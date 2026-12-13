from __future__ import annotations
import numpy as np
from src.engine.cost_solver import MAX_MANA_PROFILES, compute_remaining_civs, count_mana_profiles
from src.engine.engine import SolitaireEngine
from src.engine.models import CHOICE_TYPE_LIST, CIV_ORDER, CardDef, CardType, ChoiceType, Civ, Phase
from src.engine.state import MAX_BZ_SLOTS, MAX_HAND_SLOTS
CARD_ID_BITS = 6
MAX_CHOICE_CANDIDATES = 17
HAND_FEAT_DIM = 16
BZ_FEAT_DIM = 17
CHOICE_CAND_FEAT_DIM = 14
OBS_DIM = 16 + MAX_HAND_SLOTS * HAND_FEAT_DIM + MAX_BZ_SLOTS * BZ_FEAT_DIM + 56 + 20 + MAX_CHOICE_CANDIDATES * CHOICE_CAND_FEAT_DIM
_PHASE_BUCKET: dict[Phase, int] = {Phase.MANA_CHARGE: 0, Phase.MAIN: 1, Phase.MANA_PAY: 2, Phase.MANA_UNTAP: 2, Phase.ATTACK_DECLARE: 3, Phase.DDD_DECLARE: 4, Phase.HAND_TRIGGER_DECLARE: 4, Phase.RESOLVE_CHOICE: 5, Phase.GAME_OVER: 5}

def _write_id_bits(obs: np.ndarray, offset: int, numeric_id: int) -> None:
    val = max(0, int(numeric_id))
    for b in range(CARD_ID_BITS):
        obs[offset + b] = 1.0 if val >> b & 1 else 0.0

def _resolve_candidate_card(engine: SolitaireEngine, choice_type: ChoiceType, cand_val: int) -> tuple[CardDef | None, float]:
    st = engine.state
    if choice_type in (ChoiceType.SELECT_EVO_BASE, ChoiceType.SELECT_PUT_UNDER_TARGET, ChoiceType.SELECT_CREATURE):
        stack = st.find_stack(cand_val)
        if stack is not None:
            return (stack.top_card.card_def, stack.total_cards / 10.0)
        return (None, 0.0)
    for zone in (st.hand, st.revealed_cards, st.graveyard, st.mana_zone):
        for c in zone:
            if c.uid == cand_val:
                extra = 1.0 if c.card_def.is_key_card or c.card_def.is_neo_creature() else 0.0
                return (c.card_def, extra)
    return (None, 0.0)

