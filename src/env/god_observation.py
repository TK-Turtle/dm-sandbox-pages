from __future__ import annotations
from typing import TYPE_CHECKING
import numpy as np
from src.battle.effect_executor import get_compiled_spec
from src.engine.models import CIV_ORDER, CardType
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
BELIEF_TARGET_DIM = 16
GOD_OBS_DIM = 48
BELIEF_TARGET_NAMES: tuple[str, ...] = ('opp_shield_st_norm', 'opp_shield_gs_norm', 'opp_shield_defense_trigger_norm', 'opp_shield_defense_ratio', 'opp_hand_defense_ratio', 'opp_hand_has_ninja_strike', 'opp_hand_has_ddd', 'opp_hand_has_rev_change', 'opp_hand_low_cost_norm', 'opp_hand_blocker_norm', 'opp_hand_sa_mf_norm', 'opp_hand_civ_light', 'opp_hand_civ_water', 'opp_hand_civ_darkness', 'opp_hand_civ_fire', 'opp_hand_civ_nature')
assert len(BELIEF_TARGET_NAMES) == BELIEF_TARGET_DIM
_DEFENSIVE_OPS = frozenset({'DESTROY_OPP', 'BOUNCE_OPP', 'TAP_OPP', 'SEND_OPP_MANA', 'SHIELDIZE_OPP', 'POWER_MINUS_OPP'})

def _spec_has_defensive_op(spec) -> bool:
    for act in getattr(spec, 'actions', ()) or ():
        if getattr(act, 'op', None) in _DEFENSIVE_OPS:
            return True
    for act in getattr(spec, 'st_plus_actions', ()) or ():
        if getattr(act, 'op', None) in _DEFENSIVE_OPS:
            return True
    for act in getattr(spec, 'hyper_actions', ()) or ():
        if getattr(act, 'op', None) in _DEFENSIVE_OPS:
            return True
    for mode in getattr(spec, 'modes', ()) or ():
        mode_actions = getattr(mode, 'actions', None)
        if mode_actions is None and isinstance(mode, (list, tuple)):
            mode_actions = mode
        for act in mode_actions or ():
            if getattr(act, 'op', None) in _DEFENSIVE_OPS:
                return True
    return False

def _card_flags(card_def) -> tuple[bool, bool, bool, bool, bool, bool, bool, bool]:
    spec = get_compiled_spec(card_def)
    spell_text = getattr(card_def, 'spell_side_text', '') or getattr(spec, 'spell_side_text', '') or ''
    st = bool(spec.shield_trigger or spec.super_shield_trigger or getattr(spec, 'shield_trigger_plus', False) or ('S・トリガー' in spell_text) or ('Ｓ・トリガー' in spell_text) or ('シールド・トリガー' in spell_text))
    gs = bool(spec.guard_strike or 'G・ストライク' in spell_text or 'Ｇ・ストライク' in spell_text)
    blk = bool(card_def.is_blocker or spec.blocker or getattr(spec, 'ssx_blocker', False))
    defense_trig = st and (blk or _spec_has_defensive_op(spec))
    ns = spec.ninja_strike_mana is not None or getattr(spec, 'ninja_change_cost', None) is not None
    ddd = bool(card_def.has_ddd() or spec.ddd_alt_cost or spec.ddd_cost is not None)
    rev = bool(spec.has_rev_change)
    sa_mf = bool(card_def.has_sa or card_def.has_mf or spec.speed_attacker or spec.mach_fighter or getattr(spec, 'ssx_speed_attacker', False))
    return (st, gs, defense_trig, ns, ddd, rev, blk, sa_mf)

