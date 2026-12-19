from __future__ import annotations
import json
import logging
import os
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
import numpy as np
from src.ai.search_agent import DEFAULT_PLAYBOOKS_DIR, DeckPlaybook, SearchInferenceBattleAgent
from src.ai.weighted_agent import WeightedBattleAgent
from src.ai.weights import AIWeights
from src.battle.battle_engine import BattleEngine
from src.engine.engine import ACTION_ATTACK_START, ACTION_CHOICE_START, ACTION_MANA_CHARGE_START, ACTION_PASS, ACTION_PLAY_HAND_START, ACTION_PLAY_MANA_START, ACTION_TRIGGER_START, NUM_ACTIONS
from src.engine.models import CIV_ORDER
from src.engine.state import MAX_BZ_SLOTS, MAX_HAND_SLOTS
from src.env.kifu_feedback_features import KIFU_FEEDBACK_OBS_DIM, encode_kifu_feedback_features
from src.env.observation_v5 import ACTION_DIM_COMBINE_V5, ACTION_PASS_V5, BATTLE_OBS_V5_DIM, NUM_ACTIONS_V5, V5_CHOICE_SLOTS, encode_battle_observation_v5
from src.env.observation import BZ_FEAT_DIM, CARD_ID_BITS, HAND_FEAT_DIM, OBS_DIM
from src.env.opponent_belief import BATTLE_OBS_V2_DIM, encode_opponent_belief_extension
logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCAL_OUTPUTS_DIR = PROJECT_ROOT / 'outputs'
DEFAULT_LOCAL_MODELS_DIR = DEFAULT_LOCAL_OUTPUTS_DIR / 'models'
DEFAULT_LOCAL_PLAYBOOKS_DIR = DEFAULT_PLAYBOOKS_DIR
DEFAULT_GCS_CACHE_DIR = Path('/tmp/dm_models')
AI_POLICY_MODE_META: list[dict[str, str]] = [{'id': 'direct_ppo', 'name': '純PPO推論（Stage2評価条件・即応答）', 'description': '学習済みMaskablePPOのActor方策を直接実行します（Stage2 83.9%と同一条件・高速）。'}, {'id': 'hybrid_search', 'name': '探索＋PPOハイブリッド（PUCT探索）', 'description': 'ターン内PUCT木探索・PPO方策・DeckPlaybookを組み合わせて手を選びます。'}]
VALID_AI_POLICY_MODES = {item['id'] for item in AI_POLICY_MODE_META}
DIFFICULTY_META: list[dict[str, str]] = [{'id': 'beginner', 'name': '初級（ゆるめ重みAI）', 'description': '思考にゆらぎを入れた練習向けの重みづけAIです。'}, {'id': 'intermediate', 'name': '中級（堅実重みAI）', 'description': 'ヒューリスティック重みづけAIが堅実に手を選びます。'}, {'id': 'serious', 'name': '本気（探索＋PPO推論＋学習方針）', 'description': 'ターン内木探索・学習済みMaskablePPO推論・自己学習デッキ方針を組み合わせて最適手を選びます。'}]
VALID_DIFFICULTIES = {item['id'] for item in DIFFICULTY_META}

def _has_confirmed_lethal(attacker_breakers: list[int], opp_blockers: int, opp_shields: int) -> bool:
    if len(attacker_breakers) <= opp_blockers:
        return False
    remaining = sorted(attacker_breakers)[:len(attacker_breakers) - opp_blockers]
    if opp_shields <= 0:
        return len(remaining) >= 1
    if len(remaining) < 2:
        return False
    return sum(remaining[1:]) >= opp_shields

def _encode_card_id_bits(numeric_id: int) -> list[float]:
    return [float(numeric_id >> bit & 1) for bit in range(CARD_ID_BITS)]
CARD_ID_BITS_V3 = 10

def _encode_card_id_bits_v3(numeric_id: int) -> list[float]:
    return [float(int(numeric_id) >> bit & 1) for bit in range(CARD_ID_BITS_V3)]
PENDING_CHOICE_KINDS_V3: tuple[str, ...] = ('ADD_TO_HAND', 'CHOOSE_CARD', 'SELECT_CARD', 'SELECT_MANA', 'SELECT_MODE', 'TARGET_CREATURE')
PENDING_CHOICE_KIND_ALIASES_V3: dict[str, str] = {'MODE': 'SELECT_MODE', 'CARD': 'SELECT_CARD', 'STACK': 'TARGET_CREATURE'}

def normalize_pending_choice_kind_v3(choice_kind: str | None) -> str:
    raw = str(choice_kind or '').strip()
    return PENDING_CHOICE_KIND_ALIASES_V3.get(raw, raw)
PENDING_INTERRUPT_TYPES_V3: tuple[str, ...] = ('ATTACK_END_UNTAP', 'COUNTERATTACK', 'DDD', 'HAND_TRIGGER', 'NEO_EVO_TARGET', 'NINJA_CHANGE', 'NINJA_STRIKE', 'REV_CHANGE', 'SELECT_BREAK_SHIELD', 'TRIGGER_ORDER', 'TURN_END_DECLARE', 'YES_NO', 'SHIELD_TRIGGER', 'GUARD_STRIKE', 'MODE_SELECT', 'MEKRAID', 'DECLARE_NAME')
PENDING_EFFECT_CATEGORIES_V3: tuple[str, ...] = ('DESTROY', 'BOUNCE', 'MANA', 'TAP_FREEZE', 'DRAW_SEARCH', 'SHIELD', 'EVOLVE_PLAY', 'TRIGGER_MODE')
V3_CHOICE_CTX_DIM = 3 + len(PENDING_CHOICE_KINDS_V3) + len(PENDING_INTERRUPT_TYPES_V3) + len(PENDING_EFFECT_CATEGORIES_V3)
V3_CAND_SLOTS = 17
V3_CAND_FEAT_DIM = 22
BATTLE_OBS_V3_DELTA_DIM = MAX_HAND_SLOTS * CARD_ID_BITS_V3 + MAX_BZ_SLOTS * CARD_ID_BITS_V3 + V3_CHOICE_CTX_DIM + V3_CAND_SLOTS * V3_CAND_FEAT_DIM
BATTLE_OBS_V3_DIM = BATTLE_OBS_V2_DIM + BATTLE_OBS_V3_DELTA_DIM
V4_HIST_SLOTS = 12
V4_HIST_FEAT_DIM = 24
BATTLE_OBS_V4_EXT_DIM = V4_HIST_SLOTS * V4_HIST_FEAT_DIM
BATTLE_OBS_V4_DIM = BATTLE_OBS_V3_DIM + BATTLE_OBS_V4_EXT_DIM
BATTLE_OBS_V4B_EXT_DIM = KIFU_FEEDBACK_OBS_DIM
BATTLE_OBS_V4B_DIM = BATTLE_OBS_V4_DIM + BATTLE_OBS_V4B_EXT_DIM
OBS_VERSION_V1 = 'v1'
OBS_VERSION_V2 = 'v2'
OBS_VERSION_V3 = 'v3'
OBS_VERSION_V4 = 'v4'
OBS_VERSION_V4B = 'v4b'
OBS_VERSION_V5 = 'v5'
OBS_VERSION_LEGACY_288 = 'legacy_288'
VALID_OBS_VERSIONS = (OBS_VERSION_V1, OBS_VERSION_V2, OBS_VERSION_V3, OBS_VERSION_V4, OBS_VERSION_V4B, OBS_VERSION_V5, OBS_VERSION_LEGACY_288)
LEGACY_288_OBS_DIM = 288

def get_battle_obs_dim(obs_version: str=OBS_VERSION_V1) -> int:
    if obs_version == OBS_VERSION_V1:
        return OBS_DIM
    if obs_version == OBS_VERSION_V2:
        return BATTLE_OBS_V2_DIM
    if obs_version == OBS_VERSION_V3:
        return BATTLE_OBS_V3_DIM
    if obs_version == OBS_VERSION_V5:
        return BATTLE_OBS_V5_DIM
    if obs_version == OBS_VERSION_V4:
        return BATTLE_OBS_V4_DIM
    if obs_version == OBS_VERSION_V4B:
        return BATTLE_OBS_V4B_DIM
    if obs_version == OBS_VERSION_LEGACY_288:
        return LEGACY_288_OBS_DIM
    raise ValueError(f'Unsupported obs_version: {obs_version!r}. Expected one of {VALID_OBS_VERSIONS}.')