def encode_observation(engine: SolitaireEngine) -> np.ndarray:
    st = engine.state
    obs = np.zeros(OBS_DIM, dtype=np.float32)
    idx = 0
    obs[idx] = st.turn / 10.0
    idx += 1
    phase_bucket = _PHASE_BUCKET.get(st.phase, 5)
    obs[idx + phase_bucket] = 1.0
    idx += 6
    obs[idx] = st.virtual_opponent_shields / 5.0
    obs[idx + 1] = len(st.deck) / 40.0
    obs[idx + 2] = st.untapped_mana_count() / 15.0
    obs[idx + 3] = len(st.mana_zone) / 15.0
    idx += 4
    mana_civs = st.mana_civs()
    for c_i, civ in enumerate(CIV_ORDER):
        obs[idx + c_i] = 1.0 if mana_civs & civ else 0.0
    idx += 5
    for slot in range(MAX_HAND_SLOTS):
        base = idx + slot * HAND_FEAT_DIM
        if slot < len(st.hand):
            card = st.hand[slot]
            cd = card.card_def
            _write_id_bits(obs, base, cd.numeric_id)
            obs[base + 6] = cd.cost / 10.0
            for c_i, civ in enumerate(CIV_ORDER):
                obs[base + 7 + c_i] = 1.0 if cd.civs & civ else 0.0
            obs[base + 12] = 1.0 if cd.is_neo_creature() else 0.0
            obs[base + 13] = 1.0 if cd.has_ddd() else 0.0
            obs[base + 14] = 1.0 if cd.is_boost_card or cd.is_key_card else 0.0
            obs[base + 15] = 1.0 if st.phase == Phase.MAIN and engine.can_play_hand_card(card) else 0.0
    idx += MAX_HAND_SLOTS * HAND_FEAT_DIM
    for slot in range(MAX_BZ_SLOTS):
        base = idx + slot * BZ_FEAT_DIM
        if slot < len(st.battle_zone):
            stack = st.battle_zone[slot]
            cd = stack.top_card.card_def
            ssx = stack.effective_super_soul_x()
            _write_id_bits(obs, base, cd.numeric_id)
            obs[base + 6] = cd.power / 20000.0
            obs[base + 7] = cd.breakers / 4.0
            obs[base + 8] = 1.0 if stack.tapped else 0.0
            obs[base + 9] = 1.0 if stack.can_attack(st.turn) else 0.0
            obs[base + 10] = 1.0 if stack.is_evolution else 0.0
            obs[base + 11] = stack.total_cards / 10.0
            obs[base + 12] = ssx.count('ssx_neo_cost_minus_1') / 4.0
            obs[base + 13] = 1.0 if 'ssx_grave_return_on_attack' in ssx else 0.0
            obs[base + 14] = 1.0 if 'ssx_exec_noncreature_4' in ssx else 0.0
            obs[base + 15] = 1.0 if cd.is_dream else 0.0
            obs[base + 16] = 1.0 if stack.untap_on_first_attack_end else 0.0
    idx += MAX_BZ_SLOTS * BZ_FEAT_DIM
    grave_cost5_creatures = sum((1 for c in st.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5))
    grave_key_cards = sum((1 for c in st.graveyard if c.card_def.is_key_card))
    mana_tamaseeds = sum((1 for c in st.mana_zone if c.card_def.card_type == CardType.TAMASEED))
    mana_multicolor = sum((1 for c in st.mana_zone if c.card_def.is_multicolor()))
    max_stack_cards = max((s.total_cards for s in st.battle_zone), default=0)
    has_evolved_golphan_boss = any((s.is_evolution and s.top_card.card_id in ('president_golphan', 'saga_in_zenaku', 'drache_der_zen') for s in st.battle_zone))
    basic = [len(st.graveyard) / 40.0, grave_cost5_creatures / 10.0, grave_key_cards / 10.0, 1.0 if grave_cost5_creatures > 0 else 0.0, mana_tamaseeds / 10.0, mana_multicolor / 10.0, st.elements_entered_this_turn / 10.0, 1.0 if st.broke_shield_this_turn else 0.0, 1.0 if st.mana_charged_this_turn else 0.0, st.spells_cast_this_turn / 10.0, st.creatures_entered_this_turn / 10.0, 1.0 if st.has_drache_der_zen() else 0.0, 1.0 if st.drache_mana_tamaseed_used_turn == st.turn else 0.0, st.neo_cost_reduction() / 4.0, st.total_board_breakers() / 10.0, len(st.hand) / float(MAX_HAND_SLOTS), len(st.battle_zone) / float(MAX_BZ_SLOTS), st.actions_this_turn / 50.0, 1.0 if st.phase == Phase.MANA_PAY else 0.0, 1.0 if st.phase == Phase.MANA_UNTAP else 0.0, 1.0 if st.phase == Phase.DDD_DECLARE else 0.0, 1.0 if st.phase == Phase.HAND_TRIGGER_DECLARE else 0.0, max_stack_cards / 10.0, 1.0 if has_evolved_golphan_boss else 0.0]
    obs[idx:idx + 24] = basic
    idx += 24
    counting = st.compute_hidden_zone_counting()
    obs[idx:idx + 8] = [counting['civ_L'], counting['civ_W'], counting['civ_D'], counting['civ_F'], counting['civ_N'], counting['mono_ratio'], counting['multi_ratio'], counting['boost_key_ratio']]
    idx += 8
    untapped_counts = count_mana_profiles(st.mana_zone, st.mana_table, tapped=False)
    tapped_counts = count_mana_profiles(st.mana_zone, st.mana_table, tapped=True)
    for p_idx in range(MAX_MANA_PROFILES):
        obs[idx + p_idx * 2] = untapped_counts.get(p_idx, 0) / 10.0
        obs[idx + p_idx * 2 + 1] = tapped_counts.get(p_idx, 0) / 10.0
    idx += 24
    if st.pending_choice is not None:
        ct_idx = CHOICE_TYPE_LIST.index(st.pending_choice.choice_type)
        obs[idx + ct_idx] = 1.0
        obs[idx + 10] = len(st.pending_choice.candidates) / float(MAX_CHOICE_CANDIDATES)
        obs[idx + 19] = 1.0 if st.pending_choice.min_select == 0 else 0.0
    if st.attack_ctx is not None:
        obs[idx + 11] = len(st.attack_ctx.declared_ddd_uids) / 4.0
    if st.mana_pay_ctx is not None:
        obs[idx + 12] = st.mana_pay_ctx.remaining_cost / 10.0
        rem_civs = compute_remaining_civs(st.mana_pay_ctx.required_civs, st.mana_pay_ctx.tapped_civ_masks)
        for c_i, civ in enumerate(CIV_ORDER):
            obs[idx + 13 + c_i] = 1.0 if rem_civs & civ else 0.0
    if st.mana_untap_ctx is not None:
        obs[idx + 18] = st.mana_untap_ctx.remaining_untap / 10.0
    idx += 20
    if st.pending_choice is not None:
        pc = st.pending_choice
        for k, cand_val in enumerate(pc.candidates[:MAX_CHOICE_CANDIDATES]):
            base = idx + k * CHOICE_CAND_FEAT_DIM
            obs[base + 0] = 1.0
            if pc.choice_type in (ChoiceType.SELECT_SPELL_MODE, ChoiceType.SELECT_YES_NO, ChoiceType.SELECT_OTHER):
                _write_id_bits(obs, base + 1, int(cand_val) + 1)
            else:
                cd, extra = _resolve_candidate_card(engine, pc.choice_type, int(cand_val))
                if cd is not None:
                    _write_id_bits(obs, base + 1, cd.numeric_id)
                    obs[base + 7] = cd.cost / 10.0
                    for c_i, civ in enumerate(CIV_ORDER):
                        obs[base + 8 + c_i] = 1.0 if cd.civs & civ else 0.0
                    obs[base + 13] = extra
    idx += MAX_CHOICE_CANDIDATES * CHOICE_CAND_FEAT_DIM
    assert idx == OBS_DIM
    np.clip(obs, 0.0, 1.0, out=obs)
    return obs