def encode_god_observation(engine: BattleEngine) -> np.ndarray:
    god = np.zeros(GOD_OBS_DIM, dtype=np.float32)
    st = engine.state
    me = st.players[st.decision_player]
    opp = st.players[1 - st.decision_player]
    opp_sh_n = len(opp.shields)
    opp_sh_st = 0
    opp_sh_gs = 0
    opp_sh_def_trig = 0
    for c in opp.shields:
        is_st, is_gs, is_def_t, *_ = _card_flags(c.card_def)
        if is_st:
            opp_sh_st += 1
        if is_gs:
            opp_sh_gs += 1
        if is_def_t:
            opp_sh_def_trig += 1
    god[0] = min(opp_sh_st / 5.0, 1.0)
    god[1] = min(opp_sh_gs / 5.0, 1.0)
    god[2] = min(opp_sh_def_trig / 5.0, 1.0)
    if opp_sh_n > 0:
        god[3] = min((opp_sh_st + opp_sh_gs) / float(opp_sh_n), 1.0)
    opp_hand_n = len(opp.hand)
    oh_def = 0
    oh_has_ns = 0.0
    oh_has_ddd = 0.0
    oh_has_rev = 0.0
    oh_low_cost = 0
    oh_blocker = 0
    oh_sa_mf = 0
    oh_civ_counts = [0, 0, 0, 0, 0]
    oh_costs: list[int] = []
    oh_max_power = 0
    oh_max_breakers = 0
    oh_multicolor = 0
    oh_evo_or_neo = 0
    oh_spells = 0
    oh_non_creatures = 0
    oh_playable_next = 0
    opp_next_mana_budget = len(opp.mana_zone) + 1
    for c in opp.hand:
        cd = c.card_def
        is_st, is_gs, _is_def_t, is_ns, is_ddd, is_rev, is_blk, is_sa_mf = _card_flags(cd)
        if is_st or is_gs:
            oh_def += 1
        if is_ns:
            oh_has_ns = 1.0
        if is_ddd:
            oh_has_ddd = 1.0
        if is_rev:
            oh_has_rev = 1.0
        if cd.cost <= 3:
            oh_low_cost += 1
        if is_blk:
            oh_blocker += 1
        if is_sa_mf:
            oh_sa_mf += 1
        for ci, civ in enumerate(CIV_ORDER):
            if cd.civs & civ:
                oh_civ_counts[ci] += 1
        oh_costs.append(cd.cost)
        oh_max_power = max(oh_max_power, cd.power)
        oh_max_breakers = max(oh_max_breakers, cd.breakers)
        if cd.is_multicolor():
            oh_multicolor += 1
        if cd.is_neo_creature() or cd.is_g_neo or cd.evo_civs:
            oh_evo_or_neo += 1
        if cd.card_type == CardType.SPELL or cd.spell_side_cost is not None:
            oh_spells += 1
        if cd.card_type != CardType.CREATURE:
            oh_non_creatures += 1
        if cd.cost <= opp_next_mana_budget:
            oh_playable_next += 1
    if opp_hand_n > 0:
        god[4] = min(oh_def / float(opp_hand_n), 1.0)
        for ci in range(5):
            god[11 + ci] = min(oh_civ_counts[ci] / float(opp_hand_n), 1.0)
    god[5] = oh_has_ns
    god[6] = oh_has_ddd
    god[7] = oh_has_rev
    god[8] = min(oh_low_cost / 4.0, 1.0)
    god[9] = min(oh_blocker / 4.0, 1.0)
    god[10] = min(oh_sa_mf / 4.0, 1.0)
    god[16] = min(opp_hand_n / 10.0, 1.0)
    if oh_costs:
        god[17] = min(sum(oh_costs) / len(oh_costs) / 10.0, 1.0)
        god[18] = min(min(oh_costs) / 10.0, 1.0)
        god[19] = min(max(oh_costs) / 12.0, 1.0)
    god[20] = min(oh_max_power / 20000.0, 1.0)
    god[21] = min(oh_max_breakers / 5.0, 1.0)
    if opp_hand_n > 0:
        god[22] = min(oh_multicolor / float(opp_hand_n), 1.0)
        god[23] = min(oh_evo_or_neo / float(opp_hand_n), 1.0)
        god[24] = min(oh_spells / float(opp_hand_n), 1.0)
        god[25] = min(oh_non_creatures / float(opp_hand_n), 1.0)
        god[26] = min(oh_playable_next / float(opp_hand_n), 1.0)
    god[27] = min(oh_playable_next / 5.0, 1.0)
    god[28] = min(sum((1 for c in opp.hand if c.card_def.is_key_card)) / 4.0, 1.0)
    god[29] = min(sum((1 for c in opp.hand if c.card_def.is_boost_card)) / 4.0, 1.0)
    god[30] = min(len(opp.abyss_zone) / 10.0, 1.0)
    god[31] = min(len(me.abyss_zone) / 10.0, 1.0)
    if opp.deck:
        top0 = opp.deck[0].card_def
        is_st0, is_gs0, _, _, is_ddd0, _, _, is_sa0 = _card_flags(top0)
        god[32] = min(top0.cost / 12.0, 1.0)
        god[33] = 1.0 if is_st0 or is_gs0 else 0.0
        god[34] = 1.0 if is_sa0 or is_ddd0 else 0.0
        opp_deck_n = len(opp.deck)
        for ci, civ in enumerate(CIV_ORDER):
            god[35 + ci] = sum((1 for c in opp.deck if c.card_def.civs & civ)) / float(opp_deck_n)
        god[40] = sum((1 for c in opp.deck if any(_card_flags(c.card_def)[:2]))) / float(opp_deck_n)
        god[41] = sum((1 for c in opp.deck if c.card_def.is_boost_card)) / float(opp_deck_n)
    my_sh_n = len(me.shields)
    my_sh_st = 0
    my_sh_gs = 0
    my_sh_def_trig = 0
    for c in me.shields:
        is_st, is_gs, is_def_t, *_ = _card_flags(c.card_def)
        if is_st:
            my_sh_st += 1
        if is_gs:
            my_sh_gs += 1
        if is_def_t:
            my_sh_def_trig += 1
    god[42] = min(my_sh_st / 5.0, 1.0)
    god[43] = min(my_sh_gs / 5.0, 1.0)
    god[44] = min(my_sh_def_trig / 5.0, 1.0)
    if my_sh_n > 0:
        god[45] = min((my_sh_st + my_sh_gs) / float(my_sh_n), 1.0)
    if me.deck:
        god[46] = min(me.deck[0].card_def.cost / 12.0, 1.0)
        god[47] = 1.0 if me.deck[0].card_def.is_key_card or me.deck[0].card_def.is_boost_card else 0.0
    np.clip(god, 0.0, 1.0, out=god)
    return god
