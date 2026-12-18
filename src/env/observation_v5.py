from __future__ import annotations
from typing import TYPE_CHECKING, Any, Sequence
import numpy as np
from src.engine.models import CIV_ORDER
from src.engine.state import MAX_BZ_SLOTS, MAX_HAND_SLOTS
from src.env.card_features import CARD_FEAT_DIM, encode_card_def
from src.env.kifu_feedback_features import V5_LO_CHEAT_OBS_DIM, encode_v5_lo_and_cheat_features
from src.env.opponent_belief import OPP_BELIEF_V5_COMPACT_DIM, encode_opponent_belief_v5_compact
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
NUM_ACTIONS_V5 = 80
V5_CHOICE_SLOTS = 20
ACTION_DIM_COMBINE_V5 = 78
ACTION_PASS_V5 = 79
V5_CARD_ID_BITS = 10
V5_POOL_IDX_BITS = 6
V5_GLOBAL_DIM = 96
V5_HAND_FEAT_DIM = 1 + CARD_FEAT_DIM + V5_CARD_ID_BITS + 4
V5_HAND_DIM = MAX_HAND_SLOTS * V5_HAND_FEAT_DIM
V5_BZ_STATE_DIM = 22
V5_BZ_FEAT_DIM = 1 + CARD_FEAT_DIM + V5_CARD_ID_BITS + V5_BZ_STATE_DIM
V5_SELF_BZ_DIM = MAX_BZ_SLOTS * V5_BZ_FEAT_DIM
V5_OPP_BZ_DIM = MAX_BZ_SLOTS * V5_BZ_FEAT_DIM
V5_POOL_MAX_CARDS = 40
V5_POOL_ZONES = 5
V5_POOL_DIM = V5_POOL_MAX_CARDS * V5_POOL_ZONES
V5_KNOWN_DECK_SLOTS = 16
V5_KNOWN_DECK_FEAT_DIM = 1 + V5_POOL_IDX_BITS + 2
V5_KNOWN_DECK_DIM = V5_KNOWN_DECK_SLOTS * V5_KNOWN_DECK_FEAT_DIM
V5_OPP_RIVER_SLOTS = 8
V5_OPP_RIVER_FEAT_DIM = 21
V5_OPP_RIVER_DIM = V5_OPP_RIVER_SLOTS * V5_OPP_RIVER_FEAT_DIM
V5_OPP_PUBLIC_SLOTS = 40
V5_OPP_PUBLIC_FEAT_DIM = 18
V5_OPP_PUBLIC_DIM = V5_OPP_PUBLIC_SLOTS * V5_OPP_PUBLIC_FEAT_DIM
V5_OPP_BELIEF_DIM = OPP_BELIEF_V5_COMPACT_DIM
V5_CHOICE_CTX_DIM = 42
V5_CAND_BASE_FEAT_DIM = 21
V5_MODE_DETAIL_SLOTS = 6
V5_MODE_DETAIL_FEAT_DIM = 15
V5_CAND_DIM = V5_CHOICE_SLOTS * V5_CAND_BASE_FEAT_DIM + V5_MODE_DETAIL_SLOTS * V5_MODE_DETAIL_FEAT_DIM
V5_LO_CHEAT_DIM = V5_LO_CHEAT_OBS_DIM
BATTLE_OBS_V5_DIM = V5_GLOBAL_DIM + V5_HAND_DIM + V5_SELF_BZ_DIM + V5_OPP_BZ_DIM + V5_POOL_DIM + V5_KNOWN_DECK_DIM + V5_OPP_RIVER_DIM + V5_OPP_PUBLIC_DIM + V5_OPP_BELIEF_DIM + V5_CHOICE_CTX_DIM + V5_CAND_DIM + V5_LO_CHEAT_DIM
assert BATTLE_OBS_V5_DIM == 4190
_CARD_FEAT_CACHE: dict[str, np.ndarray] = {}

def _get_card_feat_cached(card_def: Any) -> np.ndarray:
    cid = str(getattr(card_def, 'card_id', '') or '')
    vec = _CARD_FEAT_CACHE.get(cid)
    if vec is None:
        vec = encode_card_def(card_def)
        if cid:
            _CARD_FEAT_CACHE[cid] = vec
    return vec

