from __future__ import annotations
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any
import numpy as np
from src.battle.effect_executor import get_compiled_spec
from src.engine.models import CardDef, CardType, Civ
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
KIFU_HAND_SLOTS = 15
KIFU_HAND_FEAT_DIM = 3
KIFU_GLOBAL_FEAT_DIM = 26
KIFU_FEEDBACK_OBS_DIM = KIFU_HAND_SLOTS * KIFU_HAND_FEAT_DIM + KIFU_GLOBAL_FEAT_DIM
_GOLGY_CARD_NAME = '轟䡛合体 ゴルギーオージャー'
_NUM_DRAW_RE = re.compile('(\\d+)枚引(?:く|き)')
_NUM_MILL_RE = re.compile('山札の上から(\\d+)枚(?:を)?(?:墓地|マナ|シールド|表向き)')
_RECURRING_PREFIX_RE = re.compile('(?:自分のターンの(?:はじめ|終わり)|各ターンの(?:はじめ|終わり)|ターンのはじめ)に')
_OPTIONAL_RE = re.compile('(?:てもよい|まで(?:、)?(?:引|置|選|見|出)|かわりに)')
_COST_LE_RE = re.compile('コスト(\\d+)以下')
_UNTAP_MANA_RE = re.compile('マナゾーンにあるカードを.*?アンタップ|山札の上から.*?マナゾーンに置')
_REMOVAL_TEXT_RE = re.compile('(?:相手のクリーチャー|相手のエレメント).*?(?:破壊|手札に戻|マナゾーンに置|山札の下に置|シールド化)')

@dataclass(frozen=True)
class CheatSpec:
    source_zone: str
    max_cost: int
    civ_mask: Civ
    requires_neo_evo: bool = False
    requires_creature: bool = True
    is_st_capable: bool = False

@dataclass(frozen=True)
class CardKifuMeta:
    mandatory_deck_consume: int
    recurring_mandatory_drain: int
    has_mana_untap_or_boost_on_attack: bool
    is_removal_card: bool
    cheat_specs: tuple[CheatSpec, ...]

def _extract_civ_mask(text: str) -> Civ:
    mask = Civ.NONE
    if '光' in text:
        mask |= Civ.LIGHT
    if '水' in text:
        mask |= Civ.WATER
    if '闇' in text:
        mask |= Civ.DARKNESS
    if '火' in text:
        mask |= Civ.FIRE
    if '自然' in text:
        mask |= Civ.NATURE
    return mask