def infer_model_obs_dim(model: Any) -> int | None:
    obs_space = getattr(model, 'observation_space', None)
    if obs_space is None:
        return None
    spaces = getattr(obs_space, 'spaces', None)
    if isinstance(spaces, dict) and 'obs' in spaces:
        shape = getattr(spaces['obs'], 'shape', None)
    else:
        shape = getattr(obs_space, 'shape', None)
    if shape and len(shape) >= 1 and (shape[0] is not None):
        return int(shape[0])
    return None

def infer_model_obs_version(model: Any) -> str:
    dim = infer_model_obs_dim(model)
    if dim == LEGACY_288_OBS_DIM:
        return OBS_VERSION_LEGACY_288
    if dim == BATTLE_OBS_V5_DIM:
        return OBS_VERSION_V5
    if dim == BATTLE_OBS_V4B_DIM:
        return OBS_VERSION_V4B
    if dim == BATTLE_OBS_V4_DIM:
        return OBS_VERSION_V4
    if dim == BATTLE_OBS_V3_DIM:
        return OBS_VERSION_V3
    if dim == BATTLE_OBS_V2_DIM:
        return OBS_VERSION_V2
    return OBS_VERSION_V1

def _encode_battle_observation_v1(engine: BattleEngine) -> np.ndarray:
    obs = np.zeros(OBS_DIM, dtype=np.float32)
    st = engine.state
    me = st.players[st.decision_player]
    opp = st.players[1 - st.decision_player]
    obs[0] = min(st.global_turn / 15.0, 1.0)
    obs[1] = 1.0 if st.phase == 'MANA_CHARGE' else 0.0
    obs[2] = 1.0 if st.phase == 'MAIN' else 0.0
    obs[3] = 1.0 if st.phase in ('ATTACK', 'ATTACK_DECLARE') else 0.0
    obs[4] = min(len(me.hand) / float(MAX_HAND_SLOTS), 1.0)
    obs[5] = min(len(me.battle_zone) / float(MAX_BZ_SLOTS), 1.0)
    obs[6] = min(len(me.mana_zone) / 15.0, 1.0)
    obs[7] = min(me.untapped_mana_count() / 15.0, 1.0)
    obs[8] = min(len(me.graveyard) / 40.0, 1.0)
    obs[9] = min(len(me.deck) / 40.0, 1.0)
    obs[10] = min(len(me.shields) / 5.0, 1.0)
    obs[11] = min(len(opp.shields) / 5.0, 1.0)
    obs[12] = min(len(opp.battle_zone) / float(MAX_BZ_SLOTS), 1.0)
    obs[13] = min(len(opp.hand) / float(MAX_HAND_SLOTS), 1.0)
    obs[14] = 1.0 if st.global_turn == 1 else 0.0
    obs[15] = 1.0 if st.phase != 'MANA_CHARGE' else 0.0
    offset = 16
    for i, card in enumerate(me.hand[:MAX_HAND_SLOTS]):
        base = offset + i * HAND_FEAT_DIM
        cd = card.card_def
        obs[base] = 1.0
        bits = _encode_card_id_bits(cd.numeric_id)
        obs[base + 1:base + 1 + CARD_ID_BITS] = bits
        obs[base + 7] = min(cd.cost / 12.0, 1.0)
        obs[base + 8] = 1.0 if cd.is_multicolor() else 0.0
        obs[base + 9] = 1.0 if cd.is_key_card else 0.0
        obs[base + 10] = 1.0 if cd.is_boost_card else 0.0
        for c_idx, civ in enumerate(CIV_ORDER):
            obs[base + 11 + c_idx] = 1.0 if cd.civs & civ else 0.0
    offset += MAX_HAND_SLOTS * HAND_FEAT_DIM
    for i, stack in enumerate(me.battle_zone[:MAX_BZ_SLOTS]):
        base = offset + i * BZ_FEAT_DIM
        cd = stack.top_card.card_def
        obs[base] = 1.0
        obs[base + 1:base + 1 + CARD_ID_BITS] = _encode_card_id_bits(cd.numeric_id)
        obs[base + 7] = 1.0 if stack.tapped else 0.0
        can_atk = engine._can_stack_attack_normal(me, stack)
        obs[base + 8] = 0.0 if can_atk else 1.0
        obs[base + 9] = min(stack.total_cards / 10.0, 1.0)
        obs[base + 10] = min(engine._stack_effective_power(me, stack) / 20000.0, 1.0)
        obs[base + 11] = min(engine._stack_breakers_for(me, stack) / 5.0, 1.0)
        for c_idx, civ in enumerate(CIV_ORDER):
            obs[base + 12 + c_idx] = 1.0 if cd.civs & civ else 0.0
    offset += MAX_BZ_SLOTS * BZ_FEAT_DIM
    mana_civs = me.mana_civs()
    for c_idx, civ in enumerate(CIV_ORDER):
        obs[offset + c_idx] = 1.0 if mana_civs & civ else 0.0
        cnt = sum((1 for c in me.mana_zone if not me.is_mana_face_down(c) and c.card_def.civs & civ))
        obs[offset + 5 + c_idx] = min(cnt / 10.0, 1.0)
    opp_creatures = [s for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed)]
    opp_untapped = [s for s in opp_creatures if not s.tapped]
    opp_blockers = sum((1 for s in opp_untapped if BattleEngine._stack_has_blocker(s)))
    opp_untapped_breaker_list = [max(1, engine._stack_breakers_for(opp, s)) for s in opp_untapped]
    opp_breakers = sum(opp_untapped_breaker_list)
    opp_max_power = max((engine._stack_effective_power(opp, s) for s in opp_creatures), default=0)
    opp_max_stack = max((s.total_cards for s in opp_creatures), default=0)
    my_ready = [s for s in me.battle_zone if engine._is_stack_creature(me, s) and (not s.is_sealed) and engine._can_stack_attack_normal(me, s)]
    my_ready_breaker_list = [max(1, engine._stack_breakers_for(me, s)) for s in my_ready]
    my_ready_breakers = sum(my_ready_breaker_list)
    my_blockers = sum((1 for s in me.battle_zone if engine._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped) and BattleEngine._stack_has_blocker(s)))
    obs[offset + 10] = min(len(opp.battle_zone) / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 11] = min(len(opp_untapped) / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 12] = min(opp_blockers / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 13] = min((len(opp.battle_zone) - len(opp_untapped)) / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 14] = min(opp_breakers / 10.0, 1.0)
    obs[offset + 15] = min(opp_max_power / 20000.0, 1.0)
    obs[offset + 16] = min(opp_max_stack / 10.0, 1.0)
    obs[offset + 17] = 1.0 if _has_confirmed_lethal(opp_untapped_breaker_list, my_blockers, len(me.shields)) else 0.0
    obs[offset + 18] = min(len(opp.mana_zone) / 15.0, 1.0)
    obs[offset + 19] = min(len(opp.graveyard) / 40.0, 1.0)
    obs[offset + 20] = min(my_ready_breakers / 10.0, 1.0)
    obs[offset + 21] = min(len(my_ready) / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 22] = min(my_blockers / float(MAX_BZ_SLOTS), 1.0)
    obs[offset + 23] = 1.0 if _has_confirmed_lethal(my_ready_breaker_list, opp_blockers, len(opp.shields)) else 0.0
    obs[offset + 24] = 1.0 if st.turn_player == st.decision_player else 0.0
    obs[offset + 25] = 1.0 if st.phase == 'BLOCK_DECLARE' else 0.0
    obs[offset + 26] = 1.0 if st.phase == 'EFFECT_CHOICE' else 0.0
    obs[offset + 27] = min(opp.untapped_mana_count() / 15.0, 1.0)
    opp_mana_civs = opp.mana_civs()
    obs[offset + 28] = sum((1 for civ in CIV_ORDER if opp_mana_civs & civ)) / 5.0
    obs[offset + 29] = min(len(me.graveyard) / 40.0, 1.0)
    obs[offset + 30] = min(len(opp.shields) / 5.0, 1.0)
    obs[offset + 31] = min(len(opp.deck) / 40.0, 1.0)
    own_hidden = list(me.deck) + list(me.shields)
    n_own_hidden = max(1, len(own_hidden))
    for c_idx, civ in enumerate(CIV_ORDER):
        obs[offset + 32 + c_idx] = sum((1 for c in own_hidden if c.card_def.civs & civ)) / n_own_hidden
    obs[offset + 37] = sum((1 for c in own_hidden if not c.card_def.is_multicolor())) / n_own_hidden
    obs[offset + 38] = sum((1 for c in own_hidden if c.card_def.is_multicolor())) / n_own_hidden
    obs[offset + 39] = sum((1 for c in own_hidden if c.card_def.is_boost_card or c.card_def.is_key_card)) / n_own_hidden
    for i, stack in enumerate(opp.battle_zone[:4]):
        sb = offset + 40 + i * 4
        obs[sb] = 1.0
        obs[sb + 1] = 1.0 if stack.tapped else 0.0
        obs[sb + 2] = 1.0 if stack.has_blocker() else 0.0
        obs[sb + 3] = min(engine._stack_effective_power(opp, stack) / 20000.0, 1.0)
    offset += 56
    raw_pc = st.pending_choice
    pc = raw_pc if raw_pc is not None and raw_pc.owner_id == me.player_id else None
    if pc is not None:
        obs[offset] = 1.0
        obs[offset + 1] = 1.0 if pc.choice_kind == 'ADD_TO_HAND' else 0.0
        obs[offset + 2] = 1.0 if pc.choice_kind == 'TARGET_CREATURE' else 0.0
        obs[offset + 3] = 1.0 if pc.choice_kind == 'SELECT_CARD' else 0.0
        obs[offset + 4] = 1.0 if pc.allow_pass else 0.0
        n_cands = max(len(pc.candidates), len(pc.target_instance_ids))
        obs[offset + 5] = min(n_cands / 17.0, 1.0)
    if st.phase == 'BLOCK_DECLARE' and st.pending_attacker_id is not None:
        obs[offset + 6] = 1.0
        atk_stack = opp.find_stack(st.pending_attacker_id)
        if atk_stack is not None:
            obs[offset + 7] = min(engine._stack_effective_power(opp, atk_stack) / 20000.0, 1.0)
            obs[offset + 8] = min(engine._stack_breakers_for(opp, atk_stack) / 5.0, 1.0)
        obs[offset + 9] = 1.0 if len(me.shields) == 0 else 0.0
    for c_idx, civ in enumerate(CIV_ORDER):
        obs[offset + 10 + c_idx] = 1.0 if opp_mana_civs & civ else 0.0
    itype = str(pc.meta.get('interrupt_type', '')) if pc is not None else ''
    obs[offset + 15] = min(st.creatures_entered_this_turn / 6.0, 1.0)
    obs[offset + 16] = 1.0 if st.ninja_strike_used_this_attack else 0.0
    obs[offset + 17] = 1.0 if itype in ('SHIELD_TRIGGER', 'GUARD_STRIKE', 'NINJA_STRIKE', 'NINJA_CHANGE', 'COUNTERATTACK', 'TURN_END_DECLARE') else 0.0
    obs[offset + 18] = 1.0 if itype in ('DDD', 'REV_CHANGE', 'HAND_TRIGGER') else 0.0
    obs[offset + 19] = 1.0 if itype in ('MODE_SELECT', 'YES_NO', 'MEKRAID', 'DECLARE_NAME') else 0.0
    offset += 20
    cand_defs: list[tuple[Any, float]] = []
    if pc is not None:
        if pc.candidates:
            for c in pc.candidates[:17]:
                cand_defs.append((c.card_def, 1.0 if c.card_def.is_key_card else 0.0))
        elif pc.target_instance_ids:
            for tid in pc.target_instance_ids[:17]:
                if tid is None:
                    continue
                st_target = opp.find_stack(tid) or me.find_stack(tid)
                if st_target is not None:
                    cand_defs.append((st_target.top_card.card_def, min(st_target.effective_power() / 20000.0, 1.0)))
    else:
        for stack in opp.battle_zone[:17]:
            cand_defs.append((stack.top_card.card_def, 0.0 if stack.tapped else 1.0))
    for slot, (cd, extra) in enumerate(cand_defs[:17]):
        cb = offset + slot * 14
        obs[cb] = 1.0
        obs[cb + 1:cb + 1 + CARD_ID_BITS] = _encode_card_id_bits(cd.numeric_id)
        obs[cb + 7] = min(cd.cost / 12.0, 1.0)
        obs[cb + 8] = min(extra, 1.0)
        for c_idx, civ in enumerate(CIV_ORDER):
            obs[cb + 9 + c_idx] = 1.0 if cd.civs & civ else 0.0
    np.clip(obs, 0.0, 1.0, out=obs)
    return obs