def _write_bits(arr: np.ndarray, offset: int, val: int, num_bits: int) -> None:
    v = max(0, int(val))
    for b in range(num_bits):
        arr[offset + b] = 1.0 if v >> b & 1 else 0.0

def _has_confirmed_lethal(breaker_list: list[int], opp_blockers: int, opp_shields: int) -> bool:
    if not breaker_list:
        return False
    remaining = sorted(breaker_list, reverse=True)
    unblocked = remaining[opp_blockers:] if opp_blockers < len(remaining) else []
    if not unblocked:
        return False
    if opp_shields <= 0:
        return True
    breaks = 0
    for i, br in enumerate(unblocked):
        breaks += max(1, br)
        if breaks >= opp_shields and i + 1 < len(unblocked):
            return True
    return False

def _encode_bz_slot(out: np.ndarray, base: int, engine: BattleEngine, owner: Any, stack: Any, global_turn: int) -> None:
    cd = stack.top_card.card_def
    out[base] = 1.0
    out[base + 1:base + 1 + CARD_FEAT_DIM] = _get_card_feat_cached(cd)
    _write_bits(out, base + 1 + CARD_FEAT_DIM, cd.numeric_id, V5_CARD_ID_BITS)
    s = base + 1 + CARD_FEAT_DIM + V5_CARD_ID_BITS
    out[s + 0] = 1.0 if stack.tapped else 0.0
    out[s + 1] = 1.0 if engine._can_stack_attack_normal(owner, stack) else 0.0
    out[s + 2] = min(stack.total_cards / 10.0, 1.0)
    out[s + 3] = min(engine._stack_effective_power(owner, stack) / 20000.0, 1.0)
    out[s + 4] = min(engine._stack_breakers_for(owner, stack) / 5.0, 1.0)
    seals_n = len(getattr(stack, 'seals', []) or [])
    out[s + 5] = 1.0 if getattr(stack, 'is_sealed', False) or seals_n > 0 else 0.0
    out[s + 6] = min(seals_n / 6.0, 1.0)
    out[s + 7] = 1.0 if getattr(stack, 'just_diver_until_global_turn', -1) >= global_turn else 0.0
    cant_leave_map = getattr(owner, 'cannot_leave_until', {}) or {}
    cant_leave = getattr(stack, 'cant_leave_until_turn', -1) >= owner.turn_count or cant_leave_map.get(stack.instance_id, -1) > owner.turn_count
    out[s + 8] = 1.0 if cant_leave else 0.0
    out[s + 9] = 1.0 if getattr(stack, 'spell_untargetable_until_turn', -1) >= owner.turn_count else 0.0
    out[s + 10] = 1.0 if getattr(stack, 'hyper_mode_until_turn', -1) >= owner.turn_count else 0.0
    out[s + 11] = 1.0 if getattr(stack, 'ex_life_shield_uid', None) is not None else 0.0
    freeze_active = getattr(stack, 'freeze_until_global_turn', -1) >= global_turn or getattr(stack, 'cannot_untap_until_global_turn', -1) >= global_turn or bool(getattr(stack, 'skip_next_untap_step', False))
    out[s + 12] = 1.0 if freeze_active else 0.0
    out[s + 13] = 1.0 if getattr(stack, 'cannot_attack_by_opp_until_global_turn', -1) >= global_turn else 0.0
    out[s + 14] = 1.0 if getattr(stack, 'cannot_block_until_global_turn', -1) >= global_turn else 0.0
    granted_blk = bool(getattr(stack, 'granted_blocker', False)) or getattr(stack, 'granted_blocker_until_global_turn', -1) >= global_turn
    out[s + 15] = 1.0 if granted_blk else 0.0
    granted_sa_mf = getattr(stack, 'temp_sa_turn', -1) >= owner.turn_count or getattr(stack, 'granted_mf_until_turn', -1) >= owner.turn_count or stack.instance_id in (getattr(owner, 'sa_granted_ids', set()) or set())
    out[s + 16] = 1.0 if granted_sa_mf else 0.0
    out[s + 17] = 1.0 if getattr(stack, 'granted_slayer_until_turn', -1) >= owner.turn_count else 0.0
    unblk_or_win = getattr(stack, 'granted_unblockable_until_turn', -1) >= owner.turn_count or getattr(stack, 'granted_win_all_battles_until_turn', -1) >= owner.turn_count
    out[s + 18] = 1.0 if unblk_or_win else 0.0
    atk_untap = bool(getattr(stack, 'untap_on_first_attack_end', False)) or getattr(stack, 'attack_end_untap_global_turn', 0) == global_turn
    out[s + 19] = 1.0 if atk_untap else 0.0
    out[s + 20] = min(float(getattr(stack, 'attacks_this_turn', 0) or 0) / 3.0, 1.0)
    used_opt = any((v == global_turn for v in (getattr(stack, 'used_once_per_turn', {}) or {}).values()))
    has_ssx = bool(getattr(stack, 'under_cards', None))
    out[s + 21] = (0.5 if has_ssx else 0.0) + (0.5 if used_opt else 0.0)