@lru_cache(maxsize=2048)
def analyze_card_kifu_meta(card_id: str, name: str, cost: int, card_type: CardType, civs: Civ, text: str, is_st: bool) -> CardKifuMeta:
    norm = (text or '').replace('０', '0').replace('１', '1').replace('２', '2').replace('３', '3')
    norm = norm.replace('４', '4').replace('５', '5').replace('６', '6').replace('７', '7').replace('８', '8').replace('９', '9')
    clauses = [c.strip() for c in re.split('[■\\n。]', norm) if c.strip()]
    mandatory_on_play = 0
    recurring_mandatory = 0
    has_attack_mana = False
    specs: list[CheatSpec] = []
    for cl in clauses:
        is_opt = bool(_OPTIONAL_RE.search(cl))
        is_rec = bool(_RECURRING_PREFIX_RE.search(cl))
        if not is_opt:
            draw_sum = sum((int(m.group(1)) for m in _NUM_DRAW_RE.finditer(cl)))
            mill_sum = sum((int(m.group(1)) for m in _NUM_MILL_RE.finditer(cl)))
            if draw_sum == 0 and ('1枚引く' in cl or 'カードを引く' in cl):
                draw_sum = 1
            total_c = draw_sum + mill_sum
            if total_c > 0:
                if is_rec:
                    recurring_mandatory += total_c
                elif '出た時' in cl or card_type == CardType.SPELL or 'S・トリガー' in cl:
                    mandatory_on_play += total_c
        if ('攻撃する時' in cl or '攻撃した時' in cl) and _UNTAP_MANA_RE.search(cl):
            has_attack_mana = True
        cost_m = _COST_LE_RE.search(cl)
        max_c = int(cost_m.group(1)) if cost_m else 99
        civ_m = _extract_civ_mask(cl)
        if '手札から' in cl and ('上に置' in cl or '出してもよい' in cl or '出す' in cl or ('バトルゾーンに出す' in cl)):
            req_neo = 'NEOクリーチャー' in cl or '進化できる' in cl
            if 'このタマシードから進化できる' in cl and civ_m == Civ.NONE:
                civ_m = civs if civs != Civ.NONE else Civ.LIGHT
            specs.append(CheatSpec(source_zone='hand', max_cost=max_c, civ_mask=civ_m, requires_neo_evo=req_neo, requires_creature='エレメント' not in cl and '呪文' not in cl, is_st_capable=is_st))
        if '墓地から' in cl and ('出してもよい' in cl or '出す' in cl or '召喚してもよい' in cl or ('バトルゾーンに出す' in cl)):
            specs.append(CheatSpec(source_zone='grave', max_cost=max_c, civ_mask=civ_m, requires_neo_evo=False, requires_creature='呪文' not in cl, is_st_capable=is_st))
        if 'マナゾーンから' in cl and ('出してもよい' in cl or '出す' in cl or 'バトルゾーンに出す' in cl):
            specs.append(CheatSpec(source_zone='mana', max_cost=max_c, civ_mask=civ_m, requires_neo_evo=False, requires_creature='呪文' not in cl, is_st_capable=is_st))
        if '山札の上から' in cl and ('出してもよい' in cl or '出す' in cl or 'バトルゾーンに出す' in cl) or 'メクレイド' in cl:
            specs.append(CheatSpec(source_zone='deck', max_cost=max_c, civ_mask=civ_m, requires_neo_evo=False, requires_creature='呪文' not in cl, is_st_capable=is_st))
    is_rem = bool(_REMOVAL_TEXT_RE.search(norm))
    return CardKifuMeta(mandatory_deck_consume=min(mandatory_on_play, 10), recurring_mandatory_drain=min(recurring_mandatory, 6), has_mana_untap_or_boost_on_attack=has_attack_mana, is_removal_card=is_rem, cheat_specs=tuple(specs))

def get_card_kifu_meta(cd: CardDef) -> CardKifuMeta:
    spec = get_compiled_spec(cd)
    is_st = bool(getattr(cd, 'is_shield_trigger', False) or getattr(cd, 'shield_trigger', False) or getattr(spec, 'shield_trigger', False) or ('S・トリガー' in str(getattr(cd, 'text', '') or '')))
    return analyze_card_kifu_meta(cd.card_id, cd.name, int(cd.cost), cd.card_type, cd.civs, str(getattr(cd, 'text', '') or ''), is_st)

def matches_cheat_target(target_cd: CardDef, spec: CheatSpec) -> bool:
    if int(target_cd.cost) > spec.max_cost:
        return False
    if spec.requires_creature and target_cd.card_type == CardType.SPELL:
        return False
    if spec.requires_neo_evo:
        is_neo = bool(getattr(target_cd, 'is_neo', False) or getattr(target_cd, 'is_g_neo', False) or 'NEO進化' in str(getattr(target_cd, 'text', '') or ''))
        if not is_neo:
            return False
    if spec.civ_mask != Civ.NONE and (not target_cd.civs & spec.civ_mask):
        return False
    return True

def _iter_own_deck_template_cards(engine: BattleEngine, player_id: int) -> list[CardDef]:
    me = engine.state.players[player_id]
    out: list[CardDef] = []
    for c in me.hand:
        out.append(c.card_def)
    for c in me.mana_zone:
        out.append(c.card_def)
    for c in me.graveyard:
        out.append(c.card_def)
    for stk in me.battle_zone:
        for c in (stk.top_card, *stk.under_cards):
            out.append(c.card_def)
    for c in me.shields:
        out.append(c.card_def)
    for c in me.deck:
        out.append(c.card_def)
    return out