def encode_battle_observation_v2(engine: BattleEngine) -> np.ndarray:
    base = _encode_battle_observation_v1(engine)
    ext = encode_opponent_belief_extension(engine)
    out = np.empty(BATTLE_OBS_V2_DIM, dtype=np.float32)
    out[:OBS_DIM] = base
    out[OBS_DIM:] = ext
    return out

def _classify_pending_effect_categories(effect_id: str, prompt: str) -> list[float]:
    eid = (effect_id or '').upper()
    pr = prompt or ''
    cats = [0.0] * len(PENDING_EFFECT_CATEGORIES_V3)
    if any((k in eid for k in ('DESTROY', 'SLAYER', 'KILL'))) or '破壊' in pr:
        cats[0] = 1.0
    if any((k in eid for k in ('BOUNCE', 'RETURN_HAND', 'HAND'))) or '手札に戻' in pr:
        cats[1] = 1.0
    if any((k in eid for k in ('MANA', 'BOOST'))) or 'マナ' in pr:
        cats[2] = 1.0
    if any((k in eid for k in ('TAP', 'FREEZE', 'GS', 'GUARD_STRIKE'))) or ('タップ' in pr or '攻撃できない' in pr):
        cats[3] = 1.0
    if any((k in eid for k in ('DRAW', 'SEARCH', 'ADD_TO_HAND', 'LOOK', 'REVEAL'))) or ('引く' in pr or '手札に加' in pr):
        cats[4] = 1.0
    if any((k in eid for k in ('SHIELD', 'BREAK', 'ST'))) or ('シールド' in pr or 'ブレイク' in pr):
        cats[5] = 1.0
    if any((k in eid for k in ('EVO', 'NEO', 'PLAY', 'SUMMON', 'CAST', 'DDD', 'REV_CHANGE', 'MEKRAID'))) or ('進化' in pr or '出' in pr or '唱' in pr):
        cats[6] = 1.0
    if any((k in eid for k in ('MODE', 'YES_NO', 'TRIGGER', 'ORDER', 'CHOICE'))) or ('モード' in pr or '誘発' in pr or '使いますか' in pr):
        cats[7] = 1.0
    return cats

def _infer_candidate_zone_code(card_obj: Any, me: Any, opp: Any, pc_meta: dict[str, Any]) -> tuple[float, float]:
    uid = getattr(card_obj, 'uid', None)
    if uid is not None:
        if any((c.uid == uid for c in me.hand)):
            return (1.0, 0.2)
        if any((s.top_card.uid == uid for s in me.battle_zone)):
            return (1.0, 0.4)
        if any((c.uid == uid for c in me.mana_zone)):
            return (1.0, 0.6)
        if any((c.uid == uid for c in me.graveyard)):
            return (1.0, 0.8)
        if any((c.uid == uid for c in me.shields)):
            return (1.0, 1.0)
        if any((s.top_card.uid == uid for s in opp.battle_zone)):
            return (0.0, 0.4)
        if any((c.uid == uid for c in opp.mana_zone)):
            return (0.0, 0.6)
        if any((c.uid == uid for c in opp.graveyard)):
            return (0.0, 0.8)
        if any((c.uid == uid for c in opp.shields)):
            return (0.0, 1.0)
    z = str(pc_meta.get('source_zone', pc_meta.get('zone', ''))).upper()
    if 'HAND' in z:
        return (1.0, 0.2)
    if 'BATTLE' in z or 'BZ' in z:
        return (1.0, 0.4)
    if 'MANA' in z:
        return (1.0, 0.6)
    if 'GRAVE' in z:
        return (1.0, 0.8)
    if 'SHIELD' in z or 'DECK' in z or 'REVEAL' in z:
        return (1.0, 1.0)
    return (1.0, 0.0)