def _infer_default_pool_card_ids(me: Any) -> list[str]:
    seen: set[str] = set()
    for c in me.hand:
        seen.add(c.card_id)
    for c in me.mana_zone:
        seen.add(c.card_id)
    for c in me.graveyard:
        seen.add(c.card_id)
    for c in me.abyss_zone:
        seen.add(c.card_id)
    for s in me.battle_zone:
        seen.add(s.top_card.card_id)
        for uc in s.under_cards:
            seen.add(uc.card_id)
        for sc in getattr(s, 'seals', []) or []:
            seen.add(sc.card_id)
    for c in me.deck:
        seen.add(c.card_id)
    for c in me.shields:
        seen.add(c.card_id)
    for ulist in (getattr(me, 'shield_under_cards', {}) or {}).values():
        for uc in ulist:
            seen.add(uc.card_id)
    return sorted(seen)[:V5_POOL_MAX_CARDS]

def encode_battle_observation_v5(engine: BattleEngine, *, pool_card_ids: Sequence[str] | None=None) -> np.ndarray:
    from src.ai.ppo_agent import PENDING_CHOICE_KINDS_V3, PENDING_EFFECT_CATEGORIES_V3, PENDING_INTERRUPT_TYPES_V3, _classify_pending_effect_categories, _infer_candidate_zone_code, normalize_pending_choice_kind_v3
    from src.battle.battle_engine import BattleEngine as _BE
    out = np.zeros(BATTLE_OBS_V5_DIM, dtype=np.float32)
    st = engine.state
    me = st.players[st.decision_player]
    opp = st.players[1 - st.decision_player]
    gt = int(st.global_turn)
    playable_main_slots: set[int] = set()
    playable_spell_slots: set[int] = set()
    if st.phase == 'MAIN':
        for act in engine.get_legal_actions():
            k = act.get('kind')
            i_slot = act.get('index')
            if isinstance(i_slot, int):
                if k == 'PLAY_CARD':
                    playable_main_slots.add(i_slot)
                elif k == 'PLAY_SPELL':
                    playable_spell_slots.add(i_slot)
    p = 0
    out[p + 0] = min(gt / 20.0, 1.0)
    out[p + 1] = 1.0 if me.player_id == 0 else 0.0
    out[p + 2] = 1.0 if st.turn_player == st.decision_player else 0.0
    phase_map = {'MANA_CHARGE': 0, 'MAIN': 1, 'ATTACK': 2, 'ATTACK_DECLARE': 2, 'BLOCK_DECLARE': 3, 'EFFECT_CHOICE': 4}
    out[p + 3 + phase_map.get(st.phase, 5)] = 1.0
    out[p + 9] = 1.0 if getattr(me, 'this_turn_charged_mana', False) else 0.0
    p += 10
    shield_under_total = sum((len(v) for v in (getattr(me, 'shield_under_cards', {}) or {}).values()))
    out[p + 0] = min(len(me.hand) / float(MAX_HAND_SLOTS), 1.0)
    out[p + 1] = min(len(me.battle_zone) / float(MAX_BZ_SLOTS), 1.0)
    out[p + 2] = min(len(me.mana_zone) / 25.0, 1.0)
    out[p + 3] = min(me.untapped_mana_count() / 25.0, 1.0)
    out[p + 4] = min(len(me.graveyard) / 40.0, 1.0)
    out[p + 5] = min(len(me.deck) / 40.0, 1.0)
    out[p + 6] = min(len(me.shields) / 5.0, 1.0)
    out[p + 7] = min(len(me.abyss_zone) / 10.0, 1.0)
    out[p + 8] = min(len(getattr(me, 'face_down_mana_uids', set()) or set()) / 10.0, 1.0)
    out[p + 9] = min(len(getattr(me, 'face_up_shield_uids', set()) or set()) / 5.0, 1.0)
    out[p + 10] = min(shield_under_total / 5.0, 1.0)
    out[p + 11] = min(len(playable_main_slots | playable_spell_slots) / float(MAX_HAND_SLOTS), 1.0)
    out[p + 12] = min(len(opp.hand) / float(MAX_HAND_SLOTS), 1.0)
    out[p + 13] = min(len(opp.battle_zone) / float(MAX_BZ_SLOTS), 1.0)
    out[p + 14] = min(len(opp.mana_zone) / 25.0, 1.0)
    out[p + 15] = min(opp.untapped_mana_count() / 25.0, 1.0)
    out[p + 16] = min(len(opp.graveyard) / 40.0, 1.0)
    out[p + 17] = min(len(opp.deck) / 40.0, 1.0)
    out[p + 18] = min(len(opp.shields) / 5.0, 1.0)
    out[p + 19] = min(len(opp.abyss_zone) / 10.0, 1.0)
    out[p + 20] = min(len(getattr(opp, 'face_down_mana_uids', set()) or set()) / 10.0, 1.0)
    out[p + 21] = min(len(getattr(opp, 'face_up_shield_uids', set()) or set()) / 5.0, 1.0)
    p += 22
    me_mana_civs = me.mana_civs()
    opp_mana_civs = opp.mana_civs()
    for ci, civ in enumerate(CIV_ORDER):
        out[p + ci] = 1.0 if me_mana_civs & civ else 0.0
        cnt_m = sum((1 for c in me.mana_zone if not me.is_mana_face_down(c) and c.card_def.civs & civ))
        out[p + 5 + ci] = min(cnt_m / 20.0, 1.0)
        out[p + 10 + ci] = 1.0 if opp_mana_civs & civ else 0.0
        cnt_o = sum((1 for c in opp.mana_zone if not opp.is_mana_face_down(c) and c.card_def.civs & civ))
        out[p + 15 + ci] = min(cnt_o / 20.0, 1.0)
    p += 20
    opp_creatures = [s for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed)]
    opp_untapped = [s for s in opp_creatures if not s.tapped]
    opp_blockers = sum((1 for s in opp_untapped if _BE._stack_has_blocker(s)))
    opp_brk_list = [max(1, engine._stack_breakers_for(opp, s)) for s in opp_untapped]
    my_ready = [s for s in me.battle_zone if engine._is_stack_creature(me, s) and (not s.is_sealed) and engine._can_stack_attack_normal(me, s)]
    my_brk_list = [max(1, engine._stack_breakers_for(me, s)) for s in my_ready]
    my_blockers = sum((1 for s in me.battle_zone if engine._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped) and _BE._stack_has_blocker(s)))
    out[p + 0] = min(len(my_ready) / float(MAX_BZ_SLOTS), 1.0)
    out[p + 1] = min(sum(my_brk_list) / 10.0, 1.0)
    out[p + 2] = min(my_blockers / float(MAX_BZ_SLOTS), 1.0)
    out[p + 3] = 1.0 if _has_confirmed_lethal(my_brk_list, opp_blockers, len(opp.shields)) else 0.0
    out[p + 4] = min(len(opp_untapped) / float(MAX_BZ_SLOTS), 1.0)
    out[p + 5] = min((len(opp_creatures) - len(opp_untapped)) / float(MAX_BZ_SLOTS), 1.0)
    out[p + 6] = min(opp_blockers / float(MAX_BZ_SLOTS), 1.0)
    out[p + 7] = min(sum(opp_brk_list) / 10.0, 1.0)
    out[p + 8] = 1.0 if _has_confirmed_lethal(opp_brk_list, my_blockers, len(me.shields)) else 0.0
    if st.phase == 'BLOCK_DECLARE' and st.pending_attacker_id is not None:
        out[p + 9] = 1.0
        atk_st = opp.find_stack(st.pending_attacker_id)
        if atk_st is not None:
            out[p + 10] = min(engine._stack_effective_power(opp, atk_st) / 20000.0, 1.0)
            out[p + 11] = min(engine._stack_breakers_for(opp, atk_st) / 5.0, 1.0)
            out[p + 13] = min(atk_st.top_card.card_def.cost / 12.0, 1.0)
        out[p + 12] = 1.0 if len(me.shields) == 0 else 0.0
    p += 14
    el_entered = getattr(st, 'elements_entered_this_turn', [0, 0]) or [0, 0]
    out[p + 0] = min(float(getattr(me, 'creatures_played_this_turn', 0) or 0) / 6.0, 1.0)
    out[p + 1] = min(float(getattr(me, 'spells_cast_this_turn', 0) or 0) / 6.0, 1.0)
    out[p + 2] = min(float(getattr(st, 'creatures_entered_this_turn', 0) or 0) / 6.0, 1.0)
    out[p + 3] = min(float(el_entered[me.player_id]) / 6.0, 1.0)
    out[p + 4] = min(float(el_entered[opp.player_id]) / 6.0, 1.0)
    out[p + 5] = min(float(getattr(st, 'elements_destroyed_this_turn', 0) or 0) / 6.0, 1.0)
    out[p + 6] = 1.0 if getattr(me, 'spell_locked_until_global_turn', -1) >= gt else 0.0
    out[p + 7] = 1.0 if getattr(opp, 'spell_locked_until_global_turn', -1) >= gt else 0.0
    out[p + 8] = min(float(getattr(me, 'next_creature_cost_discount', 0) or 0) / 10.0, 1.0)
    out[p + 9] = 1.0 if bool(getattr(me, 'temp_summonable_uids', set())) else 0.0
    out[p + 10] = min(float(getattr(me, 'extra_turns_queued', 0) or 0) / 3.0, 1.0)
    out[p + 11] = min(float(getattr(opp, 'extra_turns_queued', 0) or 0) / 3.0, 1.0)
    out[p + 12] = 1.0 if getattr(me, 'turbo_rush_active', False) else 0.0
    out[p + 13] = 1.0 if getattr(me, 'broke_shield_this_turn', False) else 0.0
    out[p + 14] = 1.0 if getattr(me, 'broke_shield_this_attack', False) else 0.0
    out[p + 15] = min(float(getattr(me, 'shields_broken_this_turn', 0) or 0) / 5.0, 1.0)
    out[p + 16] = 1.0 if getattr(st, 'shield_left_global_turn', 0) == gt else 0.0
    out[p + 17] = 1.0 if getattr(me, 'final_rev_used_turn', -1) == gt else 0.0
    out[p + 18] = 1.0 if getattr(me, 'extreme_final_rev_used', False) else 0.0
    out[p + 19] = 1.0 if getattr(st, 'ninja_strike_used_this_attack', False) else 0.0
    out[p + 20] = 1.0 if getattr(st, 'counterattack_used_this_turn', False) else 0.0
    p += 21
    trigs = getattr(st, 'pending_triggers', []) or []
    out[p + 0] = min(sum((1 for t in trigs if t.owner_id == me.player_id)) / 8.0, 1.0)
    out[p + 1] = min(sum((1 for t in trigs if t.owner_id == opp.player_id)) / 8.0, 1.0)
    out[p + 2] = min(len(getattr(st, 'shield_break_stack', []) or []) / 5.0, 1.0)
    out[p + 3] = 1.0 if getattr(me, 'mana_summon_used_turn', -1) == gt else 0.0
    out[p + 4] = 1.0 if getattr(me, 'drache_mana_tamaseed_used_turn', -1) == gt else 0.0
    p += 5
    opp_prev_plays = int(getattr(opp, 'prev_turn_plays', 0) or 0)
    opp_prev_chg = bool(getattr(opp, 'prev_turn_charged_mana', False))
    opp_prev_atk = bool(getattr(opp, 'prev_turn_attacked', False))
    out[p + 0] = min(opp_prev_plays / 6.0, 1.0)
    out[p + 1] = 1.0 if opp_prev_chg else 0.0
    out[p + 2] = 1.0 if opp_prev_atk else 0.0
    out[p + 3] = 1.0 if gt > 2 and opp_prev_plays == 0 and (not opp_prev_atk) else 0.0
    p += 4
    assert p == V5_GLOBAL_DIM
    for i, card in enumerate(me.hand[:MAX_HAND_SLOTS]):
        base = p + i * V5_HAND_FEAT_DIM
        cd = card.card_def
        out[base] = 1.0
        out[base + 1:base + 1 + CARD_FEAT_DIM] = _get_card_feat_cached(cd)
        _write_bits(out, base + 1 + CARD_FEAT_DIM, cd.numeric_id, V5_CARD_ID_BITS)
        ex = base + 1 + CARD_FEAT_DIM + V5_CARD_ID_BITS
        out[ex + 0] = 1.0 if i in playable_main_slots else 0.0
        out[ex + 1] = 1.0 if i in playable_spell_slots else 0.0
        out[ex + 2] = min(float(cd.spell_side_cost or 0) / 12.0, 1.0) if cd.spell_side_cost is not None else 0.0
        out[ex + 3] = min(float(cd.ddd_cost or 0) / 12.0, 1.0) if cd.ddd_cost is not None else 0.0
    p += V5_HAND_DIM
    for i, stack in enumerate(me.battle_zone[:MAX_BZ_SLOTS]):
        _encode_bz_slot(out, p + i * V5_BZ_FEAT_DIM, engine, me, stack, gt)
    p += V5_SELF_BZ_DIM
    for i, stack in enumerate(opp.battle_zone[:MAX_BZ_SLOTS]):
        _encode_bz_slot(out, p + i * V5_BZ_FEAT_DIM, engine, opp, stack, gt)
    p += V5_OPP_BZ_DIM
    pool_ids = list(pool_card_ids)[:V5_POOL_MAX_CARDS] if pool_card_ids else _infer_default_pool_card_ids(me)
    pool_idx_map = {cid: idx for idx, cid in enumerate(pool_ids)}
    init_counts = [0] * len(pool_ids)
    hidden_counts = [0] * len(pool_ids)
    mana_counts = [0] * len(pool_ids)
    grave_counts = [0] * len(pool_ids)
    abyss_fush_counts = [0] * len(pool_ids)
    for c in me.hand:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
    for s in me.battle_zone:
        for obj in [s.top_card, *s.under_cards, *(getattr(s, 'seals', []) or [])]:
            idx_c = pool_idx_map.get(obj.card_id)
            if idx_c is not None:
                init_counts[idx_c] += 1
    for c in me.mana_zone:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
            mana_counts[idx_c] += 1
    for c in me.graveyard:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
            grave_counts[idx_c] += 1
    for c in me.abyss_zone:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
            abyss_fush_counts[idx_c] += 1
    face_up_sh = getattr(me, 'face_up_shield_uids', set()) or set()
    for c in me.shields:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
            if c.uid in face_up_sh:
                abyss_fush_counts[idx_c] += 1
            else:
                hidden_counts[idx_c] += 1
    for ulist in (getattr(me, 'shield_under_cards', {}) or {}).values():
        for uc in ulist:
            idx_c = pool_idx_map.get(uc.card_id)
            if idx_c is not None:
                init_counts[idx_c] += 1
                hidden_counts[idx_c] += 1
    for c in me.deck:
        idx_c = pool_idx_map.get(c.card_id)
        if idx_c is not None:
            init_counts[idx_c] += 1
            hidden_counts[idx_c] += 1
    for idx_c in range(len(pool_ids)):
        b = p + idx_c * V5_POOL_ZONES
        out[b + 0] = min(init_counts[idx_c] / 4.0, 1.0)
        out[b + 1] = min(hidden_counts[idx_c] / 4.0, 1.0)
        out[b + 2] = min(mana_counts[idx_c] / 4.0, 1.0)
        out[b + 3] = min(grave_counts[idx_c] / 4.0, 1.0)
        out[b + 4] = min(abyss_fush_counts[idx_c] / 4.0, 1.0)
    p += V5_POOL_DIM
    known_uids = getattr(me, 'known_deck_uids', set()) or set()
    if known_uids and me.deck:
        deck_len = len(me.deck)
        slot_k = 0
        for d_idx, card in enumerate(me.deck):
            if card.uid not in known_uids:
                continue
            if slot_k >= V5_KNOWN_DECK_SLOTS:
                break
            b = p + slot_k * V5_KNOWN_DECK_FEAT_DIM
            out[b] = 1.0
            pidx = pool_idx_map.get(card.card_id, 0)
            _write_bits(out, b + 1, pidx, V5_POOL_IDX_BITS)
            out[b + 7] = min(d_idx / 40.0, 1.0)
            out[b + 8] = min((deck_len - 1 - d_idx) / 40.0, 1.0)
            slot_k += 1
    p += V5_KNOWN_DECK_DIM
    opp_uid_to_card: dict[int, Any] = {}
    opp_mana_uids: set[int] = set()
    for c in opp.mana_zone:
        opp_mana_uids.add(c.uid)
        opp_uid_to_card[c.uid] = c
    for c in opp.graveyard:
        opp_uid_to_card[c.uid] = c
    for c in opp.abyss_zone:
        opp_uid_to_card[c.uid] = c
    for s in opp.battle_zone:
        opp_uid_to_card[s.top_card.uid] = s.top_card
        for uc in s.under_cards:
            opp_uid_to_card[uc.uid] = uc
    for c in opp.shields:
        if c.uid in (getattr(opp, 'face_up_shield_uids', set()) or set()):
            opp_uid_to_card[c.uid] = c
    for c in opp.hand:
        if getattr(c, 'known_to_opponent', False):
            opp_uid_to_card[c.uid] = c
    opp_river = getattr(opp, 'mana_charge_history', []) or []
    for r_idx, (uid, nid) in enumerate(opp_river[:V5_OPP_RIVER_SLOTS]):
        b = p + r_idx * V5_OPP_RIVER_FEAT_DIM
        out[b] = 1.0
        _write_bits(out, b + 1, nid, V5_CARD_ID_BITS)
        c_obj = opp_uid_to_card.get(uid)
        if c_obj is not None:
            cd = c_obj.card_def
            out[b + 11] = min(cd.cost / 12.0, 1.0)
            out[b + 12] = 1.0 if cd.is_multicolor() else 0.0
            feat = _get_card_feat_cached(cd)
            out[b + 13] = 1.0 if feat[20] > 0.5 or feat[21] > 0.5 else 0.0
            out[b + 14] = 1.0 if cd.is_key_card or cd.is_boost_card else 0.0
            for ci, civ in enumerate(CIV_ORDER):
                out[b + 15 + ci] = 1.0 if cd.civs & civ else 0.0
        out[b + 20] = 1.0 if uid in opp_mana_uids else 0.0
    p += V5_OPP_RIVER_DIM
    opp_uid_zone: dict[int, int] = {}
    for s in opp.battle_zone:
        opp_uid_zone[s.top_card.uid] = 0
        for uc in s.under_cards:
            opp_uid_zone[uc.uid] = 0
    for c in opp.mana_zone:
        if not opp.is_mana_face_down(c):
            opp_uid_zone[c.uid] = 1
    for c in opp.graveyard:
        opp_uid_zone[c.uid] = 2
    for c in opp.abyss_zone:
        opp_uid_zone[c.uid] = 3
    for c in opp.shields:
        if c.uid in (getattr(opp, 'face_up_shield_uids', set()) or set()):
            opp_uid_zone[c.uid] = 4
    for c in opp.hand:
        if getattr(c, 'known_to_opponent', False):
            opp_uid_zone[c.uid] = 5
    pub_slots = getattr(opp, 'public_card_slots', []) or []
    if pub_slots:
        pub_set = set(pub_slots)
        for c in opp.deck:
            if c.uid in pub_set and c.uid not in opp_uid_to_card:
                opp_uid_to_card[c.uid] = c
        for c in opp.shields:
            if c.uid in pub_set and c.uid not in opp_uid_to_card:
                opp_uid_to_card[c.uid] = c
        for c in opp.hand:
            if c.uid in pub_set and c.uid not in opp_uid_to_card:
                opp_uid_to_card[c.uid] = c
    for s_idx, uid in enumerate(pub_slots[:V5_OPP_PUBLIC_SLOTS]):
        b = p + s_idx * V5_OPP_PUBLIC_FEAT_DIM
        out[b] = 1.0
        c_obj = opp_uid_to_card.get(uid)
        if c_obj is not None:
            _write_bits(out, b + 1, c_obj.card_def.numeric_id, V5_CARD_ID_BITS)
        z_code = opp_uid_zone.get(uid, 6)
        out[b + 11 + z_code] = 1.0
    p += V5_OPP_PUBLIC_DIM
    out[p:p + V5_OPP_BELIEF_DIM] = encode_opponent_belief_v5_compact(engine)
    p += V5_OPP_BELIEF_DIM
    raw_pc = st.pending_choice
    pc = raw_pc if raw_pc is not None and raw_pc.owner_id == me.player_id else None
    if pc is not None:
        pc_meta = pc.meta or {}
        out[p + 0] = 1.0
        out[p + 1] = 1.0 if pc.allow_pass else 0.0
        n_cands = max(len(pc.candidates), len(pc.target_instance_ids), len(getattr(pc, 'candidate_labels', []) or []))
        out[p + 2] = min(n_cands / float(V5_CHOICE_SLOTS), 1.0)
        ck = normalize_pending_choice_kind_v3(pc.choice_kind)
        for idx_k, k_name in enumerate(PENDING_CHOICE_KINDS_V3):
            if ck == k_name:
                out[p + 3 + idx_k] = 1.0
                break
        it_off = p + 3 + len(PENDING_CHOICE_KINDS_V3)
        itype = str(pc_meta.get('interrupt_type', '') or '')
        for idx_it, it_name in enumerate(PENDING_INTERRUPT_TYPES_V3):
            if itype == it_name:
                out[it_off + idx_it] = 1.0
                break
        cat_off = it_off + len(PENDING_INTERRUPT_TYPES_V3)
        out[cat_off:cat_off + len(PENDING_EFFECT_CATEGORIES_V3)] = _classify_pending_effect_categories(str(pc.effect_id or ''), str(pc.prompt or ''))
        src_iid = pc_meta.get('attacker_id') or pc_meta.get('source_stack_id') or st.pending_attacker_id
        if src_iid is not None:
            for bz_i, s in enumerate(me.battle_zone[:MAX_BZ_SLOTS]):
                if s.instance_id == src_iid:
                    out[p + 34 + bz_i] = 1.0
                    break
    p += V5_CHOICE_CTX_DIM
    mode_base = p + V5_CHOICE_SLOTS * V5_CAND_BASE_FEAT_DIM
    if pc is not None:
        pc_meta = pc.meta or {}
        labels = list(getattr(pc, 'candidate_labels', []) or [])
        n_slots = min(V5_CHOICE_SLOTS, max(len(pc.candidates), len(pc.target_instance_ids), len(labels)))
        ck_norm = normalize_pending_choice_kind_v3(pc.choice_kind)
        is_mode_like = ck_norm == 'SELECT_MODE' or str(pc_meta.get('interrupt_type', '')) in ('YES_NO', 'MODE_SELECT', 'TRIGGER_ORDER', 'DECLARE_NAME') or (len(labels) > 0 and (not pc.candidates) and (not pc.target_instance_ids))
        disabled_set = set(pc_meta.get('disabled_choice_indices') or ())
        mode_cats_list = pc_meta.get('mode_effect_cats') or []
        for slot in range(n_slots):
            cb = p + slot * V5_CAND_BASE_FEAT_DIM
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
                _write_bits(out, cb + 1, cd.numeric_id, V5_CARD_ID_BITS)
                out[cb + 11] = min(cd.cost / 12.0, 1.0)
                out[cb + 12] = min(power_extra, 1.0)
                for ci, civ in enumerate(CIV_ORDER):
                    out[cb + 13 + ci] = 1.0 if cd.civs & civ else 0.0
            out[cb + 18] = owner_flag
            out[cb + 19] = zone_code
            out[cb + 20] = 1.0 if is_mode_like else 0.0
            if is_mode_like and slot < V5_MODE_DETAIL_SLOTS:
                mb = mode_base + slot * V5_MODE_DETAIL_FEAT_DIM
                out[mb + slot] = 1.0
                if slot < len(mode_cats_list):
                    cats_v = mode_cats_list[slot]
                    for ci_m in range(min(8, len(cats_v))):
                        out[mb + 6 + ci_m] = float(cats_v[ci_m])
                out[mb + 14] = 1.0 if slot in disabled_set else 0.0
    p += V5_CAND_DIM
    out[p:p + V5_LO_CHEAT_DIM] = encode_v5_lo_and_cheat_features(engine)
    p += V5_LO_CHEAT_DIM
    assert p == BATTLE_OBS_V5_DIM
    np.clip(out, 0.0, 1.0, out=out)
    return out