def encode_kifu_feedback_features(engine: BattleEngine) -> np.ndarray:
    out = np.zeros(KIFU_FEEDBACK_OBS_DIM, dtype=np.float32)
    st = engine.state
    dp = int(st.decision_player)
    me = st.players[dp]
    opp = st.players[1 - dp]
    deck_len = len(me.deck)
    opp_deck_len = len(opp.deck)
    untapped_mana = sum((1 for c in me.mana_zone if not c.tapped))
    own_public_cards: list[CardDef] = []
    own_public_cards.extend((c.card_def for c in me.hand))
    own_public_cards.extend((c.card_def for c in me.mana_zone))
    own_public_cards.extend((c.card_def for c in me.graveyard))
    for stk in me.battle_zone:
        own_public_cards.extend((c.card_def for c in (stk.top_card, *stk.under_cards)))
    own_decklist = _iter_own_deck_template_cards(engine, dp)
    pub_counts: dict[str, int] = {}
    for cd in own_public_cards:
        pub_counts[cd.card_id] = pub_counts.get(cd.card_id, 0) + 1
    decklist_counts: dict[str, int] = {}
    decklist_defs: dict[str, CardDef] = {}
    for cd in own_decklist:
        decklist_counts[cd.card_id] = decklist_counts.get(cd.card_id, 0) + 1
        decklist_defs[cd.card_id] = cd
    hand_cheat_specs: list[CheatSpec] = []
    grave_cheat_specs: list[CheatSpec] = []
    mana_cheat_specs: list[CheatSpec] = []
    deck_cheat_specs: list[CheatSpec] = []
    has_hand_cheater_in_hand = False
    has_grave_cheater_ready = False
    hidden_hand_cheater_rem = 0
    for c in me.hand:
        meta = get_card_kifu_meta(c.card_def)
        for sp in meta.cheat_specs:
            if sp.source_zone == 'hand':
                has_hand_cheater_in_hand = True
                hand_cheat_specs.append(sp)
            elif sp.source_zone == 'grave':
                has_grave_cheater_ready = True
                grave_cheat_specs.append(sp)
            elif sp.source_zone == 'mana':
                mana_cheat_specs.append(sp)
            elif sp.source_zone == 'deck':
                deck_cheat_specs.append(sp)
    for stk in me.battle_zone:
        meta = get_card_kifu_meta(stk.top_card.card_def)
        for sp in meta.cheat_specs:
            if sp.source_zone == 'grave':
                has_grave_cheater_ready = True
                grave_cheat_specs.append(sp)
            elif sp.source_zone == 'hand':
                hand_cheat_specs.append(sp)
            elif sp.source_zone == 'mana':
                mana_cheat_specs.append(sp)
            elif sp.source_zone == 'deck':
                deck_cheat_specs.append(sp)
    hidden_mandatory_st_drain = 0
    for cid, total_cnt in decklist_counts.items():
        rem_hidden = max(0, total_cnt - pub_counts.get(cid, 0))
        if rem_hidden <= 0:
            continue
        cd = decklist_defs[cid]
        meta = get_card_kifu_meta(cd)
        spec_c = get_compiled_spec(cd)
        is_st = bool(getattr(cd, 'is_shield_trigger', False) or getattr(cd, 'shield_trigger', False) or getattr(spec_c, 'shield_trigger', False) or ('S・トリガー' in str(getattr(cd, 'text', '') or '')))
        if is_st and meta.mandatory_deck_consume > 0:
            hidden_mandatory_st_drain += rem_hidden * meta.mandatory_deck_consume
        for sp in meta.cheat_specs:
            if sp.source_zone == 'hand' and sp.is_st_capable:
                hidden_hand_cheater_rem += rem_hidden
                hand_cheat_specs.append(sp)
    hand_cheat_targets_count = 0
    hand_cheat_max_saved_cost = 0
    for slot, card in enumerate(me.hand[:KIFU_HAND_SLOTS]):
        hb = slot * KIFU_HAND_FEAT_DIM
        cd = card.card_def
        spec_c = get_compiled_spec(cd)
        meta = get_card_kifu_meta(cd)
        ddd_cost = cd.ddd_cost if getattr(cd, 'ddd_cost', None) is not None else getattr(spec_c, 'ddd_cost', None)
        if ddd_cost is not None and untapped_mana >= int(ddd_cost):
            out[hb + 0] = 1.0
        if meta.mandatory_deck_consume > 0 and deck_len - meta.mandatory_deck_consume <= 1:
            out[hb + 1] = 1.0
        if hand_cheat_specs and any((matches_cheat_target(cd, sp) for sp in hand_cheat_specs)):
            out[hb + 2] = min(float(cd.cost) / 10.0, 1.0)
            hand_cheat_targets_count += 1
            hand_cheat_max_saved_cost = max(hand_cheat_max_saved_cost, int(cd.cost))
    g = KIFU_HAND_SLOTS * KIFU_HAND_FEAT_DIM
    has_untap_atk = any((get_card_kifu_meta(stk.top_card.card_def).has_mana_untap_or_boost_on_attack for stk in me.battle_zone))
    pending_ddd_cost = 0
    for trig in getattr(st, 'pending_triggers', []) or []:
        if getattr(trig, 'kind', '') == 'DDD_RESOLVE' and getattr(trig, 'owner_id', -1) == dp:
            cid = (getattr(trig, 'payload', {}) or {}).get('card_uid')
            for hc in me.hand:
                if hc.uid == cid:
                    sc = get_compiled_spec(hc.card_def)
                    dc = hc.card_def.ddd_cost if getattr(hc.card_def, 'ddd_cost', None) is not None else getattr(sc, 'ddd_cost', 0)
                    pending_ddd_cost += int(dc or 0)
                    break
    out[g + 0] = 1.0 if has_untap_atk else 0.0
    out[g + 1] = min(pending_ddd_cost / 10.0, 1.0)
    golgy_in_hand = sum((1 for c in me.hand if c.card_def.name == _GOLGY_CARD_NAME))
    golgy_in_mana = sum((1 for c in me.mana_zone if c.card_def.name == _GOLGY_CARD_NAME))
    golgy_in_grave = sum((1 for c in me.graveyard if c.card_def.name == _GOLGY_CARD_NAME))
    golgy_in_bz = sum((1 for stk in me.battle_zone for c in (stk.top_card, *stk.under_cards) if c.card_def.name == _GOLGY_CARD_NAME))
    golgy_total_deck = sum((1 for cd in own_decklist if cd.name == _GOLGY_CARD_NAME))
    golgy_hidden_rem = max(0, golgy_total_deck - (golgy_in_hand + golgy_in_mana + golgy_in_grave + golgy_in_bz))
    max_stack_obj = max(me.battle_zone, key=lambda s: 1 + len(s.under_cards), default=None)
    max_stack_cards = 1 + len(max_stack_obj.under_cards) if max_stack_obj is not None else 0
    max_stack_protected = False
    if max_stack_obj is not None:
        top_t = str(getattr(max_stack_obj.top_card.card_def, 'text', '') or '')
        max_stack_protected = bool(getattr(max_stack_obj.top_card.card_def, 'is_g_neo', False) or 'G-NEO進化' in top_t or '離れる時' in top_t or (1 + len(max_stack_obj.under_cards) >= 2 and 'EXライフ' in top_t))
    golgy_eff_cost = max(2, 9 - 2 * max_stack_cards)
    opp_untapped_mana = sum((1 for c in opp.mana_zone if not c.tapped))
    opp_pub_rem = sum((1 for c in list(opp.mana_zone) + list(opp.graveyard) if get_card_kifu_meta(c.card_def).is_removal_card))
    opp_pub_total = max(1, len(opp.mana_zone) + len(opp.graveyard))
    opp_removal_pressure = min(1.0, min(opp_untapped_mana, 6) / 6.0 * 0.45 + min(len(opp.hand), 5) / 5.0 * 0.3 + opp_pub_rem / opp_pub_total * 0.25)
    out[g + 2] = min(golgy_in_hand / 4.0, 1.0)
    out[g + 3] = min(golgy_in_mana / 4.0, 1.0)
    out[g + 4] = min(golgy_hidden_rem / 4.0, 1.0)
    out[g + 5] = min(golgy_in_grave / 4.0, 1.0)
    out[g + 6] = min(max_stack_cards / 10.0, 1.0)
    out[g + 7] = 1.0 if max_stack_protected else 0.0
    out[g + 8] = min(golgy_eff_cost / 9.0, 1.0)
    out[g + 9] = opp_removal_pressure
    bz_mandatory_drain = 1 + sum((get_card_kifu_meta(stk.top_card.card_def).recurring_mandatory_drain for stk in me.battle_zone))
    eff_turns_left = min(deck_len / max(1, bz_mandatory_drain), 10.0) / 10.0
    hidden_total = max(1, deck_len + len(me.shields))
    expected_st_drain = hidden_mandatory_st_drain * (len(me.shields) / hidden_total)
    dynamic_danger_thresh = max(4.0, 2.0 * bz_mandatory_drain + expected_st_drain)
    out[g + 10] = min(deck_len / 40.0, 1.0)
    out[g + 11] = min(bz_mandatory_drain / 6.0, 1.0)
    out[g + 12] = eff_turns_left
    out[g + 13] = min(hidden_mandatory_st_drain / 10.0, 1.0)
    out[g + 14] = 1.0 if deck_len <= dynamic_danger_thresh else 0.0
    out[g + 15] = 1.0 if opp_deck_len <= 5 else 0.0
    out[g + 16] = 1.0 if has_hand_cheater_in_hand else 0.0
    out[g + 17] = min(hand_cheat_targets_count / 4.0, 1.0)
    out[g + 18] = min(hand_cheat_max_saved_cost / 8.0, 1.0)
    out[g + 19] = min(hidden_hand_cheater_rem / 4.0, 1.0)
    grave_targets = 0
    grave_max_cost = 0
    if grave_cheat_specs:
        for gc in me.graveyard:
            if any((matches_cheat_target(gc.card_def, sp) for sp in grave_cheat_specs)):
                grave_targets += 1
                grave_max_cost = max(grave_max_cost, int(gc.card_def.cost))
    out[g + 20] = 1.0 if has_grave_cheater_ready else 0.0
    out[g + 21] = min(grave_targets / 6.0, 1.0)
    out[g + 22] = min(grave_max_cost / 10.0, 1.0)
    mana_targets = 0
    mana_max_cost = 0
    if mana_cheat_specs:
        for mc in me.mana_zone:
            if any((matches_cheat_target(mc.card_def, sp) for sp in mana_cheat_specs)):
                mana_targets += 1
                mana_max_cost = max(mana_max_cost, int(mc.card_def.cost))
    out[g + 23] = min(mana_targets / 6.0, 1.0)
    out[g + 24] = min(mana_max_cost / 10.0, 1.0)
    deck_hit_rate = 0.0
    if deck_cheat_specs and deck_len > 0:
        hidden_hits = 0
        for cid, total_cnt in decklist_counts.items():
            rem_h = max(0, total_cnt - pub_counts.get(cid, 0))
            if rem_h > 0 and any((matches_cheat_target(decklist_defs[cid], sp) for sp in deck_cheat_specs)):
                hidden_hits += rem_h
        deck_hit_rate = min(hidden_hits / max(1, deck_len + len(me.shields)), 1.0)
    out[g + 25] = deck_hit_rate
    np.clip(out, 0.0, 1.0, out=out)
    return out
V5_LO_CHEAT_HAND_SLOTS = 14
V5_LO_CHEAT_OBS_DIM = V5_LO_CHEAT_HAND_SLOTS * 2 + 6 + 10

def encode_v5_lo_and_cheat_features(engine: BattleEngine) -> np.ndarray:
    full = encode_kifu_feedback_features(engine)
    out = np.empty(V5_LO_CHEAT_OBS_DIM, dtype=np.float32)
    for slot in range(V5_LO_CHEAT_HAND_SLOTS):
        out[slot * 2 + 0] = full[slot * KIFU_HAND_FEAT_DIM + 1]
        out[slot * 2 + 1] = full[slot * KIFU_HAND_FEAT_DIM + 2]
    out[28:44] = full[55:71]
    return out