def encode_battle_observation_v3(engine: BattleEngine) -> np.ndarray:
    base_v2 = encode_battle_observation_v2(engine)
    out = np.zeros(BATTLE_OBS_V3_DIM, dtype=np.float32)
    out[:BATTLE_OBS_V2_DIM] = base_v2
    st = engine.state
    me = st.players[st.decision_player]
    opp = st.players[1 - st.decision_player]
    pos = BATTLE_OBS_V2_DIM
    for i, card in enumerate(me.hand[:MAX_HAND_SLOTS]):
        b = pos + i * CARD_ID_BITS_V3
        out[b:b + CARD_ID_BITS_V3] = _encode_card_id_bits_v3(card.card_def.numeric_id)
    pos += MAX_HAND_SLOTS * CARD_ID_BITS_V3
    for i, stack in enumerate(me.battle_zone[:MAX_BZ_SLOTS]):
        b = pos + i * CARD_ID_BITS_V3
        out[b:b + CARD_ID_BITS_V3] = _encode_card_id_bits_v3(stack.top_card.card_def.numeric_id)
    pos += MAX_BZ_SLOTS * CARD_ID_BITS_V3
    raw_pc = st.pending_choice
    pc = raw_pc if raw_pc is not None and raw_pc.owner_id == me.player_id else None
    if pc is not None:
        out[pos] = 1.0
        out[pos + 1] = 1.0 if pc.allow_pass else 0.0
        n_cands = max(len(pc.candidates), len(pc.target_instance_ids), len(getattr(pc, 'candidate_labels', []) or []))
        out[pos + 2] = min(n_cands / float(V3_CAND_SLOTS), 1.0)
        ck = normalize_pending_choice_kind_v3(pc.choice_kind)
        for idx_k, k_name in enumerate(PENDING_CHOICE_KINDS_V3):
            if ck == k_name:
                out[pos + 3 + idx_k] = 1.0
                break
        it_offset = pos + 3 + len(PENDING_CHOICE_KINDS_V3)
        itype = str((pc.meta or {}).get('interrupt_type', '') or '')
        for idx_it, it_name in enumerate(PENDING_INTERRUPT_TYPES_V3):
            if itype == it_name:
                out[it_offset + idx_it] = 1.0
                break
        cat_offset = it_offset + len(PENDING_INTERRUPT_TYPES_V3)
        out[cat_offset:cat_offset + len(PENDING_EFFECT_CATEGORIES_V3)] = _classify_pending_effect_categories(str(pc.effect_id or ''), str(pc.prompt or ''))
    pos += V3_CHOICE_CTX_DIM
    if pc is not None:
        pc_meta = pc.meta or {}
        labels = list(getattr(pc, 'candidate_labels', []) or [])
        n_slots = min(V3_CAND_SLOTS, max(len(pc.candidates), len(pc.target_instance_ids), len(labels)))
        ck_norm = normalize_pending_choice_kind_v3(pc.choice_kind)
        is_mode_like = ck_norm in ('SELECT_MODE',) or str(pc_meta.get('interrupt_type', '')) in ('YES_NO', 'MODE_SELECT', 'TRIGGER_ORDER', 'DECLARE_NAME') or (len(labels) > 0 and (not pc.candidates) and (not pc.target_instance_ids))
        for slot in range(n_slots):
            cb = pos + slot * V3_CAND_FEAT_DIM
            out[cb] = 1.0
            cd = None
            power_extra = 0.0
            owner_flag = 1.0
            zone_code = 0.0
            if slot < len(pc.target_instance_ids) and pc.target_instance_ids[slot] is not None:
                tid = pc.target_instance_ids[slot]
                me_st = me.find_stack(tid)
                opp_st = opp.find_stack(tid) if me_st is None else None
                st_target = me_st if me_st is not None else opp_st
                if st_target is not None:
                    cd = st_target.top_card.card_def
                    owner_flag = 1.0 if me_st is not None else 0.0
                    zone_code = 0.4
                    power_extra = min(engine._stack_effective_power(me if me_st is not None else opp, st_target) / 20000.0, 1.0)
            if cd is None and slot < len(pc.candidates) and (pc.candidates[slot] is not None):
                c_obj = pc.candidates[slot]
                cd = getattr(c_obj, 'card_def', None)
                if cd is not None:
                    owner_flag, zone_code = _infer_candidate_zone_code(c_obj, me, opp, pc_meta)
                    power_extra = min(cd.power / 20000.0, 1.0) if cd.power > 0 else 1.0 if cd.is_key_card else 0.0
            if cd is not None:
                out[cb + 1:cb + 1 + CARD_ID_BITS_V3] = _encode_card_id_bits_v3(cd.numeric_id)
                out[cb + 11] = min(cd.cost / 12.0, 1.0)
                out[cb + 12] = min(power_extra, 1.0)
                for c_idx, civ in enumerate(CIV_ORDER):
                    out[cb + 13 + c_idx] = 1.0 if cd.civs & civ else 0.0
            out[cb + 18] = owner_flag
            out[cb + 19] = zone_code
            out[cb + 20] = (slot + 1) / float(V3_CAND_SLOTS)
            out[cb + 21] = 1.0 if is_mode_like else 0.0
    else:
        for slot, stack in enumerate(opp.battle_zone[:V3_CAND_SLOTS]):
            cb = pos + slot * V3_CAND_FEAT_DIM
            cd = stack.top_card.card_def
            out[cb] = 1.0
            out[cb + 1:cb + 1 + CARD_ID_BITS_V3] = _encode_card_id_bits_v3(cd.numeric_id)
            out[cb + 11] = min(cd.cost / 12.0, 1.0)
            out[cb + 12] = min(engine._stack_effective_power(opp, stack) / 20000.0, 1.0)
            for c_idx, civ in enumerate(CIV_ORDER):
                out[cb + 13 + c_idx] = 1.0 if cd.civs & civ else 0.0
            out[cb + 18] = 0.0
            out[cb + 19] = 0.4
            out[cb + 20] = (slot + 1) / float(V3_CAND_SLOTS)
            out[cb + 21] = 0.0
    np.clip(out, 0.0, 1.0, out=out)
    return out
_V4_ACTION_KIND_IDX: dict[str, int] = {'MANA_CHARGE': 0, 'PLAY_CARD': 1, 'PLAY_MANA': 1, 'PLAY_GRAVE': 1, 'NIGHT_RUSH': 1, 'GALAXHIELD': 1, 'MUGEN_CLIMB': 1, 'FUSHIGIVERSE': 1, 'PLAY_DECK_TOP': 1, 'DIMENSION_COMBINE': 1, 'PLAY_SPELL': 2, 'CROSS': 3, 'HYPER': 3, 'STAY_BURST': 3, 'ATTACK': 4, 'BLOCK': 5, 'GUARDMAN': 5, 'CHOOSE_CARD': 6, 'TARGET_EFFECT': 6, 'RESOLVE_CHOICE': 6, 'PASS': 7}

def encode_battle_observation_v4(engine: BattleEngine) -> np.ndarray:
    base_v3 = encode_battle_observation_v3(engine)
    out = np.zeros(BATTLE_OBS_V4_DIM, dtype=np.float32)
    out[:BATTLE_OBS_V3_DIM] = base_v3
    st = engine.state
    dp = int(st.decision_player)
    cur_turn = int(st.global_turn)
    hist = getattr(st, 'action_history', None) or []
    recent = list(reversed(hist[-V4_HIST_SLOTS:]))
    for slot, rec in enumerate(recent):
        hb = BATTLE_OBS_V3_DIM + slot * V4_HIST_FEAT_DIM
        out[hb + 0] = 1.0
        out[hb + 1] = 1.0 if int(rec.get('actor', dp)) != dp else 0.0
        turn_delta = max(0, cur_turn - int(rec.get('turn', cur_turn)))
        out[hb + 2] = min(turn_delta / 10.0, 1.0)
        k_idx = _V4_ACTION_KIND_IDX.get(str(rec.get('kind', 'PASS')), 7)
        out[hb + 3 + k_idx] = 1.0
        nid = int(rec.get('numeric_id', 0) or 0)
        if nid > 0:
            out[hb + 11:hb + 11 + CARD_ID_BITS_V3] = _encode_card_id_bits_v3(nid)
        out[hb + 21] = min(float(rec.get('cost', 0) or 0) / 12.0, 1.0)
        out[hb + 22] = 1.0 if rec.get('is_multicolor') else 0.0
        out[hb + 23] = 1.0 if rec.get('is_st_or_gs') else 0.0
    np.clip(out, 0.0, 1.0, out=out)
    return out

def get_battle_action_dim(obs_version: str=OBS_VERSION_V1) -> int:
    return NUM_ACTIONS_V5 if obs_version == OBS_VERSION_V5 else NUM_ACTIONS

def infer_model_action_dim(model: Any) -> int:
    act_space = getattr(model, 'action_space', None)
    n = getattr(act_space, 'n', None)
    if isinstance(n, (int, np.integer)) and int(n) > 0:
        return int(n)
    if infer_model_obs_version(model) == OBS_VERSION_V5:
        return NUM_ACTIONS_V5
    return NUM_ACTIONS

def encode_battle_observation_v4b(engine: BattleEngine) -> np.ndarray:
    base_v4 = encode_battle_observation_v4(engine)
    ext = encode_kifu_feedback_features(engine)
    out = np.empty(BATTLE_OBS_V4B_DIM, dtype=np.float32)
    out[:BATTLE_OBS_V4_DIM] = base_v4
    out[BATTLE_OBS_V4_DIM:] = ext
    return out

def encode_battle_observation(engine: BattleEngine, *, obs_version: str=OBS_VERSION_V1, pool_card_ids: list[str] | tuple[str, ...] | None=None) -> np.ndarray:
    if obs_version == OBS_VERSION_V1:
        return _encode_battle_observation_v1(engine)
    if obs_version == OBS_VERSION_V2:
        return encode_battle_observation_v2(engine)
    if obs_version == OBS_VERSION_V3:
        return encode_battle_observation_v3(engine)
    if obs_version == OBS_VERSION_V4:
        return encode_battle_observation_v4(engine)
    if obs_version == OBS_VERSION_V5:
        return encode_battle_observation_v5(engine, pool_card_ids=pool_card_ids)
    if obs_version == OBS_VERSION_V4B:
        return encode_battle_observation_v4b(engine)
    if obs_version == OBS_VERSION_LEGACY_288:
        return encode_battle_observation_legacy_288(engine)
    raise ValueError(f'Unsupported obs_version: {obs_version!r}. Expected one of {VALID_OBS_VERSIONS}.')

def encode_battle_observation_for_model(engine: BattleEngine, model: Any, *, pool_card_ids: list[str] | tuple[str, ...] | None=None) -> np.ndarray:
    pids = pool_card_ids if pool_card_ids is not None else getattr(model, 'pool_card_ids', None)
    return encode_battle_observation(engine, obs_version=infer_model_obs_version(model), pool_card_ids=pids)

def encode_battle_observation_legacy_288(engine: BattleEngine) -> np.ndarray:
    obs = np.zeros(288, dtype=np.float32)
    st = engine.state
    me = st.players[st.decision_player]
    opp = st.players[1 - st.decision_player]
    card_id_norm = 40.0
    idx = 0
    obs[idx] = min(st.global_turn / 10.0, 1.0)
    idx += 1
    phase_bucket = 0 if st.phase == 'MANA_CHARGE' else 1 if st.phase == 'MAIN' else 3 if st.phase in ('ATTACK', 'ATTACK_DECLARE') else 5
    obs[idx + phase_bucket] = 1.0
    idx += 6
    obs[idx] = min(len(opp.shields) / 5.0, 1.0)
    obs[idx + 1] = min(len(me.deck) / 40.0, 1.0)
    obs[idx + 2] = min(me.untapped_mana_count() / 15.0, 1.0)
    obs[idx + 3] = min(len(me.mana_zone) / 15.0, 1.0)
    idx += 4
    mana_civs = me.mana_civs()
    for c_i, civ in enumerate(CIV_ORDER):
        obs[idx + c_i] = 1.0 if mana_civs & civ else 0.0
    idx += 5
    for slot in range(10):
        base = idx + slot * 10
        if slot < len(me.hand):
            cd = me.hand[slot].card_def
            obs[base + 0] = min(cd.numeric_id / card_id_norm, 1.0)
            obs[base + 1] = min(cd.cost / 10.0, 1.0)
            for c_i, civ in enumerate(CIV_ORDER):
                obs[base + 2 + c_i] = 1.0 if cd.civs & civ else 0.0
            obs[base + 7] = 1.0 if cd.is_neo_creature() else 0.0
            obs[base + 8] = 1.0 if cd.has_ddd() else 0.0
    idx += 100
    for slot in range(min(MAX_BZ_SLOTS, 8)):
        base = idx + slot * 12
        if slot < len(me.battle_zone):
            stack = me.battle_zone[slot]
            cd = stack.top_card.card_def
            obs[base + 0] = min(cd.numeric_id / card_id_norm, 1.0)
            obs[base + 1] = min(cd.power / 20000.0, 1.0)
            obs[base + 2] = min(cd.breakers / 4.0, 1.0)
            obs[base + 3] = 1.0 if stack.tapped else 0.0
            obs[base + 4] = 1.0 if not stack.tapped and (not stack.summoning_sick) else 0.0
            obs[base + 5] = 1.0 if stack.is_evolution else 0.0
            obs[base + 6] = min(stack.total_cards / 10.0, 1.0)
            obs[base + 10] = 1.0 if cd.is_dream else 0.0
    idx += 96
    obs[idx + 0] = min(len(me.graveyard) / 40.0, 1.0)
    obs[idx + 15] = min(len(me.hand) / 10.0, 1.0)
    obs[idx + 16] = min(len(me.battle_zone) / 8.0, 1.0)
    obs[idx + 22] = min(max((s.total_cards for s in me.battle_zone), default=0) / 10.0, 1.0)
    np.clip(obs, 0.0, 1.0, out=obs)
    return obs

def build_battle_action_mask_legacy_64(legal_actions: list[dict[str, Any]]) -> tuple[np.ndarray, dict[int, list[dict[str, Any]]]]:
    mask = np.zeros(64, dtype=bool)
    action_map: dict[int, list[dict[str, Any]]] = {}
    for act in legal_actions:
        kind = act['kind']
        idx = act.get('index')
        aid: int | None = None
        if kind == 'PASS':
            aid = 63
        elif kind == 'MANA_CHARGE' and isinstance(idx, int) and (0 <= idx < 10):
            aid = 0 + idx
        elif kind == 'PLAY_CARD' and isinstance(idx, int) and (0 <= idx < 10):
            aid = 10 + idx
        elif kind == 'ATTACK' and isinstance(idx, int) and (0 <= idx < 8):
            aid = 28 + idx
        if aid is not None:
            mask[aid] = True
            action_map.setdefault(aid, []).append(act)
    return (mask, action_map)

def build_battle_action_mask(legal_actions: list[dict[str, Any]], *, num_actions: int=NUM_ACTIONS) -> tuple[np.ndarray, dict[int, list[dict[str, Any]]]]:
    is_v5 = int(num_actions) == NUM_ACTIONS_V5
    n_act = NUM_ACTIONS_V5 if is_v5 else NUM_ACTIONS
    pass_aid = ACTION_PASS_V5 if is_v5 else ACTION_PASS
    dim_combine_aid = ACTION_DIM_COMBINE_V5 if is_v5 else ACTION_PASS - 1
    max_choice_idx = V5_CHOICE_SLOTS if is_v5 else ACTION_PASS - ACTION_CHOICE_START - 1
    mask = np.zeros(n_act, dtype=bool)
    action_map: dict[int, list[dict[str, Any]]] = {}
    for act in legal_actions:
        kind = act['kind']
        idx = act.get('index')
        aid: int | None = None
        if kind == 'PASS':
            aid = pass_aid
        elif kind == 'MANA_CHARGE' and isinstance(idx, int) and (0 <= idx < MAX_HAND_SLOTS):
            aid = ACTION_MANA_CHARGE_START + idx
        elif kind in ('PLAY_CARD', 'GALAXHIELD') and isinstance(idx, int) and (idx >= 0):
            aid = ACTION_PLAY_HAND_START + idx % MAX_HAND_SLOTS
        elif kind == 'MUGEN_CLIMB' and isinstance(idx, int) and (idx >= 0):
            if str(act.get('source_zone', '')).upper() == 'GRAVE':
                aid = ACTION_CHOICE_START + MAX_BZ_SLOTS + idx % MAX_BZ_SLOTS
            else:
                aid = ACTION_PLAY_HAND_START + idx % MAX_HAND_SLOTS
        elif kind in ('CROSS', 'HYPER', 'STAY_BURST', 'PLAY_DECK_TOP') and isinstance(idx, int) and (idx >= 0):
            aid = ACTION_PLAY_MANA_START + idx % MAX_BZ_SLOTS
        elif kind == 'ATTACK' and isinstance(idx, int) and (0 <= idx < MAX_BZ_SLOTS):
            aid = ACTION_ATTACK_START + idx
        elif kind == 'PLAY_SPELL' and isinstance(idx, int) and (0 <= idx < MAX_HAND_SLOTS):
            aid = ACTION_TRIGGER_START + idx
        elif kind == 'GUARDMAN' and isinstance(idx, int) and (0 <= idx < MAX_BZ_SLOTS):
            aid = ACTION_CHOICE_START + MAX_BZ_SLOTS + idx
        elif kind == 'DIMENSION_COMBINE':
            aid = dim_combine_aid
        elif kind == 'PLAY_MANA' and isinstance(idx, int) and (idx >= 0):
            aid = ACTION_CHOICE_START + idx % MAX_BZ_SLOTS
        elif kind in ('PLAY_GRAVE', 'NIGHT_RUSH', 'FUSHIGIVERSE') and isinstance(idx, int) and (idx >= 0):
            aid = ACTION_CHOICE_START + MAX_BZ_SLOTS + idx % MAX_BZ_SLOTS
        elif kind in ('BLOCK', 'CHOOSE_CARD', 'TARGET_EFFECT', 'RESOLVE_CHOICE') and isinstance(idx, int) and (0 <= idx < max_choice_idx):
            aid = ACTION_CHOICE_START + idx
        if aid is not None and 0 <= aid < n_act:
            mask[aid] = True
            action_map.setdefault(aid, []).append(act)
    return (mask, action_map)

class PlaybookRegistry:

    def __init__(self, local_playbooks_dir: Path | None=None, local_outputs_dir: Path | None=None) -> None:
        self._local_playbooks_dir = local_playbooks_dir
        self._local_outputs_dir = local_outputs_dir
        self._lock = threading.Lock()
        self._playbooks: dict[str, DeckPlaybook] = {}
        self._sources: dict[str, str] = {}

    def _resolve_local_dir(self) -> Path:
        if self._local_playbooks_dir is not None:
            return self._local_playbooks_dir
        env_dir = os.environ.get('PLAYBOOKS_DIR', '').strip()
        return Path(env_dir) if env_dir else DEFAULT_LOCAL_PLAYBOOKS_DIR

    def _resolve_outputs_dir(self) -> Path:
        if self._local_outputs_dir is not None:
            return self._local_outputs_dir
        env_dir = os.environ.get('OUTPUTS_DIR', '').strip()
        return Path(env_dir) if env_dir else DEFAULT_LOCAL_OUTPUTS_DIR

    def sync_and_load(self) -> list[str]:
        loaded: dict[str, DeckPlaybook] = {}
        sources: dict[str, str] = {}
        local_dir = self._resolve_local_dir()
        if local_dir.exists():
            for path in sorted(local_dir.glob('*_playbook.json')):
                deck_id = path.name[:-len('_playbook.json')]
                try:
                    pb = DeckPlaybook.load(path)
                    loaded[deck_id] = pb
                    sources[deck_id] = f'local:{path.name}'
                except Exception as exc:
                    logger.warning('Failed to load DeckPlaybook %s: %s', path, exc)
        staged_root = self._resolve_outputs_dir() / 'staged'
        if self._local_playbooks_dir is None and staged_root.exists():
            for deck_dir in sorted((p for p in staged_root.iterdir() if p.is_dir())):
                deck_id = deck_dir.name
                candidates = [deck_dir / 'stage3_playbook.json', deck_dir / f'{deck_id}_playbook.json']
                for pb_path in candidates:
                    if pb_path.exists():
                        try:
                            loaded[deck_id] = DeckPlaybook.load(pb_path)
                            sources[deck_id] = f'staged:{deck_id}/{pb_path.name}'
                            break
                        except Exception as exc:
                            logger.warning('Failed to load staged DeckPlaybook %s: %s', pb_path, exc)
        with self._lock:
            self._playbooks = loaded
            self._sources = sources
        return sorted(loaded.keys())

    def register_playbook(self, deck_id: str, playbook: DeckPlaybook, source: str='injected') -> None:
        with self._lock:
            self._playbooks[deck_id] = playbook
            self._sources[deck_id] = source

    def get_playbook(self, deck_id: str) -> DeckPlaybook | None:
        with self._lock:
            return self._playbooks.get(deck_id)

    def available_decks(self) -> list[str]:
        with self._lock:
            return sorted(self._playbooks.keys())

    def clear(self) -> None:
        with self._lock:
            self._playbooks.clear()
            self._sources.clear()

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            return {'loaded_playbooks': sorted(self._playbooks.keys()), 'sources': dict(self._sources)}

@dataclass
class ModelEntry:
    model_id: str
    label: str
    deck_id: str
    category: str
    path: Path | None
    source: str
    win_rate: float | None = None
    first_win_rate: float | None = None
    second_win_rate: float | None = None
    priority: int = 50
    is_recommended: bool = False

    def to_dict(self, *, loaded: bool=False) -> dict[str, Any]:
        rel_path = ''
        if self.path is not None:
            try:
                rel_path = str(self.path.relative_to(PROJECT_ROOT))
            except ValueError:
                rel_path = str(self.path)
        return {'model_id': self.model_id, 'label': self.label, 'deck_id': self.deck_id, 'category': self.category, 'path': rel_path, 'source': self.source, 'win_rate': self.win_rate, 'first_win_rate': self.first_win_rate, 'second_win_rate': self.second_win_rate, 'priority': self.priority, 'is_recommended': self.is_recommended, 'loaded': loaded}

def _stage_priority_and_label(deck_id: str, slug: str, summary_row: dict[str, Any] | None) -> tuple[int, str, bool]:
    wr = summary_row.get('win_rate') if isinstance(summary_row, dict) else None
    wr_str = f' {wr * 100:.1f}%' if isinstance(wr, (int, float)) else ''
    if 'stage2' in slug:
        return (10, f'★ Stage 2: Asymmetric Critic{wr_str} [{deck_id}]', True)
    if 'stage3' in slug:
        return (20, f'Stage 3: Asymmetric + Belief{wr_str} [{deck_id}]', False)
    if 'stage1' in slug:
        return (30, f'Stage 1: PFSP Baseline{wr_str} [{deck_id}]', False)
    title = summary_row.get('title', slug) if isinstance(summary_row, dict) else slug
    return (35, f'{title}{wr_str} [{deck_id}]', False)

class ModelRegistry:

    def __init__(self, local_models_dir: Path | None=None, gcs_cache_dir: Path=DEFAULT_GCS_CACHE_DIR, local_playbooks_dir: Path | None=None, local_outputs_dir: Path | None=None) -> None:
        self._local_models_dir = local_models_dir
        self._local_outputs_dir = local_outputs_dir
        self._gcs_cache_dir = gcs_cache_dir
        self._playbooks = PlaybookRegistry(local_playbooks_dir=local_playbooks_dir, local_outputs_dir=local_outputs_dir)
        self._lock = threading.Lock()
        self._entries: dict[str, ModelEntry] = {}
        self._models_by_id: dict[str, Any] = {}
        self._models: dict[str, Any] = {}
        self._model_sources: dict[str, str] = {}
        self._last_error: str | None = None

    def _resolve_outputs_dir(self) -> Path:
        if self._local_outputs_dir is not None:
            return self._local_outputs_dir
        env_dir = os.environ.get('OUTPUTS_DIR', '').strip()
        return Path(env_dir) if env_dir else DEFAULT_LOCAL_OUTPUTS_DIR

    def _resolve_local_dir(self) -> Path:
        if self._local_models_dir is not None:
            return self._local_models_dir
        env_dir = os.environ.get('MODELS_DIR', '').strip()
        return Path(env_dir) if env_dir else self._resolve_outputs_dir() / 'models'

    def _download_from_gcs(self) -> list[Path]:
        bucket_name = os.environ.get('MODELS_GCS_BUCKET', '').strip()
        if not bucket_name:
            return []
        prefix = os.environ.get('MODELS_GCS_PREFIX', 'models/').strip()
        try:
            from google.cloud import storage
        except ImportError:
            logger.warning('google-cloud-storage is not installed; skipping GCS model download.')
            return []
        downloaded: list[Path] = []
        self._gcs_cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            client = storage.Client()
            bucket = client.bucket(bucket_name)
            for blob in bucket.list_blobs(prefix=prefix):
                if not blob.name.endswith('_ppo.zip'):
                    continue
                filename = Path(blob.name).name
                dest = self._gcs_cache_dir / filename
                blob.download_to_filename(str(dest))
                downloaded.append(dest)
                logger.info('Downloaded PPO model from gs://%s/%s -> %s', bucket_name, blob.name, dest)
        except Exception as exc:
            self._last_error = f'GCS download failed: {exc}'
            logger.warning("Failed to download models from GCS bucket '%s': %s", bucket_name, exc)
        return downloaded

    def _load_ppo_zip(self, path: Path) -> Any | None:
        try:
            import torch
            threads = int(os.environ.get('TORCH_NUM_THREADS', '2'))
            torch.set_num_threads(max(1, threads))
        except ImportError:
            pass
        try:
            from sb3_contrib import MaskablePPO
        except ImportError:
            self._last_error = 'sb3_contrib not installed'
            logger.info('sb3_contrib is not installed; PPO models disabled (WeightedBattleAgent fallback active).')
            return None
        custom_objs = {'learning_rate': 0.0, 'lr_schedule': lambda _: 0.0, 'clip_range': lambda _: 0.2}
        try:
            from src.ai.asymmetric_policy import build_asymmetric_ppo_classes
            _, AsymPPO = build_asymmetric_ppo_classes()
            try:
                return AsymPPO.load(str(path), device='cpu', custom_objects=custom_objs)
            except Exception:
                return MaskablePPO.load(str(path), device='cpu', custom_objects=custom_objs)
        except Exception as exc:
            self._last_error = f'Failed to load {path.name}: {exc}'
            logger.warning('Failed to load PPO model %s: %s', path, exc)
            return None

    def _discover_entries(self) -> dict[str, ModelEntry]:
        entries: dict[str, ModelEntry] = {}
        outputs_dir = self._resolve_outputs_dir()
        staged_root = outputs_dir / 'staged'
        if self._local_models_dir is None and staged_root.exists():
            for deck_dir in sorted((p for p in staged_root.iterdir() if p.is_dir())):
                deck_id = deck_dir.name
                summary_by_file: dict[str, dict[str, Any]] = {}
                summary_path = deck_dir / 'staged_summary.json'
                if summary_path.exists():
                    try:
                        summary_data = json.loads(summary_path.read_text(encoding='utf-8'))
                        for row in summary_data.get('results', []):
                            mf = row.get('model_file')
                            if mf and mf not in summary_by_file:
                                summary_by_file[mf] = row
                    except Exception as exc:
                        logger.warning('Failed to parse %s: %s', summary_path, exc)
                for path in sorted(deck_dir.glob('*_ppo.zip')):
                    slug = path.name[:-len('_ppo.zip')]
                    row = summary_by_file.get(path.name)
                    priority, label, is_rec = _stage_priority_and_label(deck_id, slug, row)
                    model_id = f'staged:{deck_id}:{slug}'
                    entries[model_id] = ModelEntry(model_id=model_id, label=label, deck_id=deck_id, category='staged', path=path, source=f'staged:{deck_id}/{path.name}', win_rate=row.get('win_rate') if isinstance(row, dict) else None, first_win_rate=row.get('first_win_rate') if isinstance(row, dict) else None, second_win_rate=row.get('second_win_rate') if isinstance(row, dict) else None, priority=priority, is_recommended=is_rec)
        league_root = outputs_dir / 'battle_league'
        if self._local_models_dir is None and league_root.exists():
            for path in sorted(league_root.glob('*_ppo.zip')):
                stem = path.name[:-len('_ppo.zip')]
                deck_id = stem.removesuffix('_battle')
                model_id = f'battle_league:{stem}'
                entries[model_id] = ModelEntry(model_id=model_id, label=f'Phase 1 Battle League PFSP [{deck_id}]', deck_id=deck_id, category='battle_league', path=path, source=f'battle_league:{path.name}', priority=40, is_recommended=False)
        local_dir = self._resolve_local_dir()
        if local_dir.exists():
            for path in sorted(local_dir.glob('*_ppo.zip')):
                deck_id = path.name[:-len('_ppo.zip')]
                model_id = f'models:{deck_id}'
                entries[model_id] = ModelEntry(model_id=model_id, label=f'Solitaire pure_win PPO [{deck_id}]', deck_id=deck_id, category='solitaire', path=path, source=f'local:{path.name}', priority=50, is_recommended=False)
        for path in self._download_from_gcs():
            deck_id = path.name[:-len('_ppo.zip')]
            model_id = f'gcs:{deck_id}'
            entries[model_id] = ModelEntry(model_id=model_id, label=f'GCS PPO [{deck_id}]', deck_id=deck_id, category='gcs', path=path, source=f'gcs:{path.name}', priority=35, is_recommended=False)
        return entries

    def _sorted_entries_locked(self) -> list[ModelEntry]:
        return sorted(self._entries.values(), key=lambda e: (e.priority, e.model_id))

    def sync_and_load(self, *, preload_default: bool=False) -> list[str]:
        discovered = self._discover_entries()
        with self._lock:
            injected_entries = {mid: ent for mid, ent in self._entries.items() if ent.category == 'injected'}
            merged = dict(discovered)
            merged.update(injected_entries)
            self._entries = merged
            for mid in list(self._models_by_id.keys()):
                if mid not in self._entries:
                    self._models_by_id.pop(mid, None)
            self._rebuild_deck_sources_locked()
        self._playbooks.sync_and_load()
        if preload_default:
            default_id = self.default_model_id()
            if default_id is not None:
                self.get_model_by_id(default_id)
        return self.available_decks()

    def _rebuild_deck_sources_locked(self) -> None:
        sources: dict[str, str] = {}
        for entry in self._sorted_entries_locked():
            if entry.deck_id not in sources:
                sources[entry.deck_id] = entry.source
        self._model_sources = sources

    def register_model(self, deck_id: str, model: Any, source: str='injected', *, model_id: str | None=None, label: str | None=None, priority: int=5) -> str:
        mid = model_id or f'injected:{deck_id}'
        entry = ModelEntry(model_id=mid, label=label or f'{deck_id} ({source})', deck_id=deck_id, category='injected', path=None, source=source, priority=priority, is_recommended=False)
        with self._lock:
            self._entries[mid] = entry
            self._models_by_id[mid] = model
            self._models[deck_id] = model
            self._rebuild_deck_sources_locked()
        return mid

    def register_playbook(self, deck_id: str, playbook: DeckPlaybook, source: str='injected') -> None:
        self._playbooks.register_playbook(deck_id, playbook, source=source)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._models_by_id.clear()
            self._models.clear()
            self._model_sources.clear()
            self._last_error = None
        self._playbooks.clear()

    def default_model_id(self) -> str | None:
        with self._lock:
            ordered = self._sorted_entries_locked()
            return ordered[0].model_id if ordered else None

    def get_entry(self, model_id: str) -> ModelEntry | None:
        with self._lock:
            return self._entries.get(model_id)

    def get_model_by_id(self, model_id: str) -> tuple[Any | None, ModelEntry | None]:
        with self._lock:
            entry = self._entries.get(model_id)
            if entry is None:
                return (None, None)
            cached = self._models_by_id.get(model_id)
            if cached is not None:
                return (cached, entry)
            path = entry.path
        if path is None or not path.exists():
            return (None, entry)
        loaded = self._load_ppo_zip(path)
        if loaded is None:
            return (None, entry)
        with self._lock:
            self._models_by_id[model_id] = loaded
            best_for_deck = next((e for e in self._sorted_entries_locked() if e.deck_id == entry.deck_id), None)
            if best_for_deck is not None and best_for_deck.model_id == model_id:
                self._models[entry.deck_id] = loaded
        return (loaded, entry)

    def get_model(self, deck_id: str) -> Any | None:
        with self._lock:
            if deck_id in self._models:
                return self._models[deck_id]
            best = next((e for e in self._sorted_entries_locked() if e.deck_id == deck_id), None)
        if best is None:
            return None
        model, _ = self.get_model_by_id(best.model_id)
        return model

    def get_best_entry_for_deck(self, deck_id: str) -> ModelEntry | None:
        with self._lock:
            return next((e for e in self._sorted_entries_locked() if e.deck_id == deck_id), None)

    def get_playbook(self, deck_id: str) -> DeckPlaybook | None:
        return self._playbooks.get_playbook(deck_id)

    def list_models(self) -> list[dict[str, Any]]:
        with self._lock:
            return [e.to_dict(loaded=e.model_id in self._models_by_id) for e in self._sorted_entries_locked()]

    def available_decks(self) -> list[str]:
        with self._lock:
            return sorted({e.deck_id for e in self._entries.values()})

    def available_playbooks(self) -> list[str]:
        return self._playbooks.available_decks()

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            return {'loaded_models': sorted({e.deck_id for e in self._entries.values()}), 'available_model_ids': [e.model_id for e in self._sorted_entries_locked()], 'cached_model_ids': sorted(self._models_by_id.keys()), 'default_model_id': self._sorted_entries_locked()[0].model_id if self._entries else None, 'sources': dict(self._model_sources), 'loaded_playbooks': self._playbooks.available_decks(), 'last_error': self._last_error}

def apply_difficulty_weights(weights: AIWeights, difficulty: str) -> AIWeights:
    if difficulty == 'beginner':
        return replace(weights, temperature=max(weights.temperature, 0.85))
    if difficulty == 'intermediate':
        return replace(weights, temperature=min(weights.temperature, 0.15))
    return replace(weights, temperature=0.0)

class HybridBattleAgent:

    def __init__(self, weights: AIWeights, seed: int=0, *, difficulty: str='intermediate', ppo_model: Any | None=None, playbook: DeckPlaybook | None=None, time_budget_ms: float=200.0, max_simulations: int=48, ai_policy_mode: str='hybrid_search') -> None:
        self.difficulty = difficulty if difficulty in VALID_DIFFICULTIES else 'intermediate'
        self.ppo_model = ppo_model if self.difficulty == 'serious' else None
        self.playbook = playbook if self.difficulty == 'serious' else None
        self.ai_policy_mode = ai_policy_mode if ai_policy_mode in VALID_AI_POLICY_MODES else 'hybrid_search'
        tuned_weights = apply_difficulty_weights(weights, self.difficulty)
        self._weighted = WeightedBattleAgent(weights=tuned_weights, seed=seed)
        self._search_agent: SearchInferenceBattleAgent | None = SearchInferenceBattleAgent(weights=tuned_weights, seed=seed, ppo_model=self.ppo_model, playbook=self.playbook, time_budget_ms=time_budget_ms, max_simulations=max_simulations) if self.difficulty == 'serious' else None

    @property
    def weights(self) -> AIWeights:
        return self._weighted.weights

    @property
    def using_ppo(self) -> bool:
        return self.difficulty == 'serious' and self.ppo_model is not None

    @property
    def using_search(self) -> bool:
        return self.difficulty == 'serious' and self.ai_policy_mode == 'hybrid_search' and (self._search_agent is not None)

    def update_weights(self, weights: AIWeights) -> None:
        self._weighted.update_weights(weights)
        if self._search_agent is not None:
            self._search_agent.update_weights(weights)

    def _is_legacy_288_model(self) -> bool:
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        act_space = getattr(self.ppo_model, 'action_space', None)
        return getattr(obs_space, 'shape', None) == (288,) and getattr(act_space, 'n', None) == 64

    def _is_asymmetric_dict_model(self) -> bool:
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        spaces = getattr(obs_space, 'spaces', None)
        return isinstance(spaces, dict) and 'obs' in spaces and ('god' in spaces)

    def _wrap_obs_for_model(self, obs_vec: np.ndarray) -> Any:
        if not self._is_asymmetric_dict_model():
            return obs_vec
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        god_shape = obs_space.spaces['god'].shape
        return {'obs': obs_vec, 'god': np.zeros(god_shape, dtype=np.float32)}

    def _select_direct_ppo(self, engine: BattleEngine, legal: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]] | None:
        if self.ppo_model is None:
            return None
        use_legacy = self._is_legacy_288_model()
        mask, action_map = build_battle_action_mask_legacy_64(legal) if use_legacy else build_battle_action_mask(legal)
        if not bool(mask.any()):
            return None
        obs_vec = encode_battle_observation_legacy_288(engine) if use_legacy else encode_battle_observation_for_model(engine, self.ppo_model)
        obs = self._wrap_obs_for_model(obs_vec)
        legal_by_key = {a['action']: a for a in legal}
        policy = getattr(self.ppo_model, 'policy', None)
        if policy is not None and hasattr(policy, 'get_distribution'):
            try:
                import torch
                with torch.no_grad():
                    if hasattr(policy, 'obs_to_tensor'):
                        obs_tensor, _ = policy.obs_to_tensor(obs)
                    else:
                        obs_tensor = torch.as_tensor(obs, dtype=torch.float32).unsqueeze(0)
                    try:
                        dist = policy.get_distribution(obs_tensor, action_masks=mask)
                    except Exception:
                        dist = policy.get_distribution(obs_tensor, action_masks=mask[None, :])
                    inner_dist = getattr(dist, 'distribution', dist)
                    if hasattr(inner_dist, 'probs'):
                        probs_np = inner_dist.probs.detach().cpu().numpy().reshape(-1)
                    else:
                        logits = inner_dist.logits.detach().cpu().numpy().reshape(-1)
                        logits = logits - float(np.max(logits))
                        exps = np.exp(logits)
                        probs_np = exps / max(float(np.sum(exps)), 1e-12)
                tie_breaker = WeightedBattleAgent(weights=AIWeights(temperature=0.0), seed=0)

                def _resolve_slot(cands_list: list[dict[str, Any]]) -> dict[str, Any]:
                    if len(cands_list) == 1:
                        return cands_list[0]
                    best_act = cands_list[0]
                    best_sc = float('-inf')
                    for cand_act in cands_list:
                        sc, _ = tie_breaker._score_action(engine, cand_act)
                        if sc > best_sc:
                            best_sc = sc
                            best_act = cand_act
                    return best_act
                scored_slots: list[tuple[float, int, dict[str, Any]]] = []
                for aid, cands in action_map.items():
                    p_slot = float(probs_np[aid]) if 0 <= aid < len(probs_np) else 0.0
                    rep_act = _resolve_slot(cands)
                    scored_slots.append((p_slot, aid, rep_act))
                if scored_slots:
                    scored_slots.sort(key=lambda item: -item[0])
                    chosen_action = scored_slots[0][2]['action']
                    if chosen_action in legal_by_key:
                        thoughts = [{'action': act['action'], 'label': act.get('label', act['action']), 'score': round(prob * 100.0, 2), 'reason': f'PPO推論(直接) 確信度 {prob * 100.0:.1f}%'} for prob, _aid, act in scored_slots[:5]]
                        return (chosen_action, thoughts)
            except Exception as exc:
                logger.warning('Direct PPO policy distribution failed; trying predict fallback: %s', exc)
        try:
            raw_action, _ = self.ppo_model.predict(obs, action_masks=mask, deterministic=True)
            action_id = int(np.asarray(raw_action).item())
        except Exception as exc:
            logger.warning('Direct PPO predict failed; falling back to weighted AI: %s', exc)
            return None
        cands = action_map.get(action_id)
        if not cands:
            return None
        if len(cands) == 1:
            chosen = cands[0]
        else:
            tie_breaker = WeightedBattleAgent(weights=AIWeights(temperature=0.0), seed=0)
            chosen = cands[0]
            best_sc = float('-inf')
            for cand_act in cands:
                sc, _ = tie_breaker._score_action(engine, cand_act)
                if sc > best_sc:
                    best_sc = sc
                    chosen = cand_act
        if chosen['action'] not in legal_by_key:
            return None
        thoughts = [{'action': chosen['action'], 'label': chosen.get('label', chosen['action']), 'score': 100.0, 'reason': 'PPO推論(直接) 選択手'}]
        return (chosen['action'], thoughts)

    def select_action(self, engine: BattleEngine) -> tuple[str, list[dict[str, Any]]]:
        legal = engine.get_legal_actions()
        if not legal:
            raise RuntimeError('No legal actions available for AI')
        if self.difficulty == 'serious' and self.ppo_model is not None and (self.ai_policy_mode == 'direct_ppo'):
            direct = self._select_direct_ppo(engine, legal)
            if direct is not None:
                return direct
        if self._search_agent is not None:
            return self._search_agent.select_action(engine)
        return self._weighted.select_action(engine)
