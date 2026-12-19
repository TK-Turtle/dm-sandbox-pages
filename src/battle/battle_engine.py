from __future__ import annotations
import random
import re
from dataclasses import replace
from pathlib import Path
from typing import Any
from src.battle.battle_state import canonical_card_id, BattleState, PendingChoice, PlayerZoneState, TriggerEvent
from src.battle.cards.registry import dispatch_choice_handler, dispatch_trigger_handler, get_replacement_hooks, get_static_hooks, get_trigger_handler
from src.battle.effect_executor import can_be_chokon_raid_source, execute_st_plus_actions, execute_triggered_effects, get_compiled_spec, resolve_dsl_effect_choice
from src.engine.cost_solver import ManaProfileTable, can_pay_cost, get_valid_next_mana_cards, get_valid_next_taps, is_mana_payment_satisfied
from src.engine.models import CIV_LABEL_SHORT, CIV_ORDER, CardDef, CardInstance, CardType, Civ, ElementStack, civ_count, format_civs
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, MAX_BZ_SLOTS
_HANDCRAFTED_ON_ATTACK_IDS: frozenset[str] = frozenset({'golgy_oger', 'ja_red', 'jado_redzone', 'genesis_golphan', 'admiral_alegre'})
_HANDCRAFTED_ON_ATTACK_END_IDS: frozenset[str] = frozenset({'dias_z', 'dm25rp3_s11', 'dagura_japanikan', 'dm26rp1_s009'})
_HANDCRAFTED_ON_DESTROY_IDS: frozenset[str] = frozenset({'top_gija', 'time_changer', 'canzone'})
_HANDCRAFTED_ON_TURN_END_IDS: frozenset[str] = frozenset({'time_changer', 'ja_gantei', 'dm25rp1_s06'})
_HANDCRAFTED_ON_OPP_TURN_END_IDS: frozenset[str] = frozenset({'pp_p'})
DIMENSION_CELL_IDS: tuple[str, ...] = ('dm26rp4_spr002', 'dm26rp4_spr003', 'dm26rp4_spr004', 'dm26rp4_spr005')
DIMENSION_CELL_NAME_SETS: tuple[tuple[str, ...], ...] = (('久遠の本質の光芒',), ('久遠の本質の湧水',), ('久遠の本質の燎火',), ('久遠の本質の霊脈', '久遠の本質の例脈'))

def make_kuon_geldo_card_def() -> CardDef:
    return CardDef(card_id='dm26rp4_kuon_geldo', numeric_id=9901, name='境界主クゥオーン・ゲルド', card_type=CardType.CREATURE, civs=Civ.DARKNESS, cost=666, power=666666, breakers=5, races=('???',), text='■ワールド・ブレイカー\n■このクリーチャーは、出たターンに相手プレイヤーを攻撃できる。\n■このクリーチャーが攻撃する時、相手は、自身のエレメントを1つと、手札とマナゾーンにある自身のカードを1枚ずつ選び、それらを好きな順序で山札の下に置く。\n■このクリーチャーが離れる時または自分がゲームに負ける時、かわりに自分の墓地にあるカードを4枚、シャッフルして山札の下に置いてもよい。')

def _civ_codes(civs: Civ) -> list[str]:
    return [CIV_LABEL_SHORT[c] for c in CIV_ORDER if civs & c]

class BattleEngine:

    def __init__(self, human_deck_id: str='area26_deari_redzone', ai_deck_id: str='area26_golgy_oger', seed: int=42, *, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH, first_player: int=0, manual_mana_players: set[int] | list[int] | tuple[int, ...] | None=None, human_deck_cards: list[str] | None=None, ai_deck_cards: list[str] | None=None) -> None:
        self.state = BattleState.create(human_deck_id=human_deck_id, ai_deck_id=ai_deck_id, seed=seed, cards_path=cards_path, decks_path=decks_path, first_player=first_player, human_deck_cards=human_deck_cards, ai_deck_cards=ai_deck_cards)
        self.manual_mana_players: set[int] = {int(p) for p in manual_mana_players} if manual_mana_players is not None else set()

    def set_manual_mana_players(self, players: set[int] | list[int] | tuple[int, ...] | None) -> None:
        self.manual_mana_players = {int(p) for p in players} if players is not None else set()

    @classmethod
    def from_card_defs(cls, p0_deck: list[CardDef], p1_deck: list[CardDef], *, seed: int=42, p0_name: str | None=None, p1_name: str | None=None, p0_deck_id: str='custom_2block_p0', p1_deck_id: str='custom_2block_p1', first_player: int=0, manual_mana_players: set[int] | list[int] | tuple[int, ...] | None=None) -> BattleEngine:
        fp = 1 if int(first_player) == 1 else 0
        resolved_p0 = p0_name if p0_name is not None else 'あなた (先攻)' if fp == 0 else 'あなた (後攻)'
        resolved_p1 = p1_name if p1_name is not None else 'AI (後攻)' if fp == 0 else 'AI (先攻)'
        players: list[PlayerZoneState] = []
        for pid, (label, deck_id, deck_defs) in enumerate([(resolved_p0, p0_deck_id, p0_deck), (resolved_p1, p1_deck_id, p1_deck)]):
            rng = random.Random(seed + pid * 10007)
            instances = [CardInstance(uid=pid * 100 + i, card_def=cd) for i, cd in enumerate(deck_defs)]
            rng.shuffle(instances)
            players.append(PlayerZoneState(player_id=pid, name=label, deck_id=deck_id, mana_table=ManaProfileTable.from_deck_defs(deck_defs), shields=instances[:5], hand=instances[5:10], deck=instances[10:], turn_count=1 if pid == fp else 0))
        inst = cls.__new__(cls)
        inst.manual_mana_players = {int(p) for p in manual_mana_players} if manual_mana_players is not None else set()
        inst.state = BattleState(players=players, turn_player=fp, decision_player=fp, global_turn=1, phase='MANA_CHARGE', seed=seed)
        first_label = f'{resolved_p0}先攻' if fp == 0 else f'{resolved_p1}先攻'
        inst.state.event_log.append(f'[Turn 1] 対戦開始 ({first_label} / {p0_deck_id} vs {p1_deck_id} / Seed={seed})')
        return inst

    @staticmethod
    def _stack_has_hyper_kw(s: ElementStack, owner_turn: int, kw: str, global_turn: int=0) -> bool:
        if s.is_sealed or (owner_turn <= 0 and global_turn <= 0) or (not s.is_hyper_active(owner_turn, global_turn)):
            return False
        spec = get_compiled_spec(s.top_card.card_def)
        h_text = spec.hyper_text or s.top_card.card_def.hyper_text or ''
        return kw in h_text

    @staticmethod
    def _stack_has_blocker(s: ElementStack, owner_turn: int=0, global_turn: int=0) -> bool:
        if s.is_sealed:
            return False
        return s.has_blocker() or get_compiled_spec(s.top_card.card_def).blocker or BattleEngine._stack_has_hyper_kw(s, owner_turn, 'ブロッカー', global_turn)

    def _iter_plugin_static_hooks(self, hook_kind: str):
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for fn in get_static_hooks(hs.top_card.card_id, hook_kind):
                    yield (pl, hs, fn)
                for uc in hs.under_cards:
                    for fn in get_static_hooks(uc.card_id, hook_kind):
                        yield (pl, hs, fn)
            for sh in pl.shields:
                if sh.uid in pl.face_up_shield_uids and sh.card_def.card_type == CardType.CASTLE:
                    for fn in get_static_hooks(sh.card_id, hook_kind):
                        yield (pl, None, fn)

    def _iter_plugin_replacement_hooks(self, owner: PlayerZoneState, event_kind: str):
        for hs in list(owner.battle_zone):
            if hs.is_sealed:
                continue
            for fn in get_replacement_hooks(hs.top_card.card_id, event_kind):
                yield (hs, fn)
            for uc in list(hs.under_cards):
                for fn in get_replacement_hooks(uc.card_id, event_kind):
                    yield (hs, fn)
        for sh in list(owner.shields):
            if sh.uid in owner.face_up_shield_uids and sh.card_def.card_type == CardType.CASTLE:
                for fn in get_replacement_hooks(sh.card_id, event_kind):
                    yield (None, fn)

    def _enqueue_face_up_g_castle_triggers(self, owner: PlayerZoneState, trigger_type: str, payload: dict[str, Any] | None=None) -> None:
        for sh in list(owner.shields):
            if sh.uid in owner.face_up_shield_uids:
                if get_trigger_handler(sh.card_id, trigger_type) is not None:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type=trigger_type, source_card=sh, source_stack_id=None, payload=dict(payload) if payload else {})

    def _place_g_castle_to_shields(self, owner: PlayerZoneState, card: CardInstance, *, from_zone: str='HAND') -> None:
        card.tapped = False
        owner.shields.append(card)
        owner.face_up_shield_uids.add(card.uid)
        owner.non_creatures_played_this_turn = getattr(owner, 'non_creatures_played_this_turn', 0) + 1
        self.state.event_log.append(f'  -> G城(CR 822.2a / QA 48488): 《{card.name}》を表向きシールドとしてシールドゾーンに置いた')
        if get_trigger_handler(card.card_id, 'ON_SHIELD_ADD') is not None:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SHIELD_ADD', source_card=card, source_stack_id=None, payload={'from_zone': from_zone, 'face_up_castle': True})
        else:
            self._apply_simple_card_effect(owner, card, None)

    def _add_shield_card(self, owner: PlayerZoneState, card: CardInstance, *, face_up: bool=False, from_zone: str='EFFECT', from_deck: bool=False) -> None:
        if (from_deck or from_zone in ('DECK', 'EX_LIFE')) and self._check_opp_deck_to_non_hand_replace(owner, card, 'SHIELD'):
            return
        card.tapped = False
        owner.shields.append(card)
        if face_up:
            owner.face_up_shield_uids.add(card.uid)
        pl = {'shield_uid': card.uid, 'face_up': face_up, 'from_zone': from_zone, 'shield_owner_id': owner.player_id}
        for s in list(owner.battle_zone):
            if s.is_sealed:
                continue
            if self._stack_has_dsl_trigger(owner, s, 'ON_SHIELD_ADD'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SHIELD_ADD', source_card=s.top_card, source_stack_id=s.instance_id, payload=pl)
        opp = self.state.players[1 - owner.player_id]
        for s in list(opp.battle_zone):
            if s.is_sealed:
                continue
            if get_trigger_handler(s.top_card.card_id, 'ON_SHIELD_ADD') is not None:
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_SHIELD_ADD', source_card=s.top_card, source_stack_id=s.instance_id, payload=pl)
        self._enqueue_face_up_g_castle_triggers(owner, 'ON_SHIELD_ADD', payload=pl)
        for gc in list(owner.graveyard):
            if get_trigger_handler(gc.card_id, 'ON_SHIELD_ADD') is not None:
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SHIELD_ADD', source_card=gc, source_stack_id=None, payload=pl)

    def _stack_has_blocker_for(self, owner: PlayerZoneState, s: ElementStack) -> bool:
        if s.is_sealed:
            return False
        _w07_tb = getattr(self.state, '_w07_temp_blocker_until', None)
        has_blk = s.has_blocker(self.state.global_turn) or BattleEngine._stack_has_blocker(s, owner.turn_count, self.state.global_turn) or (bool(_w07_tb) and int(_w07_tb.get(s.instance_id, -1)) > self.state.global_turn) or (self._is_stack_creature(owner, s) and any((not o.is_sealed and get_compiled_spec(o.top_card.card_def).grant_all_creatures_blocker for o in owner.battle_zone)))
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for cid in (hs.top_card.card_id, *(uc.card_id for uc in hs.under_cards)):
                    for fn in get_static_hooks(cid, 'CAN_BLOCK'):
                        res = fn(self, owner, s, pl, hs)
                        if res is True:
                            has_blk = True
        return has_blk

    def _can_stack_block_now(self, owner: PlayerZoneState, s: ElementStack) -> bool:
        if not self._stack_has_blocker_for(owner, s):
            return False
        if self.state.global_turn <= getattr(s, 'cannot_block_until_global_turn', -1):
            return False
        _w06_lock = getattr(self.state, '_w06_cant_atk_blk', None)
        if _w06_lock and s.instance_id in _w06_lock:
            _l_pid, _l_until = _w06_lock[s.instance_id]
            if self.state.players[_l_pid].turn_count < _l_until:
                return False
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for cid in (hs.top_card.card_id, *(uc.card_id for uc in hs.under_cards)):
                    for fn in get_static_hooks(cid, 'CAN_BLOCK'):
                        res = fn(self, owner, s, pl, hs)
                        if res is False:
                            return False
        return True

    @staticmethod
    def _stack_breakers(s: ElementStack, global_turn: int=0, owner_turn: int=0, opp_shield_count: int | None=None) -> int:
        if s.is_sealed:
            return 0
        spec = get_compiled_spec(s.top_card.card_def)
        if (owner_turn > 0 or global_turn > 0) and s.is_hyper_active(owner_turn, global_turn) and (spec.hyper_breakers > 0):
            base = spec.hyper_breakers
        elif spec.world_breaker:
            return opp_shield_count if opp_shield_count is not None else 99
        else:
            base = s.top_card.card_def.breakers if s.top_card.card_def.breakers > 0 else max(1, spec.breakers)
        if 'ヌル・ブレイカー' in (s.top_card.card_def.text or ''):
            base = 0
        if global_turn > 0 and getattr(s, 'extra_breakers_until_global_turn', -1) >= global_turn:
            base += s.extra_breakers_value
        elif global_turn > 0 and s.extra_breakers_until_turn >= global_turn:
            base = max(base, s.extra_breakers_value)
        if spec.powered_breaker or (global_turn > 0 and s.powered_breaker_until_turn >= global_turn):
            base = max(base, 1 + max(0, s.effective_power() // 6000))
        if 'ヌル・ブレイカー' in (s.top_card.card_def.text or '') and base <= 0:
            return 0
        return max(1, base)

    @staticmethod
    def _stack_has_slayer(s: ElementStack, global_turn: int=-1) -> bool:
        if s.is_sealed:
            return False
        if global_turn >= 0 and getattr(s, 'granted_slayer_until_turn', -1) >= global_turn:
            return True
        if 'ssx_slayer' in s.effective_super_soul_x():
            return True
        return 'スレイヤー' in s.top_card.card_def.text or get_compiled_spec(s.top_card.card_def).slayer

    def _is_stack_creature(self, owner: PlayerZoneState, s: ElementStack) -> bool:
        if not s.is_creature or s.is_sealed:
            return False
        spec = get_compiled_spec(s.top_card.card_def)
        return not (spec.grave_threshold_creature > 0 and len(owner.graveyard) < spec.grave_threshold_creature)

    @staticmethod
    def _restore_copied_card(s: ElementStack) -> None:
        if s.original_card_def is not None:
            s.top_card = CardInstance(uid=s.top_card.uid, card_def=s.original_card_def)
            s.original_card_def = None
            s.memotta_linked_shield_uid = None
            s.granted_blocker = False
            s.granted_untap_eot = False

    def _stack_raw_power(self, owner: PlayerZoneState, s: ElementStack) -> int:
        if s.is_sealed:
            return 0
        spec = get_compiled_spec(s.top_card.card_def)
        eff_hyper_pw = s.top_card.card_def.hyper_power if s.top_card.card_def.hyper_power is not None else spec.hyper_power
        base_pw = eff_hyper_pw if s.is_hyper_active(owner.turn_count, self.state.global_turn) and eff_hyper_pw is not None else s.top_card.card_def.power or 0
        bonus = s.power_mod_turn
        if spec.power_bonus_per_empty_hand_player > 0:
            empty_players = sum((1 for pl in self.state.players if not pl.hand))
            bonus += spec.power_bonus_per_empty_hand_player * empty_players
        if spec.power_bonus_per_grave_creature > 0:
            grave_cr = sum((1 for gc in owner.graveyard if gc.card_def.card_type == CardType.CREATURE))
            bonus += spec.power_bonus_per_grave_creature * grave_cr
        if spec.power_bonus_per_under_card > 0:
            bonus += spec.power_bonus_per_under_card * len(s.under_cards)
        if spec.static_power_bonus > 0:
            bonus += spec.static_power_bonus
        if spec.opp_turn_power_bonus > 0 and self.state.turn_player != owner.player_id:
            bonus += spec.opp_turn_power_bonus
        if spec.power_mod_dynamic == 'MANA_1000':
            bonus += 1000 * len(owner.mana_zone)
        elif spec.power_mod_dynamic == 'SHIELD_MINUS_2000':
            bonus -= 2000 * len(owner.shields)
        elif spec.power_mod_dynamic == 'STACK_2000':
            bonus += 2000 * s.total_cards
        elif spec.power_mod_dynamic == 'GRAVE_ABYSS_2000':
            bonus += 2000 * sum((1 for gc in owner.graveyard if self._is_abyss_card(gc.card_def)))
        elif spec.power_mod_dynamic == 'GRAVE_FIRE_1000':
            bonus += 1000 * sum((1 for gc in owner.graveyard if gc.card_def.civs & Civ.FIRE))
        elif spec.power_mod_dynamic == 'GRAVE_ALL_1000':
            bonus += 1000 * len(owner.graveyard)
        elif spec.power_mod_dynamic == 'HAND_1000' and s.is_evolution:
            bonus += 1000 * len(owner.hand)
        elif spec.power_mod_dynamic == 'ALLIES3_6000' and sum((1 for al in owner.battle_zone if al.is_creature and (not al.is_sealed))) >= 3:
            bonus += 6000
        elif spec.power_mod_dynamic == 'STACK3_10000' and s.total_cards >= 3:
            bonus += 10000
        for uc in s.under_cards:
            uc_sp = get_compiled_spec(uc.card_def)
            if uc_sp.ssx_power_bonus > 0:
                bonus += uc_sp.ssx_power_bonus
        if self._is_stack_creature(owner, s):
            for other in owner.battle_zone:
                if other is not s and (not other.is_sealed) and self._is_stack_creature(owner, other):
                    o_spec = get_compiled_spec(other.top_card.card_def)
                    if o_spec.other_creatures_power_plus > 0:
                        bonus += o_spec.other_creatures_power_plus
            if s.tapped:
                opp = self.state.players[1 - owner.player_id]
                for opp_s in opp.battle_zone:
                    if opp_s.is_sealed:
                        continue
                    osp = get_compiled_spec(opp_s.top_card.card_def)
                    if osp.cc_opp_tapped_power_minus > 0 and opp.civil_count(osp.civil_count_civ) >= osp.civil_count_threshold:
                        bonus -= osp.cc_opp_tapped_power_minus
        for pl, hs, fn in self._iter_plugin_static_hooks('POWER_MOD'):
            delta = fn(self, owner, s, pl, hs)
            if delta:
                bonus += int(delta)
        return base_pw + bonus

    def _stack_effective_power(self, owner: PlayerZoneState, s: ElementStack) -> int:
        if s.is_sealed:
            return 0
        p = self._stack_raw_power(owner, s)
        _ukon_ids = getattr(self.state, '_w09_ukon_buffed_ids', None)
        if _ukon_ids and s.instance_id in _ukon_ids:
            p += 4000
        return max(0, p)

    def _stack_breakers_for(self, owner: PlayerZoneState, s: ElementStack, *, attacking: bool=False) -> int:
        if s.is_sealed:
            return 0
        st = self.state
        spec = get_compiled_spec(s.top_card.card_def)
        is_null_brk = spec.null_breaker or 'ヌル・ブレイカー' in (s.top_card.card_def.text or '')
        if s.is_hyper_active(owner.turn_count, st.global_turn) and spec.hyper_breakers > 0:
            base = spec.hyper_breakers
        elif is_null_brk:
            base = 0
        elif spec.world_breaker:
            base = len(st.players[1 - owner.player_id].shields)
        else:
            base = s.top_card.card_def.breakers if s.top_card.card_def.breakers > 0 else max(1, spec.breakers)
        if st.global_turn > 0 and getattr(s, 'extra_breakers_until_global_turn', -1) >= st.global_turn:
            base += s.extra_breakers_value
        elif st.global_turn > 0 and s.extra_breakers_until_turn >= st.global_turn:
            base = max(base, s.extra_breakers_value)
        has_other_pb = any((other is not s and (not other.is_sealed) and self._is_stack_creature(owner, other) and get_compiled_spec(other.top_card.card_def).other_creatures_powered_breaker for other in owner.battle_zone))
        if spec.powered_breaker or has_other_pb or (st.global_turn > 0 and s.powered_breaker_until_turn >= st.global_turn):
            eff_pw = self._stack_effective_power(owner, s) + (spec.power_attacker if attacking else 0)
            base = max(base, 1 + max(0, eff_pw // 6000))
        opp = st.players[1 - owner.player_id]
        for opp_s in opp.battle_zone:
            if opp_s.is_sealed:
                continue
            osp = get_compiled_spec(opp_s.top_card.card_def)
            if s.tapped and osp.cc_opp_tapped_breakers_minus > 0 and (opp.civil_count(osp.civil_count_civ) >= osp.civil_count_threshold):
                base = max(0, base - osp.cc_opp_tapped_breakers_minus)
            if osp.opp_max_breakers is not None and osp.opp_max_breakers > 0:
                base = min(base, osp.opp_max_breakers)
        for pl, hs, fn in self._iter_plugin_static_hooks('BREAKERS_MOD'):
            res = fn(self, owner, s, base, pl, hs)
            if res is not None:
                base = int(res)
        return max(0, base)

    def _player_ignores_cannot_attack(self, player: PlayerZoneState) -> bool:
        for s in player.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            if canonical_card_id(s.top_card.card_id) == 'jado_redzone' or get_compiled_spec(s.top_card.card_def).ignore_cannot_attack:
                return True
        return False

    def _stack_has_crossed_sa(self, player: PlayerZoneState, s: ElementStack) -> bool:
        for g in player.battle_zone:
            if g.is_cross_gear and (not g.is_sealed) and (g.crossed_to_id == s.instance_id) and get_compiled_spec(g.top_card.card_def).cross_gear_grant_sa:
                return True
        return False

    def _is_attack_locked_by_face_down_mana(self, attacker_player: PlayerZoneState, s: ElementStack) -> bool:
        opp = self.state.players[1 - attacker_player.player_id]
        fd_cnt = opp.face_down_mana_count()
        if fd_cnt <= 0:
            return False
        for opp_s in opp.battle_zone:
            if opp_s.is_sealed or not self._is_stack_creature(opp, opp_s):
                continue
            if get_compiled_spec(opp_s.top_card.card_def).opp_low_cost_cant_attack_by_face_down_mana and s.top_card.card_def.cost <= fd_cnt:
                return True
        return False

    def _opp_blocks_enter_turn_attack(self, player: PlayerZoneState) -> bool:
        opp = self.state.players[1 - player.player_id]
        for os in opp.battle_zone:
            if os.is_sealed or not os.is_creature:
                continue
            if canonical_card_id(os.top_card.card_id) == 'shinfu_daimakuma':
                return True
        return False

    def _can_stack_attack_normal(self, player: PlayerZoneState, s: ElementStack) -> bool:
        st = self.state
        if not self._is_stack_creature(player, s) or s.tapped:
            return False
        ignore_ca = self._player_ignores_cannot_attack(player)
        if not ignore_ca and s.entered_turn == player.turn_count and self._opp_blocks_enter_turn_attack(player):
            return False
        if not ignore_ca and st.global_turn <= max(s.cannot_attack_until_global_turn, s.freeze_until_global_turn):
            return False
        if not ignore_ca:
            _w06_lock = getattr(st, '_w06_cant_atk_blk', None)
            if _w06_lock and s.instance_id in _w06_lock:
                _l_pid, _l_until = _w06_lock[s.instance_id]
                if st.players[_l_pid].turn_count < _l_until:
                    return False
        if not ignore_ca and self._is_attack_locked_by_face_down_mana(player, s):
            return False
        spec = get_compiled_spec(s.top_card.card_def)
        has_ssx_sa = 'ssx_speed_attacker' in s.effective_super_soul_x()
        has_aura_sa = any((self._is_stack_creature(player, other) and get_compiled_spec(other.top_card.card_def).grant_all_creatures_sa for other in player.battle_zone))
        _nr_po = (getattr(st, '_w07_night_rush_player_only', None) or {}).get(s.instance_id, -1) == st.global_turn
        can_atk = s.can_attack(player.turn_count, allow_first_turn_attack=True, global_turn=st.global_turn, ignore_cannot_attack=ignore_ca) or s.instance_id in player.sa_granted_ids or spec.speed_attacker or spec.can_attack_player_on_enter or (getattr(s, 'can_attack_player_only_turn', -1) == player.turn_count) or _nr_po or has_ssx_sa or has_aura_sa or self._stack_has_crossed_sa(player, s) or self._stack_has_hyper_kw(s, player.turn_count, 'スピードアタッカー', self.state.global_turn)
        override_self_cant_attack = False
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for fn in get_static_hooks(hs.top_card.card_id, 'CAN_ATTACK'):
                    res = fn(self, player, s, pl, hs)
                    if res is False and (not ignore_ca):
                        return False
                    if res is True:
                        can_atk = True
                        override_self_cant_attack = True
        if spec.cant_attack and (not override_self_cant_attack):
            return False
        return can_atk

    def _is_ooparts_cost_locked(self, player: PlayerZoneState, card_cost: int | None) -> bool:
        if card_cost is None:
            return False
        locks = getattr(self.state, '_w06_ooparts_cost_locks', None)
        if not locks:
            return False
        opp = self.state.players[1 - player.player_id]
        for locked_num, until_turn in locks.get(player.player_id, ()):
            if opp.turn_count < until_turn and card_cost == locked_num:
                return True
        return False

    def _has_opp_daidara_grave_mana_lock(self, player: PlayerZoneState) -> bool:
        opp = self.state.players[1 - player.player_id]
        return any((not os.is_sealed and canonical_card_id(os.top_card.card_id) == 'dm26rp4_s010' for os in opp.battle_zone))

    def _can_player_play_creature(self, player: PlayerZoneState, *, card_cost: int | None=None, from_zone: str | None=None) -> bool:
        if getattr(player, '_w06_max_1_card_global_turn', -1) == self.state.global_turn and player.creatures_played_this_turn + player.spells_cast_this_turn >= 1:
            return False
        if self._is_ooparts_cost_locked(player, card_cost):
            return False
        if from_zone in ('GRAVE', 'MANA', 'GRAVE_SUMMON', 'MANA_SUMMON') and self._has_opp_daidara_grave_mana_lock(player):
            return False
        opp = self.state.players[1 - player.player_id]
        limit: int | None = None
        for s in opp.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if canonical_card_id(s.top_card.card_id) == 'one_on_fairy' or sp.opp_max_creatures_per_turn == 1:
                if s.is_evolution:
                    limit = 1 if limit is None else min(limit, 1)
            elif canonical_card_id(s.top_card.card_id) == 'golgy_next':
                limit = 2 if limit is None else min(limit, 2)
            elif sp.opp_max_creatures_per_turn is not None:
                limit = sp.opp_max_creatures_per_turn if limit is None else min(limit, sp.opp_max_creatures_per_turn)
        seen_hook_cids: set[str] = set()
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                cid_h = canonical_card_id(hs.top_card.card_id)
                for fn in get_static_hooks(hs.top_card.card_id, 'CAN_PLAY_CREATURE'):
                    seen_hook_cids.add(cid_h)
                    res = fn(self, player, pl, hs)
                    if res is False:
                        return False
        if (getattr(self, '_w09_burn_rescue_lock', None) or getattr(self.state, '_w09_burn_rescue_lock', None)) and 'dm26rp4_005' not in seen_hook_cids:
            for fn in get_static_hooks('dm26rp4_005', 'CAN_PLAY_CREATURE'):
                if fn(self, player, opp, None) is False:
                    return False
        if limit is None:
            return True
        return player.creatures_played_this_turn < limit

    def _can_player_cast_spell(self, player: PlayerZoneState, *, spell_cost: int | None=None, from_zone: str | None=None) -> bool:
        if self.state.global_turn < player.spell_locked_until_global_turn:
            return False
        if getattr(player, '_w06_max_1_card_global_turn', -1) == self.state.global_turn and player.creatures_played_this_turn + player.spells_cast_this_turn >= 1:
            return False
        if self._is_ooparts_cost_locked(player, spell_cost):
            return False
        if from_zone in ('GRAVE', 'MANA', 'GRAVE_SUMMON', 'MANA_SUMMON') and self._has_opp_daidara_grave_mana_lock(player):
            return False
        _w07_slock = getattr(self.state, '_w07_spell_max_cost_lock', None)
        if _w07_slock:
            _sl_entry = _w07_slock.get(player.player_id)
            if _sl_entry and self.state.global_turn < int(_sl_entry['until_gt']):
                _max_c = int(_sl_entry['max_cost'])
                if spell_cost is not None and spell_cost <= _max_c:
                    return False
                if spell_cost is None:
                    has_higher = any((c.card_def.card_type == CardType.SPELL and c.card_def.cost > _max_c or (c.card_def.spell_side_cost is not None and c.card_def.spell_side_cost > _max_c) for c in player.hand))
                    if not has_higher:
                        return False
        locked_costs = getattr(player, 'w03_locked_spell_costs', None)
        if locked_costs and spell_cost is not None:
            if self.state.global_turn <= int(locked_costs.get(spell_cost, -1)):
                return False
        opp = self.state.players[1 - player.player_id]
        limit: int | None = None
        for s in opp.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if canonical_card_id(s.top_card.card_id) == 'one_on_fairy' or sp.opp_max_spells_per_turn == 1:
                limit = 1 if limit is None else min(limit, 1)
            elif sp.opp_max_spells_per_turn is not None:
                limit = sp.opp_max_spells_per_turn if limit is None else min(limit, sp.opp_max_spells_per_turn)
            if sp.meta_spell_lock_max_cost is not None:
                if sp.meta_spell_lock_max_cost >= 99:
                    return False
                if spell_cost is not None and spell_cost <= sp.meta_spell_lock_max_cost:
                    return False
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for cid in (hs.top_card.card_id, *(uc.card_id for uc in hs.under_cards)):
                    for fn in get_static_hooks(cid, 'CAN_CAST_SPELL'):
                        try:
                            res = fn(self, player, pl, hs, spell_cost=spell_cost)
                        except TypeError:
                            res = fn(self, player, pl, hs)
                        if res is False:
                            return False
        if limit is None:
            return True
        return player.spells_cast_this_turn < limit

    def _has_non_attack_loss_protection(self, player: PlayerZoneState) -> bool:
        for s in player.battle_zone:
            if s.is_sealed:
                continue
            if canonical_card_id(s.top_card.card_id) == 'valhalla_jewel' or get_compiled_spec(s.top_card.card_def).opp_cant_win:
                return True
        return False

    def _try_lose_replacement(self, loser: PlayerZoneState, *, by_creature_attack: bool=False) -> bool:
        if loser.turn_count < getattr(loser, '_w06_dogiragon_cant_lose_until', -1):
            self.state.event_log.append(f'  -> 極限ファイナル革命: {loser.name}はゲームに負けない')
            return True
        if getattr(loser, '_w06_baksu_cant_lose_turn', -1) == self.state.global_turn:
            self.state.event_log.append(f'  -> バクスザク: {loser.name}はこのターンゲームに負けない')
            return True
        if not by_creature_attack and self._has_non_attack_loss_protection(loser):
            self.state.event_log.append(f'  -> ヴァルハラ効果: {loser.name} はクリーチャーの攻撃以外では敗北しない')
            return True
        for hs, fn in self._iter_plugin_replacement_hooks(loser, 'ON_LOSE'):
            if fn(self, loser, hs, by_creature_attack=by_creature_attack):
                return True
        smax_stacks = [s for s in list(loser.battle_zone) if s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).s_max_evolution]
        if smax_stacks:
            target = smax_stacks[0]
            loser.battle_zone.remove(target)
            loser.cannot_leave_until.pop(target.instance_id, None)
            moved_sm = target.all_cards()
            loser.graveyard.extend(moved_sm)
            self._on_cards_put_to_grave(loser, moved_sm)
            self._enqueue_bz_to_grave_triggers(loser, target.top_card)
            self.state.event_log.append(f'  -> S-MAX進化敗北置換: 《{target.top_card.name}》を破壊して敗北を回避')
            return True
        for i, c in enumerate(loser.hand):
            if get_compiled_spec(c.card_def).s_max_evolution:
                loser.hand.pop(i)
                c.tapped = False
                loser.graveyard.append(c)
                self.state.event_log.append(f'  -> S-MAX進化敗北置換: 手札の《{c.name}》を捨てて敗北を回避')
                return True
        for s in list(loser.battle_zone):
            if s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if sp.leave_or_lose_replace_mana_to_grave > 0 and len(loser.mana_zone) >= sp.leave_or_lose_replace_mana_to_grave:
                n = sp.leave_or_lose_replace_mana_to_grave
                for _ in range(n):
                    mc = loser.mana_zone.pop()
                    loser.face_down_mana_uids.discard(mc.uid)
                    mc.tapped = False
                    loser.graveyard.append(mc)
                self.state.event_log.append(f'  -> 《{s.top_card.name}》敗北置換: マナを{n}枚墓地に置いて敗北を回避')
                return True
            if sp.leave_or_lose_replace_grave_to_deck_bottom > 0 and len(loser.graveyard) >= sp.leave_or_lose_replace_grave_to_deck_bottom and (not getattr(self, '_skip_kuon_lose_repl', False)):
                n = sp.leave_or_lose_replace_grave_to_deck_bottom
                st = self.state
                self._open_effect_choice(PendingChoice(effect_id='KUON_LOSE_REPL_OPT', choice_kind='MODE', source_card_name=s.top_card.name, prompt=f'{s.top_card.name}: 敗北するかわりに墓地{n}枚を好きな順序で山札の下に置きますか？（任意）', candidates=[s.top_card], target_instance_ids=[s.instance_id], candidate_labels=[f'[敗北回避] 墓地{n}枚を山札の下に置く'], allow_pass=True, pass_label='使わない（敗北する）', return_phase=st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN', meta={'loser_id': loser.player_id, 'need_n': n}, owner_id=loser.player_id, return_decision_player=st.decision_player))
                return True
            if sp.lose_replacement:
                txt = s.top_card.card_def.text
                if '墓地から' in txt and len(loser.graveyard) >= 5:
                    moved = [loser.graveyard.pop() for _ in range(5)]
                    for gc in moved:
                        gc.tapped = False
                        loser.deck.append(gc)
                    self.state.event_log.append(f'  -> 《{s.top_card.name}》敗北置換: 墓地5枚を山札の下に置いて敗北を回避')
                    return True
                if 'マナゾーンに置く' in txt and s in loser.battle_zone:
                    loser.battle_zone.remove(s)
                    loser.cannot_leave_until.pop(s.instance_id, None)
                    for c in s.all_cards():
                        self._put_to_mana(loser, c)
                    self.state.event_log.append(f'  -> 《{s.top_card.name}》敗北置換: マナゾーンに置いて敗北を回避')
                    return True
                if s in loser.battle_zone:
                    self._destroy_stack(loser, s, by_replacement=True)
                    self.state.event_log.append(f'  -> 《{s.top_card.name}》敗北置換: 自身を破壊して敗北を回避')
                    return True
        return False

    def _add_seals(self, owner: PlayerZoneState, stack: ElementStack, count: int, *, reason: str='') -> int:
        added = 0
        for _ in range(max(0, count)):
            if not owner.deck:
                break
            c = owner.deck.pop(0)
            if self._check_opp_deck_to_non_hand_replace(owner, c, 'SEAL'):
                continue
            c.tapped = False
            stack.seals.append(c)
            added += 1
        if added > 0:
            note = f'（{reason}）' if reason else ''
            self.state.event_log.append(f'  -> 封印{added}枚付与{note}: 《{stack.top_card.name}》（残封印:{len(stack.seals)}）')
        return added

    def _check_unseal_on_command(self, owner: PlayerZoneState, card: CardInstance) -> None:
        if not any(('コマンド' in r for r in card.card_def.races)):
            return
        cmd_civs = card.card_def.civs
        for s in owner.battle_zone:
            base_def = s.original_card_def if s.is_sealed and s.original_card_def is not None else s.top_card.card_def
            if s.seals and base_def.civs & cmd_civs:
                removed = s.seals.pop()
                removed.tapped = False
                owner.graveyard.append(removed)
                self.state.event_log.append(f'  -> 封印解除(CR 703.4j): 《{base_def.name}》の封印を1つ墓地へ（残封印:{len(s.seals)}）')
                seal_pl = {'unsealed_stack_id': s.instance_id, 'removed_card_uid': removed.uid, 'from_seal': True}
                for ally in list(owner.battle_zone):
                    if not ally.is_sealed and (self._stack_has_dsl_trigger(owner, ally, 'ON_SEAL_REMOVED') or get_trigger_handler(ally.top_card.card_id, 'ON_SEAL_REMOVED') is not None):
                        self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SEAL_REMOVED', source_card=ally.top_card, source_stack_id=ally.instance_id, payload=seal_pl)
                self._on_cards_put_to_grave(owner, [removed], from_seal=True)
                break

    def _send_to_abyss(self, owner: PlayerZoneState, target: ElementStack, reason: str='') -> None:
        if target in owner.battle_zone:
            owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        for g in owner.battle_zone:
            if g.is_cross_gear and g.crossed_to_id == target.instance_id:
                g.crossed_to_id = None
        for c in target.all_cards():
            c.tapped = False
            owner.abyss_zone.append(c)
        for sc in target.seals:
            sc.tapped = False
            owner.abyss_zone.append(sc)
        target.seals.clear()
        note = f'（{reason}）' if reason else ''
        self.state.event_log.append(f'  -> 深淵送り{note}: 《{target.top_card.name}》を深淵ゾーンへ移動')

    def _unlock_z_rush_on_shield_leave(self, owner: PlayerZoneState) -> None:
        gt = self.state.global_turn
        self.state.shield_left_global_turn = gt
        for pl in self.state.players:
            until_turn = pl.turn_count + 1
            for s in pl.battle_zone:
                if s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).z_rush and (s.hyper_mode_until_turn < until_turn):
                    s.hyper_mode_until_turn = until_turn
                    self.state.event_log.append(f'  -> Zラッシュ解放: 《{s.top_card.name}》がハイパーモード化（次の自分のターンのはじめまで）')

    def _pop_shield_card(self, owner: PlayerZoneState, index: int=0, *, to_hand: bool=True, allow_st: bool=False, defer_triggers: bool=False, by_replacement: bool=False) -> CardInstance | None:
        if not owner.shields or index < 0 or index >= len(owner.shields):
            return None
        cand_card = owner.shields[index]
        if not by_replacement:
            for fn in get_replacement_hooks(cand_card.card_id, 'ON_SHIELD_LEAVE'):
                if fn(self, owner, cand_card, None):
                    return None
            _is_fu_shield_go = cand_card.uid in owner.face_up_shield_uids and (get_compiled_spec(cand_card.card_def).shield_go or canonical_card_id(cand_card.card_id) == 'dm26rp2_075' or cand_card.uid in (getattr(self.state, '_w10_inca_face_up_uids', None) or set()))
            if _is_fu_shield_go:
                sg_card = owner.shields.pop(index)
                owner.face_up_shield_uids.discard(sg_card.uid)
                _inca_set = getattr(self.state, '_w10_inca_face_up_uids', None)
                if _inca_set is not None:
                    _inca_set.discard(sg_card.uid)
                self._unlock_z_rush_on_shield_leave(owner)
                sg_card.tapped = False
                owner.graveyard.append(sg_card)
                self._on_cards_put_to_grave(owner, [sg_card])
                self.state.event_log.append(f'  -> シールド・ゴー置換: 表向きの《{sg_card.name}》はシールドゾーンを離れるかわりに墓地へ')
                return None
        card = owner.shields.pop(index)
        was_face_up = card.uid in owner.face_up_shield_uids
        is_face_up_castle = was_face_up and card.card_def.card_type == CardType.CASTLE
        owner.face_up_shield_uids.discard(card.uid)
        self._unlock_z_rush_on_shield_leave(owner)
        opp = self.state.players[1 - owner.player_id]
        for s in list(opp.battle_zone):
            if s.is_sealed:
                continue
            if canonical_card_id(s.top_card.card_id) == 'atsuki_redzone_z':
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='REDZONE_Z_DRAW', source_card=s.top_card, source_stack_id=s.instance_id)
            elif self._stack_has_dsl_trigger(opp, s, 'ON_OPP_SHIELD_LEAVE'):
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_OPP_SHIELD_LEAVE', source_card=s.top_card, source_stack_id=s.instance_id)
        for s in list(owner.battle_zone):
            if s.memotta_linked_shield_uid == card.uid:
                if defer_triggers:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='MEMOTTA_BOUNCE', source_card=s.top_card, source_stack_id=s.instance_id, payload={'shield_uid': card.uid})
                else:
                    s.memotta_linked_shield_uid = None
                    if s in owner.battle_zone:
                        owner.battle_zone.remove(s)
                        owner.cannot_leave_until.pop(s.instance_id, None)
                        self._restore_copied_card(s)
                        for mc in s.all_cards():
                            mc.tapped = False
                            owner.hand.append(mc)
                        self.state.event_log.append(f'  -> 秘王邪伏 メモッタ効果: 表向きシールドが離れたため《{s.top_card.name}》を手札に戻した')
        sh_leave_pl = {'shield_uid': card.uid, 'card_uid': card.uid, 'owner_id': owner.player_id, 'dest': 'HAND' if to_hand else 'LEAVE', 'face_up': was_face_up}
        for s in list(owner.battle_zone):
            if s.is_sealed:
                continue
            if self._stack_has_dsl_trigger(owner, s, 'ON_SHIELD_LEAVE'):
                is_opt_only = canonical_card_id(s.top_card.card_id) not in ('dm26rp1_020', 'dm26rp2_075', 'dm26rp4_007')
                if is_opt_only and s.used_shield_leave_turn >= self.state.global_turn:
                    continue
                if is_opt_only:
                    s.used_shield_leave_turn = self.state.global_turn
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SHIELD_LEAVE', source_card=s.top_card, source_stack_id=s.instance_id, payload=sh_leave_pl)
        for s in list(owner.battle_zone):
            if s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if sp.cc_on_shield_leave_break_opp and owner.civil_count(sp.civil_count_civ) >= sp.civil_count_threshold and opp.shields:
                if defer_triggers:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='CC_SHIELD_LEAVE_BREAK', source_card=s.top_card, source_stack_id=s.instance_id)
                else:
                    self.state.event_log.append(f'  -> {s.top_card.name}効果(CC3): 相手のシールドを1つブレイク')
                    self._break_shields(owner, opp, 1, reason=s.top_card.name)
        if was_face_up and get_trigger_handler(card.card_id, 'ON_SHIELD_LEAVE') is not None:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SHIELD_LEAVE', source_card=card, source_stack_id=None, payload={**sh_leave_pl, 'face_up_castle': is_face_up_castle})
        if to_hand:
            card.tapped = False
            under_cards = owner.shield_under_cards.pop(card.uid, [])
            if is_face_up_castle and (not by_replacement):
                owner.graveyard.append(card)
                for uc in under_cards:
                    uc.tapped = False
                    owner.graveyard.append(uc)
                self.state.event_log.append(f'  -> G城離脱(CR 822.3 / QA 48486): 表向きの《{card.name}》は手札ではなく墓地へ')
            else:
                owner.hand.append(card)
                for uc in under_cards:
                    uc.tapped = False
                    owner.hand.append(uc)
        return card

    @staticmethod
    def _serialize_card(c: CardInstance, *, slot: int | None=None, include_tapped: bool=False, force_untapped: bool=False, face_down: bool | None=None) -> dict[str, Any]:
        dto: dict[str, Any] = {}
        if slot is not None:
            dto['slot'] = slot
        dto.update({'uid': c.uid, 'name': c.name, 'cost': c.card_def.cost, 'power': c.card_def.power, 'breakers': c.card_def.breakers, 'card_type': c.card_def.card_type.value, 'civ_codes': _civ_codes(c.card_def.civs)})
        if include_tapped:
            tapped = False if force_untapped else c.tapped
            dto['tapped'] = tapped
            dto['orientation'] = 'TAPPED' if tapped else 'UNTAPPED'
        if face_down is not None:
            dto['face_down'] = face_down
        dto['text'] = c.card_def.text
        return dto

    def _serialize_stack(self, s: ElementStack, *, slot: int | None=None, owner: PlayerZoneState | None=None) -> dict[str, Any]:
        dto: dict[str, Any] = {}
        if slot is not None:
            dto['slot'] = slot
        owner_turn = owner.turn_count if owner is not None else self.state.global_turn
        eff_power = self._stack_effective_power(owner, s) if owner is not None else s.effective_power()
        eff_breakers = self._stack_breakers_for(owner, s) if owner is not None else BattleEngine._stack_breakers(s, self.state.global_turn, owner_turn)
        dto.update({'instance_id': s.instance_id, 'name': s.top_card.name, 'cost': s.top_card.card_def.cost, 'power': eff_power, 'breakers': eff_breakers, 'card_type': s.top_card.card_def.card_type.value, 'civ_codes': _civ_codes(s.top_card.card_def.civs), 'tapped': s.tapped, 'orientation': 'TAPPED' if s.tapped else 'UNTAPPED', 'is_evolution': s.is_evolution, 'total_cards': s.total_cards, 'under_cards': [u.name for u in s.under_cards], 'under_card_details': [self._serialize_card(u, slot=i) for i, u in enumerate(s.under_cards)], 'has_blocker': BattleEngine._stack_has_blocker(s, owner_turn, self.state.global_turn), 'seals_count': len(s.seals), 'is_sealed': s.is_sealed, 'is_cross_gear': s.is_cross_gear, 'is_castle': s.is_castle, 'is_field': s.is_field, 'crossed_to_id': s.crossed_to_id, 'is_hyper_active': s.is_hyper_active(owner_turn, self.state.global_turn), 'text': s.top_card.card_def.text})
        return dto

    def _build_pending_choice_candidates(self, pc: PendingChoice, *, reveal_shields: bool=False) -> list[dict[str, Any]]:
        st = self.state
        me = st.players[st.decision_player]
        opp = st.players[1 - st.decision_player]
        me_stack_by_id = {s.instance_id: (j, s) for j, s in enumerate(me.battle_zone)}
        opp_stack_by_id = {s.instance_id: (j, s) for j, s in enumerate(opp.battle_zone)}
        is_hidden_shield_choice = pc.effect_id in ('SELECT_BREAK_SHIELD', 'ESCAPE_OPTIONAL_REPL', 'W05_KAKUSEI_SELF_BREAK', 'W07_OPT_SHIELD_REPL', 'EVERLAST_MANA_ARMS5_REPL') or pc.effect_id.startswith('W06_ESCAPE_') or (pc.effect_id == 'AUTO_DSL_SELECT_ZONE_CARD' and pc.meta.get('zone_select_code') == 'SHIELD')
        if pc.effect_id == 'SELECT_BREAK_SHIELD':
            shield_owner = st.players[int(pc.meta.get('break_defender_id', 1 - st.decision_player))]
        elif pc.effect_id == 'EVERLAST_MANA_ARMS5_REPL':
            shield_owner = st.players[int(pc.meta.get('everlast_owner_id', pc.owner_id if pc.owner_id is not None else st.decision_player))]
        elif is_hidden_shield_choice:
            shield_owner = st.players[int(pc.meta.get('escape_owner_id', pc.owner_id if pc.owner_id is not None else st.decision_player))]
        else:
            shield_owner = None
        items: list[dict[str, Any]] = []
        for idx, card in enumerate(pc.candidates):
            tid = pc.target_instance_ids[idx] if idx < len(pc.target_instance_ids) else None
            is_stack_obj = isinstance(card, ElementStack) or hasattr(card, 'top_card')
            card_name = card.top_card.name if is_stack_obj else card.name
            label = pc.candidate_labels[idx] if idx < len(pc.candidate_labels) else f'[選択] {card_name}'
            hidden_shield = False
            if is_hidden_shield_choice and shield_owner is not None:
                is_face_up = card.uid in shield_owner.face_up_shield_uids
                if not reveal_shields and (not is_face_up):
                    card_dto: dict[str, Any] | None = None
                    hidden_shield = True
                else:
                    card_dto = self._serialize_card(card, slot=idx)
                    if reveal_shields and (not is_face_up) and ('（裏向き）' in label):
                        label = label.replace('（裏向き）', f'（公開: 《{card.name}》）')
            elif pc.choice_kind in ('TARGET_CREATURE', 'STACK') and tid is not None and (tid in opp_stack_by_id):
                slot_idx, stack = opp_stack_by_id[tid]
                card_dto = self._serialize_stack(stack, slot=slot_idx, owner=opp)
            elif pc.choice_kind in ('TARGET_CREATURE', 'STACK') and tid is not None and (tid in me_stack_by_id):
                slot_idx, stack = me_stack_by_id[tid]
                card_dto = self._serialize_stack(stack, slot=slot_idx, owner=me)
            elif pc.choice_kind in ('TARGET_CREATURE', 'STACK') and is_stack_obj:
                card_dto = self._serialize_stack(card, slot=idx, owner=me)
            else:
                card_dto = self._serialize_card(card, slot=idx)
            item: dict[str, Any] = {'index': idx, 'action': f'CHOOSE:{idx}', 'label': label, 'target_instance_id': tid, 'card': card_dto}
            if hidden_shield:
                item['hidden_shield'] = True
            items.append(item)
        return items

    def _serialize_pending_choice(self, viewer_player: int, *, reveal_shields: bool=False) -> dict[str, Any] | None:
        st = self.state
        pc = st.pending_choice
        if st.phase != 'EFFECT_CHOICE' or pc is None or st.decision_player != viewer_player:
            return None
        out: dict[str, Any] = {'effect_id': pc.effect_id, 'choice_kind': pc.choice_kind, 'source_card_name': pc.source_card_name, 'prompt': pc.prompt, 'candidates': self._build_pending_choice_candidates(pc, reveal_shields=reveal_shields), 'allow_pass': pc.allow_pass, 'pass_label': pc.pass_label}
        if pc.allow_pass:
            out['pass_action'] = 'PASS'
        if pc.choice_kind == 'SELECT_MANA':
            out['mana_owner_id'] = pc.meta.get('mana_owner_id', pc.owner_id if pc.owner_id is not None else st.decision_player)
            out['total_cost'] = int(pc.meta.get('total_cost', 0))
            out['remaining_cost'] = int(pc.meta.get('remaining_cost', 0))
            out['tapped_count'] = int(pc.meta.get('tapped_count', 0))
            out['required_civs_ja'] = str(pc.meta.get('required_civs_ja', 'なし'))
        return out

    def _compute_cost(self, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, *, skip_sasageru: bool=False) -> tuple[int, Civ]:
        cd = card.card_def
        cost = cd.cost
        req_civs = cd.civs
        _dim_spell_civ = {'dm26rp4_spr002': Civ.LIGHT, 'dm26rp4_spr003': Civ.WATER, 'dm26rp4_spr004': Civ.FIRE, 'dm26rp4_spr005': Civ.NATURE}.get(canonical_card_id(cd.card_id))
        if _dim_spell_civ is not None and cd.card_type == CardType.SPELL:
            req_civs = _dim_spell_civ
        spec = get_compiled_spec(cd)
        if canonical_card_id(cd.card_id) == 'akane_asagi_kohaku':
            lwn = Civ.LIGHT | Civ.WATER | Civ.NATURE
            if player.mana_civs() & lwn == lwn:
                cost = 2
                req_civs = Civ.NONE
        if spec.alt_cast_cost is not None and len(player.graveyard) >= spec.alt_cast_grave_min:
            if spec.alt_cast_cost < cost:
                cost = spec.alt_cast_cost
                req_civs = spec.alt_cast_civs
        opp_p = self.state.players[1 - player.player_id]
        for os in opp_p.battle_zone:
            if os.is_sealed:
                continue
            osp = get_compiled_spec(os.top_card.card_def)
            if osp.opp_cost_tax is not None and osp.opp_cost_tax > 0:
                cost += osp.opp_cost_tax
        min_floor = 1 if cost > 0 else 0
        if cd.card_type == CardType.TAMASEED:
            cost -= player.drache_tamaseed_discount()
        if cd.is_neo_creature():
            cost -= player.neo_cost_reduction()
        if canonical_card_id(cd.card_id) == 'golgy_oger' and evo_target is not None:
            cost -= 2 * evo_target.total_cards
            min_floor = max(min_floor, 3)
        if spec.cost_minus_per_creature > 0:
            total_cr = sum((1 for pl in self.state.players for st_el in pl.battle_zone if st_el.is_creature and (not st_el.is_sealed)))
            cost -= spec.cost_minus_per_creature * total_cr
        if spec.cost_minus_per_distinct_grave_creature_cost > 0:
            distinct_costs = {gc.card_def.cost for gc in player.graveyard if gc.card_def.card_type == CardType.CREATURE}
            cost -= spec.cost_minus_per_distinct_grave_creature_cost * len(distinct_costs)
        if spec.sympathy_grave_and_mana:
            symp = len(player.graveyard) + len(player.mana_zone)
            cost -= symp
        if spec.sympathy_target:
            if 'シールド' in spec.sympathy_target:
                symp_n = sum((1 for sh in player.shields if sh.uid in player.face_up_shield_uids))
            elif 'タマシード' in spec.sympathy_target:
                symp_n = sum((1 for el in player.battle_zone if not el.is_sealed and el.top_card.card_def.card_type == CardType.TAMASEED))
            else:
                symp_n = sum((1 for el in player.battle_zone if not el.is_sealed and ('クリーチャー' in spec.sympathy_target and el.is_creature or any((tok in r for r in el.top_card.card_def.races for tok in spec.sympathy_target.split('・') if tok)))))
            symp_mult = 2 if spec.sympathy_double else 1
            cost -= symp_n * symp_mult
        if evo_target is not None and spec.neo_cost_minus > 0:
            cost -= spec.neo_cost_minus
        if spec.joe_cost_minus > 0:
            cost -= spec.joe_cost_minus
        if spec.j_climb > 0:
            untapped_allies = sum((1 for el in player.battle_zone if el.is_creature and (not el.is_sealed) and (not el.tapped)))
            if untapped_allies >= spec.j_climb:
                cost -= spec.j_climb
        if spec.mana_arms_threshold > 0:
            if spec.mana_arms_civ != Civ.NONE:
                ma_cnt = sum((1 for mc in player.mana_zone if mc.uid not in player.face_down_mana_uids and bool(mc.card_def.civs & spec.mana_arms_civ)))
            else:
                ma_cnt = len(player.mana_zone)
            if ma_cnt >= spec.mana_arms_threshold:
                cost -= 2
        has_all_mana_all_civs = False
        for ally_s in player.battle_zone:
            if ally_s.is_sealed:
                continue
            a_sp = get_compiled_spec(ally_s.top_card.card_def)
            if a_sp.all_mana_all_civs:
                has_all_mana_all_civs = True
            if not skip_sasageru and a_sp.sasageru > 0 and (cd.card_type == CardType.CREATURE):
                cost -= a_sp.sasageru
            if a_sp.cost_reduction_amount > 0 and canonical_card_id(ally_s.top_card.card_id) != 'soul_sunlight_kohaku':
                tgt = a_sp.cost_reduction_target
                if 'NEO' in tgt:
                    if cd.is_neo_creature():
                        cost -= a_sp.cost_reduction_amount
                elif not tgt or ('呪文' in tgt and cd.card_type == CardType.SPELL) or (cd.card_type == CardType.CREATURE and ('クリーチャー' in tgt or any((r in tgt for r in cd.races)))):
                    cost -= a_sp.cost_reduction_amount
        cost = max(min_floor, cost)
        declined_opts = getattr(self, '_decline_opt_cost_ids', set()) or set()
        for fn in get_static_hooks(cd.card_id, 'COST_MOD'):
            if 'SENRITSU_ALT' in declined_opts and canonical_card_id(cd.card_id) == 'dm26rp4_047':
                continue
            if 'G_ZERO' in declined_opts and canonical_card_id(cd.card_id) == 'dm26rp1_006':
                continue
            res = fn(self, player, card, evo_target, cost, req_civs, player, None)
            if isinstance(res, tuple):
                cost, req_civs = (int(res[0]), res[1])
            elif res is not None:
                cost = int(res)
        for pl, hs, fn in self._iter_plugin_static_hooks('COST_MOD'):
            hs_cid = canonical_card_id(hs.top_card.card_id) if hs is not None else ''
            if (skip_sasageru or 'SASAGERU' in declined_opts) and hs is not None and (get_compiled_spec(hs.top_card.card_def).sasageru > 0 or 'ササゲール' in (hs.top_card.card_def.text or '')):
                continue
            if 'GREEN_GRANDCROSS' in declined_opts and hs_cid == 'dm26rp1_024':
                continue
            if 'YUPI' in declined_opts and hs_cid == 'dm25rp1_076':
                continue
            res = fn(self, player, card, evo_target, cost, req_civs, pl, hs)
            if isinstance(res, tuple):
                cost, req_civs = (int(res[0]), res[1])
            elif res is not None:
                cost = int(res)
        cost = max(0, cost)
        if has_all_mana_all_civs:
            req_civs = Civ.NONE
        return (cost, req_civs)

    def _compute_effective_spell_side_cost(self, player: PlayerZoneState, card: CardInstance) -> tuple[int, Civ]:
        cd = card.card_def
        sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
        sp_civs = cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs
        sp_cd = replace(cd, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, cost=sp_cost, civs=sp_civs)
        sp_inst = CardInstance(uid=card.uid, card_def=sp_cd, tapped=card.tapped)
        return self._compute_cost(player, sp_inst, None)

    @staticmethod
    def _is_abyss_card(card_def: CardDef) -> bool:
        return any(('アビス' in r for r in card_def.races))

    def _effective_night_rush(self, player: PlayerZoneState, card: CardInstance) -> tuple[int, Civ] | None:
        cd = card.card_def
        if cd.card_type != CardType.CREATURE:
            return None
        spec = get_compiled_spec(cd)
        if spec.night_rush_cost is not None:
            return (spec.night_rush_cost, spec.night_rush_civs)
        if self._is_abyss_card(cd):
            for s in player.battle_zone:
                if s.is_creature and (not s.is_sealed):
                    sp = get_compiled_spec(s.top_card.card_def)
                    if sp.grant_grave_abyss_night_rush_cost is not None:
                        return (sp.grant_grave_abyss_night_rush_cost, sp.grant_grave_abyss_night_rush_civs)
        return None

    def _card_mana_value(self, player: PlayerZoneState, card: CardInstance) -> int:
        mv = 2 if get_compiled_spec(card.card_def).double_mana_value else 1
        dummy_stack = ElementStack(instance_id=0, top_card=card)
        for fn in get_static_hooks(card.card_id, 'MANA_VALUE_MOD'):
            res = fn(self, player, player, dummy_stack)
            if res is not None:
                mv = max(mv, int(res))
        for pl, hs, fn in self._iter_plugin_static_hooks('MANA_VALUE_MOD'):
            res = fn(self, player, pl, hs)
            if res is not None:
                mv = max(mv, int(res))
        return mv

    def _find_double_mana_tap_plan(self, player: PlayerZoneState, fu_untapped: list[CardInstance], cost: int, req_civs: Civ) -> tuple[list[CardInstance], int, Civ] | None:
        from itertools import combinations
        dbl_cards = [c for c in fu_untapped if self._card_mana_value(player, c) >= 2]
        if not dbl_cards:
            return None
        dbl_set = {c.uid for c in dbl_cards}
        other_fu = [c for c in fu_untapped if c.uid not in dbl_set]
        req_bits = [bit for bit in CIV_ORDER if req_civs & bit]
        max_k = min(len(dbl_cards), 4)
        for k in range(0, max_k + 1):
            for combo in combinations(dbl_cards, k):
                mv_sum = sum((self._card_mana_value(player, c) for c in combo))
                rem_cost = max(0, cost - mv_sum)
                rem_civ_options: list[Civ] = [req_civs]
                for dc in combo:
                    dc_civs = dc.card_def.civs
                    next_opts: list[Civ] = []
                    for opt in rem_civ_options:
                        matched = False
                        for bit in req_bits:
                            if opt & bit and dc_civs & bit:
                                next_opts.append(opt & ~bit)
                                matched = True
                        if not matched:
                            next_opts.append(opt)
                    seen_o: set[int] = set()
                    dedup: list[Civ] = []
                    for o in next_opts:
                        if int(o) not in seen_o:
                            seen_o.add(int(o))
                            dedup.append(o)
                    rem_civ_options = dedup
                rem_pool = other_fu + [c for c in dbl_cards if c not in combo]
                for r_civ in rem_civ_options:
                    eff_rem = max(rem_cost, civ_count(r_civ))
                    if eff_rem == 0 or can_pay_cost(rem_pool, player.mana_table, eff_rem, r_civ):
                        return (list(combo), eff_rem, r_civ)
        return None

    @staticmethod
    def _unique_mana_pool(player: PlayerZoneState, *, exclude_uid: int | None=None) -> list[CardInstance]:
        seen_uids: set[int] = set()
        pool: list[CardInstance] = []
        for c in player.mana_zone:
            if exclude_uid is not None and c.uid == exclude_uid:
                continue
            if c.uid in seen_uids:
                continue
            seen_uids.add(c.uid)
            pool.append(c)
        return pool

    def _has_all_mana_all_civs(self, player: PlayerZoneState) -> bool:
        for ally_s in player.battle_zone:
            if ally_s.is_sealed:
                continue
            if get_compiled_spec(ally_s.top_card.card_def).all_mana_all_civs:
                return True
        return False

    def _effective_mana_civs(self, player: PlayerZoneState, mana_card: CardInstance) -> Civ:
        civs = mana_card.card_def.civs
        for pl, hs, fn in self._iter_plugin_static_hooks('MANA_CIVS_MOD'):
            res = fn(self, player, mana_card, pl, hs)
            if res is not None:
                civs = res
        return civs

    def _effective_mana_table(self, player: PlayerZoneState):
        hooks = list(self._iter_plugin_static_hooks('MANA_CIVS_MOD'))
        if not hooks:
            return player.mana_table
        base_table = player.mana_table
        eng = self

        class _HookedManaTable:
            keys = base_table.keys
            key_to_idx = base_table.key_to_idx

            def register(self, key):
                return base_table.register(key)

            def index_of(self, card: CardInstance) -> int:
                civs = eng._effective_mana_civs(player, card)
                key = (int(civs), card.card_def.card_type == CardType.TAMASEED)
                return base_table.register(key)

            def civ_mask_of(self, profile_idx: int) -> int:
                return base_table.civ_mask_of(profile_idx)

            def label_of(self, profile_idx: int) -> str:
                return base_table.label_of(profile_idx)
        return _HookedManaTable()

    def _can_pay_mana(self, player: PlayerZoneState, cost: int, req_civs: Civ, *, crystal_soul: int=0, exclude_uid: int | None=None) -> bool:
        all_civs = self._has_all_mana_all_civs(player)
        eff_req_civs = Civ.NONE if all_civs else req_civs
        if cost <= 0 and eff_req_civs == Civ.NONE:
            return True
        mana_pool = self._unique_mana_pool(player, exclude_uid=exclude_uid)
        fu_untapped = [c for c in mana_pool if not c.tapped and c.uid not in player.face_down_mana_uids]
        has_dbl = any((self._card_mana_value(player, c) >= 2 for c in fu_untapped))
        if not player.face_down_mana_uids and crystal_soul <= 1:
            if has_dbl:
                return self._find_double_mana_tap_plan(player, fu_untapped, cost, eff_req_civs) is not None
            return can_pay_cost(mana_pool, self._effective_mana_table(player), cost, req_civs, all_mana_all_civs=all_civs)
        fd_untapped = [c for c in mana_pool if not c.tapped and c.uid in player.face_down_mana_uids]
        val_fd = max(1, crystal_soul)
        max_fd = min(len(fd_untapped), (cost + val_fd - 1) // val_fd) if cost > 0 else 0
        req_min = civ_count(eff_req_civs)
        for n_fd in range(max_fd, -1, -1):
            rem = max(0, cost - n_fd * val_fd)
            n_fu = max(rem, req_min)
            if has_dbl:
                if self._find_double_mana_tap_plan(player, fu_untapped, rem, eff_req_civs) is not None:
                    return True
            elif n_fu <= len(fu_untapped) and (n_fu == 0 or can_pay_cost(fu_untapped, self._effective_mana_table(player), n_fu, req_civs, all_mana_all_civs=all_civs)):
                return True
        return False

    def _pay_mana(self, player: PlayerZoneState, cost: int, req_civs: Civ, *, crystal_soul: bool=False) -> bool:
        return self._auto_pay_mana(player, cost, req_civs, crystal_soul=crystal_soul)

    def _auto_pay_mana(self, player: PlayerZoneState, cost: int, req_civs: Civ, *, crystal_soul: int=0, exclude_uid: int | None=None) -> None:
        all_civs = self._has_all_mana_all_civs(player)
        eff_req_civs = Civ.NONE if all_civs else req_civs
        if cost <= 0 and eff_req_civs == Civ.NONE:
            return
        mana_pool = self._unique_mana_pool(player, exclude_uid=exclude_uid)
        fu_untapped = [c for c in mana_pool if not c.tapped and c.uid not in player.face_down_mana_uids]
        has_dbl = any((self._card_mana_value(player, c) >= 2 for c in fu_untapped))
        if not player.face_down_mana_uids and crystal_soul <= 1:
            if has_dbl:
                plan = self._find_double_mana_tap_plan(player, fu_untapped, cost, eff_req_civs)
                if plan is None:
                    raise RuntimeError('Failed to auto-pay mana with double mana value')
                dbl_chosen, eff_rem, r_civ = plan
                for dc in dbl_chosen:
                    dc.tapped = True
                rem_pool = [c for c in fu_untapped if not c.tapped]
                tapped_masks: list[int] = []
                rem = eff_rem
                while rem > 0:
                    valid = get_valid_next_taps(rem_pool, self._effective_mana_table(player), tapped_masks, rem, r_civ, all_mana_all_civs=all_civs)
                    if not valid:
                        raise RuntimeError('Failed to auto-pay remaining mana with double mana value')
                    p_idx = valid[0]
                    for c in rem_pool:
                        if not c.tapped and player.mana_table.index_of(c) == p_idx:
                            c.tapped = True
                            tapped_masks.append(player.mana_table.civ_mask_of(p_idx))
                            rem -= 1
                            break
                return
            tapped_masks: list[int] = []
            rem = cost
            while rem > 0:
                valid = get_valid_next_taps(mana_pool, self._effective_mana_table(player), tapped_masks, rem, req_civs, all_mana_all_civs=all_civs)
                if not valid:
                    raise RuntimeError('Failed to auto-pay mana despite can_pay_cost check')
                p_idx = valid[0]
                for c in mana_pool:
                    if not c.tapped and player.mana_table.index_of(c) == p_idx:
                        c.tapped = True
                        tapped_masks.append(player.mana_table.civ_mask_of(p_idx))
                        rem -= 1
                        break
            return
        fd_untapped = [c for c in mana_pool if not c.tapped and c.uid in player.face_down_mana_uids]
        val_fd = max(1, crystal_soul)
        max_fd = min(len(fd_untapped), (cost + val_fd - 1) // val_fd) if cost > 0 else 0
        req_min = civ_count(req_civs)
        chosen_plan: tuple[int, int, tuple[list[CardInstance], int, Civ] | None] | None = None
        for n_fd in range(max_fd, -1, -1):
            rem = max(0, cost - n_fd * val_fd)
            n_fu = max(rem, req_min)
            if has_dbl:
                dbl_plan = self._find_double_mana_tap_plan(player, fu_untapped, rem, req_civs)
                if dbl_plan is not None:
                    chosen_plan = (n_fd, n_fu, dbl_plan)
                    break
            elif n_fu <= len(fu_untapped) and (n_fu == 0 or can_pay_cost(fu_untapped, player.mana_table, n_fu, req_civs)):
                chosen_plan = (n_fd, n_fu, None)
                break
        if chosen_plan is None:
            raise RuntimeError('Failed to auto-pay mana with face-down / crystal soul')
        n_fd, n_fu, dbl_plan = chosen_plan
        for c in fd_untapped[:n_fd]:
            c.tapped = True
        if dbl_plan is not None:
            dbl_chosen, eff_rem, r_civ = dbl_plan
            for dc in dbl_chosen:
                dc.tapped = True
            rem_pool = [c for c in fu_untapped if not c.tapped]
            tapped_masks = []
            rem_fu = eff_rem
            while rem_fu > 0:
                valid = get_valid_next_taps(rem_pool, self._effective_mana_table(player), tapped_masks, rem_fu, r_civ, all_mana_all_civs=all_civs)
                if not valid:
                    raise RuntimeError('Failed to auto-pay remaining face-up mana with double mana value')
                p_idx = valid[0]
                for c in rem_pool:
                    if not c.tapped and player.mana_table.index_of(c) == p_idx:
                        c.tapped = True
                        tapped_masks.append(player.mana_table.civ_mask_of(p_idx))
                        rem_fu -= 1
                        break
            return
        tapped_masks = []
        rem_fu = n_fu
        while rem_fu > 0:
            valid = get_valid_next_taps(fu_untapped, self._effective_mana_table(player), tapped_masks, rem_fu, req_civs, all_mana_all_civs=all_civs)
            if not valid:
                raise RuntimeError('Failed to auto-pay face-up mana portion')
            p_idx = valid[0]
            for c in fu_untapped:
                if not c.tapped and player.mana_table.index_of(c) == p_idx:
                    c.tapped = True
                    tapped_masks.append(player.mana_table.civ_mask_of(p_idx))
                    rem_fu -= 1
                    break

    def _has_dimension_cells_ready(self, player: PlayerZoneState) -> list[CardInstance] | None:
        picked: list[CardInstance] = []
        used_uids: set[int] = set()
        for cid, names in zip(DIMENSION_CELL_IDS, DIMENSION_CELL_NAME_SETS):
            found = next((c for c in player.graveyard if c.uid not in used_uids and (c.card_id == cid or c.name in names or (get_compiled_spec(c.card_def).dimension_cell_part and c.card_id == cid))), None)
            if found is None:
                return None
            picked.append(found)
            used_uids.add(found.uid)
        return picked

    def _on_card_milled(self, owner: PlayerZoneState, card: CardInstance) -> None:
        if card not in owner.graveyard:
            return
        if self._check_opp_deck_to_non_hand_replace(owner, card, 'GRAVE'):
            if card in owner.graveyard:
                owner.graveyard.remove(card)
            return
        if get_trigger_handler(card.card_id, 'ON_MILL') is not None:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_MILL', source_card=card, source_stack_id=None, payload={'milled_card_uid': card.uid})
            return
        if len(owner.battle_zone) >= MAX_BZ_SLOTS:
            return
        sp = get_compiled_spec(card.card_def)
        if sp.cc_mill_self_revive and owner.civil_count(sp.civil_count_civ) >= sp.civil_count_threshold:
            owner.graveyard.remove(card)
            stk = self._enter_battle_zone(owner, card, from_zone='GRAVE', paid_mana=False)
            if stk.instance_id > 0 and stk in owner.battle_zone:
                self.state.event_log.append(f'  -> シビルカウント{sp.civil_count_threshold}: 山札から墓地に置かれた《{card.name}》を場に出した')
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=stk.top_card, source_stack_id=stk.instance_id)

    def _compute_effective_summon_cost(self, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, *, exclude_mana_uid: int | None=None) -> tuple[int, Civ, bool, ElementStack | None]:
        base_cost, req_civs = self._compute_cost(player, card, evo_target)
        cd = card.card_def
        spec = get_compiled_spec(cd)
        if cd.card_type == CardType.CREATURE and player.next_creature_cost_discount > 0:
            base_cost = max(1, base_cost - player.next_creature_cost_discount)
            if req_civs != Civ.NONE:
                base_cost = max(base_cost, civ_count(req_civs))
        if self._can_pay_mana(player, base_cost, req_civs, crystal_soul=spec.crystal_soul, exclude_uid=exclude_mana_uid):
            return (base_cost, req_civs, False, None)
        if spec.bad_cost_minus > 0:
            bad_c = max(civ_count(req_civs) if req_civs != Civ.NONE else 1, base_cost - spec.bad_cost_minus)
            if self._can_pay_mana(player, bad_c, req_civs, crystal_soul=spec.crystal_soul, exclude_uid=exclude_mana_uid):
                return (bad_c, req_civs, False, None)
        has_gamma = cd.card_type == CardType.CREATURE and player.gamma_discount_used_turn < player.turn_count and (len(player.shields) >= 1) and any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).once_per_turn_shield_to_grave_cost_minus > 0 for s in player.battle_zone))
        inro_stack = next((s for s in player.battle_zone if not s.is_sealed and s is not evo_target and (get_compiled_spec(s.top_card.card_def).sacrifice_for_abyss_cost_minus > 0)), None) if cd.card_type == CardType.CREATURE and self._is_abyss_card(cd) else None
        if has_gamma:
            c_g = max(1, base_cost - 2)
            if req_civs != Civ.NONE:
                c_g = max(c_g, civ_count(req_civs))
            if self._can_pay_mana(player, c_g, req_civs, crystal_soul=spec.crystal_soul, exclude_uid=exclude_mana_uid):
                return (c_g, req_civs, True, None)
        if inro_stack is not None:
            c_i = max(1, base_cost - 2)
            if req_civs != Civ.NONE:
                c_i = max(c_i, civ_count(req_civs))
            if self._can_pay_mana(player, c_i, req_civs, crystal_soul=spec.crystal_soul, exclude_uid=exclude_mana_uid):
                return (c_i, req_civs, False, inro_stack)
        if has_gamma and inro_stack is not None:
            c_both = max(1, base_cost - 4)
            if req_civs != Civ.NONE:
                c_both = max(c_both, civ_count(req_civs))
            if self._can_pay_mana(player, c_both, req_civs, crystal_soul=spec.crystal_soul, exclude_uid=exclude_mana_uid):
                return (c_both, req_civs, True, inro_stack)
        return (base_cost, req_civs, False, None)

    def get_legal_actions(self, *, reveal_shields: bool=False) -> list[dict[str, Any]]:
        st = self.state
        if st.phase == 'GAME_OVER':
            return []
        me = st.players[st.decision_player]
        actions: list[dict[str, Any]] = []
        if st.phase == 'MANA_CHARGE':
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'マナチャージしない（メインへ）'})
            for i, c in enumerate(me.hand):
                tap = '多色タップイン' if c.card_def.is_multicolor() else '単色アンタップ'
                actions.append({'action': f'CHARGE:{i}', 'kind': 'MANA_CHARGE', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': 'MANA_ZONE', 'target_instance_id': None, 'label': f'[マナ埋め] {c.name}（{tap}）'})
        elif st.phase == 'MAIN':
            pass_lbl = 'ターン終了（先攻1T攻撃不可）' if st.global_turn == 1 else 'メイン終了 → 攻撃ステップへ'
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': pass_lbl})
            can_play_creature = self._can_player_play_creature(me)
            can_cast_spell = self._can_player_cast_spell(me)
            for i, c in enumerate(me.hand):
                cd = c.card_def
                spec = get_compiled_spec(cd)
                if cd.is_dream and any((s.top_card.card_id == cd.card_id for s in me.battle_zone)):
                    continue
                is_spell = cd.card_type == CardType.SPELL
                is_castle = cd.card_type == CardType.CASTLE
                is_creature = cd.card_type == CardType.CREATURE
                allowed_by_lock = self._can_player_cast_spell(me, spell_cost=cd.cost) if is_spell else self._can_player_play_creature(me, card_cost=cd.cost) if is_creature else not self._is_ooparts_cost_locked(me, cd.cost)
                has_neo_evo_bases = bool(cd.is_neo_creature() and self._find_neo_evo_targets(me, cd))
                if allowed_by_lock and (not cd.is_pure_evolution()) and (is_spell or is_castle or len(me.battle_zone) < MAX_BZ_SLOTS or has_neo_evo_bases):
                    cost, civs, _, _ = self._compute_effective_summon_cost(me, c, None)
                    can_pay_normal = self._can_pay_mana(me, cost, civs, crystal_soul=spec.crystal_soul)
                    can_pay_011_alt = canonical_card_id(c.card_id) == 'dm26rp3_011' and sum((1 for s in me.battle_zone if not s.is_sealed)) >= 2 and self._can_pay_mana(me, 5, Civ.LIGHT | Civ.DARKNESS | Civ.NATURE)
                    if can_pay_normal or can_pay_011_alt:
                        actions.append({'action': f'PLAY:{i}:NONE', 'kind': 'PLAY_CARD', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[プレイ] {c.name}（コスト{cost}）'})
                if (spec.is_twinpact or cd.spell_side_cost is not None) and cd.spell_side_cost is not None and self._can_player_cast_spell(me, spell_cost=cd.spell_side_cost):
                    sp_cost, sp_civs = self._compute_effective_spell_side_cost(me, c)
                    if self._can_pay_mana(me, sp_cost, sp_civs):
                        actions.append({'action': f'PLAY_SPELL:{i}', 'kind': 'PLAY_SPELL', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[呪文側] {cd.spell_side_name or c.name}（コスト{sp_cost}）'})
                needs_pre_evo = cd.is_pure_evolution() or (cd.is_neo_creature() and (canonical_card_id(cd.card_id) == 'golgy_oger' or spec.neo_cost_minus > 0))
                if needs_pre_evo and can_play_creature:
                    for s in me.battle_zone:
                        if not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=self._is_stack_creature(me, s)):
                            cost, civs, _, _ = self._compute_effective_summon_cost(me, c, s)
                            if self._can_pay_mana(me, cost, civs, crystal_soul=spec.crystal_soul):
                                actions.append({'action': f'PLAY:{i}:{s.instance_id}', 'kind': 'PLAY_CARD', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': s.instance_id, 'target_kind': 'MY_CREATURE', 'target_instance_id': s.instance_id, 'label': f'[進化] {c.name} → {s.top_card.name}の上（コスト{cost}）'})
            for gi, gear in enumerate(me.battle_zone):
                if gear.is_cross_gear and (not gear.is_sealed):
                    g_cost = gear.top_card.card_def.cost
                    g_civs = gear.top_card.card_def.civs
                    if self._can_pay_mana(me, g_cost, g_civs):
                        for tgt in me.battle_zone:
                            if tgt.is_creature and (not tgt.is_sealed) and (gear.crossed_to_id != tgt.instance_id):
                                actions.append({'action': f'CROSS:{gi}:{tgt.instance_id}', 'kind': 'CROSS', 'index': gi, 'target_instance_id': tgt.instance_id, 'evolve_target_id': tgt.instance_id, 'label': f'[クロス] {gear.top_card.name} → {tgt.top_card.name}（コスト{g_cost}）'})
            for hi, hstack in enumerate(me.battle_zone):
                if hstack.is_creature and (not hstack.is_sealed) and (not hstack.is_hyper_active(me.turn_count, st.global_turn)):
                    h_spec = get_compiled_spec(hstack.top_card.card_def)
                    if h_spec.hyper_mode and (not h_spec.z_rush):
                        for tap_s in me.battle_zone:
                            if tap_s is not hstack and tap_s.is_creature and (not tap_s.is_sealed) and (not tap_s.tapped):
                                actions.append({'action': f'HYPER:{hi}:{tap_s.instance_id}', 'kind': 'HYPER', 'index': hi, 'target_instance_id': tap_s.instance_id, 'evolve_target_id': tap_s.instance_id, 'label': f'[ハイパー化] {hstack.top_card.name}（{tap_s.top_card.name}をタップ）'})
            if can_cast_spell and len(me.hand) >= 1:
                for bi, bstack in enumerate(me.battle_zone):
                    if bstack.is_creature and (not bstack.is_sealed) and (not bstack.tapped):
                        b_cd = bstack.top_card.card_def
                        b_spec = get_compiled_spec(b_cd)
                        if b_spec.stay_burst and (b_cd.spell_side_text or b_cd.spell_side_cost is not None) and self._can_player_cast_spell(me, spell_cost=b_cd.spell_side_cost):
                            sp_name = b_cd.spell_side_name or b_cd.name
                            actions.append({'action': f'STAY_BURST:{bi}', 'kind': 'STAY_BURST', 'index': bi, 'source_index': bi, 'source_instance_id': bstack.instance_id, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[ステイ・バースト] {bstack.top_card.name} → 《{sp_name}》（手札1枚捨て無料詠唱）'})
            _opp_meta_p = st.players[1 - me.player_id]
            _no_non_hand_enter = self._has_meta_no_non_hand_enter(_opp_meta_p)
            _grave_mana_locked = self._is_grave_or_mana_leave_locked(me)
            if can_play_creature and (not _no_non_hand_enter) and (not _grave_mana_locked):
                grant_grave_stack = next((gs for gs in me.battle_zone if not gs.is_sealed and any((bool(fn(self, me, me, gs)) for fn in get_static_hooks(gs.top_card.card_id, 'GRAVE_SUMMON_GRANT')))), None)
                for gi, gcard in enumerate(me.graveyard):
                    _is_braize_sac = gcard.card_def.card_id == 'dm26rp1_s005' and len(me.shields) >= 2 and any((self._is_stack_creature(me, s) for s in me.battle_zone))
                    if len(me.battle_zone) >= MAX_BZ_SLOTS and (not _is_braize_sac):
                        continue
                    if gcard.card_def.is_dream and any((s.top_card.card_id == gcard.card_def.card_id for s in me.battle_zone)):
                        continue
                    nr = self._effective_night_rush(me, gcard)
                    if nr is not None:
                        nr_cost, nr_civs = nr
                        if self._can_pay_mana(me, nr_cost, nr_civs):
                            actions.append({'action': f'NIGHT_RUSH:{gi}', 'kind': 'NIGHT_RUSH', 'index': gi, 'source_index': gi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[ナイトラッシュ] {gcard.name}（墓地からコスト{nr_cost}）'})
                    g_sp_check = get_compiled_spec(gcard.card_def)
                    if (gcard.uid in me.temp_summonable_uids or g_sp_check.abyss_rush or g_sp_check.summon_from_grave or (grant_grave_stack is not None)) and gcard.card_def.card_type == CardType.CREATURE:
                        g_sp = get_compiled_spec(gcard.card_def)
                        g_cost, g_civs, _, _ = self._compute_effective_summon_cost(me, gcard, None)
                        if self._can_pay_mana(me, g_cost, g_civs, crystal_soul=g_sp.crystal_soul):
                            actions.append({'action': f'PLAY_GRAVE:{gi}', 'kind': 'PLAY_GRAVE', 'index': gi, 'source_index': gi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[墓地召喚] {gcard.name}（コスト{g_cost}）'})
            if can_play_creature and len(me.battle_zone) < MAX_BZ_SLOTS and (not _no_non_hand_enter) and (not _grave_mana_locked):
                has_mana_summon_grant = me.mana_summon_used_turn < me.turn_count and any((self._is_stack_creature(me, s) and (not s.is_sealed) and (get_compiled_spec(s.top_card.card_def).grant_mana_summon_once_per_turn or get_compiled_spec(s.top_card.card_def).ssx_grant_mana_summon or canonical_card_id(s.top_card.card_id) == 'soul_scarlet_akane' or any((canonical_card_id(uc.card_id) == 'soul_scarlet_akane' or get_compiled_spec(uc.card_def).ssx_grant_mana_summon for uc in s.under_cards))) for s in me.battle_zone))
                has_drache_mana_tamaseed = me.mana_summon_used_turn < me.turn_count and any((self._is_stack_creature(me, s) and (not s.is_sealed) and (canonical_card_id(s.top_card.card_id) == 'drache_der_zen') for s in me.battle_zone))
                for mi, mcard in enumerate(me.mana_zone):
                    if me.is_mana_face_down(mcard):
                        continue
                    mcd = mcard.card_def
                    if mcd.card_type == CardType.TAMASEED and has_drache_mana_tamaseed:
                        t_cost, t_civs, _, _ = self._compute_effective_summon_cost(me, mcard, None, exclude_mana_uid=mcard.uid)
                        if self._can_pay_mana(me, t_cost, t_civs, exclude_uid=mcard.uid):
                            actions.append({'action': f'PLAY_MANA:{mi}', 'kind': 'PLAY_MANA', 'index': mi, 'source_index': mi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[マナからタマシード実行] {mcard.name}（コスト{t_cost}）'})
                        continue
                    if mcd.card_type == CardType.SPELL:
                        msp = get_compiled_spec(mcd)
                        if msp.cast_from_mana and self._can_player_cast_spell(me, spell_cost=mcd.cost, from_zone='MANA'):
                            s_cost, s_civs = self._compute_cost(me, mcard, None)
                            if self._can_pay_mana(me, s_cost, s_civs, exclude_uid=mcard.uid):
                                actions.append({'action': f'PLAY_MANA:{mi}', 'kind': 'PLAY_MANA', 'index': mi, 'source_index': mi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[マナ詠唱] {mcard.name}（コスト{s_cost}）'})
                        continue
                    if mcd.card_type != CardType.CREATURE:
                        continue
                    if not self._can_player_play_creature(me, card_cost=mcd.cost, from_zone='MANA'):
                        continue
                    if mcd.is_dream and any((s.top_card.card_id == mcd.card_id for s in me.battle_zone)):
                        continue
                    msp = get_compiled_spec(mcd)
                    if msp.self_mana_summon_min_grave is not None and msp.self_mana_summon_cost is not None and (len(me.graveyard) >= msp.self_mana_summon_min_grave) and self._can_pay_mana(me, msp.self_mana_summon_cost, msp.self_mana_summon_civs, exclude_uid=mcard.uid):
                        actions.append({'action': f'PLAY_MANA:{mi}', 'kind': 'PLAY_MANA', 'index': mi, 'source_index': mi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[マナ召喚] {mcard.name}（コスト{msp.self_mana_summon_cost}）'})
                        continue
                    if has_mana_summon_grant or mcard.uid in me.temp_summonable_uids or msp.summon_from_mana:
                        m_cost, m_civs, _, _ = self._compute_effective_summon_cost(me, mcard, None, exclude_mana_uid=mcard.uid)
                        if self._can_pay_mana(me, m_cost, m_civs, crystal_soul=msp.crystal_soul, exclude_uid=mcard.uid):
                            actions.append({'action': f'PLAY_MANA:{mi}', 'kind': 'PLAY_MANA', 'index': mi, 'source_index': mi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[マナ召喚] {mcard.name}（コスト{m_cost}）'})
            for i, card in enumerate(me.hand):
                g_sp = get_compiled_spec(card.card_def)
                if g_sp.galaxhield_cost is not None and self._can_pay_mana(me, g_sp.galaxhield_cost, g_sp.galaxhield_civs):
                    actions.append({'action': f'GALAXHIELD:{i}', 'kind': 'GALAXHIELD', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[ギャラクシールド] {card.name}（コスト{g_sp.galaxhield_cost}・表向きシールド化）'})
            if can_play_creature and len(me.battle_zone) < MAX_BZ_SLOTS:
                untapped_cr_cnt = sum((1 for s in me.battle_zone if self._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped)))
                for z_tag, z_list in (('HAND', me.hand), ('GRAVE', me.graveyard)):
                    for zi, zc in enumerate(z_list):
                        mc_sp = get_compiled_spec(zc.card_def)
                        if mc_sp.mugen_climb > 0 and untapped_cr_cnt >= mc_sp.mugen_climb:
                            mc_civs = getattr(mc_sp, 'mugen_climb_civs', Civ.NONE) or zc.card_def.civs
                            if self._can_pay_mana(me, mc_sp.mugen_climb, mc_civs):
                                actions.append({'action': f'MUGEN_CLIMB:{z_tag}:{zi}', 'kind': 'MUGEN_CLIMB', 'index': zi, 'source_index': zi, 'source_zone': z_tag, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[ムゲンクライム{mc_sp.mugen_climb}({z_tag})] {zc.name}（コスト{mc_sp.mugen_climb}）'})
            if can_play_creature and len(me.battle_zone) < MAX_BZ_SLOTS:
                my_bz_crs = [s for s in me.battle_zone if self._is_stack_creature(me, s) and (not s.is_sealed)]
                if my_bz_crs:
                    for gi, gcard in enumerate(me.graveyard):
                        fv_sp = get_compiled_spec(gcard.card_def)
                        if fv_sp.fushigiverse_cost is not None:
                            fv_civs = fv_sp.fushigiverse_civs
                            fv_floor = 1
                            if any((self._can_pay_mana(me, max(fv_floor, fv_sp.fushigiverse_cost - s.top_card.card_def.cost), fv_civs) for s in my_bz_crs)):
                                actions.append({'action': f'FUSHIGIVERSE:{gi}', 'kind': 'FUSHIGIVERSE', 'index': gi, 'source_index': gi, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[フシギバース] {gcard.name}（基本コスト{fv_sp.fushigiverse_cost}）'})
            if can_play_creature and len(me.battle_zone) < MAX_BZ_SLOTS and me.deck:
                top_d = me.deck[0]
                for bi, bstack in enumerate(me.battle_zone):
                    if bstack.is_sealed or bstack.used_once_per_turn.get('main_deck_top_summon') == st.global_turn:
                        continue
                    if get_trigger_handler(bstack.top_card.card_id, 'ON_MAIN_DECK_TOP_SUMMON') is None:
                        continue
                    bcid = canonical_card_id(bstack.top_card.card_id)
                    if bcid == 'dm26rp3_003':
                        if top_d.card_def.card_type != CardType.CREATURE or 'ジョーカーズ' not in (top_d.card_def.races or ()):
                            continue
                        dcost, dcivs = self._compute_cost(me, top_d, None)
                        if not self._can_pay_mana(me, dcost, dcivs):
                            continue
                    elif bcid == 'dm26rp1_004':
                        if top_d.card_def.card_type != CardType.CREATURE or top_d.card_def.cost > 6 or '超化獣' not in (top_d.card_def.races or ()):
                            continue
                    actions.append({'action': f'PLAY_DECK_TOP:{bi}', 'kind': 'PLAY_DECK_TOP', 'index': bi, 'source_index': bi, 'source_instance_id': bstack.instance_id, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[山札上召喚] {bstack.top_card.name} → 《{top_d.name}》'})
            if can_play_creature and len(me.battle_zone) < MAX_BZ_SLOTS and (self._has_dimension_cells_ready(me) is not None) and self._can_pay_mana(me, 1, Civ.DARKNESS):
                actions.append({'action': 'DIMENSION_COMBINE', 'kind': 'DIMENSION_COMBINE', 'index': 0, 'source_index': None, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': '[ディメンジョン・セル合体] 境界主クゥオーン・ゲルド（コスト闇1）'})
        elif st.phase == 'ATTACK_DECLARE':
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ターン終了'})
            opp = st.players[1 - st.decision_player]
            ignore_ca = self._player_ignores_cannot_attack(me)
            must_be_attacked_ids = {s_m.instance_id for s_m in self._must_be_attacked_targets(opp)}
            for j, s in enumerate(me.battle_zone):
                if not self._is_stack_creature(me, s) or s.is_sealed or s.tapped:
                    continue
                if not ignore_ca and st.global_turn <= max(s.cannot_attack_until_global_turn, s.freeze_until_global_turn):
                    continue
                if not ignore_ca:
                    _w06_lock = getattr(st, '_w06_cant_atk_blk', None)
                    if _w06_lock and s.instance_id in _w06_lock:
                        _l_pid, _l_until = _w06_lock[s.instance_id]
                        if st.players[_l_pid].turn_count < _l_until:
                            continue
                if not ignore_ca and self._is_attack_locked_by_face_down_mana(me, s):
                    continue
                spec = get_compiled_spec(s.top_card.card_def)
                can_atk_normal = self._can_stack_attack_normal(me, s)
                is_mf_enter_turn = not (not ignore_ca and self._opp_blocks_enter_turn_attack(me)) and (s.top_card.card_def.has_mf or spec.mach_fighter or getattr(s, 'granted_mf_until_turn', -1) in (st.global_turn, me.turn_count) or self._stack_has_hyper_kw(s, me.turn_count, 'マッハファイター', st.global_turn)) and (s.entered_turn == me.turn_count)
                _po_attr = getattr(s, 'player_only_attack_turn', -1) == me.turn_count or getattr(s, 'can_attack_player_only_turn', -1) == me.turn_count or (getattr(st, '_w07_night_rush_player_only', None) or {}).get(s.instance_id, -1) == st.global_turn
                player_only_enter = _po_attr and s.entered_turn == me.turn_count and (not is_mf_enter_turn) and (not spec.speed_attacker) and (not s.is_evolution)
                unit_actions: list[dict[str, Any]] = []
                if can_atk_normal and (not spec.cant_attack_players) and (getattr(s, 'w03_cant_attack_players_turn', -1) != st.global_turn):
                    unit_actions.append({'action': f'ATTACK:{j}', 'kind': 'ATTACK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'evolve_target_id': None, 'target_id': None, 'target_kind': 'OPPONENT_PLAYER', 'target_instance_id': None, 'label': f'[プレイヤー攻撃] {s.top_card.name}（打点:{self._stack_breakers_for(me, s, attacking=True)} / 枚数:{s.total_cards}）'})
                if (can_atk_normal or is_mf_enter_turn) and (not player_only_enter):
                    for opp_s in opp.battle_zone:
                        if not self._is_stack_creature(opp, opp_s) or opp_s.is_sealed:
                            continue
                        if not ignore_ca and (get_compiled_spec(opp_s.top_card.card_def).cant_be_attacked or st.global_turn <= getattr(opp_s, 'w03_cant_be_attacked_until_global_turn', -1) or any((fn(self, opp, opp_s, pl, hs) is False for pl, hs, fn in self._iter_plugin_static_hooks('CAN_BE_ATTACKED')))):
                            continue
                        if not ignore_ca and opp_s.has_just_diver(st.global_turn):
                            continue
                        if not ignore_ca and 'ssx_cost_protection' in opp_s.effective_super_soul_x() and (s.top_card.card_def.cost < opp_s.top_card.card_def.cost):
                            continue
                        can_hit_untapped = is_mf_enter_turn or spec.can_attack_untapped or any((bool(fn(self, me, s, pl, hs)) for pl in st.players for hs in pl.battle_zone if not hs.is_sealed for fn in get_static_hooks(hs.top_card.card_id, 'CAN_ATTACK_UNTAPPED')))
                        if opp_s.tapped or can_hit_untapped:
                            mf_tag = ' [MF]' if is_mf_enter_turn and (not opp_s.tapped) else ''
                            unit_actions.append({'action': f'ATTACK:{j}:CREATURE:{opp_s.instance_id}', 'kind': 'ATTACK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'evolve_target_id': None, 'target_id': opp_s.instance_id, 'target_kind': 'OPPONENT_CREATURE', 'target_instance_id': opp_s.instance_id, 'label': f'[クリーチャー攻撃{mf_tag}] {s.top_card.name}(P:{self._stack_effective_power(me, s)}) → {opp_s.top_card.name}(P:{self._stack_effective_power(opp, opp_s)})'})
                if must_be_attacked_ids:
                    forced_targets = [a for a in unit_actions if a.get('target_id') in must_be_attacked_ids]
                    if forced_targets:
                        unit_actions = forced_targets
                actions.extend(unit_actions)
            if self._has_must_attack_creature(me) and any((a['kind'] == 'ATTACK' for a in actions)):
                actions = [a for a in actions if a['kind'] != 'PASS']
        elif st.phase == 'BLOCK_DECLARE':
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ブロックしない'})
            atk_player = st.players[st.turn_player]
            atk_stk = atk_player.find_stack(st.pending_attacker_id) if st.pending_attacker_id is not None else None
            atk_unblockable = atk_stk is not None and self._is_stack_unblockable(atk_stk)
            for j, s in enumerate(me.battle_zone):
                if self._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped) and (st.global_turn > s.freeze_until_global_turn):
                    if not atk_unblockable and self._can_stack_block_now(me, s):
                        actions.append({'action': f'BLOCK:{j}', 'kind': 'BLOCK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'target_kind': None, 'target_instance_id': None, 'label': f'[ブロック] {s.top_card.name}（P:{self._stack_effective_power(me, s)}）'})
                    if st.pending_attack_target_id is not None and s.instance_id != st.pending_attack_target_id and (get_compiled_spec(s.top_card.card_def).guardman or get_compiled_spec(s.top_card.card_def).super_guardman):
                        actions.append({'action': f'GUARDMAN:{j}', 'kind': 'GUARDMAN', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'target_kind': None, 'target_instance_id': None, 'label': f'[ガードマン] {s.top_card.name}（P:{self._stack_effective_power(me, s)}）'})
        elif st.phase == 'RESOLVE_CHOICE':
            if st.pending_effect == 'ROYAL_BEAR5_MANA':
                actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ROYAL-減亜5: マナに置かない'})
                for i, c in enumerate(me.hand):
                    neo_note = '（NEO→1ドロー）' if c.card_def.is_neo_creature() else ''
                    actions.append({'action': f'CHOICE:{i}', 'kind': 'RESOLVE_CHOICE', 'index': i, 'label': f'[減亜5効果] {c.name} をタップしてマナへ{neo_note}'})
            elif st.pending_effect == 'YAMATA_SNAKE_ATTACK':
                opp = st.players[1 - me.player_id]
                actions.append({'action': 'CHOICE:YAMATA_HANDES', 'kind': 'RESOLVE_CHOICE', 'index': 0, 'label': f'[八叉ノ蛇神] 相手の手札を1枚ランダムハンデス（相手手札:{len(opp.hand)}）'})
                if opp.shields:
                    actions.append({'action': 'CHOICE:YAMATA_BREAK', 'kind': 'RESOLVE_CHOICE', 'index': 1, 'label': f'[八叉ノ蛇神] 相手のシールドを1枚ブレイク（残盾:{len(opp.shields)}）'})
        elif st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
            pc = st.pending_choice
            cands = self._build_pending_choice_candidates(pc, reveal_shields=reveal_shields)
            is_target = pc.choice_kind in ('TARGET_CREATURE', 'STACK')
            disabled_indices = set((pc.meta or {}).get('disabled_choice_indices') or ())
            for idx, cand in enumerate(cands):
                if idx in disabled_indices:
                    continue
                act_entry: dict[str, Any] = {'action': cand['action'], 'kind': 'TARGET_EFFECT' if is_target else 'CHOOSE_CARD', 'index': idx, 'label': cand['label'], 'target_instance_id': cand['target_instance_id'], 'card': cand['card']}
                if cand.get('hidden_shield'):
                    act_entry['hidden_shield'] = True
                if is_target:
                    tid_v = cand['target_instance_id']
                    is_mine = tid_v is not None and any((s.instance_id == tid_v for s in me.battle_zone))
                    act_entry['target_kind'] = 'MY_CREATURE' if is_mine else 'OPPONENT_CREATURE'
                actions.append(act_entry)
            if pc.allow_pass or not cands:
                actions.append({'action': 'PASS', 'kind': 'PASS', 'label': pc.pass_label})
        return actions

    def _record_public_action(self, actor_id: int, act: dict[str, Any]) -> None:
        st = self.state
        me = st.players[actor_id]
        kind = str(act.get('kind', 'OTHER'))
        numeric_id = 0
        cost = 0
        is_multi = 0
        is_st_gs = 0
        cd = None
        idx = act.get('index')
        if kind in ('MANA_CHARGE', 'PLAY_CARD', 'PLAY_SPELL') and isinstance(idx, int) and (0 <= idx < len(me.hand)):
            cd = me.hand[idx].card_def
        elif kind in ('ATTACK', 'BLOCK', 'GUARDMAN', 'CROSS', 'HYPER') and isinstance(idx, int) and (0 <= idx < len(me.battle_zone)):
            cd = me.battle_zone[idx].top_card.card_def
        if cd is not None:
            numeric_id = int(getattr(cd, 'numeric_id', 0) or 0)
            cost = int(getattr(cd, 'cost', 0) or 0)
            is_multi = 1 if cd.is_multicolor() else 0
            text = str(getattr(cd, 'text', '') or '')
            is_st_gs = 1 if 'S・トリガー' in text or 'G・ストライク' in text or getattr(cd, 'has_shield_trigger', False) else 0
        st.action_history.append({'turn': int(st.global_turn), 'actor': int(actor_id), 'kind': kind, 'numeric_id': numeric_id, 'cost': cost, 'is_multicolor': is_multi, 'is_st_or_gs': is_st_gs})
        if len(st.action_history) > 16:
            del st.action_history[:-16]

    def _sync_public_visibility(self) -> None:
        st = self.state
        for pl in st.players:
            for stack in pl.battle_zone:
                pl.mark_card_public(stack.top_card)
                for uc in stack.under_cards:
                    pl.mark_card_public(uc)
            for c in pl.mana_zone:
                if not pl.is_mana_face_down(c):
                    pl.mark_card_public(c)
            for c in pl.graveyard:
                pl.mark_card_public(c)
            for c in pl.abyss_zone:
                pl.mark_card_public(c)
            for c in pl.shields:
                if c.uid in pl.face_up_shield_uids:
                    pl.mark_card_public(c)
            for c in pl.hand:
                c.known_to_owner = True
            for c in pl.deck:
                if c.known_to_owner:
                    pl.known_deck_uids.add(c.uid)
            if pl.known_deck_uids:
                deck_uids = {c.uid for c in pl.deck}
                pl.known_deck_uids.intersection_update(deck_uids)

    def step(self, action_key: str) -> None:
        try:
            self._step_core(action_key)
        finally:
            self._sync_public_visibility()

    def _step_core(self, action_key: str) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        legal = {a['action']: a for a in self.get_legal_actions()}
        if action_key not in legal:
            raise ValueError(f"Illegal action '{action_key}' in phase {st.phase}")
        act = legal[action_key]
        me = st.players[st.decision_player]
        self._record_public_action(st.decision_player, act)
        if act.get('kind') == 'ATTACK':
            me.this_turn_attacked = True
        if st.phase == 'MANA_CHARGE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] マナチャージしない')
            else:
                card = me.hand.pop(act['index'])
                me.this_turn_charged_mana = True
                if len(me.mana_charge_history) < 8:
                    me.mana_charge_history.append((int(card.uid), int(card.card_def.numeric_id)))
                tap_src = self._opp_mana_tap_source(me)
                tap_note = f'（{tap_src}効果でタップイン）' if tap_src is not None and (not card.card_def.is_multicolor()) else ''
                st.event_log.append(f'[{me.name}] マナチャージ: {card.name}{tap_note}')
                self._put_to_mana(me, card)
            st.phase = 'MAIN'
            if st.pending_triggers and st.phase == 'MAIN':
                self._drain_pending_triggers()
        elif st.phase == 'MAIN':
            if act['kind'] == 'PASS':
                st.phase = 'ATTACK_DECLARE'
                return
            if act['kind'] == 'PLAY_SPELL':
                self._resolve_play_spell_side(me, act['index'])
                return
            if act['kind'] == 'CROSS':
                gear = me.battle_zone[act['index']]
                tgt = me.find_stack(act['target_instance_id'])
                if tgt is not None:
                    self._begin_mana_payment(me, gear.top_card.card_def.cost, gear.top_card.card_def.civs, source_card_name=gear.top_card.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=True, payment_payload={'payment_kind': 'CROSS', 'gear_stack_id': gear.instance_id, 'target_stack_id': tgt.instance_id})
                return
            if act['kind'] == 'HYPER':
                hstack = me.battle_zone[act['index']]
                tap_s = me.find_stack(act['target_instance_id'])
                if tap_s is not None:
                    self._set_stack_tapped(me, tap_s, True)
                    hstack.hyper_mode_until_turn = me.turn_count + 1
                    st.event_log.append(f'[{me.name}] ハイパー化: 《{hstack.top_card.name}》（《{tap_s.top_card.name}》をタップ）')
                return
            if act['kind'] == 'STAY_BURST':
                self._resolve_stay_burst(me, act['index'])
                return
            if act['kind'] == 'NIGHT_RUSH':
                self._resolve_night_rush(me, act['index'])
                return
            if act['kind'] == 'PLAY_MANA':
                self._resolve_play_from_mana(me, act['index'])
                return
            if act['kind'] == 'PLAY_GRAVE':
                self._resolve_play_from_grave(me, act['index'])
                return
            if act['kind'] == 'GALAXHIELD':
                hi = int(act['index'])
                if 0 <= hi < len(me.hand):
                    gcard = me.hand[hi]
                    g_sp = get_compiled_spec(gcard.card_def)
                    if g_sp.galaxhield_cost is not None:
                        self._begin_mana_payment(me, g_sp.galaxhield_cost, g_sp.galaxhield_civs, source_card_name=gcard.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=True, payment_payload={'payment_kind': 'GALAXHIELD', 'card_uid': gcard.uid, 'cost': g_sp.galaxhield_cost})
                return
            if act['kind'] == 'MUGEN_CLIMB':
                z_tag = str(act.get('source_zone', 'HAND'))
                zi = int(act['index'])
                z_list = me.hand if z_tag == 'HAND' else me.graveyard
                if 0 <= zi < len(z_list):
                    mcard = z_list[zi]
                    mc_sp = get_compiled_spec(mcard.card_def)
                    untapped_crs = [s for s in me.battle_zone if self._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped)]
                    mc_civs = getattr(mc_sp, 'mugen_climb_civs', Civ.NONE) or mcard.card_def.civs
                    if len(untapped_crs) == mc_sp.mugen_climb:
                        for s in untapped_crs:
                            self._set_stack_tapped(me, s, True)
                        self._begin_mana_payment(me, mc_sp.mugen_climb, mc_civs, source_card_name=mcard.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=False, payment_payload={'payment_kind': 'MUGEN_CLIMB', 'card_uid': mcard.uid, 'src_zone': z_tag, 'cost': mc_sp.mugen_climb})
                    elif len(untapped_crs) > mc_sp.mugen_climb:
                        self._open_effect_choice(PendingChoice(effect_id='W06_MUGEN_CLIMB_TAP', choice_kind='STACK', source_card_name=mcard.name, prompt=f'{mcard.name}: ムゲンクライムのためタップするクリーチャーを選んでください（残り{mc_sp.mugen_climb}体）', candidates=[s.top_card for s in untapped_crs], target_instance_ids=[s.instance_id for s in untapped_crs], candidate_labels=[f'[タップ] {s.top_card.name}' for s in untapped_crs], allow_pass=False, return_phase='MAIN', meta={'card_uid': mcard.uid, 'src_zone': z_tag, 'remaining': mc_sp.mugen_climb}, owner_id=me.player_id, return_decision_player=me.player_id))
                return
            if act['kind'] == 'FUSHIGIVERSE':
                gi = int(act['index'])
                if 0 <= gi < len(me.graveyard):
                    fcard = me.graveyard[gi]
                    fv_sp = get_compiled_spec(fcard.card_def)
                    fv_civs = fv_sp.fushigiverse_civs
                    fv_floor = 1
                    cands = [s for s in me.battle_zone if self._is_stack_creature(me, s) and (not s.is_sealed) and self._can_pay_mana(me, max(fv_floor, (fv_sp.fushigiverse_cost or 0) - s.top_card.card_def.cost), fv_civs)]
                    if cands:
                        self._open_effect_choice(PendingChoice(effect_id='W06_FUSHIGIVERSE_PICK', choice_kind='STACK', source_card_name=fcard.name, prompt=f'{fcard.name}: フシギバースのためマナゾーンに置く自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[マナへ] {s.top_card.name}（残コスト{max(fv_floor, (fv_sp.fushigiverse_cost or 0) - s.top_card.card_def.cost)}）' for s in cands], allow_pass=False, return_phase='MAIN', meta={'card_uid': fcard.uid}, owner_id=me.player_id, return_decision_player=me.player_id))
                return
            if act['kind'] == 'PLAY_DECK_TOP':
                bi = int(act['index'])
                if 0 <= bi < len(me.battle_zone):
                    bstack = me.battle_zone[bi]
                    bstack.used_once_per_turn['main_deck_top_summon'] = st.global_turn
                    dispatch_trigger_handler(self, me.player_id, bstack.top_card.card_def, 'ON_MAIN_DECK_TOP_SUMMON', bstack, bstack.top_card, ctx={'allow_interactive': True, 'return_phase': 'MAIN', 'return_decision_player': me.player_id})
                    self._check_state_based_actions()
                    if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                        self._drain_pending_triggers()
                return
            if act['kind'] == 'DIMENSION_COMBINE':
                self._resolve_dimension_combine(me)
                return
            self._resolve_play_card(me, act['index'], act['evolve_target_id'])
        elif st.phase == 'ATTACK_DECLARE':
            if act['kind'] == 'PASS':
                self._end_turn()
                return
            self._resolve_attack_declare(me, act['index'], act.get('target_id'))
        elif st.phase == 'BLOCK_DECLARE':
            self._resolve_block(act)
        elif st.phase == 'RESOLVE_CHOICE':
            self._resolve_choice(me, act)
        elif st.phase == 'EFFECT_CHOICE':
            self._resolve_effect_choice(me, act)

    def _check_state_based_actions(self) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        skipped_ids: set[tuple[int, int]] = set()
        seen_sigs: set[tuple[Any, ...]] = set()
        for _ in range(32):
            changed = False
            for p in (st.players[st.turn_player], st.players[1 - st.turn_player]):
                if p.deck:
                    setattr(p, '_deck_was_nonempty', True)
                elif getattr(p, '_deck_was_nonempty', False) and st.phase not in ('INIT', 'EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                    if not self._try_lose_replacement(p, by_creature_attack=False):
                        st.winner = 1 - p.player_id
                        st.win_reason = 'DECK_OUT'
                        st.phase = 'GAME_OVER'
                        st.event_log.append(f'★ 状況起因処理(CR 704.5a): {p.name} の山札が0枚になり敗北')
                        return
            for p in st.players:
                smax_list = [s for s in list(p.battle_zone) if s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).s_max_evolution]
                if len(smax_list) >= 2:
                    for extra in smax_list[1:]:
                        p.battle_zone.remove(extra)
                        p.cannot_leave_until.pop(extra.instance_id, None)
                        for c in extra.all_cards():
                            c.tapped = False
                            p.hand.append(c)
                        st.event_log.append(f'  -> 状況起因処理(CR 815): S-MAX進化重複により《{extra.top_card.name}》を手札へ')
                        changed = True
            all_fields: list[tuple[PlayerZoneState, ElementStack]] = []
            for p in st.players:
                for s in list(p.battle_zone):
                    if s.is_field and (not s.is_sealed) and (s.top_card.card_id != 'dm26rp4_spr001') and ('ディメンジョン・フィールド' not in (s.top_card.card_def.text or '')):
                        all_fields.append((p, s))
            if len(all_fields) >= 2:
                all_fields.sort(key=lambda pair: (getattr(pair[1], 'entered_seq', 0), pair[1].instance_id))
                for p, old_f in all_fields[:-1]:
                    if old_f in p.battle_zone:
                        p.battle_zone.remove(old_f)
                        moved_f = old_f.all_cards()
                        p.graveyard.extend(moved_f)
                        self._on_cards_put_to_grave(p, moved_f)
                        self._enqueue_bz_to_grave_triggers(p, old_f.top_card)
                        st.event_log.append(f'  -> 状況起因処理(CR 817.1c D2フィールド): 《{old_f.top_card.name}》を墓地へ')
                        changed = True
            for p in st.players:
                zero_stacks = [s for s in list(p.battle_zone) if self._is_stack_creature(p, s) and (not s.is_sealed) and (self._stack_raw_power(p, s) <= 0) and (not self._has_conditional_zero_power_immunity(p, s)) and ((p.player_id, s.instance_id) not in skipped_ids)]
                for s in zero_stacks:
                    if s not in p.battle_zone:
                        continue
                    prev_cards = s.total_cards
                    st.event_log.append(f'  -> 状況起因処理: 《{s.top_card.name}》のパワーが0以下になり破壊')
                    self._destroy_stack(p, s, ignore_opp_leave_immunity=True)
                    if s not in p.battle_zone or s.total_cards < prev_cards:
                        changed = True
                    else:
                        skipped_ids.add((p.player_id, s.instance_id))
            if not changed or st.phase == 'GAME_OVER':
                break

    def _check_enter_replacement(self, owner: PlayerZoneState, card: CardInstance, from_zone: str='HAND', *, is_summon: bool | None=None) -> bool:
        if card.card_def.card_type != CardType.CREATURE:
            return False
        st = self.state
        opp = st.players[1 - owner.player_id]
        if is_summon is None:
            is_summon = from_zone in ('HAND', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST')
        for hs, fn in self._iter_plugin_replacement_hooks(opp, 'ON_OPP_ENTER'):
            try:
                if fn(self, owner, card, hs, from_zone=from_zone):
                    return True
            except TypeError:
                if fn(self, owner, card, hs):
                    return True
        for os in opp.battle_zone:
            if os.is_sealed or not os.is_creature:
                continue
            osp = get_compiled_spec(os.top_card.card_def)
            if osp.opp_enter_replacement_dest and canonical_card_id(os.top_card.card_id) == 'dm25rp4_s04':
                if st.turn_player == opp.player_id and getattr(os, 'used_opp_enter_repl_turn', -1) < st.global_turn and (len(opp.hand) <= 1):
                    ret_p = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
                    if ret_p in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                        ret_p = 'MAIN'
                    self._open_effect_choice(PendingChoice(effect_id='OPP_ENTER_REPLACE_CHOICE', choice_kind='MODE', source_card_name=os.top_card.name, prompt=f'{os.top_card.name}: 相手の《{card.name}》が場に出るかわりに墓地に置きますか？（任意）', candidates=[card], target_instance_ids=[os.instance_id], candidate_labels=[f'[置換] 《{card.name}》を墓地に置く'], allow_pass=True, pass_label='置換しない（場に出す）', return_phase=ret_p, return_decision_player=st.decision_player, owner_id=opp.player_id, pool=[card], meta={'enter_owner_id': owner.player_id, 'from_zone': from_zone, 'hook_stack_id': os.instance_id}))
                    return True
        if not is_summon and any((sh.uid in opp.face_up_shield_uids and canonical_card_id(sh.card_id) == 'hustle_castle_7th' for sh in opp.shields)):
            self._put_to_mana(owner, card)
            st.event_log.append(f'  -> ハッスル・キャッスル置換: 《{card.name}》は召喚以外で出るかわりにマナゾーンへ')
            return True
        for os in opp.battle_zone:
            if os.is_sealed or not os.is_creature:
                continue
            if canonical_card_id(os.top_card.card_id) == 'atsuki_redzone_z' and st.turn_player == opp.player_id:
                has_other_fc = any((s2 is not os and (not s2.is_sealed) and bool(s2.top_card.card_def.civs & Civ.FIRE) and any(('コマンド' in r for r in s2.top_card.card_def.races)) for s2 in opp.battle_zone))
                if has_other_fc:
                    card.tapped = False
                    owner.graveyard.append(card)
                    st.event_log.append(f'  -> 熱き邪道レッドゾーンZ置換: 《{card.name}》は出るかわりに墓地へ')
                    self._on_cards_put_to_grave(owner, [card])
                    return True
            if canonical_card_id(os.top_card.card_id) == 'pp_p' and card.card_def.cost > len(owner.mana_zone):
                self._put_to_mana(owner, card)
                st.event_log.append(f'  -> PP-「P」置換: コスト{card.card_def.cost}＞マナ{len(owner.mana_zone)}のため《{card.name}》はマナゾーンへ')
                return True
        return False

    def _would_enter_be_blocked_or_replaced(self, owner: PlayerZoneState, card: CardInstance, *, from_zone: str='HAND', is_summon: bool=False, paid_mana: bool=False, leaving_stack: ElementStack | None=None) -> str | None:
        st = self.state
        opp = st.players[1 - owner.player_id]
        if card.card_def.card_type == CardType.CREATURE:
            if not self._can_player_play_creature(owner):
                return 'クリーチャーを出せない効果'
            if card.card_def.is_dream and any((s is not leaving_stack and s.top_card.card_id == card.card_id for s in owner.battle_zone)):
                return 'ドリーム・クリーチャー重複'
        if from_zone in ('GRAVE', 'GRAVE_SUMMON', 'MANA', 'MANA_SUMMON') and self._is_grave_or_mana_leave_locked(owner):
            return 'ダイダラ＝メイカー制限'
        if self._is_blocked_by_no_non_hand_enter(owner, from_zone=from_zone, is_summon=is_summon, paid_mana=paid_mana):
            return 'メタ効果(手札以外/実行以外で出ない)'
        if card.card_def.card_type != CardType.CREATURE:
            return None
        for hs, _fn in self._iter_plugin_replacement_hooks(opp, 'ON_OPP_ENTER'):
            hcid = canonical_card_id(hs.top_card.card_id)
            if hcid == 'dm26rp2_s001':
                if st.turn_player == owner.player_id and from_zone != 'HYPERSPATIAL':
                    return 'ゾロ・ア・スタート置換'
        for os in opp.battle_zone:
            if os.is_sealed or not os.is_creature:
                continue
            osp = get_compiled_spec(os.top_card.card_def)
            if osp.opp_enter_replacement_dest and canonical_card_id(os.top_card.card_id) == 'dm25rp4_s04':
                if st.turn_player == opp.player_id and getattr(os, 'used_opp_enter_repl_turn', -1) < st.global_turn and (len(opp.hand) <= 1):
                    return f'{os.top_card.name}置換'
        if not is_summon and any((sh.uid in opp.face_up_shield_uids and canonical_card_id(sh.card_id) == 'hustle_castle_7th' for sh in opp.shields)):
            return 'ハッスル・キャッスル置換'
        for os in opp.battle_zone:
            if os.is_sealed or not os.is_creature:
                continue
            ocid = canonical_card_id(os.top_card.card_id)
            if ocid == 'atsuki_redzone_z' and st.turn_player == opp.player_id:
                has_other_fc = any((s2 is not os and (not s2.is_sealed) and bool(s2.top_card.card_def.civs & Civ.FIRE) and any(('コマンド' in r for r in s2.top_card.card_def.races)) for s2 in opp.battle_zone))
                if has_other_fc:
                    return '熱き邪道レッドゾーンZ置換'
            if ocid == 'pp_p' and card.card_def.cost > len(owner.mana_zone):
                return 'PP-「P」置換'
        return None

    def _would_leave_be_blocked_or_replaced(self, owner: PlayerZoneState, stack: ElementStack, *, leave_dest: str='HAND') -> str | None:
        if self._has_leave_immunity(owner, stack):
            return '離れない効果'
        cand_uids: list[int] = []
        extra_uids: list[int] | None = getattr(stack, '_w06_extra_ex_life_uids', None)
        if extra_uids:
            cand_uids.extend(extra_uids)
        if stack.ex_life_shield_uid is not None and stack.ex_life_shield_uid not in cand_uids:
            cand_uids.append(stack.ex_life_shield_uid)
        if cand_uids and any((sh.uid in cand_uids for sh in owner.shields)):
            return 'EXライフ置換'
        if stack.top_card.card_def.is_g_neo and stack.is_evolution:
            return 'G-NEO置換'
        t_spec = get_compiled_spec(stack.top_card.card_def)
        if t_spec.star_evolution and (not t_spec.s_max_evolution) and stack.under_cards:
            return 'スター進化置換'
        if t_spec.eternal_omega:
            return 'エターナル・Ω置換'
        return None

    def _can_execute_swap(self, owner: PlayerZoneState, leaving_stack: ElementStack, entering_card: CardInstance, *, from_zone: str, leave_dest: str='HAND', is_summon: bool=False, paid_mana: bool=False) -> tuple[bool, str | None]:
        leave_reason = self._would_leave_be_blocked_or_replaced(owner, leaving_stack, leave_dest=leave_dest)
        if leave_reason is not None:
            return (False, leave_reason)
        enter_reason = self._would_enter_be_blocked_or_replaced(owner, entering_card, from_zone=from_zone, is_summon=is_summon, paid_mana=paid_mana, leaving_stack=leaving_stack)
        if enter_reason is not None:
            return (False, enter_reason)
        return (True, None)

    def _enter_battle_zone(self, owner: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None=None, *, tapped: bool=False, from_ninja_strike: bool=False, from_zone: str='HAND', skip_replacement: bool=False, paid_mana: bool | None=None, is_summon: bool | None=None) -> ElementStack:
        st = self.state
        if card.card_def.card_type == CardType.CASTLE:
            self._place_g_castle_to_shields(owner, card, from_zone=from_zone)
            return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        opp = st.players[1 - owner.player_id]
        if not skip_replacement and from_zone in ('DECK', 'MEKRAID'):
            if self._check_opp_deck_to_non_hand_replace(owner, card, 'BZ'):
                return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        if not skip_replacement and from_zone in ('GRAVE', 'GRAVE_SUMMON', 'MANA', 'MANA_SUMMON'):
            if self._is_grave_or_mana_leave_locked(owner):
                if from_zone.startswith('GRAVE') and card not in owner.graveyard:
                    owner.graveyard.append(card)
                elif from_zone.startswith('MANA') and card not in owner.mana_zone:
                    owner.mana_zone.append(card)
                st.event_log.append(f'  -> ダイダラ＝メイカー制限: 《{card.name}》は墓地/マナを離れられない')
                return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        if not skip_replacement and self._is_blocked_by_no_non_hand_enter(owner, from_zone=from_zone, is_summon=is_summon, paid_mana=paid_mana):
            if from_zone in ('HAND', 'REV_CHANGE', 'NINJA_CHANGE') and card not in owner.hand:
                owner.hand.append(card)
            elif from_zone in ('GRAVE', 'GRAVE_SUMMON') and card not in owner.graveyard:
                owner.graveyard.append(card)
            elif from_zone in ('MANA', 'MANA_SUMMON') and card not in owner.mana_zone:
                owner.mana_zone.append(card)
            elif from_zone in ('SHIELD', 'ST') and card not in owner.shields:
                owner.shields.append(card)
            elif from_zone in ('DECK', 'MEKRAID') and card not in owner.deck:
                owner.deck.append(card)
            st.event_log.append(f'  -> メタ効果(手札以外/実行以外で出ない): 《{card.name}》はバトルゾーンに出せない')
            return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        if card.card_def.card_type != CardType.CREATURE and (not skip_replacement):
            for hs, fn in self._iter_plugin_replacement_hooks(opp, 'ON_OPP_NON_CREATURE_EXEC'):
                if fn(self, owner, card, hs):
                    return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        if not skip_replacement and self._check_enter_replacement(owner, card, from_zone=from_zone, is_summon=is_summon):
            return ElementStack(instance_id=-1, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn)
        orig_spec_pre = get_compiled_spec(card.card_def)
        if not tapped and orig_spec_pre.enters_tapped and (card.card_def.card_type == CardType.CREATURE):
            tapped = True
        if not tapped and card.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED):
            for os in opp.battle_zone:
                if os.is_sealed:
                    continue
                osp = get_compiled_spec(os.top_card.card_def)
                if osp.opp_enters_tapped and card.card_def.card_type == CardType.CREATURE:
                    tapped = True
                    break
                if osp.hyper_opp_bz_enters_tapped and os.is_hyper_active(opp.turn_count, st.global_turn):
                    tapped = True
                    st.event_log.append(f'  -> ハイパーモード({os.top_card.name}): 《{card.name}》はタップして出る')
                    break
                if card.card_def.card_type == CardType.CREATURE:
                    if osp.cc_opp_enters_tapped and opp.civil_count(osp.civil_count_civ) >= osp.civil_count_threshold:
                        tapped = True
                        st.event_log.append(f'  -> シビルカウント{osp.civil_count_threshold}({os.top_card.name}): 《{card.name}》はタップして出る')
                        break
                    if osp.opp_creature_enters_tapped:
                        tapped = True
                        st.event_log.append(f'  -> {os.top_card.name}効果: 《{card.name}》はタップして出る')
                        break
                    if osp.opp_smaller_creature_enters_tapped and card.card_def.power < self._stack_effective_power(opp, os):
                        tapped = True
                        st.event_log.append(f'  -> {os.top_card.name}効果: 《{card.name}》はタップして出る')
                        break
        if evo_target is not None:
            if evo_target not in owner.battle_zone:
                raise ValueError("Cannot evolve onto a creature outside the owner's battle zone")
            evo_target.evolve_with(card)
            if tapped:
                evo_target.tapped = True
            evo_target.entered_turn = owner.turn_count
            evo_target.entered_global_turn = st.global_turn
            evo_target.entered_seq = st.next_enter_seq
            st.next_enter_seq += 1
            stack = evo_target
            if self._stack_has_dsl_trigger(owner, stack, 'ON_EVOLVE'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_EVOLVE', source_card=stack.top_card, source_stack_id=stack.instance_id, payload={'evolved_stack_id': stack.instance_id})
            for ally_ev in list(owner.battle_zone):
                if ally_ev is not stack and (not ally_ev.is_sealed) and self._stack_has_dsl_trigger(owner, ally_ev, 'ON_EVOLVE'):
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_EVOLVE', source_card=ally_ev.top_card, source_stack_id=ally_ev.instance_id, payload={'evolved_stack_id': stack.instance_id})
        else:
            stack = ElementStack(instance_id=owner.next_instance_id, top_card=card, entered_turn=owner.turn_count, entered_global_turn=st.global_turn, entered_seq=st.next_enter_seq, tapped=tapped)
            st.next_enter_seq += 1
            owner.next_instance_id += 1
            owner.battle_zone.append(stack)
        orig_spec = get_compiled_spec(card.card_def)
        if orig_spec.memotta_copy_from_shield and owner.deck:
            top_sh = owner.deck.pop(0)
            top_sh.tapped = False
            owner.shields.append(top_sh)
            owner.face_up_shield_uids.add(top_sh.uid)
            st.event_log.append(f'  -> メモッタ効果: 山札上《{top_sh.name}》を表向きシールドとして追加')
            if top_sh.card_def.card_type == CardType.CREATURE and (not (top_sh.card_def.evo_civs != Civ.NONE and (not top_sh.card_def.is_neo))):
                stack.original_card_def = card.card_def
                stack.top_card = CardInstance(uid=card.uid, card_def=top_sh.card_def, tapped=stack.tapped)
                stack.memotta_linked_shield_uid = top_sh.uid
                stack.granted_blocker = True
                stack.granted_untap_eot = True
                card = stack.top_card
                st.event_log.append(f'  -> メモッタ変身: 《{top_sh.name}》のコピーになり、ブロッカー＆ターン終了時アンタップを得た')
        is_memotta_copy = stack.original_card_def is not None
        setattr(stack, '_entered_from_zone', from_zone)
        setattr(stack, '_entered_paid_mana', paid_mana)
        st.elements_entered_this_turn[owner.player_id] += 1
        if self._is_stack_creature(owner, stack):
            st.creatures_entered_this_turn += 1
            owner.creatures_played_this_turn += 1
        else:
            owner.non_creatures_played_this_turn = getattr(owner, 'non_creatures_played_this_turn', 0) + 1
        self._check_unseal_on_command(owner, card)
        if self._is_stack_creature(owner, stack):
            opp = st.players[1 - owner.player_id]
            for gear in owner.battle_zone:
                if gear.is_cross_gear and (not gear.is_sealed) and get_compiled_spec(gear.top_card.card_def).cross_gear_free_cross_on_etb:
                    gear.crossed_to_id = stack.instance_id
                    st.event_log.append(f'  -> {gear.top_card.name}効果: 《{card.name}》に無料クロス')
                    untapped_opp = [os for os in opp.battle_zone if os.is_creature and (not os.is_sealed) and (not os.tapped) and (not self._is_untargetable(opp, os))]
                    if untapped_opp:
                        self._notify_creature_targeted_by_opp(opp, untapped_opp[0])
                        self._set_stack_tapped(opp, untapped_opp[0], True)
                        st.event_log.append(f'  -> {gear.top_card.name}効果: 相手の《{untapped_opp[0].top_card.name}》をタップ')
        if not is_memotta_copy and (spec_check := get_compiled_spec(card.card_def)) and spec_check.ex_life and owner.deck:
            ex_c = owner.deck.pop(0)
            stack.ex_life_shield_uid = ex_c.uid
            self._add_shield_card(owner, ex_c, from_zone='EX_LIFE')
            st.event_log.append(f'  -> EXライフ: 《{card.name}》にシールドを1つ追加')
        spec = get_compiled_spec(card.card_def)
        if not is_memotta_copy and spec.may_enter_tapped and (not stack.tapped) and (not skip_replacement) and (st.phase not in ('INIT', 'GAME_OVER', 'EFFECT_CHOICE', 'RESOLVE_CHOICE')):
            ret_p = st.phase
            ret_d = st.decision_player
            setattr(stack, '_may_enter_tapped_handled', True)
            self._open_effect_choice(PendingChoice(effect_id='MAY_ENTER_TAPPED_REPL', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'{stack.top_card.name}: タップしてバトルゾーンに出しますか？（任意・置換）', candidates=[stack.top_card, stack.top_card], target_instance_ids=[stack.instance_id, stack.instance_id], candidate_labels=['[タップして出す] タップ状態で場に出す', '[アンタップで出す] アンタップ状態で場に出す'], allow_pass=False, return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'stack_id': stack.instance_id, 'owner_id': owner.player_id}))
        if spec.just_diver:
            stack.just_diver_until_global_turn = st.global_turn + 1 if owner.player_id == st.turn_player else st.global_turn
            st.event_log.append(f'  -> ジャストダイバー: 《{card.name}》は次の自分ターンはじめまで選ばれず攻撃されない')
        if from_ninja_strike:
            owner.return_to_deck_bottom_eot_ids.append(stack.instance_id)
        if self._find_hand_trigger_candidates(owner):
            already_queued = any((t.owner_id == owner.player_id and t.trigger_type == 'HAND_TRIGGER' for t in st.pending_triggers))
            if not already_queued:
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='HAND_TRIGGER', source_card=card, source_stack_id=stack.instance_id)
        _is_non_hand_enter = from_zone not in ('HAND', 'HAND_SUMMON', 'HAND_FREE', 'DDD', 'REV_CHANGE', 'NINJA_CHANGE')
        if _is_non_hand_enter and self._is_stack_creature(owner, stack):
            has_karakasa = any((self._is_stack_creature(opp, os) and (not os.is_sealed) and get_compiled_spec(os.top_card.card_def).meta_non_hand_opp_to_mana for os in opp.battle_zone))
            if has_karakasa:
                owner_creatures = [s for s in owner.battle_zone if self._is_stack_creature(owner, s) and (not s.is_sealed)]
                if len(owner_creatures) > 1 and st.phase not in ('INIT', 'GAME_OVER', 'EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                    ret_p = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
                    self._open_effect_choice(PendingChoice(effect_id='KARAKASA_OPP_TO_MANA', choice_kind='TARGET_CREATURE', source_card_name='邪精 カラカサ＝スイング', prompt='邪精 カラカサ＝スイング: マナゾーンに置く自身のクリーチャーを1体選んでください', candidates=[s.top_card for s in owner_creatures], target_instance_ids=[s.instance_id for s in owner_creatures], candidate_labels=[f'[マナ送り] {s.top_card.name}' for s in owner_creatures], allow_pass=False, return_phase=ret_p, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={'actor_id': opp.player_id, 'target_owner_id': owner.player_id}))
                elif owner_creatures:
                    owner_creatures.sort(key=lambda s: (self._stack_effective_power(owner, s), s.top_card.card_def.cost))
                    victim = owner_creatures[0]
                    self._remove_specific_opp_element(opp, owner, victim, 'mana', '邪精 カラカサ＝スイング(手札以外メタ)')
        if card.card_def.card_type == CardType.CREATURE:
            is_free = paid_mana is False or (paid_mana is None and from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD'))
            if is_free:
                setattr(owner, 'w03_free_creature_entered_turn', st.global_turn)
            is_non_summon = from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST_SUMMON')
            is_non_hand = from_zone not in ('HAND', 'HAND_SUMMON', 'HAND_FREE', 'DDD', 'REV_CHANGE', 'NINJA_CHANGE')
            is_over_mana = card.card_def.cost > len(owner.mana_zone)
            opp_enter_conditions = (('ON_OPP_PLAY', True), ('ON_OPP_FREE_PLAY', is_free), ('ON_OPP_NON_SUMMON_PLAY', is_non_summon), ('ON_OPP_NON_HAND_PLAY', is_non_hand), ('ON_OPP_OVER_MANA_PLAY', is_over_mana))
            for os in list(opp.battle_zone):
                if os.is_sealed:
                    continue
                for trig_name, cond_met in opp_enter_conditions:
                    if cond_met and self._stack_has_dsl_trigger(opp, os, trig_name):
                        self._enqueue_trigger(owner_id=opp.player_id, trigger_type=trig_name, source_card=os.top_card, source_stack_id=os.instance_id, payload={'entered_stack_id': stack.instance_id, 'entered_card_uid': card.uid, 'from_zone': from_zone})
        if stack.is_creature:
            self._apply_miradante_spear_lock(owner, stack)
        elif stack.top_card.card_def.card_type == CardType.TAMASEED:
            if any((not s.is_sealed and s.is_creature and (canonical_card_id(s.top_card.card_id) == 'drache_der_zen') for s in owner.battle_zone)):
                evo_hosts = [s for s in owner.battle_zone if s is not stack and (not s.is_sealed) and s.is_creature and (s.is_evolution or s.top_card.card_def.is_neo or s.top_card.card_def.is_g_neo)]
                if evo_hosts:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='DRACHE_TUCK_TAMASEED', source_card=stack.top_card, source_stack_id=stack.instance_id)
        return stack

    def _find_neo_evo_targets(self, owner: PlayerZoneState, card_def: CardDef) -> list[ElementStack]:
        if not card_def.is_neo_creature():
            return []
        return [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(card_def, is_creature_override=self._is_stack_creature(owner, s))]

    def _deploy_creature_with_neo_choice(self, owner: PlayerZoneState, card: CardInstance, *, from_zone: str='HAND', tapped: bool=False, from_ninja_strike: bool=False, grant_sa: bool=False, return_to_deck_bottom_eot: bool=False, allow_final_revolution: bool=False, from_ddd: bool=False, enqueue_on_play: bool=True, is_st_plus: bool=False, return_phase: str | None=None, return_decision_player: int | None=None, resume_meta: dict[str, Any] | None=None, log_prefix: str='', paid_mana: bool | None=None) -> tuple[ElementStack | None, bool]:
        st = self.state
        if self._check_enter_replacement(owner, card, from_zone=from_zone):
            return (None, False)
        evo_targets = self._find_neo_evo_targets(owner, card.card_def)
        can_play_non_evo = len(owner.battle_zone) < MAX_BZ_SLOTS
        if evo_targets:
            ret_ph = return_phase or (st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase)
            ret_dp = return_decision_player if return_decision_player is not None else st.decision_player
            meta: dict[str, Any] = dict(resume_meta or {})
            meta.update({'interrupt_type': 'NEO_EVO_TARGET', 'neo_from_zone': from_zone, 'neo_tapped': bool(tapped), 'neo_from_ninja_strike': bool(from_ninja_strike), 'neo_grant_sa': bool(grant_sa), 'neo_return_eot': bool(return_to_deck_bottom_eot), 'neo_allow_fr': bool(allow_final_revolution), 'neo_from_ddd': bool(from_ddd), 'neo_enqueue_on_play': bool(enqueue_on_play), 'neo_is_st_plus': bool(is_st_plus), 'neo_log_prefix': log_prefix, 'neo_paid_mana': paid_mana})
            labels = [f"[進化] {card.name} → {s.top_card.name}の上（P:{self._stack_effective_power(owner, s)}, 構成:{s.total_cards}枚{('・攻撃中' if st.pending_attacker_id == s.instance_id else '')}）" for s in evo_targets]
            self._open_effect_choice(PendingChoice(effect_id='SELECT_NEO_EVO_TARGET', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt=f'NEO/G-NEO進化選択: 《{card.name}》を進化させるクリーチャーを選んでください（パスで進化せず通常出し）' if can_play_non_evo else f'NEO/G-NEO進化選択: 盤面上限のため《{card.name}》を進化させる対象を選んでください', candidates=[s.top_card for s in evo_targets], target_instance_ids=[s.instance_id for s in evo_targets], candidate_labels=labels, allow_pass=can_play_non_evo, pass_label=f'進化せず通常通り出す（《{card.name}》）', return_phase=ret_ph, pool=[card], meta=meta, owner_id=owner.player_id, return_decision_player=ret_dp))
            return (None, True)
        if not can_play_non_evo:
            return (None, False)
        stack = self._enter_battle_zone(owner, card, evo_target=None, tapped=tapped, from_ninja_strike=from_ninja_strike, from_zone=from_zone, skip_replacement=True, paid_mana=paid_mana)
        self._finalize_deployed_creature(owner, card, stack, grant_sa=grant_sa, return_to_deck_bottom_eot=return_to_deck_bottom_eot, allow_final_revolution=allow_final_revolution, from_ddd=from_ddd, enqueue_on_play=enqueue_on_play, is_st_plus=is_st_plus)
        return (stack, False)
    _HANDCRAFTED_CIP_IDS: frozenset[str] = frozenset({'royal_bear5', 'soul_sunlight_kohaku', 'jado_redzone', 'hole_in_land_hercules', 'president_golphan', 'hydro_bismarck', 'saga_in_zenaku', 'canzone', 'genesis_golphan', 'soul_scarlet_akane', 'gindan_fairy', 'everlast_v', 'uru_jewel', 'maga_warudo_barom', 'sixfall_partaki', 'svelnir', 'shinfu_daimakuma', 'great_blue_vision', 'be_together', 'golgy_oger', 'akane_asagi_kohaku'})

    def _should_enqueue_on_play(self, owner: PlayerZoneState, stack: ElementStack, *, from_ddd: bool=False, allow_final_revolution: bool=False) -> bool:
        cd = stack.top_card.card_def
        cid = canonical_card_id(cd.card_id)
        if cid == 'golgy_next':
            return bool(from_ddd)
        if cid == 'miradante_spear':
            return bool(allow_final_revolution)
        if cid in self._HANDCRAFTED_CIP_IDS:
            return True
        if get_trigger_handler(cd.card_id, 'ON_PLAY') is not None:
            return True
        spec = get_compiled_spec(cd)
        if spec.actions:
            for a in spec.actions:
                if a.trigger != 'ON_PLAY':
                    continue
                if a.is_ddd_only and (not from_ddd):
                    continue
                if a.is_final_revolution and (not allow_final_revolution):
                    continue
                return True
        if spec.hyper_actions and stack.is_hyper_active(owner.turn_count, self.state.global_turn):
            if any((a.trigger == 'ON_PLAY' for a in spec.hyper_actions)):
                return True
        for uc in stack.under_cards:
            if get_trigger_handler(uc.card_id, 'ON_PLAY') is not None:
                return True
            u_sp = get_compiled_spec(uc.card_def)
            if any((a.trigger == 'ON_PLAY' for a in u_sp.ssx_actions)):
                return True
        return False

    def _finalize_deployed_creature(self, owner: PlayerZoneState, card: CardInstance, stack: ElementStack, *, grant_sa: bool=False, return_to_deck_bottom_eot: bool=False, allow_final_revolution: bool=False, from_ddd: bool=False, enqueue_on_play: bool=True, is_st_plus: bool=False, extra_payload: dict[str, Any] | None=None) -> None:
        if stack not in owner.battle_zone:
            return
        st = self.state
        from_zone = getattr(stack, '_entered_from_zone', '')
        paid_mana = getattr(stack, '_entered_paid_mana', None)
        if grant_sa:
            owner.sa_granted_ids.add(stack.instance_id)
        if return_to_deck_bottom_eot:
            owner.return_to_deck_bottom_eot_ids.append(stack.instance_id)
        if enqueue_on_play and self._should_enqueue_on_play(owner, stack, from_ddd=from_ddd, allow_final_revolution=allow_final_revolution):
            payload: dict[str, Any] = dict(extra_payload or {})
            if allow_final_revolution:
                payload['allow_final_revolution'] = True
            if from_ddd:
                payload['from_ddd'] = True
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=stack.top_card, source_stack_id=stack.instance_id, payload=payload)
        if is_st_plus:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ST_PLUS_RESOLVE', source_card=stack.top_card, source_stack_id=stack.instance_id)
        _stk_declined = getattr(stack, '_decline_opt_cost_ids', set()) or set()
        for ally in list(owner.battle_zone):
            _ally_cid = canonical_card_id(ally.top_card.card_id)
            if ally is not stack and (not ally.is_sealed) and (not ((getattr(stack, '_skip_sasageru_destroy', False) or 'SASAGERU' in _stk_declined) and (get_compiled_spec(ally.top_card.card_def).sasageru > 0 or 'ササゲール' in (ally.top_card.card_def.text or '')))) and (not ('GREEN_GRANDCROSS' in _stk_declined and _ally_cid == 'dm26rp1_024')) and (not ('YUPI' in _stk_declined and _ally_cid == 'dm25rp1_076')) and self._stack_has_dsl_trigger(owner, ally, 'ON_ALLY_PLAY'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_ALLY_PLAY', source_card=ally.top_card, source_stack_id=ally.instance_id, payload={'played_stack_id': stack.instance_id, 'played_card_uid': stack.top_card.uid, 'from_zone': from_zone, 'paid_mana': paid_mana, 'is_summon': from_zone in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST_SUMMON')})
        if from_zone in ('MANA', 'MANA_SUMMON') and card.card_def.card_type == CardType.CREATURE:
            for ally in list(owner.battle_zone):
                if ally.is_sealed:
                    continue
                if get_trigger_handler(ally.top_card.card_id, 'ON_MANA_SUMMON') is not None or any((get_trigger_handler(uc.card_id, 'ON_MANA_SUMMON') is not None for uc in ally.under_cards)):
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_MANA_SUMMON', source_card=ally.top_card, source_stack_id=ally.instance_id, payload={'played_stack_id': stack.instance_id, 'played_card_uid': stack.top_card.uid, 'from_zone': from_zone})
        for pl in st.players:
            for hs in list(pl.battle_zone):
                if hs.is_sealed:
                    continue
                if get_trigger_handler(hs.top_card.card_id, 'ON_ANY_PLAY') is not None or any((get_trigger_handler(uc.card_id, 'ON_ANY_PLAY') is not None for uc in hs.under_cards)):
                    self._enqueue_trigger(owner_id=pl.player_id, trigger_type='ON_ANY_PLAY', source_card=hs.top_card, source_stack_id=hs.instance_id, payload={'played_stack_id': stack.instance_id, 'played_card_uid': stack.top_card.uid, 'from_zone': from_zone})
        self._enqueue_face_up_g_castle_triggers(owner, 'ON_ALLY_PLAY', payload={'played_stack_id': stack.instance_id, 'from_zone': from_zone, 'paid_mana': paid_mana})
        self._enqueue_face_up_g_castle_triggers(self.state.players[1 - owner.player_id], 'ON_OPP_PLAY', payload={'played_stack_id': stack.instance_id, 'from_zone': from_zone})

    def _enqueue_trigger(self, *, owner_id: int, trigger_type: str, source_card: CardInstance, source_stack_id: int | None=None, payload: dict[str, Any] | None=None) -> None:
        st = self.state
        pl = dict(payload or {})
        if source_stack_id is not None and 'was_hyper' not in pl:
            own_p = st.players[owner_id]
            src_stk = own_p.find_stack(source_stack_id)
            if src_stk is not None:
                pl['was_hyper'] = src_stk.is_hyper_active(own_p.turn_count, st.global_turn)
        st.pending_triggers.append(TriggerEvent(trigger_id=st.next_trigger_id, owner_id=owner_id, trigger_type=trigger_type, source_card=source_card, source_stack_id=source_stack_id, payload=pl))
        st.next_trigger_id += 1

    @staticmethod
    def _has_dsl_trigger(card_def: CardDef, trigger_type: str) -> bool:
        if get_trigger_handler(card_def.card_id, trigger_type) is not None:
            return True
        return any((a.trigger == trigger_type for a in get_compiled_spec(card_def).actions))

    def _stack_has_dsl_trigger(self, owner: PlayerZoneState, stack: ElementStack, trigger_type: str) -> bool:
        if get_trigger_handler(stack.top_card.card_id, trigger_type) is not None:
            return True
        sp = get_compiled_spec(stack.top_card.card_def)
        if any((a.trigger == trigger_type for a in sp.actions)) or any((a.trigger == trigger_type for a in sp.ssx_actions)):
            return True
        if sp.modes and (sp.mode_trigger or 'ON_PLAY') == trigger_type:
            return True
        if stack.is_hyper_active(owner.turn_count, self.state.global_turn):
            if any((a.trigger == trigger_type for a in sp.hyper_actions)):
                return True
        for uc in stack.under_cards:
            if trigger_type == 'ON_ATTACK' and canonical_card_id(uc.card_id) in ('great_blue_vision', 'maga_warudo_barom'):
                continue
            if get_trigger_handler(uc.card_id, trigger_type) is not None:
                return True
            if any((a.trigger == trigger_type for a in get_compiled_spec(uc.card_def).ssx_actions)):
                return True
        return False

    def _is_untargetable(self, owner: PlayerZoneState, stack: ElementStack, *, by_spell: bool | None=None) -> bool:
        if stack.has_just_diver(self.state.global_turn):
            return True
        if get_compiled_spec(stack.top_card.card_def).untargetable:
            return True
        is_spell_ctx = bool(by_spell) if by_spell is not None else bool(self.state.resolving_spell_meta)
        if is_spell_ctx:
            _su_turn = max(int(getattr(stack, 'spell_untargetable_until_turn', -1)), int((getattr(owner, 'spell_untargetable_until', None) or {}).get(stack.instance_id, -1)))
            if owner.turn_count < _su_turn:
                return True
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for fn in get_static_hooks(hs.top_card.card_id, 'UNTARGETABLE'):
                    if fn(self, owner, stack, pl, hs):
                        return True
        return False

    def _notify_creature_targeted_by_opp(self, owner: PlayerZoneState, target: ElementStack) -> None:
        if target.is_sealed or not target.is_creature:
            return
        if self._stack_has_dsl_trigger(owner, target, 'ON_TARGETED'):
            was_hyper = target.is_hyper_active(owner.turn_count, self.state.global_turn)
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_TARGETED', source_card=target.top_card, source_stack_id=target.instance_id, payload={'was_hyper': was_hyper})

    def _apply_miradante_spear_lock(self, victim_owner: PlayerZoneState, stack: ElementStack) -> None:
        st = self.state
        opp = st.players[1 - victim_owner.player_id]
        if any((not s.is_sealed and s.is_creature and (canonical_card_id(s.top_card.card_id) == 'miradante_spear') for s in opp.battle_zone)):
            until_t = st.global_turn + 1 if opp.player_id == st.turn_player else st.global_turn
            stack.cannot_attack_until_global_turn = max(stack.cannot_attack_until_global_turn, until_t)
            st.event_log.append(f'  -> 時の団長 ミラダンテ槍効果: 《{stack.top_card.name}》は次の相手のターンのはじめまで攻撃できない')

    def _try_everlast_mana_arms5_replace(self, owner: PlayerZoneState, stack: ElementStack, *, leave_kind: str='DESTROY', dest: str='', actor_id: int | None=None, reason: str='', defer_triggers: bool=False, ignore_opp_leave_immunity: bool=False) -> bool:
        if not stack.is_creature:
            return False
        if len(owner.shields) < 2:
            return False
        if not any((not s.is_sealed and s.is_creature and (canonical_card_id(s.top_card.card_id) == 'everlast_v') for s in owner.battle_zone)):
            return False
        light_mana = sum((1 for mc in owner.mana_zone if mc.uid not in owner.face_down_mana_uids and bool(mc.card_def.civs & Civ.LIGHT)))
        if light_mana < 5:
            return False
        st = self.state
        if st.pending_choice is not None:
            ret_phase = st.pending_choice.return_phase
            ret_dp = st.pending_choice.return_decision_player if st.pending_choice.return_decision_player is not None else st.turn_player
        else:
            ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_dp = st.decision_player
        labels = [f'シールド{i + 1}: 《{sh.name}》（表向き）' if sh.uid in owner.face_up_shield_uids else f'シールド{i + 1}（裏向き）' for i, sh in enumerate(owner.shields)]
        self._open_effect_choice(PendingChoice(effect_id='EVERLAST_MANA_ARMS5_REPL', choice_kind='CARD', source_card_name=stack.top_card.name, prompt=f'天V王 エバーラスト(マナ武装5): 《{stack.top_card.name}》が離れるかわりにシールドを2つ手札に加えますか？（1枚目を選択・ST不可）', candidates=list(owner.shields), target_instance_ids=[None] * len(owner.shields), candidate_labels=labels, allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'everlast_owner_id': owner.player_id, 'everlast_stack_id': stack.instance_id, 'picked_uids': [], 'leave_kind': leave_kind, 'dest': dest, 'actor_id': actor_id, 'reason': reason, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
        return True

    def _open_everlast_deck_shield_opt(self, me: PlayerZoneState, card: CardInstance, ret_phase: str, ret_dp: int | None=None) -> None:
        if not me.deck:
            return
        st = self.state
        self._open_effect_choice(PendingChoice(effect_id='EVERLAST_DECK_SHIELD_OPT', choice_kind='MODE', source_card_name=card.name, prompt='天V王 エバーラスト: 山札の上から1枚目をシールド化しますか？（任意）', candidates=[card], target_instance_ids=[None], candidate_labels=['[シールド化] 山札の上から1枚をシールドゾーンに置く'], allow_pass=True, pass_label='シールド化しない', return_phase=ret_phase, return_decision_player=ret_dp if ret_dp is not None else st.decision_player, owner_id=me.player_id, meta={}))

    def _open_everlast_shieldize_choice(self, me: PlayerZoneState, opp: PlayerZoneState, card: CardInstance, ret_phase: str) -> None:
        st = self.state
        target_pairs: list[tuple[PlayerZoneState, ElementStack]] = [(opp, s) for s in opp.battle_zone if not s.is_sealed and (not self._is_untargetable(opp, s))] + [(me, s) for s in me.battle_zone if not s.is_sealed]
        if not target_pairs:
            self._open_everlast_deck_shield_opt(me, card, ret_phase, st.decision_player)
            return
        self._open_effect_choice(PendingChoice(effect_id='EVERLAST_SHIELDIZE_OR_DECK', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt='天V王 エバーラスト: シールド化するエレメントを1つ選ぶ（選ばなければ山札の上1枚をシールド化）', candidates=[s.top_card for _, s in target_pairs], target_instance_ids=[s.instance_id for _, s in target_pairs], candidate_labels=[f"[{('相手' if owner_p.player_id == opp.player_id else '自分')}シールド化] {s.top_card.name}" for owner_p, s in target_pairs], allow_pass=True, pass_label='選ばない（山札の上1枚をシールド化）', return_phase=ret_phase, meta={'opp_id': opp.player_id, 'target_owner_ids': [owner_p.player_id for owner_p, _ in target_pairs]}, owner_id=me.player_id, return_decision_player=st.decision_player))

    def _open_maga_warudo_tuck(self, me: PlayerZoneState, card: CardInstance, stack: ElementStack | None, ret_phase: str) -> None:
        if stack is None or stack not in me.battle_zone or stack.is_sealed:
            return
        evo_hosts = [s for s in me.battle_zone if s is not stack and (not s.is_sealed) and s.is_creature and (s.is_evolution or s.top_card.card_def.is_neo or s.top_card.card_def.is_g_neo or s.top_card.card_def.is_pure_evolution())]
        if not evo_hosts:
            return
        st = self.state
        self._open_effect_choice(PendingChoice(effect_id='MAGA_WARUDO_TUCK', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt='邪心タル悪魔神ノ禍魂: このタマシードを下に置く自分のNEO/進化クリーチャーを選ぶ（任意）', candidates=[s.top_card for s in evo_hosts], target_instance_ids=[s.instance_id for s in evo_hosts], candidate_labels=[f'[下に置く] {s.top_card.name}（枚数:{s.total_cards}）' for s in evo_hosts], allow_pass=True, pass_label='下に置かない', return_phase=ret_phase, meta={'tamaseed_stack_id': stack.instance_id}, owner_id=me.player_id, return_decision_player=st.decision_player))

    def _open_sixfall_tuck_step(self, me: PlayerZoneState, card: CardInstance, remaining_owner_ids: list[int], ret_phase: str) -> bool:
        st = self.state
        while remaining_owner_ids:
            tid = remaining_owner_ids[0]
            rest = remaining_owner_ids[1:]
            tgt_owner = st.players[tid]
            if tid == me.player_id:
                elig = [s for s in tgt_owner.battle_zone if self._is_stack_creature(tgt_owner, s) and (not s.is_sealed)]
            else:
                elig = [s for s in tgt_owner.battle_zone if self._is_stack_creature(tgt_owner, s) and (not s.is_sealed) and (not self._is_untargetable(tgt_owner, s)) and (not ('ssx_cost_protection' in s.effective_super_soul_x() and card.card_def.cost < s.top_card.card_def.cost))]
            if len(elig) >= 2:
                who = '自分' if tid == me.player_id else '相手'
                self._open_effect_choice(PendingChoice(effect_id='SIXFALL_TUCK_PICK1', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt=f'六番龍 シックスフォール Par滝: 下に置く{who}のクリーチャーを選ぶ（任意）', candidates=[s.top_card for s in elig], target_instance_ids=[s.instance_id for s in elig], candidate_labels=[f'[下に送る/{who}] {s.top_card.name}' for s in elig], allow_pass=True, pass_label=f'{who}は行わない', return_phase=ret_phase, meta={'target_owner_id': tid, 'remaining_owner_ids': rest, 'source_card_cost': card.card_def.cost, 'source_card': card}, owner_id=me.player_id, return_decision_player=st.decision_player))
                return True
            remaining_owner_ids = rest
        return False

    def _open_president_golphan_choice(self, me: PlayerZoneState, card: CardInstance, remaining_civs: list[str], ret_phase: str) -> bool:
        st = self.state
        civ_map = {'L': (Civ.LIGHT, '光'), 'W': (Civ.WATER, '水'), 'N': (Civ.NATURE, '自然')}
        while remaining_civs:
            if not self._can_player_play_creature(me):
                return False
            code = remaining_civs[0]
            rest = remaining_civs[1:]
            civ_flag, civ_jp = civ_map[code]
            cands = [c for c in me.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5 and bool(c.card_def.civs & civ_flag) and (len(me.battle_zone) < MAX_BZ_SLOTS or bool(self._find_neo_evo_targets(me, c.card_def)))]
            if not cands:
                remaining_civs = rest
                continue
            self._open_effect_choice(PendingChoice(effect_id='PRESIDENT_GOLPHAN_PLAY', choice_kind='SELECT_CARD', source_card_name=card.name, prompt=f'竜社長 ゴルファウンデーション({civ_jp}枠): 手札からコスト5以下の{civ_jp}クリーチャーを1体出せます', candidates=list(cands), target_instance_ids=[None] * len(cands), candidate_labels=[f'[{civ_jp}枠で出す] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label=f'{civ_jp}枠は出さない', return_phase=ret_phase, meta={'remaining_civs': rest, 'source_card': card}, owner_id=me.player_id, return_decision_player=st.decision_player))
            return True
        return False

    def _set_stack_tapped(self, owner: PlayerZoneState, stack: ElementStack, tapped: bool) -> None:
        if not tapped and stack.tapped and (self.state.global_turn <= stack.cannot_untap_until_global_turn):
            return
        prev = stack.tapped
        stack.tapped = tapped
        if not prev and tapped:
            is_abyss_or_evo = not stack.is_sealed and self._is_stack_creature(owner, stack) and (stack.is_evolution or any(('アビス' in r for r in stack.top_card.card_def.races)))
            is_first_abyss_or_evo_tap = False
            if is_abyss_or_evo and owner.abyss_or_evo_tapped_turn != self.state.global_turn:
                owner.abyss_or_evo_tapped_turn = self.state.global_turn
                is_first_abyss_or_evo_tap = True
            tap_payload = {'tapped_stack_id': stack.instance_id, 'tapped_owner_id': owner.player_id, 'is_first_abyss_or_evo_tap': is_first_abyss_or_evo_tap}
            if self._stack_has_dsl_trigger(owner, stack, 'ON_TAP'):
                if canonical_card_id(stack.top_card.card_id) != 'dm25rp1_or1' or is_first_abyss_or_evo_tap:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_TAP', source_card=stack.top_card, source_stack_id=stack.instance_id, payload=tap_payload)
            for ally_t in list(owner.battle_zone):
                if ally_t is not stack and (not ally_t.is_sealed) and self._stack_has_dsl_trigger(owner, ally_t, 'ON_TAP'):
                    if canonical_card_id(ally_t.top_card.card_id) != 'dm25rp1_or1' or is_first_abyss_or_evo_tap:
                        self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_TAP', source_card=ally_t.top_card, source_stack_id=ally_t.instance_id, payload=tap_payload)
            opp_t = self.state.players[1 - owner.player_id]
            for os_t in list(opp_t.battle_zone):
                if not os_t.is_sealed and self._stack_has_dsl_trigger(opp_t, os_t, 'ON_OPP_TAP'):
                    self._enqueue_trigger(owner_id=opp_t.player_id, trigger_type='ON_OPP_TAP', source_card=os_t.top_card, source_stack_id=os_t.instance_id, payload=tap_payload)
        elif prev and (not tapped):
            if stack.is_creature:
                self._apply_miradante_spear_lock(owner, stack)
            if self._stack_has_dsl_trigger(owner, stack, 'ON_UNTAP'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNTAP', source_card=stack.top_card, source_stack_id=stack.instance_id)

    @staticmethod
    def _format_trigger_label(trig: TriggerEvent) -> str:
        name = trig.source_card.name
        t = trig.trigger_type
        if t == 'DDD_RESOLVE':
            cd = trig.source_card.card_def
            spec = get_compiled_spec(cd)
            c_val = cd.ddd_cost if cd.ddd_cost is not None else spec.ddd_cost
            cost_txt = f'コスト{c_val}' if c_val is not None else '代替コスト'
            return f'[D・D・D解決] 《{name}》（{cost_txt}）'
        if t == 'REV_CHANGE_RESOLVE':
            return f'[革命チェンジ解決] 《{name}》'
        if t in ('ON_ATTACK', 'ON_ATTACK_YAMATA'):
            return f'[攻撃時] 《{name}》'
        if t == 'ON_PLAY':
            return f'[出た時] 《{name}》'
        if t == 'SPELL_RESOLVE':
            return f'[呪文解決] 《{name}》'
        if t == 'ST_PLUS_RESOLVE':
            return f'[S・トリガー・プラス] 《{name}》'
        if t == 'ON_TAP':
            return f'[タップ時] 《{name}》'
        if t == 'ON_UNTAP':
            return f'[アンタップ時] 《{name}》'
        if t == 'ON_BLOCK':
            return f'[ブロック時] 《{name}》'
        if t == 'ON_BREAK':
            return f'[ブレイク時] 《{name}》'
        if t == 'ON_OPP_ATTACK':
            return f'[相手攻撃時] 《{name}》'
        if t == 'ON_OPP_BLOCK':
            return f'[相手ブロック時] 《{name}》'
        if t == 'ON_DESTROY':
            return f'[離れた時/破壊時] 《{name}》'
        if t == 'HAND_TRIGGER':
            return f'[手札誘発] 《{name}》'
        if t == 'SMASH_BURST':
            return f'[スマッシュ・バースト] 《{name}》'
        if t == 'REDZONE_Z_DRAW':
            return f'[盾離脱時] 《{name}》'
        if t == 'DIAS_Z_ATTACK_END':
            return f'[攻撃終了時] 《{name}》'
        if t == 'ATTACK_END_UNTAP':
            return f'[攻撃終了時アンタップ] 《{name}》'
        if t == 'ON_BREAK_REVIVE_ABYSS':
            return f'[ブレイク時] 《{name}》'
        return f'[誘発効果] 《{name}》'

    def _resolve_ddd_trigger(self, owner: PlayerZoneState, trig: TriggerEvent) -> None:
        st = self.state
        chosen = trig.source_card
        src_zone = str(trig.payload.get('src_zone', 'hand'))
        zone_list = owner.hand if src_zone == 'hand' else owner.graveyard if src_zone == 'grave' else owner.mana_zone
        if chosen not in zone_list:
            st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（元のゾーンに存在しない）')
            return
        cd = chosen.card_def
        spec = get_compiled_spec(cd)
        if cd.is_dream and any((s.top_card.card_id == cd.card_id for s in owner.battle_zone)):
            st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（同名ドリーム・レアがバトルゾーンにあるため不発・コスト未払い）')
            return
        if cd.card_type != CardType.SPELL and len(owner.battle_zone) >= MAX_BZ_SLOTS and (not self._find_neo_evo_targets(owner, cd)):
            st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（バトルゾーン上限のため不発・コスト未払い）')
            return
        base_ddd_cost = cd.ddd_cost if cd.ddd_cost is not None else spec.ddd_cost
        req_civs = cd.ddd_civs if cd.ddd_civs != Civ.NONE else spec.ddd_civs
        if base_ddd_cost is not None:
            eff_cost = base_ddd_cost
            if spec.ddd_cost_reduce_by_attacker_cost:
                atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else trig.payload.get('attacker_id')
                atk_stk = owner.find_stack(int(atk_id)) if atk_id is not None else None
                if atk_stk is not None:
                    eff_cost = max(1, eff_cost - atk_stk.top_card.card_def.cost)
            if not self._can_pay_mana(owner, eff_cost, req_civs, crystal_soul=spec.crystal_soul):
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（マナコストを支払えないため手札にとどまる）')
                return
            self._begin_mana_payment(owner, eff_cost, req_civs, source_card_name=chosen.name, return_phase='ATTACK_DECLARE', return_decision_player=owner.player_id, crystal_soul=spec.crystal_soul, allow_cancel=False, payment_payload={'payment_kind': 'DDD', 'card_uid': chosen.uid, 'src_zone': src_zone})
            return
        elif spec.ddd_alt_cost == 'TAP_FACE_DOWN_MANA_3':
            fd_untapped = [c for c in owner.mana_zone if not c.tapped and owner.is_mana_face_down(c)]
            if len(fd_untapped) < 3:
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（アンタップの裏向きマナが3枚未満）')
                return
            self._begin_mana_payment(owner, 3, Civ.NONE, source_card_name=chosen.name, return_phase='ATTACK_DECLARE', return_decision_player=owner.player_id, face_down_only=True, allow_cancel=False, payment_payload={'payment_kind': 'DDD', 'card_uid': chosen.uid, 'src_zone': src_zone, 'log_fd3': True})
            return
        elif spec.ddd_alt_cost == 'GRAVE_13':
            if len(owner.graveyard) < 13:
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（墓地13枚未満のため不発）')
                return
            if len(owner.graveyard) == 13:
                moved = [owner.graveyard.pop() for _ in range(13)]
                random.Random(st.seed + st.global_turn + len(owner.deck)).shuffle(moved)
                for gc in moved:
                    gc.tapped = False
                    owner.deck.append(gc)
            else:
                self._open_effect_choice(PendingChoice(effect_id='DDD_GRAVE_13_PICK', choice_kind='SELECT_CARD', source_card_name=chosen.name, prompt=f'{chosen.name}: D・D・Dのため墓地から山札の下に置くカードを13枚選んでください（残り13枚）', candidates=list(owner.graveyard), target_instance_ids=[None] * len(owner.graveyard), candidate_labels=[f'[墓地選択] {c.name}' for c in owner.graveyard], allow_pass=False, return_phase='ATTACK_DECLARE', meta={'card_uid': chosen.uid, 'src_zone': src_zone, 'remaining': 13, 'picked_uids': []}, owner_id=owner.player_id, return_decision_player=owner.player_id))
                return
        elif spec.ddd_alt_cost and spec.ddd_alt_cost.startswith('DISCARD_'):
            req_n = int(spec.ddd_alt_cost.split('_')[1])
            disc_cands = [c for c in owner.hand if c is not chosen and (req_civs == Civ.NONE or c.card_def.civs & req_civs)]
            if len(disc_cands) < req_n:
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（捨てる手札が不足しているため不発）')
                return
            if len(disc_cands) == req_n:
                for dc in disc_cands:
                    owner.hand.remove(dc)
                    owner.graveyard.append(dc)
            else:
                self._open_effect_choice(PendingChoice(effect_id='DDD_DISCARD_PICK', choice_kind='SELECT_CARD', source_card_name=chosen.name, prompt=f'{chosen.name}: D・D・Dのため捨てる手札を選んでください（残り{req_n}枚）', candidates=list(disc_cands), target_instance_ids=[None] * len(disc_cands), candidate_labels=[f'[捨てる] {c.name}' for c in disc_cands], allow_pass=False, return_phase='ATTACK_DECLARE', meta={'card_uid': chosen.uid, 'src_zone': src_zone, 'remaining': req_n, 'req_civs': int(req_civs)}, owner_id=owner.player_id, return_decision_player=owner.player_id))
                return
        else:
            st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》')
            return
        zone_list.remove(chosen)
        st.event_log.append(f'[{owner.name}] D・D・D解決: 《{chosen.name}》を実行')
        if cd.card_type == CardType.SPELL:
            if self._check_opp_non_creature_exec_replace(owner, chosen):
                return
            owner.spells_cast_this_turn += 1
            st.resolving_zone.append(chosen)
            self._apply_simple_card_effect(owner, chosen, None, from_ddd=True)
            if chosen in st.resolving_zone:
                st.resolving_zone.remove(chosen)
                chosen.tapped = False
                owner.graveyard.append(chosen)
        else:
            self._deploy_creature_with_neo_choice(owner, chosen, from_zone='HAND' if src_zone == 'hand' else src_zone.upper(), return_phase='ATTACK_DECLARE', return_decision_player=owner.player_id, from_ddd=True, log_prefix='D・D・D')

    def _resolve_rev_change_trigger(self, owner: PlayerZoneState, trig: TriggerEvent) -> None:
        st = self.state
        chosen = trig.source_card
        atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else trig.payload.get('attacker_id')
        attacker = owner.find_stack(int(atk_id)) if atk_id is not None else None
        if chosen not in owner.hand or attacker is None or attacker not in owner.battle_zone:
            st.event_log.append(f'[{owner.name}] 革命チェンジ不発: 《{chosen.name}》（入れ替え対象が不在のため手札にとどまる）')
            return
        can_swap, block_reason = self._can_execute_swap(owner, attacker, chosen, from_zone='REV_CHANGE', leave_dest='HAND', is_summon=False, paid_mana=False)
        if not can_swap:
            st.event_log.append(f'[{owner.name}] 革命チェンジ不発(CR 701.26b): 《{chosen.name}》（{block_reason}により入れ替え失敗・両クリーチャー状態変化なし）')
            return
        owner.hand.remove(chosen)
        self._restore_copied_card(attacker)
        owner.battle_zone.remove(attacker)
        owner.cannot_leave_until.pop(attacker.instance_id, None)
        for c in attacker.all_cards():
            c.tapped = False
            owner.hand.append(c)
        new_stack = self._enter_battle_zone(owner, chosen, evo_target=None, tapped=True, from_zone='REV_CHANGE', paid_mana=False, is_summon=False)
        if new_stack.instance_id <= 0 or new_stack not in owner.battle_zone:
            st.pending_attacker_id = None
            return
        st.pending_attacker_id = new_stack.instance_id
        if st.post_triggers_continuation is not None and 'attacker_id' in st.post_triggers_continuation:
            st.post_triggers_continuation['attacker_id'] = new_stack.instance_id
        st.event_log.append(f'[{owner.name}] 革命チェンジ解決: 《{attacker.top_card.name}》を手札に戻し《{chosen.name}》が攻撃を引き継ぐ')
        spec = get_compiled_spec(chosen.card_def)
        allow_fr = False
        if (spec.final_revolution or spec.extreme_final_revolution) and (not st.final_revolution_used_this_turn):
            st.final_revolution_used_this_turn = True
            allow_fr = True
        self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id, payload={'allow_final_revolution': allow_fr})

    def _resolve_on_attack_trigger(self, owner: PlayerZoneState, trig: TriggerEvent, ret_phase: str) -> None:
        st = self.state
        defender = st.players[1 - owner.player_id]
        stack = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
        cid = canonical_card_id(trig.source_card.card_id)
        if stack is not None and (not stack.is_sealed):
            sp_atk = get_compiled_spec(stack.top_card.card_def)
            if sp_atk.turbo_rush and owner.broke_shield_this_turn and defender.hand:
                disc_n = len(defender.hand)
                for _ in range(disc_n):
                    c = defender.hand.pop(0)
                    c.tapped = False
                    defender.graveyard.append(c)
                st.event_log.append(f'  -> ターボラッシュ(QA 48037): {stack.top_card.name}効果で相手の手札{disc_n}枚をすべて捨てさせた')
            for gear in owner.battle_zone:
                if gear.is_cross_gear and (not gear.is_sealed) and (gear.crossed_to_id == stack.instance_id) and get_compiled_spec(gear.top_card.card_def).cross_gear_recross_on_attack:
                    others = [s for s in owner.battle_zone if s is not stack and s.is_creature and (not s.is_sealed)]
                    if others:
                        gear.crossed_to_id = others[0].instance_id
                        st.event_log.append(f'  -> クロスギア攻撃時能力: 《{gear.top_card.name}》を《{others[0].top_card.name}》に無料クロス')
        if cid == 'golgy_oger':
            if stack is not None and stack.total_cards >= 10 and (not self._try_lose_replacement(defender, by_creature_attack=False)):
                st.winner = owner.player_id
                st.win_reason = 'EX_WIN'
                st.phase = 'GAME_OVER'
                st.event_log.append(f'★ [{owner.name}] ゴルギーオージャー10枚 EXWIN!')
            return
        if cid == 'ja_red':
            self._open_untap_mana_choice(owner, 4, 'ジャ・レッド攻撃時', ret_phase, st.decision_player)
            return
        if cid == 'jado_redzone':
            self._destroy_opp_lowest_power(owner, defender, '轟く邪道 レッドゾーン(攻撃時)')
            return
        if cid == 'president_golphan':
            self._open_president_golphan_choice(owner, trig.source_card, ['L', 'W', 'N'], ret_phase)
            return
        if cid == 'everlast_v':
            self._open_everlast_shieldize_choice(owner, defender, trig.source_card, ret_phase)
            return
        if cid == 'admiral_alegre':
            atk_stk = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
            if atk_stk is not None and atk_stk.is_hyper_active(owner.turn_count, st.global_turn):
                max_c = len(owner.hand)
                nc_cands = [c for c in owner.hand if c.card_def.card_type != CardType.CREATURE and c.card_def.cost <= max_c and (c.card_def.card_type != CardType.SPELL or self._can_player_cast_spell(owner, spell_cost=c.card_def.cost))]
                if nc_cands:
                    self._open_effect_choice(PendingChoice(effect_id='ADMIRAL_ALEGRE_FREE_PLAY', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt=f'アドミラル・アレグル(ハイパー攻撃時): 手札からコスト{max_c}以下の非クリーチャーを1枚タダで実行しますか？（任意）', candidates=nc_cands, target_instance_ids=[None] * len(nc_cands), candidate_labels=[f'[無料実行] {c.name}（コスト{c.card_def.cost}）' for c in nc_cands], allow_pass=True, pass_label='実行しない', return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={}))
            return
        if cid == 'genesis_golphan':
            self._start_target_opp_creature_choice(defender, dest='shield', source_card_name=trig.source_card.name, reason='創世竜 ゴルファウンデーション(攻撃時)', allow_pass=True, return_phase=ret_phase)
            return
        if stack is not None and get_compiled_spec(stack.top_card.card_def).kuon_geldo_attack_bottom_3:
            self._start_kuon_attack_bottom_3(owner, defender, ret_phase)
            return
        execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, 'ON_ATTACK', source_stack=stack, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player, force_hyper=bool(trig.payload.get('was_hyper', False)))

    def _execute_single_trigger(self, trig: TriggerEvent, ret_phase: str) -> None:
        st = self.state
        owner = st.players[trig.owner_id]
        stack = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
        if trig.trigger_type == 'HAND_TRIGGER':
            hand_trigs = self._find_hand_trigger_candidates(owner)
            if hand_trigs:
                self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_HAND_TRIGGER', choice_kind='SELECT_CARD', source_card_name=hand_trigs[0].name, prompt='手札誘発: バトルゾーンに出すカードを選んでください（任意）', candidates=hand_trigs, target_instance_ids=[None] * len(hand_trigs), candidate_labels=[f'[手札誘発] {c.name}' for c in hand_trigs], allow_pass=True, pass_label='宣言しない', return_phase=ret_phase, meta={'interrupt_type': 'HAND_TRIGGER'}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'SMASH_BURST':
            if stack is not None and stack in owner.battle_zone:
                cd_sb = stack.top_card.card_def
                sp_cost_sb = cd_sb.spell_side_cost if cd_sb.spell_side_cost is not None else cd_sb.cost
                sp_name_sb = cd_sb.spell_side_name or cd_sb.name
                if self._can_player_cast_spell(owner, spell_cost=sp_cost_sb):
                    self._open_effect_choice(PendingChoice(effect_id='SMASH_BURST_OPTIONAL', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'スマッシュ・バースト({stack.top_card.name}): 呪文側《{sp_name_sb}》をコストを支払わずに唱えますか？', candidates=[stack.top_card], target_instance_ids=[stack.instance_id], candidate_labels=[f'[唱える] 《{sp_name_sb}》'], allow_pass=True, pass_label='唱えない', return_phase=ret_phase, return_decision_player=owner.player_id, owner_id=owner.player_id, meta={'smash_burst_stack_id': stack.instance_id}))
                    return True
        elif trig.trigger_type == 'CC_ON_DRAW_OPP_DISCARD':
            opp_p = self.state.players[1 - owner.player_id]
            opp_discard_immune = any((not os.is_sealed and get_compiled_spec(os.top_card.card_def).hand_discard_immune for os in opp_p.battle_zone))
            if opp_p.hand and (not opp_discard_immune):
                thr = int(trig.payload.get('threshold', 3))
                src_name = str(trig.payload.get('source_name') or trig.source_card.name)
                if len(opp_p.hand) == 1:
                    dc = opp_p.hand.pop(0)
                    dc.tapped = False
                    opp_p.graveyard.append(dc)
                    self._on_cards_put_to_grave(opp_p, [dc])
                    self._on_opp_cards_discarded(owner, opp_p, [dc])
                    self.state.event_log.append(f'  -> シビルカウント{thr}({src_name}): ドロー誘発で相手の手札《{dc.name}》を捨てさせた')
                else:
                    self._open_effect_choice(PendingChoice(effect_id='CC_ON_DRAW_OPP_DISCARD', choice_kind='CARD', source_card_name=src_name, prompt=f'シビルカウント{thr}({src_name}): 捨てる自身の手札を1枚選ぶ', candidates=list(opp_p.hand), allow_pass=False, return_phase=ret_phase, return_decision_player=self.state.decision_player, owner_id=opp_p.player_id, meta={'actor_id': owner.player_id, 'threshold': thr, 'source_name': src_name}))
                    return True
        elif trig.trigger_type == 'REDZONE_Z_DRAW':
            if owner.deck:
                self._open_effect_choice(PendingChoice(effect_id='REDZONE_Z_DRAW_OPT', choice_kind='MODE', source_card_name=trig.source_card.name, prompt='熱き邪道 レッドゾーンZ: 相手のシールドが離れた時、カードを1枚引きますか？（任意）', candidates=[trig.source_card], target_instance_ids=[trig.source_stack_id], candidate_labels=['[ドローする] カードを1枚引く'], allow_pass=True, pass_label='ドローしない', return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={}))
        elif trig.trigger_type == 'DEATH_WERMUT_SPACE_CHARGE':
            civs_val = int(trig.payload.get('civs', 0))
            civ_list = [cname for cname, cbit in (('LIGHT', Civ.LIGHT), ('WATER', Civ.WATER), ('DARKNESS', Civ.DARKNESS), ('FIRE', Civ.FIRE)) if bool(civs_val & int(cbit))]
            if civ_list:
                self._advance_death_wermut_sc(owner, st.players[1 - owner.player_id], trig.source_card, civ_list, ret_phase, st.decision_player)
        elif trig.trigger_type == 'TOP_GIJA_DESTROY_MANA':
            if owner.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='TOP_GIJA_DESTROY_MANA', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt='轟速奪取 トップギジャ(破壊時): 自分のマナゾーンから墓地に置くカードを1枚選んでください', candidates=list(owner.mana_zone), target_instance_ids=[None] * len(owner.mana_zone), candidate_labels=[f'[墓地へ] {c.name}（コスト{c.card_def.cost}）' for c in owner.mana_zone], allow_pass=False, return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={}))
        elif trig.trigger_type == 'MEMOTTA_BOUNCE':
            if stack is not None and stack in owner.battle_zone:
                owner.battle_zone.remove(stack)
                owner.cannot_leave_until.pop(stack.instance_id, None)
                self._restore_copied_card(stack)
                for mc in stack.all_cards():
                    mc.tapped = False
                    owner.hand.append(mc)
                st.event_log.append(f'  -> 秘王邪伏 メモッタ効果: 表向きシールドが離れたため《{stack.top_card.name}》を手札に戻した')
        elif trig.trigger_type == 'CC_SHIELD_LEAVE_BREAK':
            opp_p = st.players[1 - owner.player_id]
            if opp_p.shields:
                self._break_shields(owner, opp_p, 1, reason=f'シビルカウント3(《{trig.source_card.name}》)')
        elif trig.trigger_type == 'ON_BREAK_REVIVE_ABYSS':
            max_c = int(trig.payload.get('max_cost') or 0)
            if max_c > 0 and self._can_player_play_creature(owner):
                elig = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and self._is_abyss_card(c.card_def) and (c.card_def.cost <= max_c) and (len(owner.battle_zone) < MAX_BZ_SLOTS or bool(self._find_neo_evo_targets(owner, c.card_def)))]
                if elig:
                    rev = max(elig, key=lambda c: (c.card_def.cost, c.card_def.power))
                    owner.graveyard.remove(rev)
                    rev.tapped = False
                    st.event_log.append(f'  -> {trig.source_card.name}ブレイク時効果: 墓地から《{rev.name}》を蘇生（このターン攻撃可・ターン終了時山札下）')
                    self._deploy_creature_with_neo_choice(owner, rev, from_zone='GRAVE', grant_sa=True, return_to_deck_bottom_eot=True, return_phase=ret_phase, return_decision_player=owner.player_id)
        elif trig.trigger_type == 'DIAS_Z_ATTACK_END':
            cands: list[CardInstance] = [] if self._can_player_play_creature(owner) else []
            if not self._can_player_play_creature(owner):
                return
            labels: list[str] = []
            src_zones: list[str] = []
            for c in owner.graveyard:
                if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5:
                    can_put = bool(self._find_neo_evo_targets(owner, c.card_def)) if c.card_def.is_pure_evolution() else len(owner.battle_zone) < MAX_BZ_SLOTS or bool(self._find_neo_evo_targets(owner, c.card_def))
                    if can_put:
                        cands.append(c)
                        labels.append(f'[墓地から出す] {c.name}（コスト{c.card_def.cost}）')
                        src_zones.append('grave')
            for c in owner.mana_zone:
                if owner.is_mana_face_down(c):
                    continue
                if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5:
                    can_put = bool(self._find_neo_evo_targets(owner, c.card_def)) if c.card_def.is_pure_evolution() else len(owner.battle_zone) < MAX_BZ_SLOTS or bool(self._find_neo_evo_targets(owner, c.card_def))
                    if can_put:
                        cands.append(c)
                        labels.append(f'[マナから出す] {c.name}（コスト{c.card_def.cost}）')
                        src_zones.append('mana')
            if cands:
                self._open_effect_choice(PendingChoice(effect_id='DIAS_Z_REVIVE', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt='ディアスZ攻撃終了時: 墓地またはマナから出すコスト5以下のクリーチャーを1体選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=False, return_phase='ATTACK_DECLARE', meta={'src_zones': src_zones}, owner_id=owner.player_id, return_decision_player=owner.player_id))
        elif trig.trigger_type == 'DAGURA_JAPANIKAN_ATTACK_END':
            if not self._can_player_play_creature(owner):
                return
            mana_cnt = len(owner.mana_zone)
            cands: list[CardInstance] = []
            labels: list[str] = []
            for c in owner.mana_zone:
                if owner.is_mana_face_down(c):
                    continue
                cd = c.card_def
                if cd.card_type == CardType.CREATURE and (not cd.is_pure_evolution()) and (cd.cost < mana_cnt):
                    if len(owner.battle_zone) < MAX_BZ_SLOTS:
                        cands.append(c)
                        labels.append(f'[マナから非進化で出す] {c.name}（コスト{cd.cost}）')
            if cands:
                self._open_effect_choice(PendingChoice(effect_id='DAGURA_JAPANIKAN_MANA_PLAY', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt=f'ダグラジャパニカン攻撃終了時: マナからコスト{mana_cnt - 1}以下の非進化クリーチャーを1体出せます（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=True, pass_label='出さない', return_phase='ATTACK_DECLARE', meta={}, owner_id=owner.player_id, return_decision_player=owner.player_id))
        elif trig.trigger_type == 'ATTACK_END_UNTAP':
            if trig.source_stack_id is not None:
                tgt = owner.find_stack(trig.source_stack_id)
                if tgt is not None and tgt.tapped:
                    if self._set_stack_tapped(owner, tgt, False):
                        st.event_log.append(f'  -> 弐闘路と轟点火の決断(攻撃終了時): 《{tgt.top_card.name}》をアンタップ')
                    else:
                        st.event_log.append(f'  -> 弐闘路と轟点火の決断(攻撃終了時): 《{tgt.top_card.name}》はアンタップ不可のためアンタップされない')
            else:
                tapped_crs = [s for s in owner.battle_zone if s.is_creature and (not s.is_sealed) and s.tapped]
                if tapped_crs:
                    if len(tapped_crs) == 1:
                        self._set_stack_tapped(owner, tapped_crs[0], False)
                        st.event_log.append(f'  -> 弐闘路と轟点火の決断(攻撃終了時): 《{tapped_crs[0].top_card.name}》をアンタップ')
                    else:
                        self._open_effect_choice(PendingChoice(effect_id='ATTACK_END_UNTAP_CHOICE', choice_kind='TARGET_CREATURE', source_card_name=trig.source_card.name, prompt='攻撃終了時アンタップ: アンタップする自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in tapped_crs], target_instance_ids=[s.instance_id for s in tapped_crs], candidate_labels=[f'[アンタップ] {s.top_card.name}' for s in tapped_crs], allow_pass=False, return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'ATTACK_END_UNTAP'}, owner_id=owner.player_id, return_decision_player=owner.player_id))
        elif trig.trigger_type == 'HYPER_SELF_REVIVE':
            if trig.source_card in owner.graveyard:
                self._open_effect_choice(PendingChoice(effect_id='HYPER_SELF_REVIVE_CHOICE', choice_kind='ADD_TO_HAND', source_card_name=trig.source_card.name, prompt=f'ハイパーモード破壊時: 《{trig.source_card.name}》を墓地からタップして出しますか？', candidates=[trig.source_card], target_instance_ids=[None], candidate_labels=[f'[墓地からタップして出す] {trig.source_card.name}'], allow_pass=True, pass_label='出さない', return_phase=ret_phase, meta={}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'DDD_RESOLVE':
            self._resolve_ddd_trigger(owner, trig)
        elif trig.trigger_type == 'REV_CHANGE_RESOLVE':
            self._resolve_rev_change_trigger(owner, trig)
        elif trig.trigger_type == 'ATTACK_CHANCE_RESOLVE':
            sc = trig.source_card
            if sc in owner.hand and self._can_player_cast_spell(owner, spell_cost=sc.card_def.cost):
                owner.hand.remove(sc)
                owner.spells_cast_this_turn += 1
                self.state.event_log.append(f'  -> アタック・チャンス詠唱: 《{sc.name}》')
                self._begin_resolving_spell(owner, sc, spell_spec=get_compiled_spec(sc.card_def))
                self._apply_simple_card_effect(owner, sc, None)
                self._flush_resolving_spells()
        elif trig.trigger_type == 'W03_DESTROY_ATTACKER_END':
            if stack is not None and stack in owner.battle_zone:
                self.state.event_log.append(f'  -> 攻撃の終わり破壊: 《{stack.top_card.name}》')
                self._destroy_stack(owner, stack)
        elif trig.trigger_type == 'W06_FLAME_GRACE_OPP_ATK_SAC':
            opp = st.players[1 - owner.player_id]
            untapped = [s for s in opp.battle_zone if self._is_stack_creature(opp, s) and (not s.tapped)]
            if untapped:
                if len(untapped) == 1:
                    self._destroy_stack(opp, untapped[0])
                else:
                    self._open_effect_choice(PendingChoice(effect_id='W06_FG_OPP_SAC', choice_kind='STACK', source_card_name='邪竜 フレイム＝グレイス', prompt='攻撃時遅延誘発：破壊する自身のアンタップしているクリーチャーを1体選ぶ', candidates=[t.top_card for t in untapped], target_instance_ids=[t.instance_id for t in untapped], allow_pass=False, return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=opp.player_id, meta={}))
        elif trig.trigger_type == 'W03_ON_BREAK_SHIELDIZE':
            if owner.hand and owner.deck:
                cands = [owner.deck[0]] + list(owner.hand)
                labels = ['[山札の上] 山札の上から1枚をシールド化'] + [f'[手札] {c.name}をシールド化' for c in owner.hand]
                self._open_effect_choice(PendingChoice(effect_id='W03_ON_BREAK_SHIELDIZE_PICK', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt='ブレイク時シールド化: 手札または山札の上からシールド化するカードを選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=False, return_phase=self.state.phase if self.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'ATTACK_DECLARE', return_decision_player=owner.player_id, owner_id=owner.player_id, meta={'has_deck_top': True}))
            elif owner.deck:
                c = owner.deck.pop(0)
                c.tapped = False
                self._add_shield_card(owner, c)
                self.state.event_log.append('  -> ブレイク時シールド化: 山札の上から1枚をシールド化')
            elif owner.hand:
                cands = list(owner.hand)
                self._open_effect_choice(PendingChoice(effect_id='W03_ON_BREAK_SHIELDIZE_PICK', choice_kind='SELECT_CARD', source_card_name=trig.source_card.name, prompt='ブレイク時シールド化: 手札からシールド化するカードを選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[手札] {c.name}をシールド化' for c in cands], allow_pass=False, return_phase=self.state.phase if self.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'ATTACK_DECLARE', return_decision_player=owner.player_id, owner_id=owner.player_id, meta={'has_deck_top': False}))
        elif trig.trigger_type == 'SSX_EXEC_NONCREATURE_4':
            can_spell = self._can_player_cast_spell(owner)
            cands: list[CardInstance] = []
            labels: list[str] = []
            exec_modes: list[str] = []
            for c in owner.hand:
                cd = c.card_def
                if cd.card_type != CardType.CREATURE and cd.cost <= 4:
                    if cd.card_type == CardType.SPELL:
                        if can_spell:
                            cands.append(c)
                            labels.append(f'[無料詠唱] {c.name}（コスト{cd.cost}）')
                            exec_modes.append('SPELL')
                    elif len(owner.battle_zone) < MAX_BZ_SLOTS:
                        cands.append(c)
                        labels.append(f'[無料実行] {c.name}（コスト{cd.cost}）')
                        exec_modes.append('PERMANENT')
                elif cd.card_type == CardType.CREATURE and cd.spell_side_cost is not None and (cd.spell_side_cost <= 4) and can_spell:
                    cands.append(c)
                    labels.append(f'[呪文側無料詠唱] {cd.spell_side_name or c.name}（コスト{cd.spell_side_cost}）')
                    exec_modes.append('TWINPACT_SPELL')
            if cands:
                self._open_effect_choice(PendingChoice(effect_id='SSX_EXEC_NONCREATURE_4', choice_kind='SELECT_CARD', source_card_name='グレートブルーの海幻(超魂X)', prompt='超魂X(グレートブルーの海幻): コスト4以下のクリーチャーではないカードを1枚手札から無料実行（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=True, pass_label='実行しない', return_phase=ret_phase, meta={'exec_modes': exec_modes}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'SSX_GRAVE_RETURN_ON_ATTACK':
            if owner.graveyard:
                cands = list(owner.graveyard)
                self._open_effect_choice(PendingChoice(effect_id='SSX_GRAVE_RETURN', choice_kind='SELECT_CARD', source_card_name='邪心タル悪魔神ノ禍魂(超魂X)', prompt='超魂X(邪心タル悪魔神ノ禍魂): 墓地から手札に戻すカードを1枚選ぶ（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[墓地回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='戻さない', return_phase=ret_phase, meta={}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'HYDRO_BISMARCK_OPP_ATTACK':
            b_stk = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
            if b_stk is not None and b_stk in owner.battle_zone and (not b_stk.is_sealed) and (b_stk.used_once_per_turn.get('hydro_bismarck', -1) != st.global_turn) and owner.deck:
                b_stk.used_once_per_turn['hydro_bismarck'] = st.global_turn
                self._open_effect_choice(PendingChoice(effect_id='HYDRO_BISMARCK_PEEK_CHOICE', choice_kind='MODE', source_card_name=trig.source_card.name, prompt='～西方より来る激流の竜騎公～: 自分の山札の上から1枚を見ますか？（任意）', candidates=[trig.source_card], target_instance_ids=[None], candidate_labels=['[見る] 山札の上から1枚を見る'], allow_pass=True, pass_label='見ない', return_phase=ret_phase, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'CANZONE_ON_DESTROY':
            under_uids = list(trig.payload.get('under_uids') or [])
            if under_uids:
                self._open_canzone_on_destroy_choice(owner, trig.source_card, under_uids, return_phase=ret_phase)
        elif trig.trigger_type == 'DRACHE_TUCK_TAMASEED':
            tama_stk = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
            if tama_stk is not None and tama_stk in owner.battle_zone:
                evo_hosts = [s for s in owner.battle_zone if s is not tama_stk and (not s.is_sealed) and s.is_creature and (s.is_evolution or s.top_card.card_def.is_neo or s.top_card.card_def.is_g_neo)]
                if evo_hosts:
                    self._open_effect_choice(PendingChoice(effect_id='DRACHE_TUCK_TAMASEED', choice_kind='TARGET_CREATURE', source_card_name="創世竜 Drache der'Zen", prompt=f"創世竜 Drache der'Zen: 《{tama_stk.top_card.name}》を下に置くNEO/進化クリーチャーを選ぶ", candidates=[s.top_card for s in evo_hosts], target_instance_ids=[s.instance_id for s in evo_hosts], candidate_labels=[f'[下に置く] {s.top_card.name}（枚数:{s.total_cards}）' for s in evo_hosts], allow_pass=True, pass_label='下に置かない', return_phase=ret_phase, meta={'tamaseed_stack_id': tama_stk.instance_id}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'ON_ATTACK':
            self._resolve_on_attack_trigger(owner, trig, ret_phase)
        elif trig.trigger_type == 'ON_ALLY_ATTACK_MANA':
            _fn = get_trigger_handler(trig.source_card.card_id, 'ON_ALLY_ATTACK_MANA')
            if _fn is not None:
                _ctx = {'return_phase': ret_phase, 'return_decision_player': st.decision_player, 'allow_interactive': True, **dict(trig.payload)}
                _fn(self, owner, trig.source_card, None, _ctx)
        elif trig.trigger_type == 'KIRIFUDASH_DM001':
            hc = trig.source_card
            if hc in owner.hand and owner.broke_shield_this_attack and self._can_pay_mana(owner, 5, Civ.WATER | Civ.DARKNESS | Civ.FIRE):
                self._open_effect_choice(PendingChoice(effect_id='W06_DM001_KD', choice_kind='MODE', source_card_name=hc.name, prompt='勝敵逆夢王 モウジャキンガ: キリフダッシュ[水/闇/火(5)]で召喚しますか？（任意）', candidates=[hc, hc], target_instance_ids=[None, None], candidate_labels=['キリフダッシュで召喚する', 'しない'], allow_pass=False, return_phase=ret_phase, meta={'card_uid': hc.uid}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'ON_ATTACK_YAMATA':
            atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else trig.payload.get('attacker_id', -1)
            if True:
                st.pending_effect = 'YAMATA_SNAKE_ATTACK'
                st.pending_effect_ctx = {'attacker_id': int(atk_id), 'yamata_stack_id': trig.source_stack_id, 'remaining_yamata': 0}
                if trig.payload.get('target_id') is not None:
                    st.pending_effect_ctx['target_id'] = trig.payload['target_id']
                st.return_phase = ret_phase
                st.phase = 'RESOLVE_CHOICE'
                st.event_log.append('  -> 堕チシ八叉ノ蛇神(攻撃時)解決: ハンデス or 1ブレイクを選択')
        elif trig.trigger_type == 'ON_PLAY':
            if any((k in trig.payload for k in ('used_bad', 'used_alt_cost', 'buzzrender_count'))) and get_trigger_handler(trig.source_card.card_id, 'ON_PLAY') is not None:
                p_ctx = dict(trig.payload)
                p_ctx.setdefault('allow_interactive', True)
                p_ctx.setdefault('return_phase', ret_phase)
                p_ctx.setdefault('return_decision_player', st.decision_player)
                dispatch_trigger_handler(self, owner.player_id, trig.source_card.card_def, 'ON_PLAY', stack, trig.source_card, ctx=p_ctx)
            else:
                allow_fr = bool(trig.payload.get('allow_final_revolution', False))
                from_ddd = bool(trig.payload.get('from_ddd', False))
                self._apply_simple_card_effect(owner, trig.source_card, stack, allow_final_revolution=allow_fr, from_ddd=from_ddd, force_hyper=bool(trig.payload.get('was_hyper', False)))
        elif trig.trigger_type == 'SPELL_RESOLVE':
            eff_card = trig.source_card
            if trig.payload.get('as_spell_side'):
                cd = eff_card.card_def
                sp_view = CardDef(card_id=cd.card_id, numeric_id=cd.numeric_id, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, civs=cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs, cost=cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost, text=cd.spell_side_text or cd.text)
                eff_card = CardInstance(uid=eff_card.uid, card_def=sp_view, tapped=False)
            if trig.source_card.uid not in st.resolving_spell_meta:
                self._begin_resolving_spell(owner, trig.source_card, dest=trig.payload.get('resolving_dest'), spell_spec=get_compiled_spec(eff_card.card_def))
            self._apply_simple_card_effect(owner, eff_card, None)
            self._flush_resolving_spells()
        elif trig.trigger_type == 'ST_PLUS_RESOLVE':
            execute_st_plus_actions(self, owner.player_id, trig.source_card.card_def, source_stack=stack, return_phase=st.phase, return_decision_player=owner.player_id)
        elif trig.trigger_type == 'ON_DESTROY':
            execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, 'ON_DESTROY', source_stack=None, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player, force_hyper=bool(trig.payload.get('was_hyper', False)))
        elif trig.trigger_type == 'ON_TURN_END' and canonical_card_id(trig.source_card.card_id) in ('ja_gantei', 'dm25rp1_s06'):
            if stack is not None and stack in owner.battle_zone and (not stack.is_sealed) and stack.tapped:
                other_creatures = [s for s in owner.battle_zone if s is not stack and self._is_stack_creature(owner, s) and (not s.is_sealed)]
                if other_creatures:
                    self._open_effect_choice(PendingChoice(effect_id='JA_GANTEI_EOT_BOUNCE', choice_kind='TARGET_CREATURE', source_card_name=trig.source_card.name, prompt='～邪眼帝～終了時: 手札に戻す自分の他のクリーチャーを1体選んでください（任意・戻らなくても同名を参照して出せます）', candidates=[s.top_card for s in other_creatures], target_instance_ids=[s.instance_id for s in other_creatures], candidate_labels=[f'[手札に戻す] {s.top_card.name}（P:{self._stack_effective_power(owner, s)}）' for s in other_creatures], allow_pass=True, pass_label='戻さない', return_phase=ret_phase, meta={'source_stack_id': stack.instance_id}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'ON_OPP_DISCARD':
            opp = st.players[1 - owner.player_id]
            disc_uid = trig.payload.get('discarded_uid')
            disc_card = next((c for c in opp.graveyard if c.uid == disc_uid), None) if disc_uid is not None else None
            is_tp_spell = bool(disc_card is not None and disc_card.card_def.card_type != CardType.SPELL and disc_card.card_def.spell_side_text)
            disc_sp_cost = (disc_card.card_def.spell_side_cost if disc_card.card_def.spell_side_cost is not None else disc_card.card_def.cost) if disc_card is not None and is_tp_spell else disc_card.card_def.cost if disc_card is not None else 0
            if canonical_card_id(trig.source_card.card_id) == 'saga_in_zenaku' and disc_card is not None and (disc_card.card_def.card_type == CardType.SPELL or is_tp_spell) and self._can_player_cast_spell(owner, spell_cost=disc_sp_cost):
                sp_disp = disc_card.card_def.spell_side_name or disc_card.name if is_tp_spell else disc_card.name
                self._open_effect_choice(PendingChoice(effect_id='SAGA_IN_ZENAKU_CAST_OPP_SPELL', choice_kind='MODE', source_card_name=trig.source_card.name, prompt=f'～世紀末の善悪～: 相手が捨てた呪文《{sp_disp}》をコストを支払わずに唱えますか？（任意）', candidates=[disc_card], target_instance_ids=[None], candidate_labels=[f'[タダで唱える] 《{sp_disp}》'], allow_pass=True, pass_label='唱えない', return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={'disc_uid': disc_card.uid, 'opp_id': opp.player_id, 'is_twinpact_spell': is_tp_spell}))
            else:
                execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, 'ON_OPP_DISCARD', source_stack=stack, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player, force_hyper=bool(trig.payload.get('was_hyper', False)))
        elif trig.trigger_type == 'GALAXHIELD_TURN_START':
            sh_uid = trig.payload.get('shield_uid')
            sh_idx = next((idx for idx, c in enumerate(owner.shields) if c.uid == sh_uid), None)
            sh_card = owner.shields[sh_idx] if sh_idx is not None else None
            if sh_idx is not None and sh_card is not None and (sh_card.uid in owner.face_up_shield_uids) and self._can_player_play_creature(owner, card_cost=sh_card.card_def.cost, from_zone='SHIELD') and (len(owner.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(owner, sh_card.card_def)):
                popped = self._pop_shield_card(owner, sh_idx, to_hand=False)
                if popped is not None:
                    st.event_log.append(f'[{owner.name}] ギャラクシールド発動(CR 702.142): 表向きシールド《{popped.name}》をコストを支払わず召喚')
                    self._deploy_creature_with_neo_choice(owner, popped, from_zone='SHIELD', paid_mana=False, return_phase=ret_phase, return_decision_player=st.decision_player, log_prefix='ギャラクシールド')
        elif trig.trigger_type == 'W03_DODONGA_SST_BURN':
            tgt_pid = int(trig.payload.get('target_owner_id', 1 - owner.player_id))
            tgt_pl = st.players[tgt_pid]
            if tgt_pl.shields:
                self._open_effect_choice(PendingChoice(effect_id='W03_DODONGA_SST_BURN', choice_kind='SELECT_CARD', source_card_name='ドドンガ轟キャイエス', prompt='ドドンガ轟キャイエス(SST): 墓地に置く相手のシールドを1つ選んでください（任意）', candidates=list(tgt_pl.shields), target_instance_ids=[None] * len(tgt_pl.shields), candidate_labels=[f'[墓地へ] 相手シールド#{i + 1}' for i in range(len(tgt_pl.shields))], allow_pass=True, pass_label='置かない（スキップ）', return_phase=ret_phase, return_decision_player=st.decision_player, owner_id=owner.player_id, meta={'target_owner_id': tgt_pid}))
        elif trig.trigger_type in ('ON_ATTACK_END', 'ON_TURN_START', 'ON_OPP_TURN_START', 'ON_TURN_END', 'ON_OPP_TURN_END', 'ON_SELF_BZ_TO_GRAVE', 'ON_BZ_TO_GRAVE', 'ON_TAP', 'ON_UNTAP', 'ON_BLOCK', 'ON_BREAK', 'ON_OPP_ATTACK', 'ON_OPP_BLOCK', 'ON_SHIELD_LEAVE', 'ON_OPP_PLAY', 'ON_OPP_FREE_PLAY', 'ON_OPP_NON_SUMMON_PLAY', 'ON_OPP_NON_HAND_PLAY', 'ON_OPP_OVER_MANA_PLAY', 'ON_OPP_DESTROY', 'ON_BATTLE_WIN', 'ON_SHIELD_ADD', 'ON_GRAVE_PUT', 'ON_ALLY_DESTROY', 'ON_UNDER_LEAVE', 'ON_CAST_SPELL', 'ON_OPP_DISCARD', 'ON_MANA_PUT', 'ON_TARGETED', 'ON_GRAVE_LEAVE', 'ON_BLOCKED', 'ON_OPP_SHIELD_LEAVE', 'ON_SELF_DISCARD', 'ON_DRAW', 'ON_MILL', 'ON_LEAVE', 'ON_OTHER_LEAVE', 'ON_BATTLE', 'ON_EVOLVE', 'ON_ALLY_PLAY', 'ON_MANA_SUMMON', 'ON_ANY_PLAY', 'ON_ANY_DESTROY', 'ON_OPP_TAP', 'ON_ALLY_ATTACK', 'ON_BEFORE_BREAK', 'REV_ZERO_TRIGGER'):
            _trig_ctx = dict(trig.payload)
            _trig_ctx.setdefault('return_phase', ret_phase)
            _trig_ctx.setdefault('return_decision_player', st.decision_player)
            _handled_plugin = dispatch_trigger_handler(self, owner.player_id, trig.source_card.card_def, trig.trigger_type, stack, trig.source_card, ctx=_trig_ctx)
            if stack is not None and (not self._has_active_choice_or_game_over()):
                for _uc in list(stack.under_cards):
                    if get_trigger_handler(_uc.card_id, trig.trigger_type) is not None:
                        if dispatch_trigger_handler(self, owner.player_id, _uc.card_def, trig.trigger_type, stack, _uc, ctx=_trig_ctx):
                            _handled_plugin = True
                            if self._has_active_choice_or_game_over():
                                break
            if not _handled_plugin and (not self._has_active_choice_or_game_over()):
                if trig.trigger_type == 'ON_GRAVE_LEAVE' and trig.payload.get('grave_owner_id') is not None and (trig.payload.get('grave_owner_id') != owner.player_id) and ('相手の墓地' not in (trig.source_card.card_def.text or '')) and ('いずれかの墓地' not in (trig.source_card.card_def.text or '')):
                    return
                execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, trig.trigger_type, source_stack=stack, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player, force_hyper=bool(trig.payload.get('was_hyper', False)))

    def _drain_pending_triggers(self, *, ap_only: bool=False, spells_only: bool=False) -> bool:
        st = self.state
        while (any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)) if spells_only else st.pending_triggers or (not ap_only and st.pending_slayer_destroys)) and st.phase != 'GAME_OVER':
            if spells_only:
                sp_ap = [i for i, t in enumerate(st.pending_triggers) if t.trigger_type == 'SPELL_RESOLVE' and t.owner_id == st.turn_player]
                sp_all = sp_ap if sp_ap else [i for i, t in enumerate(st.pending_triggers) if t.trigger_type == 'SPELL_RESOLVE']
                if not sp_all:
                    return False
                ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
                trig = st.pending_triggers.pop(sp_all[0])
                self._execute_single_trigger(trig, ret_phase=ret_phase)
                self._check_state_based_actions()
                if st.phase == 'GAME_OVER' or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or (st.phase == 'RESOLVE_CHOICE' and st.pending_effect is not None):
                    return True
                continue
            if not st.pending_triggers and st.pending_slayer_destroys and (not ap_only):
                slayers = list(st.pending_slayer_destroys)
                st.pending_slayer_destroys.clear()
                for v_pid, v_iid, slayer_src_name in slayers:
                    v_player = st.players[v_pid]
                    v_stack = v_player.find_stack(v_iid)
                    if v_stack is not None:
                        st.event_log.append(f'  -> スレイヤー(QA 40380): 《{slayer_src_name}》のスレイヤーで《{v_stack.top_card.name}》を破壊')
                        self._destroy_stack(v_player, v_stack, defer_triggers=True)
                self._check_state_based_actions()
                if st.phase == 'GAME_OVER':
                    return True
                continue
            ap_indices = [i for i, t in enumerate(st.pending_triggers) if t.owner_id == st.turn_player]
            if ap_indices:
                active_owner_id = st.turn_player
                owner_indices = ap_indices
            elif ap_only:
                return False
            else:
                active_owner_id = 1 - st.turn_player
                owner_indices = [i for i, t in enumerate(st.pending_triggers) if t.owner_id == active_owner_id]
                if not owner_indices:
                    return False
            ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
            spell_indices = [i for i in owner_indices if st.pending_triggers[i].trigger_type == 'SPELL_RESOLVE']
            if spell_indices:
                trig = st.pending_triggers.pop(spell_indices[0])
                self._execute_single_trigger(trig, ret_phase=ret_phase)
                self._check_state_based_actions()
                if st.phase == 'GAME_OVER' or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or (st.phase == 'RESOLVE_CHOICE' and st.pending_effect is not None):
                    return True
                continue
            if len(owner_indices) >= 2:
                chosen_trigs = [st.pending_triggers[i] for i in owner_indices]
                self._open_effect_choice(PendingChoice(effect_id='SELECT_TRIGGER_ORDER', choice_kind='SELECT_CARD', source_card_name=chosen_trigs[0].source_card.name, prompt='待機中の誘発効果: 先に解決する効果を選んでください', candidates=[t.source_card for t in chosen_trigs], target_instance_ids=[t.source_stack_id for t in chosen_trigs], candidate_labels=[self._format_trigger_label(t) for t in chosen_trigs], allow_pass=False, return_phase=ret_phase, meta={'interrupt_type': 'TRIGGER_ORDER', 'trigger_ids': [t.trigger_id for t in chosen_trigs]}, owner_id=active_owner_id, return_decision_player=st.decision_player))
                return True
            trig = st.pending_triggers.pop(owner_indices[0])
            self._execute_single_trigger(trig, ret_phase=ret_phase)
            self._check_state_based_actions()
            if st.phase == 'GAME_OVER' or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or (st.phase == 'RESOLVE_CHOICE' and st.pending_effect is not None):
                return True
        return st.phase == 'GAME_OVER'

    def _has_active_choice_or_game_over(self) -> bool:
        st = self.state
        return st.phase == 'GAME_OVER' or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or (st.phase == 'RESOLVE_CHOICE' and st.pending_effect is not None)

    def _sanitize_return_phase(self, phase: str | None, *, fallback: str='MAIN') -> str:
        if phase and phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'INIT'):
            return phase
        st = self.state
        if st.return_phase and st.return_phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'INIT'):
            return st.return_phase
        return fallback

    def _open_effect_choice(self, pc: PendingChoice) -> None:
        st = self.state
        if pc.effect_id != 'SELECT_MANA_PAYMENT' and len(pc.candidates) > 20:
            pc.candidates = pc.candidates[:20]
            if len(pc.target_instance_ids) > 20:
                pc.target_instance_ids = pc.target_instance_ids[:20]
            if len(pc.candidate_labels) > 20:
                pc.candidate_labels = pc.candidate_labels[:20]
            for list_key in ('dests', 'item_kinds', 'src_zones', 'avail_mode_indices', 'trigger_ids', 'ddd_src_zones'):
                if isinstance(pc.meta.get(list_key), list) and len(pc.meta[list_key]) > 20:
                    pc.meta[list_key] = pc.meta[list_key][:20]
        pc.return_phase = self._sanitize_return_phase(pc.return_phase)
        if pc.return_decision_player is None:
            pc.return_decision_player = st.decision_player
        if pc.owner_id is None:
            pc.owner_id = st.decision_player
        if not pc.meta.get('_opp_choice_stolen') and pc.target_instance_ids and any((tid is not None and any((pl.find_stack(int(tid)) is not None and pl.find_stack(int(tid)).is_creature for pl in st.players)) for tid in pc.target_instance_ids)):
            stealer = st.players[1 - pc.owner_id]
            if any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).opp_choice_steal for s in stealer.battle_zone)) or any((c.card_def.card_type == CardType.CASTLE and c.uid in stealer.face_up_shield_uids and get_compiled_spec(c.card_def).opp_choice_steal for c in stealer.shields)):
                pc.meta['_opp_choice_stolen'] = True
                pc.meta['_original_owner_id'] = pc.owner_id
                pc.owner_id = stealer.player_id
        st.decision_player = pc.owner_id
        st.pending_choice = pc
        st.phase = 'EFFECT_CHOICE'

    def _finish_effect_choice(self, pc: PendingChoice) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
        st.phase = self._sanitize_return_phase(pc.return_phase)
        self._check_state_based_actions()
        if st.phase == 'GAME_OVER':
            return
        _tie_destroys = getattr(st, '_pending_battle_tie_destroys', None)
        if _tie_destroys:
            while _tie_destroys:
                _t_pid, _t_iid = _tie_destroys.pop(0)
                _t_owner = st.players[_t_pid]
                _t_stk = _t_owner.find_stack(_t_iid)
                if _t_stk is not None and _t_stk in _t_owner.battle_zone:
                    self._destroy_stack(_t_owner, _t_stk, defer_triggers=True)
                    if self._has_active_choice_or_game_over():
                        return
        if pc.meta.get('resume_stage') not in ('RESUME_DSL_ACTIONS', 'RESUME_MODE_SELECT'):
            self._flush_resolving_spells()
        cont_keys = ('resume_attack', 'resume_stage', 'attacker_id', 'target_id', 'blocker_id', 'resume_end_turn', 'resume_eot_stage', 'pp_p_remaining', 'remaining_yamata', 'remaining_broken', 'after_shield_break_cont', 'prev_post_cont')
        local_cont = {k: pc.meta.get(k) for k in cont_keys if pc.meta.get(k) is not None}
        if st.shield_break_stack:
            if local_cont.get('resume_stage') in ('RESUME_DSL_ACTIONS', 'RESUME_MODE_SELECT'):
                self._run_continuation(local_cont)
                return
            if any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)):
                if self._drain_pending_triggers(spells_only=True):
                    return
            if st.post_triggers_continuation is not None and st.post_triggers_continuation.get('resume_stage') in ('RESUME_DSL_ACTIONS', 'RESUME_MODE_SELECT'):
                mid_cont = st.post_triggers_continuation
                st.post_triggers_continuation = None
                self._run_continuation(mid_cont)
                return
            self._resume_shield_break_stack()
            return
        if st.pending_triggers or st.pending_slayer_destroys:
            if local_cont and st.post_triggers_continuation is None:
                st.post_triggers_continuation = local_cont
            ap_only_flag = bool(st.post_triggers_continuation and st.post_triggers_continuation.get('ap_only_triggers'))
            if self._drain_pending_triggers(ap_only=ap_only_flag):
                return
        if local_cont:
            cont = local_cont
            if st.post_triggers_continuation == local_cont:
                st.post_triggers_continuation = None
        elif st.post_triggers_continuation is not None:
            cont = st.post_triggers_continuation
            st.post_triggers_continuation = None
        else:
            return
        self._run_continuation(cont)

    def _run_continuation(self, cont: dict[str, Any]) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        eot_stage = cont.get('resume_eot_stage')
        if eot_stage:
            self._advance_end_turn(str(eot_stage), pp_p_remaining=int(cont.get('pp_p_remaining') or 0))
            return
        if cont.get('resume_end_turn'):
            self._finalize_end_turn()
            return
        stage = cont.get('resume_stage')
        if not stage and cont.get('resume_attack'):
            stage = 'AFTER_ATTACK_TRIGGERS'
        if not stage:
            return
        if stage == 'TURN_START_DRAW':
            nxt = st.players[st.turn_player]
            self._draw(nxt, 1, from_draw_step=True)
            if st.phase not in ('GAME_OVER', 'EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                st.phase = 'MANA_CHARGE'
                st.decision_player = st.turn_player
                if st.pending_triggers:
                    self._drain_pending_triggers()
            return
        if stage == 'RESUME_MODE_SELECT':
            from src.battle.effect_executor import _open_next_mode_choice
            owner = st.players[int(cont['mode_owner_id'])]
            src_sid = cont.get('mode_source_stack_id')
            src_stk = owner.find_stack(int(src_sid)) if src_sid is not None else None
            opened = _open_next_mode_choice(self, owner, source_name=str(cont['mode_source_name']), source_card=cont.get('mode_source_card'), source_stack=src_stk, mode_ctx=cont['mode_ctx'], return_phase=str(cont['mode_return_phase']), return_decision_player=cont.get('mode_return_decision_player'), resume_attack_ctx=cont.get('resume_attack_ctx'))
            if not opened and st.post_triggers_continuation:
                nxt_cont = st.post_triggers_continuation
                st.post_triggers_continuation = None
                self._run_continuation(nxt_cont)
            return
        if stage == 'RESUME_DSL_ACTIONS':
            from src.battle.effect_executor import _execute_action_list
            owner = st.players[int(cont['dsl_owner_id'])]
            src_sid = cont.get('dsl_source_stack_id')
            src_stk = owner.find_stack(int(src_sid)) if src_sid is not None else None
            opened = _execute_action_list(self, owner, str(cont['dsl_source_name']), list(cont.get('dsl_actions') or []), src_stk, source_card=cont.get('dsl_source_card'), allow_interactive=True, return_phase=str(cont['dsl_return_phase']), return_decision_player=cont.get('dsl_return_decision_player'), resume_attack_ctx=cont.get('dsl_resume_attack_ctx'), prev_succeeded=bool(cont.get('dsl_prev_succeeded', True)), mode_ctx=cont.get('dsl_mode_ctx'))
            if not opened:
                if st.shield_break_stack:
                    self._resume_shield_break_stack()
                elif st.post_triggers_continuation:
                    nxt_cont = st.post_triggers_continuation
                    st.post_triggers_continuation = None
                    self._run_continuation(nxt_cont)
            return
        if stage == 'CONTINUE_SHIELD_BREAK':
            if st.shield_break_stack:
                self._resume_shield_break_stack()
                return
            def_id = int(cont.get('defender_id', 1 - st.turn_player))
            defender = st.players[def_id]
            rem_broken = list(cont.get('remaining_broken') or [])
            after_cont = dict(cont.get('after_shield_break_cont') or {})
            if rem_broken:
                st.shield_break_stack.append({'defender_id': defender.player_id, 'remaining_broken': rem_broken, 'return_phase': self._sanitize_return_phase(st.phase), 'return_decision_player': st.turn_player, 'after_cont': after_cont})
                self._resume_shield_break_stack()
                return
            prev_post = after_cont.get('prev_post_cont')
            ap_only_flag = bool(prev_post and prev_post.get('ap_only_triggers') or after_cont.get('ap_only_triggers'))
            if st.pending_triggers:
                st.post_triggers_continuation = after_cont if after_cont else prev_post
                if self._drain_pending_triggers(ap_only=ap_only_flag):
                    return
                st.post_triggers_continuation = None
            self._run_continuation(after_cont)
            return
        attacker_player = st.players[st.turn_player]
        defender = st.players[1 - st.turn_player]
        attacker = attacker_player.find_stack(int(cont.get('attacker_id') or -1))
        target_id = cont.get('target_id')
        st.decision_player = st.turn_player
        st.phase = 'ATTACK_DECLARE'
        if stage == 'AFTER_AP_ATTACK_TRIGGERS':
            self._after_ap_attack_triggers(attacker_player, defender, int(cont.get('attacker_id') or -1), target_id)
            return
        if stage == 'AFTER_YAMATA_BREAK':
            prev_post = cont.get('prev_post_cont')
            if prev_post is not None and st.post_triggers_continuation is None:
                st.post_triggers_continuation = dict(prev_post)
            rem_yamata = int(cont.get('remaining_yamata') or 0)
            if rem_yamata > 0:
                st.pending_effect = 'YAMATA_SNAKE_ATTACK'
                st.pending_effect_ctx = {'attacker_id': int(cont.get('attacker_id') or -1), 'remaining_yamata': rem_yamata - 1}
                if target_id is not None:
                    st.pending_effect_ctx['target_id'] = target_id
                st.return_phase = 'ATTACK_DECLARE'
                st.phase = 'RESOLVE_CHOICE'
                return
            ap_only_flag = bool(st.post_triggers_continuation and st.post_triggers_continuation.get('ap_only_triggers'))
            if st.pending_triggers and self._drain_pending_triggers(ap_only=ap_only_flag):
                return
            if st.post_triggers_continuation is not None:
                nxt_c = st.post_triggers_continuation
                st.post_triggers_continuation = None
                self._run_continuation(nxt_c)
                return
            if attacker is not None:
                self._after_ap_attack_triggers(attacker_player, defender, attacker.instance_id, target_id)
            return
        if stage == 'AFTER_ATTACK_TRIGGERS':
            self._after_ap_attack_triggers(attacker_player, defender, int(cont.get('attacker_id') or -1), target_id)
            return
        if stage == 'AFTER_NS_PRE_BLOCK':
            if st.pending_triggers:
                st.post_triggers_continuation = {'resume_stage': 'AFTER_NAP_ATTACK_TRIGGERS', 'attacker_id': int(cont.get('attacker_id') or -1), 'target_id': target_id}
                if self._drain_pending_triggers():
                    return
                st.post_triggers_continuation = None
            cur_atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else int(cont.get('attacker_id') or -1)
            cur_atk = attacker_player.find_stack(cur_atk_id)
            target_gone = target_id is not None and defender.find_stack(target_id) is None
            if cur_atk is not None and (not target_gone):
                self._step_block_or_unblocked(attacker_player, defender, cur_atk, target_id)
            return
        if stage == 'AFTER_NAP_ATTACK_TRIGGERS':
            cur_atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else int(cont.get('attacker_id') or -1)
            cur_atk = attacker_player.find_stack(cur_atk_id)
            target_gone = target_id is not None and defender.find_stack(target_id) is None
            if cur_atk is not None and (not target_gone):
                self._step_block_or_unblocked(attacker_player, defender, cur_atk, target_id)
            return
        if stage == 'AFTER_NS_BLOCKED':
            blocker = defender.find_stack(int(cont.get('blocker_id') or -1))
            if attacker is not None and blocker is not None:
                paused = self._resolve_creature_battle(attacker_player, attacker, defender, blocker)
                if paused:
                    st.post_triggers_continuation = {'resume_stage': 'AFTER_BATTLE', 'attacker_id': attacker.instance_id}
                    return
            if attacker is not None:
                self._resolve_attack_end(attacker_player, attacker)
            return
        if stage in ('AFTER_BATTLE', 'AFTER_SHIELD_BREAK'):
            self._resolve_attack_end(attacker_player, attacker)
            return

    def _advance_death_wermut_sc(self, owner: PlayerZoneState, opp: PlayerZoneState, src_card: CardInstance, civs: list[str], ret_phase: str, ret_dp: int) -> bool:
        rem = list(civs)
        while rem:
            c = rem.pop(0)
            if c == 'LIGHT':
                if owner.deck:
                    self._open_effect_choice(PendingChoice(effect_id='DEATH_WERMUT_SC_LIGHT', choice_kind='MODE', source_card_name=src_card.name, prompt=f'スペース・チャージ光({src_card.name}): 山札の上から1枚をシールド化しますか？（任意）', candidates=[src_card], target_instance_ids=[None], candidate_labels=['[シールド化] 山札の上から1枚をシールドゾーンに置く'], allow_pass=True, pass_label='シールド化しない', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'remaining_civs': rem, 'src_card': src_card, 'sc_owner_id': owner.player_id}))
                    return True
            elif c == 'WATER':
                opp_cr = [os for os in opp.battle_zone if os.is_creature and (not os.is_sealed) and (not self._is_untargetable(opp, os))]
                if opp_cr:
                    self._open_effect_choice(PendingChoice(effect_id='DEATH_WERMUT_SC_WATER', choice_kind='TARGET_CREATURE', source_card_name=src_card.name, prompt=f'スペース・チャージ水({src_card.name}): 相手クリーチャーを1体手札に戻しますか？（任意）', candidates=[os.top_card for os in opp_cr], target_instance_ids=[os.instance_id for os in opp_cr], candidate_labels=[f'[手札に戻す] {os.top_card.name}' for os in opp_cr], allow_pass=True, pass_label='戻さない', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'remaining_civs': rem, 'src_card': src_card, 'sc_owner_id': owner.player_id}))
                    return True
            elif c == 'DARKNESS':
                if opp.hand:
                    self._open_effect_choice(PendingChoice(effect_id='DEATH_WERMUT_SC_DARKNESS_OPT', choice_kind='MODE', source_card_name=src_card.name, prompt=f'スペース・チャージ闇({src_card.name}): 相手に手札を1枚選ばせて捨てさせますか？（任意）', candidates=[src_card], target_instance_ids=[None], candidate_labels=['[ハンデス] 相手に手札を1枚捨てさせる'], allow_pass=True, pass_label='使わない', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'remaining_civs': rem, 'src_card': src_card, 'sc_owner_id': owner.player_id}))
                    return True
            elif c == 'FIRE':
                my_cr = [ms for ms in owner.battle_zone if ms.is_creature and (not ms.is_sealed)]
                if my_cr:
                    self._open_effect_choice(PendingChoice(effect_id='DEATH_WERMUT_SC_FIRE', choice_kind='TARGET_CREATURE', source_card_name=src_card.name, prompt=f'スペース・チャージ火({src_card.name}): パワーを+6000する自分のクリーチャーを1体選びますか？（任意）', candidates=[ms.top_card for ms in my_cr], target_instance_ids=[ms.instance_id for ms in my_cr], candidate_labels=[f'[パワー+6000] {ms.top_card.name}' for ms in my_cr], allow_pass=True, pass_label='パワー+6000しない', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'remaining_civs': rem, 'src_card': src_card, 'sc_owner_id': owner.player_id}))
                    return True
        return False

    def _start_kuon_attack_bottom_3(self, owner: PlayerZoneState, defender: PlayerZoneState, ret_phase: str) -> None:
        opp_bz = [s for s in defender.battle_zone if not s.is_sealed and (not self._is_untargetable(defender, s))]
        if opp_bz:
            self._open_effect_choice(PendingChoice(effect_id='KUON_ATK_PICK_BZ', choice_kind='STACK', source_card_name='境界主クゥオーン・ゲルド', prompt='山札の下に置く自分のエレメントを1つ選んでください', candidates=[s.top_card for s in opp_bz], target_instance_ids=[s.instance_id for s in opp_bz], candidate_labels=[f'[エレメント] {s.top_card.name}' for s in opp_bz], allow_pass=False, return_phase=ret_phase, meta={'attacker_owner_id': owner.player_id, 'defender_id': defender.player_id, 'order_cards': []}, owner_id=defender.player_id, return_decision_player=self.state.decision_player))
            return
        self._continue_kuon_attack_bottom_3(owner, defender, [], ret_phase, self.state.decision_player, step='HAND')

    def _continue_kuon_attack_bottom_3(self, owner: PlayerZoneState, defender: PlayerZoneState, order_cards: list[CardInstance], ret_phase: str, ret_dp: int | None, *, step: str) -> None:
        if step == 'HAND':
            if defender.hand:
                self._open_effect_choice(PendingChoice(effect_id='KUON_ATK_PICK_HAND', choice_kind='SELECT_CARD', source_card_name='境界主クゥオーン・ゲルド', prompt='山札の下に置く自分の手札を1枚選んでください', candidates=list(defender.hand), target_instance_ids=[None] * len(defender.hand), candidate_labels=[f'[手札] {c.name}' for c in defender.hand], allow_pass=False, return_phase=ret_phase, pool=list(order_cards), meta={'attacker_owner_id': owner.player_id, 'defender_id': defender.player_id}, owner_id=defender.player_id, return_decision_player=ret_dp))
                return
            step = 'MANA'
        if step == 'MANA':
            if defender.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='KUON_ATK_PICK_MANA', choice_kind='SELECT_CARD', source_card_name='境界主クゥオーン・ゲルド', prompt='山札の下に置く自分のマナを1枚選んでください', candidates=list(defender.mana_zone), target_instance_ids=[None] * len(defender.mana_zone), candidate_labels=[f'[マナ] {c.name}' for c in defender.mana_zone], allow_pass=False, return_phase=ret_phase, pool=list(order_cards), meta={'attacker_owner_id': owner.player_id, 'defender_id': defender.player_id}, owner_id=defender.player_id, return_decision_player=ret_dp))
                return
            step = 'ORDER'
        if len(order_cards) >= 2:
            self._open_effect_choice(PendingChoice(effect_id='KUON_ATK_PICK_ORDER', choice_kind='SELECT_CARD', source_card_name='境界主クゥオーン・ゲルド', prompt='山札の一番下に置くカードを選んでください（順に下へ置かれます）', candidates=list(order_cards), target_instance_ids=[None] * len(order_cards), candidate_labels=[f'[山札下へ] {c.name}' for c in order_cards], allow_pass=False, return_phase=ret_phase, pool=list(order_cards), meta={'attacker_owner_id': owner.player_id, 'defender_id': defender.player_id}, owner_id=defender.player_id, return_decision_player=ret_dp))
            return
        for c in order_cards:
            c.tapped = False
            defender.deck.append(c)
            self.state.event_log.append(f'  -> クゥオーン・ゲルド攻撃時: 《{c.name}》を山札の下へ')
        if self.state.pending_choice is None:
            self.state.decision_player = ret_dp if ret_dp is not None else self.state.turn_player
            self.state.phase = ret_phase

    def _finish_ddd_after_alt_cost(self, owner: PlayerZoneState, chosen: CardInstance, src_zone: str) -> None:
        st = self.state
        zone_list = {'hand': owner.hand, 'grave': owner.graveyard, 'mana': owner.mana_zone}[src_zone]
        if chosen in zone_list:
            zone_list.remove(chosen)
        st.event_log.append(f'[{owner.name}] D・D・D解決: 《{chosen.name}》を実行')
        if chosen.card_def.card_type == CardType.SPELL:
            if self._check_opp_non_creature_exec_replace(owner, chosen):
                return
            owner.spells_cast_this_turn += 1
            st.resolving_zone.append(chosen)
            self._apply_simple_card_effect(owner, chosen, None, from_ddd=True)
            if chosen in st.resolving_zone:
                st.resolving_zone.remove(chosen)
                chosen.tapped = False
                owner.graveyard.append(chosen)
        else:
            self._deploy_creature_with_neo_choice(owner, chosen, from_zone='HAND' if src_zone == 'hand' else src_zone.upper(), return_phase='ATTACK_DECLARE', return_decision_player=owner.player_id, from_ddd=True, log_prefix='D・D・D')

    def _handle_p3_choice(self, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> None:
        st = self.state
        eid = pc.effect_id
        if eid == 'KUON_ATK_PICK_BZ':
            owner = st.players[int(pc.meta['attacker_owner_id'])]
            defender = st.players[int(pc.meta['defender_id'])]
            idx = int(act['index'])
            iid = pc.target_instance_ids[idx]
            tgt = defender.find_stack(int(iid)) if iid is not None else None
            order_cards = list(pc.pool)
            if tgt is not None and tgt in defender.battle_zone:
                cards = tgt.all_cards()
                self._remove_specific_opp_element(owner, defender, tgt, 'deck_bottom', 'クゥオーン・ゲルド攻撃時')
                if tgt not in defender.battle_zone:
                    for c in cards:
                        if c in defender.deck:
                            defender.deck.remove(c)
                            order_cards.append(c)
            self._continue_kuon_attack_bottom_3(owner, defender, order_cards, pc.return_phase, pc.return_decision_player, step='HAND')
            return
        if eid == 'KUON_ATK_PICK_HAND':
            owner = st.players[int(pc.meta['attacker_owner_id'])]
            defender = st.players[int(pc.meta['defender_id'])]
            idx = int(act['index'])
            order_cards = list(pc.pool)
            if 0 <= idx < len(pc.candidates):
                hc = pc.candidates[idx]
                if hc in defender.hand:
                    defender.hand.remove(hc)
                    order_cards.append(hc)
            self._continue_kuon_attack_bottom_3(owner, defender, order_cards, pc.return_phase, pc.return_decision_player, step='MANA')
            return
        if eid == 'KUON_ATK_PICK_MANA':
            owner = st.players[int(pc.meta['attacker_owner_id'])]
            defender = st.players[int(pc.meta['defender_id'])]
            idx = int(act['index'])
            order_cards = list(pc.pool)
            if 0 <= idx < len(pc.candidates):
                mc = pc.candidates[idx]
                if mc in defender.mana_zone:
                    defender.mana_zone.remove(mc)
                    defender.face_down_mana_uids.discard(mc.uid)
                    order_cards.append(mc)
            self._continue_kuon_attack_bottom_3(owner, defender, order_cards, pc.return_phase, pc.return_decision_player, step='ORDER')
            return
        if eid == 'KUON_ATK_PICK_ORDER':
            defender = st.players[int(pc.meta['defender_id'])]
            idx = int(act['index'])
            rem = list(pc.pool)
            if 0 <= idx < len(rem):
                picked = rem.pop(idx)
                picked.tapped = False
                defender.deck.append(picked)
                st.event_log.append(f'  -> クゥオーン・ゲルド攻撃時: 《{picked.name}》を山札の下へ')
            if len(rem) >= 2:
                self._open_effect_choice(PendingChoice(effect_id='KUON_ATK_PICK_ORDER', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt='山札の一番下に置くカードを選んでください', candidates=list(rem), target_instance_ids=[None] * len(rem), candidate_labels=[f'[山札下へ] {c.name}' for c in rem], allow_pass=False, return_phase=pc.return_phase, pool=list(rem), meta=dict(pc.meta), owner_id=defender.player_id, return_decision_player=pc.return_decision_player))
                return
            for c in rem:
                c.tapped = False
                defender.deck.append(c)
                st.event_log.append(f'  -> クゥオーン・ゲルド攻撃時: 《{c.name}》を山札の下へ')
            self._finish_effect_choice(pc)
            return
        if eid == 'KUON_LOSE_REPL_OPT':
            loser = st.players[int(pc.meta['loser_id'])]
            need_n = int(pc.meta.get('need_n', 4))
            if act.get('kind') == 'PASS':
                self._skip_kuon_lose_repl = True
                try:
                    if not self._try_lose_replacement(loser, by_creature_attack=False):
                        st.winner = 1 - loser.player_id
                        st.win_reason = 'LOSE_DECLINED'
                        st.phase = 'GAME_OVER'
                        st.event_log.append(f'★ {loser.name} 敗北置換を使用せず敗北')
                finally:
                    self._skip_kuon_lose_repl = False
                return
            self._open_effect_choice(PendingChoice(effect_id='KUON_REPL_GRAVE_PICK', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 墓地から山札の下に置くカードを{need_n}枚選んでください（残り{need_n}枚）', candidates=list(loser.graveyard), target_instance_ids=[None] * len(loser.graveyard), candidate_labels=[f'[墓地選択] {c.name}' for c in loser.graveyard], allow_pass=False, return_phase=pc.return_phase, pool=[], meta={'target_player_id': loser.player_id, 'remaining': need_n, 'kind': 'lose'}, owner_id=loser.player_id, return_decision_player=pc.return_decision_player))
            return
        if eid == 'KUON_LEAVE_REPL_OPT':
            need_n = int(pc.meta.get('need_n', 4))
            if act.get('kind') == 'PASS':
                mode = pc.meta.get('mode')
                if mode == 'remove_opp':
                    rem_p = st.players[int(pc.meta['remover_id'])]
                    opp_p = st.players[int(pc.meta['opp_id'])]
                    tgt = opp_p.find_stack(int(pc.meta['target_stack_id']))
                    if tgt is not None:
                        setattr(tgt, '_skip_kuon_leave_repl', True)
                        try:
                            self._remove_specific_opp_element(rem_p, opp_p, tgt, str(pc.meta['dest']), str(pc.meta['reason']))
                        finally:
                            setattr(tgt, '_skip_kuon_leave_repl', False)
                elif mode == 'destroy_stack':
                    own_p = st.players[int(pc.meta['owner_id'])]
                    tgt = own_p.find_stack(int(pc.meta['target_stack_id']))
                    if tgt is not None:
                        setattr(tgt, '_skip_kuon_leave_repl', True)
                        try:
                            self._destroy_stack(own_p, tgt, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)))
                        finally:
                            setattr(tgt, '_skip_kuon_leave_repl', False)
                if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                    return
                self._finish_effect_choice(pc)
                return
            tpid = int(pc.meta['opp_id'] if pc.meta.get('mode') == 'remove_opp' else pc.meta['owner_id'])
            own_p = st.players[tpid]
            self._open_effect_choice(PendingChoice(effect_id='KUON_REPL_GRAVE_PICK', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 墓地から山札の下に置くカードを{need_n}枚選んでください（残り{need_n}枚）', candidates=list(own_p.graveyard), target_instance_ids=[None] * len(own_p.graveyard), candidate_labels=[f'[墓地選択] {c.name}' for c in own_p.graveyard], allow_pass=False, return_phase=pc.return_phase, pool=[], meta={'target_player_id': tpid, 'remaining': need_n, 'kind': 'leave'}, owner_id=own_p.player_id, return_decision_player=pc.return_decision_player))
            return
        if eid == 'KUON_REPL_GRAVE_PICK':
            tpid = int(pc.meta['target_player_id'])
            own_p = st.players[tpid]
            idx = int(act['index'])
            rem_pool = list(pc.candidates)
            picked = list(pc.pool)
            if 0 <= idx < len(rem_pool):
                c = rem_pool.pop(idx)
                if c in own_p.graveyard:
                    own_p.graveyard.remove(c)
                    picked.append(c)
            rem_n = int(pc.meta.get('remaining', 1)) - 1
            if rem_n > 0 and rem_pool:
                self._open_effect_choice(PendingChoice(effect_id='KUON_REPL_GRAVE_PICK', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 墓地から山札の下に置くカードを選んでください（残り{rem_n}枚）', candidates=rem_pool, target_instance_ids=[None] * len(rem_pool), candidate_labels=[f'[墓地選択] {c.name}' for c in rem_pool], allow_pass=False, return_phase=pc.return_phase, pool=picked, meta={**dict(pc.meta), 'remaining': rem_n}, owner_id=own_p.player_id, return_decision_player=pc.return_decision_player))
                return
            if len(picked) >= 2:
                self._open_effect_choice(PendingChoice(effect_id='KUON_REPL_GRAVE_ORDER', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 山札の一番下に置くカードを選んでください', candidates=list(picked), target_instance_ids=[None] * len(picked), candidate_labels=[f'[山札下へ] {c.name}' for c in picked], allow_pass=False, return_phase=pc.return_phase, pool=picked, meta=dict(pc.meta), owner_id=own_p.player_id, return_decision_player=pc.return_decision_player))
                return
            for c in picked:
                c.tapped = False
                own_p.deck.append(c)
            st.event_log.append(f'  -> {pc.source_card_name}置換: 墓地から山札の下に置きとどまる')
            self._finish_effect_choice(pc)
            return
        if eid == 'KUON_REPL_GRAVE_ORDER':
            tpid = int(pc.meta['target_player_id'])
            own_p = st.players[tpid]
            idx = int(act['index'])
            rem = list(pc.pool)
            if 0 <= idx < len(rem):
                c = rem.pop(idx)
                c.tapped = False
                own_p.deck.append(c)
            if len(rem) >= 2:
                self._open_effect_choice(PendingChoice(effect_id='KUON_REPL_GRAVE_ORDER', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 山札の一番下に置くカードを選んでください', candidates=list(rem), target_instance_ids=[None] * len(rem), candidate_labels=[f'[山札下へ] {c.name}' for c in rem], allow_pass=False, return_phase=pc.return_phase, pool=rem, meta=dict(pc.meta), owner_id=own_p.player_id, return_decision_player=pc.return_decision_player))
                return
            for c in rem:
                c.tapped = False
                own_p.deck.append(c)
            st.event_log.append(f'  -> {pc.source_card_name}置換: 墓地から山札の下に置きとどまる')
            self._finish_effect_choice(pc)
            return
        if eid == 'DDD_GRAVE_13_PICK':
            idx = int(act['index'])
            rem_pool = list(pc.candidates)
            picked = list(pc.pool)
            if 0 <= idx < len(rem_pool):
                c = rem_pool.pop(idx)
                if c in me.graveyard:
                    me.graveyard.remove(c)
                    picked.append(c)
            rem_n = int(pc.meta.get('remaining', 1)) - 1
            if rem_n > 0 and rem_pool:
                self._open_effect_choice(PendingChoice(effect_id='DDD_GRAVE_13_PICK', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 墓地から山札の下に置くカードを選んでください（残り{rem_n}枚）', candidates=rem_pool, target_instance_ids=[None] * len(rem_pool), candidate_labels=[f'[墓地選択] {c.name}' for c in rem_pool], allow_pass=False, return_phase=pc.return_phase, pool=picked, meta={**dict(pc.meta), 'remaining': rem_n}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            random.Random(st.seed + st.global_turn + len(me.deck)).shuffle(picked)
            for gc in picked:
                gc.tapped = False
                me.deck.append(gc)
            src_zone = str(pc.meta['src_zone'])
            zone_list = {'hand': me.hand, 'grave': me.graveyard, 'mana': me.mana_zone}[src_zone]
            chosen = next((c for c in zone_list if c.uid == pc.meta['card_uid']), None)
            if chosen is not None:
                self._finish_ddd_after_alt_cost(me, chosen, src_zone)
            if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                return
            self._finish_effect_choice(pc)
            return
        if eid == 'DDD_DISCARD_PICK':
            idx = int(act['index'])
            rem_pool = list(pc.candidates)
            if 0 <= idx < len(rem_pool):
                dc = rem_pool.pop(idx)
                if dc in me.hand:
                    me.hand.remove(dc)
                    me.graveyard.append(dc)
            rem_n = int(pc.meta.get('remaining', 1)) - 1
            if rem_n > 0 and rem_pool:
                self._open_effect_choice(PendingChoice(effect_id='DDD_DISCARD_PICK', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: 捨てる手札を選んでください（残り{rem_n}枚）', candidates=rem_pool, target_instance_ids=[None] * len(rem_pool), candidate_labels=[f'[捨てる] {c.name}' for c in rem_pool], allow_pass=False, return_phase=pc.return_phase, meta={**dict(pc.meta), 'remaining': rem_n}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            src_zone = str(pc.meta['src_zone'])
            zone_list = {'hand': me.hand, 'grave': me.graveyard, 'mana': me.mana_zone}[src_zone]
            chosen = next((c for c in zone_list if c.uid == pc.meta['card_uid']), None)
            if chosen is not None:
                self._finish_ddd_after_alt_cost(me, chosen, src_zone)
            if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                return
            self._finish_effect_choice(pc)
            return
        if eid == 'SUMMON_OPT_CHOICE':
            opt_kind = pc.meta.get('opt_kind')
            idx = int(act.get('index', 0))
            card = next((c for c in me.hand if c.uid == pc.meta.get('card_uid')), None)
            if card is None:
                self._finish_effect_choice(pc)
                return
            evo_id = pc.meta.get('evo_id')
            evo_target = me.find_stack(evo_id) if evo_id is not None else None
            ctx_opt = {k: v for k, v in pc.meta.items() if k not in ('opt_kind', 'bad_cost', 'no_sas_cost', 'no_sas_civs_int', 'sas_cand_ids', 'g_cost', 'i_cost', 'inro_cand_id', 'inro_cand_ids', 'no_gz_cost', 'no_gz_civs_int', 'no_gg_cost', 'no_gg_civs_int', 'no_yupi_cost', 'no_yupi_civs_int', 'no_sen_cost', 'no_sen_civs_int')}
            declined_list = list(ctx_opt.get('decline_opt_cost_ids') or [])
            if opt_kind == 'BAD' and idx == 1:
                ctx_opt['cost'] = int(pc.meta['bad_cost'])
                ctx_opt['used_bad'] = True
            elif opt_kind == 'ENYASU' and idx == 1:
                ctx_opt['cost'] = 4
                ctx_opt['civs_int'] = int(Civ.LIGHT)
                ctx_opt['used_alt_cost'] = True
            elif opt_kind == 'DM26RP3_011_ALT' and idx == 1:
                ctx_opt['use_dm26rp3_011_alt'] = True
                ctx_opt['cost'] = 5
                ctx_opt['civs_int'] = int(Civ.LIGHT | Civ.DARKNESS | Civ.NATURE)
            elif opt_kind == 'DM26RP3_011_SAC':
                sac_ids = list(ctx_opt.get('dm26rp3_011_sac_ids') or [])
                if 0 <= idx < len(pc.target_instance_ids) and pc.target_instance_ids[idx] is not None:
                    sac_ids.append(int(pc.target_instance_ids[idx]))
                ctx_opt['dm26rp3_011_sac_ids'] = sac_ids
                if len(sac_ids) < 2 and 'DM26RP3_011_SAC' in ctx_opt.get('step_done', []):
                    ctx_opt['step_done'] = [x for x in ctx_opt['step_done'] if x != 'DM26RP3_011_SAC']
            elif opt_kind == 'G_ZERO':
                if idx == 1:
                    ctx_opt['cost'] = int(pc.meta['no_gz_cost'])
                    ctx_opt['civs_int'] = int(pc.meta.get('no_gz_civs_int', ctx_opt['civs_int']))
                    if 'G_ZERO' not in declined_list:
                        declined_list.append('G_ZERO')
            elif opt_kind == 'GREEN_GRANDCROSS':
                if idx == 1:
                    ctx_opt['cost'] = int(pc.meta['no_gg_cost'])
                    ctx_opt['civs_int'] = int(pc.meta.get('no_gg_civs_int', ctx_opt['civs_int']))
                    if 'GREEN_GRANDCROSS' not in declined_list:
                        declined_list.append('GREEN_GRANDCROSS')
            elif opt_kind == 'YUPI':
                if idx == 1:
                    ctx_opt['cost'] = int(pc.meta['no_yupi_cost'])
                    ctx_opt['civs_int'] = int(pc.meta.get('no_yupi_civs_int', ctx_opt['civs_int']))
                    if 'YUPI' not in declined_list:
                        declined_list.append('YUPI')
            elif opt_kind == 'SENRITSU_ALT':
                if idx == 1:
                    ctx_opt['cost'] = int(pc.meta['no_sen_cost'])
                    ctx_opt['civs_int'] = int(pc.meta.get('no_sen_civs_int', ctx_opt['civs_int']))
                    if 'SENRITSU_ALT' not in declined_list:
                        declined_list.append('SENRITSU_ALT')
                    setattr(card, '_w06_senritsu_alt_ready_turn', -1)
            elif opt_kind == 'SASAGERU':
                sas_cand_ids = list(pc.meta.get('sas_cand_ids') or [])
                if 0 <= idx < len(sas_cand_ids):
                    ctx_opt['sasageru_stack_ids'] = [int(sas_cand_ids[idx])]
                    ctx_opt['skip_sasageru'] = False
                else:
                    ctx_opt['cost'] = int(pc.meta['no_sas_cost'])
                    ctx_opt['civs_int'] = int(pc.meta.get('no_sas_civs_int', ctx_opt['civs_int']))
                    ctx_opt['skip_sasageru'] = True
                    ctx_opt['sasageru_stack_ids'] = []
                    if 'SASAGERU' not in declined_list:
                        declined_list.append('SASAGERU')
            elif opt_kind == 'GAMMA' and idx == 0:
                ctx_opt['cost'] = int(pc.meta['g_cost'])
                ctx_opt['use_gamma'] = True
            elif opt_kind == 'GAMMA_SHIELD':
                if 0 <= idx < len(pc.candidates):
                    ctx_opt['gamma_shield_uid'] = pc.candidates[idx].uid
            elif opt_kind == 'INRO':
                inro_cand_ids = list(pc.meta.get('inro_cand_ids') or [])
                if not inro_cand_ids and pc.meta.get('inro_cand_id') is not None:
                    inro_cand_ids = [int(pc.meta['inro_cand_id'])]
                if 0 <= idx < len(inro_cand_ids):
                    ctx_opt['cost'] = int(pc.meta['i_cost'])
                    ctx_opt['inro_stack_id'] = int(inro_cand_ids[idx])
                elif 'INRO' not in declined_list:
                    declined_list.append('INRO')
            elif opt_kind == 'BUZZRENDER':
                ctx_opt['buzzrender_count'] = idx
            ctx_opt['decline_opt_cost_ids'] = declined_list
            st.decision_player = me.player_id
            st.phase = 'MAIN'
            self._advance_summon_option_steps(me, card, evo_target, ctx_opt)
            return
        if eid == 'W06_MUGEN_CLIMB_TAP':
            idx = int(act['index'])
            iid = pc.target_instance_ids[idx]
            tgt = me.find_stack(int(iid)) if iid is not None else None
            if tgt is not None:
                self._set_stack_tapped(me, tgt, True)
            rem_n = int(pc.meta.get('remaining', 1)) - 1
            if rem_n > 0:
                untapped_crs = [s for s in me.battle_zone if self._is_stack_creature(me, s) and (not s.is_sealed) and (not s.tapped)]
                if untapped_crs:
                    self._open_effect_choice(PendingChoice(effect_id='W06_MUGEN_CLIMB_TAP', choice_kind='STACK', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: タップするクリーチャーを選んでください（残り{rem_n}体）', candidates=[s.top_card for s in untapped_crs], target_instance_ids=[s.instance_id for s in untapped_crs], candidate_labels=[f'[タップ] {s.top_card.name}' for s in untapped_crs], allow_pass=False, return_phase='MAIN', meta={**dict(pc.meta), 'remaining': rem_n}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
            src_zone = str(pc.meta.get('src_zone', 'HAND'))
            z_list = me.hand if src_zone == 'HAND' else me.graveyard
            mcard = next((c for c in z_list if c.uid == pc.meta.get('card_uid')), None)
            if mcard is None:
                self._finish_effect_choice(pc)
                return
            mc_sp = get_compiled_spec(mcard.card_def)
            mc_civs = getattr(mc_sp, 'mugen_climb_civs', Civ.NONE) or mcard.card_def.civs
            self._begin_mana_payment(me, mc_sp.mugen_climb, mc_civs, source_card_name=mcard.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=False, payment_payload={'payment_kind': 'MUGEN_CLIMB', 'card_uid': mcard.uid, 'src_zone': src_zone, 'cost': mc_sp.mugen_climb})
            return
        if eid == 'W06_FUSHIGIVERSE_PICK':
            idx = int(act['index'])
            iid = pc.target_instance_ids[idx]
            tgt = me.find_stack(int(iid)) if iid is not None else None
            fcard = next((c for c in me.graveyard if c.uid == pc.meta.get('card_uid')), None)
            if tgt is None or fcard is None:
                self._finish_effect_choice(pc)
                return
            fv_sp = get_compiled_spec(fcard.card_def)
            fv_civs = fv_sp.fushigiverse_civs
            fv_floor = 1
            rem_cost = max(fv_floor, (fv_sp.fushigiverse_cost or 0) - tgt.top_card.card_def.cost)
            self._restore_copied_card(tgt)
            me.battle_zone.remove(tgt)
            me.cannot_leave_until.pop(tgt.instance_id, None)
            for c in tgt.all_cards():
                self._put_to_mana(me, c, force_tapped=True)
            self._begin_mana_payment(me, rem_cost, fv_civs, source_card_name=fcard.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=False, payment_payload={'payment_kind': 'FUSHIGIVERSE', 'card_uid': fcard.uid, 'src_zone': 'GRAVE', 'cost': rem_cost})
            return
        if eid == 'W06_VIVIDRAW_REVEAL':
            if int(act.get('index', 1)) == 0:
                c = next((x for x in me.hand if x.uid == pc.meta.get('card_uid')), None)
                if c is not None:
                    setattr(c, '_w06_vividraw_turn', st.global_turn)
                    st.event_log.append(f'  -> ビビッドロー公開: 《{c.name}》')
            self._finish_effect_choice(pc)
            return
        if eid == 'W06_DM001_KD':
            if int(act.get('index', 1)) == 0:
                c = next((x for x in me.hand if x.uid == pc.meta.get('card_uid')), None)
                if c is not None and self._can_pay_mana(me, 5, Civ.WATER | Civ.DARKNESS | Civ.FIRE):
                    self._auto_pay_mana(me, 5, Civ.WATER | Civ.DARKNESS | Civ.FIRE)
                    me.hand.remove(c)
                    self._enter_battle_zone(me, c, tapped=False, from_zone='HAND', paid_mana=True)
            self._finish_effect_choice(pc)
            return

    def _resolve_effect_choice(self, me: PlayerZoneState, act: dict[str, Any]) -> None:
        st = self.state
        pc = st.pending_choice
        if pc is None:
            st.phase = 'MAIN'
            return
        st.pending_choice = None
        eff_me = st.players[int(pc.meta['_original_owner_id'])] if pc.meta.get('_opp_choice_stolen') and '_original_owner_id' in pc.meta else me
        eff_opp = st.players[1 - eff_me.player_id]
        opp = eff_opp
        effect_id = pc.effect_id
        if effect_id.startswith('AUTO_DSL_'):
            resolve_dsl_effect_choice(self, eff_me, pc, act)
            return
        if dispatch_choice_handler(self, eff_me, eff_opp, pc, act):
            return
        if effect_id in ('KUON_ATK_PICK_BZ', 'KUON_ATK_PICK_HAND', 'KUON_ATK_PICK_MANA', 'KUON_ATK_PICK_ORDER', 'KUON_LOSE_REPL_OPT', 'KUON_LEAVE_REPL_OPT', 'KUON_REPL_GRAVE_PICK', 'KUON_REPL_GRAVE_ORDER', 'DDD_GRAVE_13_PICK', 'DDD_DISCARD_PICK', 'SUMMON_OPT_CHOICE', 'W06_MUGEN_CLIMB_TAP', 'W06_FUSHIGIVERSE_PICK', 'W06_VIVIDRAW_REVEAL', 'W06_DM001_KD'):
            self._handle_p3_choice(eff_me, opp, pc, act)
            return
        if effect_id == 'ESCAPE_OPTIONAL_REPL':
            esc_owner = st.players[int(pc.meta.get('escape_owner_id', me.player_id))]
            esc_stack_id = int(pc.meta.get('escape_stack_id', -1))
            esc_stack = esc_owner.find_stack(esc_stack_id)
            if act['kind'] == 'PASS':
                if esc_stack is not None and esc_stack in esc_owner.battle_zone:
                    self._destroy_stack(esc_owner, esc_stack, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)), skip_escape=True)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                self._finish_effect_choice(pc)
                return
            idx = int(act['index'])
            chosen_sh = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
            sh_idx = next((i for i, sc in enumerate(esc_owner.shields) if chosen_sh is not None and sc.uid == chosen_sh.uid), None)
            if sh_idx is not None:
                sh = self._pop_shield_card(esc_owner, sh_idx, to_hand=True, allow_st=False, by_replacement=True)
                if sh is not None:
                    st.event_log.append(f'  -> エスケープ置換(CR 702): シールド《{sh.name}》を手札に加え《{pc.source_card_name}》の破壊を回避')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'CC_ON_DRAW_OPP_DISCARD':
            actor = st.players[int(pc.meta.get('actor_id', 1 - me.player_id))]
            thr = int(pc.meta.get('threshold', 3))
            src_name = str(pc.meta.get('source_name') or pc.source_card_name)
            idx = int(act.get('index', 0))
            chosen = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
            opp_discard_immune = any((not os.is_sealed and get_compiled_spec(os.top_card.card_def).hand_discard_immune for os in me.battle_zone))
            if chosen is not None and (not opp_discard_immune):
                h_idx = next((i for i, hc in enumerate(me.hand) if hc.uid == chosen.uid), None)
                if h_idx is not None:
                    dc = me.hand.pop(h_idx)
                    dc.tapped = False
                    me.graveyard.append(dc)
                    self._on_cards_put_to_grave(me, [dc])
                    self._on_opp_cards_discarded(actor, me, [dc])
                    st.event_log.append(f'  -> シビルカウント{thr}({src_name}): ドロー誘発で相手の手札《{dc.name}》を捨てさせた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SMASH_BURST_OPTIONAL':
            if act['kind'] != 'PASS':
                sb_sid = int(pc.meta.get('smash_burst_stack_id', -1))
                sb_stack = me.find_stack(sb_sid)
                if sb_stack is not None and sb_stack in me.battle_zone:
                    self._cast_twinpact_spell_in_place(me, sb_stack)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'PRESIDENT_GOLPHAN_DRAW':
            n = 0 if act['kind'] == 'PASS' else int(act['index'])
            if n > 0:
                self._draw(me, n)
                st.event_log.append(f'  -> 竜社長 ゴルファウンデーション効果: {n}ドロー')
            else:
                st.event_log.append('  -> 竜社長 ゴルファウンデーション効果: ドローしない（0枚）')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'REDZONE_Z_DRAW_OPT':
            if act['kind'] != 'PASS' and me.deck:
                self._draw(me, 1)
                st.event_log.append('  -> 熱き邪道 レッドゾーンZ効果: 1枚ドロー')
            else:
                st.event_log.append('  -> 熱き邪道 レッドゾーンZ効果: ドローしない')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'EVERLAST_MANA_ARMS5_REPL':
            ev_owner = st.players[int(pc.meta.get('everlast_owner_id', me.player_id))]
            ev_stack_id = int(pc.meta.get('everlast_stack_id', -1))
            ev_stack = ev_owner.find_stack(ev_stack_id)
            if act['kind'] == 'PASS':
                if ev_stack is not None and ev_stack in ev_owner.battle_zone:
                    if pc.meta.get('leave_kind') == 'REMOVE':
                        actor_p = st.players[int(pc.meta.get('actor_id', 1 - ev_owner.player_id))]
                        self._remove_specific_opp_element(actor_p, ev_owner, ev_stack, str(pc.meta.get('dest', 'hand')), str(pc.meta.get('reason', '')), is_targeted=False, skip_everlast=True)
                    else:
                        self._destroy_stack(ev_owner, ev_stack, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)), skip_everlast=True)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                self._finish_effect_choice(pc)
                return
            idx = int(act['index'])
            chosen_sh = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
            picked_uids = list(pc.meta.get('picked_uids') or [])
            if chosen_sh is not None and chosen_sh.uid not in picked_uids:
                picked_uids.append(chosen_sh.uid)
            if len(picked_uids) < 2:
                rem_sh = [sh for sh in ev_owner.shields if sh.uid not in picked_uids]
                if rem_sh:
                    labels = [f'シールド{i + 1}: 《{sh.name}》（表向き）' if sh.uid in ev_owner.face_up_shield_uids else f'シールド{i + 1}（裏向き）' for i, sh in enumerate(rem_sh)]
                    new_meta = dict(pc.meta)
                    new_meta['picked_uids'] = picked_uids
                    self._open_effect_choice(PendingChoice(effect_id='EVERLAST_MANA_ARMS5_REPL', choice_kind='CARD', source_card_name=pc.source_card_name, prompt=f'天V王 エバーラスト(マナ武装5): 手札に加える2枚目のシールドを選んでください（ST不可）', candidates=rem_sh, target_instance_ids=[None] * len(rem_sh), candidate_labels=labels, allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, owner_id=ev_owner.player_id, meta=new_meta))
                    return
            for uid in picked_uids:
                sh_i = next((i for i, sc in enumerate(ev_owner.shields) if sc.uid == uid), None)
                if sh_i is not None:
                    self._pop_shield_card(ev_owner, sh_i, to_hand=True, allow_st=False, by_replacement=True)
            st.event_log.append(f'  -> 天V王 エバーラスト(マナ武装5): 《{pc.source_card_name}》が離れるかわりにシールドを{len(picked_uids)}つ手札へ(ST不可)')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'EVERLAST_DECK_SHIELD_OPT':
            if act['kind'] != 'PASS' and me.deck:
                top_c = me.deck.pop(0)
                top_c.tapped = False
                me.shields.append(top_c)
                st.event_log.append('  -> 天V王 エバーラスト効果: 山札の上から1枚をシールド化')
            else:
                st.event_log.append('  -> 天V王 エバーラスト効果: 山札からのシールド化はしない')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'CR616_LEAVE_REPLACEMENT_CHOICE':
            c_owner = st.players[int(pc.meta.get('owner_id', me.player_id))]
            c_stack = c_owner.find_stack(int(pc.meta.get('stack_id', -1)))
            c_defer = bool(pc.meta.get('defer_triggers', False))
            c_ignore = bool(pc.meta.get('ignore_opp_leave_immunity', False))
            repl_keys = list(pc.meta.get('repl_keys', []))
            if c_stack is None or c_stack not in c_owner.battle_zone:
                self._finish_effect_choice(pc)
                return
            if act['kind'] == 'PASS':
                self._destroy_stack_direct(c_owner, c_stack, defer_triggers=c_defer)
                self._finish_effect_choice(pc)
                return
            idx = int(act.get('index', 0))
            chosen_key = repl_keys[idx] if 0 <= idx < len(repl_keys) else ''
            if chosen_key:
                self._apply_single_destroy_replacement(c_owner, c_stack, chosen_key, defer_triggers=c_defer, ignore_opp_leave_immunity=c_ignore)
                if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None and (st.pending_choice is not pc):
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'NAISHOEL_OPTIONAL_REPL':
            n_owner = st.players[int(pc.meta.get('naishoel_owner_id', me.player_id))]
            n_stack_id = int(pc.meta.get('naishoel_stack_id', -1))
            n_stack = n_owner.find_stack(n_stack_id)
            if act['kind'] == 'PASS':
                if n_stack is not None and n_stack in n_owner.battle_zone:
                    self._destroy_stack(n_owner, n_stack, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)), skip_naishoel=True)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                self._finish_effect_choice(pc)
                return
            if n_stack is not None and n_stack in n_owner.battle_zone:
                n_owner.battle_zone.remove(n_stack)
                n_owner.cannot_leave_until.pop(n_stack.instance_id, None)
                for c in n_stack.all_cards():
                    c.tapped = False
                    n_owner.shields.append(c)
                st.event_log.append(f'  -> ナイッショエル置換: 進化クリーチャー《{n_stack.top_card.name}》は破壊されるかわりにシールド化')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'ADMIRAL_ALEGRE_FREE_PLAY':
            if act['kind'] == 'PASS':
                st.event_log.append('  -> アドミラル・アレグル(ハイパー攻撃時): 無料実行しない')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[int(act['index'])]
            if chosen in me.hand:
                me.hand.remove(chosen)
                if chosen.card_def.card_type == CardType.SPELL:
                    me.spells_cast_this_turn += 1
                    self._begin_resolving_spell(me, chosen)
                    st.event_log.append(f'  -> アドミラル・アレグル(ハイパー攻撃時): 手札から《{chosen.name}》を無料実行')
                    self._apply_simple_card_effect(me, chosen, None)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                    self._flush_resolving_spells()
                else:
                    st.event_log.append(f'  -> アドミラル・アレグル(ハイパー攻撃時): 手札から《{chosen.name}》を無料実行')
                    new_s = self._enter_battle_zone(me, chosen, from_zone='EFFECT', is_summon=False)
                    if new_s in me.battle_zone:
                        self._finalize_deployed_creature(me, chosen, new_s, enqueue_on_play=True)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'MIRADANTE_SPEAR_DRAW':
            n = 0 if act['kind'] == 'PASS' else int(act['index'])
            if n > 0:
                self._draw(me, n)
                st.event_log.append(f'  -> 時の団長 ミラダンテ槍(ファイナル革命): {n}ドロー')
            else:
                st.event_log.append('  -> 時の団長 ミラダンテ槍(ファイナル革命): ドローしない（0枚）')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SAGA_IN_ZENAKU_CAST_OPP_SPELL':
            if act['kind'] == 'PASS':
                st.event_log.append(f'  -> {pc.source_card_name}効果: 相手の呪文を唱えない')
                self._finish_effect_choice(pc)
                return
            disc_uid = pc.meta.get('disc_uid')
            opp_p = st.players[int(pc.meta.get('opp_id', 1 - me.player_id))]
            is_tp_spell = bool(pc.meta.get('is_twinpact_spell', False))
            disc_card = next((c for c in opp_p.graveyard if c.uid == disc_uid), None)
            if disc_card is not None:
                opp_p.graveyard.remove(disc_card)
                self._on_cards_left_grave(opp_p, [disc_card])
                me.spells_cast_this_turn += 1
                if is_tp_spell:
                    cd = disc_card.card_def
                    sp_cd = CardDef(card_id=f'{cd.card_id}__spell', numeric_id=cd.numeric_id, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, civs=cd.spell_side_civs or cd.civs, cost=cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost, text=cd.spell_side_text)
                    self._begin_resolving_spell(me, disc_card, dest_owner_id=opp_p.player_id, dest='GRAVE', spell_spec=get_compiled_spec(sp_cd))
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 相手が捨てた呪文側《{sp_cd.name}》をタダで唱える')
                    opened = execute_triggered_effects(self, me.player_id, sp_cd, 'SPELL_RESOLVE', source_card=disc_card, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, allow_interactive=True)
                    if opened or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None):
                        return
                    self._flush_resolving_spells()
                else:
                    self._begin_resolving_spell(me, disc_card, dest_owner_id=opp_p.player_id, dest='GRAVE')
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 相手が捨てた呪文《{disc_card.name}》をタダで唱える')
                    self._apply_simple_card_effect(me, disc_card, None)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                    self._flush_resolving_spells()
            self._finish_effect_choice(pc)
            return
        if effect_id in ('DEATH_WERMUT_SC_LIGHT', 'DEATH_WERMUT_SC_WATER', 'DEATH_WERMUT_SC_DARKNESS_OPT', 'DEATH_WERMUT_SC_DARKNESS_DISCARD', 'DEATH_WERMUT_SC_FIRE'):
            rem_civs = list(pc.meta.get('remaining_civs') or [])
            src_card_sc = pc.meta.get('src_card') or (pc.candidates[0] if pc.candidates else None)
            sc_owner = st.players[int(pc.meta.get('sc_owner_id', me.player_id))]
            sc_opp = st.players[1 - sc_owner.player_id]
            if effect_id == 'DEATH_WERMUT_SC_LIGHT':
                if act['kind'] != 'PASS' and sc_owner.deck:
                    sc_c = sc_owner.deck.pop(0)
                    sc_c.tapped = False
                    sc_owner.shields.append(sc_c)
                    st.event_log.append(f'  -> スペース・チャージ光({pc.source_card_name}): 山札上1枚をシールド化')
            elif effect_id == 'DEATH_WERMUT_SC_WATER':
                if act['kind'] != 'PASS':
                    tid = pc.target_instance_ids[int(act['index'])]
                    tgt = sc_opp.find_stack(tid) if tid is not None else None
                    if tgt is not None:
                        self._remove_specific_opp_element(sc_owner, sc_opp, tgt, 'hand', f'スペース・チャージ水({pc.source_card_name})')
                        if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                            return
            elif effect_id == 'DEATH_WERMUT_SC_DARKNESS_OPT':
                if act['kind'] != 'PASS' and sc_opp.hand:
                    self._open_effect_choice(PendingChoice(effect_id='DEATH_WERMUT_SC_DARKNESS_DISCARD', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'スペース・チャージ闇({pc.source_card_name}): 捨てる手札を1枚選んでください', candidates=list(sc_opp.hand), target_instance_ids=[None] * len(sc_opp.hand), candidate_labels=[f'[捨てる] {c.name}（コスト{c.card_def.cost}）' for c in sc_opp.hand], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, owner_id=sc_opp.player_id, meta={'remaining_civs': rem_civs, 'src_card': src_card_sc, 'sc_owner_id': sc_owner.player_id}))
                    return
            elif effect_id == 'DEATH_WERMUT_SC_DARKNESS_DISCARD':
                chosen_d = pc.candidates[int(act['index'])]
                if chosen_d in sc_opp.hand:
                    sc_opp.hand.remove(chosen_d)
                    chosen_d.tapped = False
                    sc_opp.graveyard.append(chosen_d)
                    st.event_log.append(f'  -> スペース・チャージ闇({pc.source_card_name}): 相手は《{chosen_d.name}》を捨てた')
                    self._on_opp_cards_discarded(sc_owner, sc_opp, [chosen_d])
                    self._on_cards_put_to_grave(sc_opp, [chosen_d])
            elif effect_id == 'DEATH_WERMUT_SC_FIRE':
                if act['kind'] != 'PASS':
                    tid = pc.target_instance_ids[int(act['index'])]
                    ally_t = sc_owner.find_stack(tid) if tid is not None else None
                    if ally_t is not None:
                        ally_t.power_mod_turn += 6000
                        st.event_log.append(f'  -> スペース・チャージ火({pc.source_card_name}): 《{ally_t.top_card.name}》パワー+6000')
            if rem_civs and src_card_sc is not None:
                if self._advance_death_wermut_sc(sc_owner, sc_opp, src_card_sc, rem_civs, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else st.turn_player):
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SAKUSAKU_MANA_RECOVER':
            chosen_m = pc.candidates[int(act['index'])]
            if chosen_m in me.mana_zone:
                me.mana_zone.remove(chosen_m)
                me.face_down_mana_uids.discard(chosen_m.uid)
                chosen_m.tapped = False
                me.hand.append(chosen_m)
                st.event_log.append(f'  -> サクサク打つべしナウ: マナから《{chosen_m.name}》を回収')
                if chosen_m.card_def.card_type == CardType.CREATURE and chosen_m.card_def.power >= 6000:
                    opp_p = st.players[int(pc.meta.get('opp_id', 1 - me.player_id))]
                    self._start_target_opp_creature_choice(opp_p, dest='mana', source_card_name=pc.source_card_name, reason='サクサク打つべしナウ(パワー6000以上回収ボーナス)', allow_pass=True, return_phase=pc.return_phase, include_elements=True, max_cost=6)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'GINDAN_FAIRY_TAP':
            opp_p = st.players[int(pc.meta.get('opp_id', 1 - me.player_id))]
            tid = pc.target_instance_ids[int(act['index'])]
            until_t = int(pc.meta.get('until_t', st.global_turn + 1))
            picked_ids = list(pc.meta.get('picked_ids') or [])
            rem_picks = int(pc.meta.get('remaining_picks', 1))
            tgt = opp_p.find_stack(tid) if tid is not None else None
            if tgt is not None:
                self._notify_creature_targeted_by_opp(opp_p, tgt)
                self._set_stack_tapped(opp_p, tgt, True)
                tgt.cannot_untap_until_global_turn = max(tgt.cannot_untap_until_global_turn, until_t)
                st.event_log.append(f'  -> 吟弾の妖精: 《{tgt.top_card.name}》をタップ＆次自ターンまでアンタップ不可')
                picked_ids.append(tgt.instance_id)
            rem_picks -= 1
            if rem_picks > 0:
                rem_opp = [s for s in opp_p.battle_zone if s.is_creature and (not s.is_sealed) and (not self._is_untargetable(opp_p, s)) and (s.instance_id not in picked_ids)]
                if rem_opp:
                    self._open_effect_choice(PendingChoice(effect_id='GINDAN_FAIRY_TAP', choice_kind='TARGET_CREATURE', source_card_name=pc.source_card_name, prompt=f'吟弾の妖精: タップして次自ターンまでアンタップ不可にする相手クリーチャーを選んでください（残り{rem_picks}体）', candidates=[s.top_card for s in rem_opp], target_instance_ids=[s.instance_id for s in rem_opp], candidate_labels=[f'[タップ＆フリーズ] {s.top_card.name}' for s in rem_opp], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, owner_id=me.player_id, meta={'opp_id': opp_p.player_id, 'remaining_picks': rem_picks, 'picked_ids': picked_ids, 'until_t': until_t}))
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'ABYSS_LOVE_LEAVE_REPL':
            al_owner = st.players[int(pc.meta.get('owner_id', me.player_id))]
            al_stack_id = int(pc.meta.get('stack_id', -1))
            al_stack = al_owner.find_stack(al_stack_id)
            if act['kind'] == 'PASS':
                if al_stack is not None and al_stack in al_owner.battle_zone:
                    if pc.meta.get('leave_kind') == 'REMOVE':
                        actor_p = st.players[int(pc.meta.get('actor_id', 1 - al_owner.player_id))]
                        self._remove_specific_opp_element(actor_p, al_owner, al_stack, str(pc.meta.get('dest', 'hand')), str(pc.meta.get('reason', '')), is_targeted=False, skip_abyss_love=True)
                    else:
                        self._destroy_stack(al_owner, al_stack, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)), skip_abyss_love=True)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                self._finish_effect_choice(pc)
                return
            if len(al_owner.deck) >= 5:
                milled = [al_owner.deck.pop(0) for _ in range(5)]
                for mc in milled:
                    mc.tapped = False
                al_owner.graveyard.extend(milled)
                self._on_cards_put_to_grave(al_owner, milled)
                st.event_log.append(f'  -> {pc.source_card_name}置換: 山札上5枚を墓地に置き場にとどまる')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'TOP_GIJA_DESTROY_MANA':
            chosen_mg = pc.candidates[int(act['index'])]
            if chosen_mg in me.mana_zone:
                me.mana_zone.remove(chosen_mg)
                me.face_down_mana_uids.discard(chosen_mg.uid)
                chosen_mg.tapped = False
                me.graveyard.append(chosen_mg)
                self._on_cards_put_to_grave(me, [chosen_mg])
                st.event_log.append(f'  -> トップギジャ破壊時: マナから《{chosen_mg.name}》を墓地へ')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'KARAKASA_OPP_TO_MANA':
            k_actor = st.players[int(pc.meta.get('actor_id', 1 - me.player_id))]
            k_owner = st.players[int(pc.meta.get('target_owner_id', me.player_id))]
            idx = int(act.get('index', 0))
            if 0 <= idx < len(pc.target_instance_ids):
                tid = pc.target_instance_ids[idx]
                victim = k_owner.find_stack(tid) if tid is not None else None
                if victim is not None and victim in k_owner.battle_zone:
                    self._remove_specific_opp_element(k_actor, k_owner, victim, 'mana', '邪精 カラカサ＝スイング(手札以外メタ)')
            if st.pending_choice is pc:
                self._finish_effect_choice(pc)
            return
        if effect_id == 'SABER_OPTIONAL_REPL':
            s_owner = st.players[int(pc.meta.get('saber_owner_id', me.player_id))]
            tgt_sid = int(pc.meta.get('saber_target_stack_id', -1))
            tgt_stack = s_owner.find_stack(tgt_sid)
            if act['kind'] == 'PASS':
                if tgt_stack is not None and tgt_stack in s_owner.battle_zone:
                    self._destroy_stack(s_owner, tgt_stack, defer_triggers=bool(pc.meta.get('defer_triggers', False)), ignore_opp_leave_immunity=bool(pc.meta.get('ignore_opp_leave_immunity', False)), skip_saber=True)
                    if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                        return
                self._finish_effect_choice(pc)
                return
            chosen_sid = pc.target_instance_ids[int(act['index'])]
            saber_ally = s_owner.find_stack(chosen_sid) if chosen_sid is not None else None
            if saber_ally is not None and saber_ally in s_owner.battle_zone:
                was_hyper_sb = saber_ally.is_hyper_active(s_owner.turn_count, st.global_turn)
                has_on_destroy = self._stack_has_dsl_trigger(s_owner, saber_ally, 'ON_DESTROY')
                has_on_leave = self._stack_has_dsl_trigger(s_owner, saber_ally, 'ON_LEAVE')
                self._restore_copied_card(saber_ally)
                s_owner.battle_zone.remove(saber_ally)
                s_owner.cannot_leave_until.pop(saber_ally.instance_id, None)
                st.elements_destroyed_this_turn += 1
                saber_cards = saber_ally.all_cards()
                for sc in saber_cards:
                    sc.tapped = False
                s_owner.graveyard.extend(saber_cards)
                self._on_cards_put_to_grave(s_owner, saber_cards)
                if has_on_destroy:
                    self._enqueue_trigger(owner_id=s_owner.player_id, trigger_type='ON_DESTROY', source_card=saber_ally.top_card, source_stack_id=None, payload={'was_hyper': was_hyper_sb})
                if has_on_leave:
                    self._enqueue_trigger(owner_id=s_owner.player_id, trigger_type='ON_LEAVE', source_card=saber_ally.top_card, source_stack_id=None, payload={'was_hyper': was_hyper_sb, 'reason': 'DESTROY'})
                st.event_log.append(f'  -> セイバー置換: 《{saber_ally.top_card.name}》を破壊して《{pc.source_card_name}》は場にとどまる')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SHIELD_SABER_OPTIONAL_REPL':
            atk_p = st.players[int(pc.meta.get('attacker_player_id', 1 - me.player_id))]
            def_p = st.players[int(pc.meta.get('defender_id', me.player_id))]
            brk_cnt = int(pc.meta.get('break_count', 1))
            brk_reason = str(pc.meta.get('break_reason', ''))
            brk_resume = dict(pc.meta.get('break_resume_meta') or {})
            atk_id = pc.meta.get('break_attacker_id')
            atk_stk = atk_p.find_stack(atk_id) if atk_id is not None else None
            allow_ch = bool(pc.meta.get('allow_choose', True))
            if act['kind'] == 'PASS':
                opened_b = self._break_shields(atk_p, def_p, brk_cnt, reason=brk_reason, resume_meta=brk_resume, attacker=atk_stk, allow_choose=allow_ch, skip_shield_saber=True)
                if opened_b or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or st.phase == 'GAME_OVER':
                    return
                self._finish_effect_choice(pc)
                return
            chosen_sid = pc.target_instance_ids[int(act['index'])]
            ss_ally = def_p.find_stack(chosen_sid) if chosen_sid is not None else None
            if ss_ally is not None and ss_ally in def_p.battle_zone:
                was_hyper_ss = ss_ally.is_hyper_active(def_p.turn_count, st.global_turn)
                has_on_destroy = self._stack_has_dsl_trigger(def_p, ss_ally, 'ON_DESTROY')
                self._restore_copied_card(ss_ally)
                def_p.battle_zone.remove(ss_ally)
                def_p.cannot_leave_until.pop(ss_ally.instance_id, None)
                st.elements_destroyed_this_turn += 1
                ss_cards = ss_ally.all_cards()
                for sc in ss_cards:
                    sc.tapped = False
                def_p.graveyard.extend(ss_cards)
                self._on_cards_put_to_grave(def_p, ss_cards)
                if has_on_destroy:
                    self._enqueue_trigger(owner_id=def_p.player_id, trigger_type='ON_DESTROY', source_card=ss_ally.top_card, source_stack_id=None, payload={'was_hyper': was_hyper_ss})
                st.event_log.append(f'  -> シールド・セイバー置換: 《{ss_ally.top_card.name}》を破壊してシールドブレイクを1つ防いだ')
                brk_cnt -= 1
            if brk_cnt > 0:
                opened_b = self._break_shields(atk_p, def_p, brk_cnt, reason=brk_reason, resume_meta=brk_resume, attacker=atk_stk, allow_choose=allow_ch, skip_shield_saber=False)
                if opened_b or (st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None) or st.phase == 'GAME_OVER':
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SELECT_MANA_PAYMENT':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] マナ支払いキャンセル: 《{pc.source_card_name}》')
                self._finish_effect_choice(pc)
                return
            idx = int(act['index'])
            chosen_uid = pc.target_instance_ids[idx] if idx < len(pc.target_instance_ids) else pc.candidates[idx].uid
            mana_card = next((c for c in me.mana_zone if c.uid == chosen_uid and (not c.tapped)), None)
            if mana_card is None:
                self._finish_effect_choice(pc)
                return
            mana_card.tapped = True
            tapped_uids = list(pc.meta.get('tapped_uids') or [])
            tapped_uids.append(mana_card.uid)
            tapped_civ_masks = list(pc.meta.get('tapped_civ_masks') or [])
            paid_value = int(pc.meta.get('paid_value', 0))
            total_cost = int(pc.meta.get('total_cost', 0))
            req_civs = Civ(int(pc.meta.get('req_civs_int', 0)))
            crystal_soul = int(pc.meta.get('crystal_soul', 0))
            face_down_only = bool(pc.meta.get('face_down_only', False))
            exclude_uid = pc.meta.get('exclude_uid')
            allow_cancel = bool(pc.meta.get('allow_cancel', False))
            if me.is_mana_face_down(mana_card):
                paid_value += 1 if face_down_only else max(1, crystal_soul)
            else:
                paid_value += 1
                tapped_civ_masks.append(int(mana_card.card_def.civs))
            rem_after = max(0, total_cost - paid_value)
            if face_down_only and rem_after <= 0 or (not face_down_only and is_mana_payment_satisfied(tapped_civ_masks, rem_after, req_civs)):
                st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else me.player_id
                st.phase = pc.return_phase
                self._finalize_after_mana_payment(me, dict(pc.meta.get('payment_payload') or {}))
                return
            self._open_next_mana_payment_choice(me, total_cost=total_cost, req_civs=req_civs, source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player if pc.return_decision_player is not None else me.player_id, tapped_uids=tapped_uids, tapped_civ_masks=tapped_civ_masks, paid_value=paid_value, crystal_soul=crystal_soul, face_down_only=face_down_only, exclude_uid=exclude_uid, allow_cancel=allow_cancel, payment_payload=dict(pc.meta.get('payment_payload') or {}))
            return
        if effect_id == 'SELECT_NEO_EVO_TARGET':
            card = pc.pool[0] if pc.pool else None
            if card is not None:
                evo_target = None
                if act['kind'] != 'PASS':
                    tid = pc.target_instance_ids[act['index']]
                    evo_target = me.find_stack(tid) if tid is not None else None
                stack = self._enter_battle_zone(me, card, evo_target=evo_target, tapped=bool(pc.meta.get('neo_tapped', False)), from_ninja_strike=bool(pc.meta.get('neo_from_ninja_strike', False)), from_zone=str(pc.meta.get('neo_from_zone', 'HAND')), skip_replacement=True, paid_mana=pc.meta.get('neo_paid_mana'))
                prefix = str(pc.meta.get('neo_log_prefix', ''))
                pfx = f'{prefix} / ' if prefix else ''
                if evo_target is not None:
                    st.event_log.append(f'  -> {pfx}NEO/G-NEO進化: 《{card.name}》を進化させて出した（構成:{stack.total_cards}枚）')
                else:
                    st.event_log.append(f'  -> {pfx}NEO/G-NEO非進化: 《{card.name}》を通常通り出した')
                self._finalize_deployed_creature(me, card, stack, grant_sa=bool(pc.meta.get('neo_grant_sa', False)), return_to_deck_bottom_eot=bool(pc.meta.get('neo_return_eot', False)), allow_final_revolution=bool(pc.meta.get('neo_allow_fr', False)), from_ddd=bool(pc.meta.get('neo_from_ddd', False)), enqueue_on_play=bool(pc.meta.get('neo_enqueue_on_play', True)), is_st_plus=bool(pc.meta.get('neo_is_st_plus', False)))
            rem_broken = list(pc.meta.get('neo_remaining_broken') or [])
            if rem_broken:
                after_cont = dict(pc.meta.get('neo_after_shield_break_cont') or {})
                opened = self._open_next_shield_break_choice(me, rem_broken, resume_meta=after_cont)
                if opened:
                    return
                if after_cont:
                    st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
                    st.phase = pc.return_phase
                    prev_post = after_cont.get('prev_post_cont')
                    ap_only_flag = bool(prev_post and prev_post.get('ap_only_triggers') or after_cont.get('ap_only_triggers'))
                    if st.pending_triggers:
                        st.post_triggers_continuation = after_cont
                        if self._drain_pending_triggers(ap_only=ap_only_flag):
                            return
                        st.post_triggers_continuation = None
                    self._run_continuation(after_cont)
                    return
            pg_rem = list(pc.meta.get('neo_president_rem_civs') or [])
            pg_src = pc.meta.get('neo_president_source_card')
            if pg_src is not None and pg_rem:
                if self._open_president_golphan_choice(me, pg_src, pg_rem, pc.return_phase):
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'ATTACK_END_UNTAP_CHOICE':
            tid = pc.target_instance_ids[act['index']]
            tgt = me.find_stack(tid) if tid is not None else None
            if tgt is not None:
                self._set_stack_tapped(me, tgt, False)
                st.event_log.append(f'  -> 攻撃終了時アンタップ: 《{tgt.top_card.name}》をアンタップ')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SELECT_TRIGGER_ORDER':
            trig_ids = list(pc.meta.get('trigger_ids') or [])
            chosen_tid = trig_ids[act['index']]
            match_idx = next((i for i, t in enumerate(st.pending_triggers) if t.trigger_id == chosen_tid), None)
            st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
            safe_ret_phase = self._sanitize_return_phase(pc.return_phase)
            st.phase = safe_ret_phase
            if match_idx is not None:
                trig = st.pending_triggers.pop(match_idx)
                self._execute_single_trigger(trig, ret_phase=safe_ret_phase)
                self._check_state_based_actions()
                if self._has_active_choice_or_game_over():
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_DDD':
            attacker_id = int(pc.meta.get('attacker_id') or -1)
            target_id = pc.meta.get('target_id')
            declared_uids = list(pc.meta.get('declared_ddd_uids') or [])
            st.decision_player = me.player_id
            st.phase = 'ATTACK_DECLARE'
            attacker = me.find_stack(attacker_id)
            if act['kind'] == 'PASS':
                if not declared_uids:
                    st.event_log.append(f'[{me.name}] D・D・D宣言なし')
                if attacker is not None:
                    self._step_attack_rev_change(me, opp, attacker, target_id)
                return
            idx = act['index']
            chosen = pc.candidates[idx]
            src_zones = list(pc.meta.get('ddd_src_zones') or [])
            src_zone = src_zones[idx] if idx < len(src_zones) else 'hand'
            declared_uids.append(chosen.uid)
            st.event_log.append(f'[{me.name}] D・D・D使用宣言: 《{chosen.name}》（待機状態）')
            self._enqueue_trigger(owner_id=me.player_id, trigger_type='DDD_RESOLVE', source_card=chosen, payload={'src_zone': src_zone, 'attacker_id': attacker_id})
            if attacker is not None:
                self._step_attack_ddd(me, opp, attacker, target_id, declared_ddd_uids=declared_uids)
            return
        if effect_id == 'SSX_SHIELD_LEAVE_REPL':
            atk_p = st.players[int(pc.meta['attacker_player_id'])]
            def_p = st.players[int(pc.meta['defender_id'])]
            brk = int(pc.meta['break_count'])
            reason = str(pc.meta.get('break_reason', ''))
            res_meta = dict(pc.meta.get('break_resume_meta') or {})
            atk_id = pc.meta.get('break_attacker_id')
            atk_stk = atk_p.find_stack(atk_id) if atk_id is not None else None
            allow_choose = bool(pc.meta.get('allow_choose', True))
            if act['kind'] == 'PASS':
                self._finish_effect_choice(pc)
                self._break_shields(atk_p, def_p, brk, reason=reason, resume_meta=res_meta, attacker=atk_stk, allow_choose=allow_choose, skip_shield_saber=True)
                return
            tid = pc.target_instance_ids[int(act['index'])]
            stk = def_p.find_stack(int(tid)) if tid is not None else None
            if stk is not None and stk.under_cards:
                moved = list(stk.under_cards)
                stk.under_cards.clear()
                for c in moved:
                    c.tapped = False
                    def_p.graveyard.append(c)
                self._on_cards_put_to_grave(def_p, moved)
                st.event_log.append(f'  -> 超魂X置換: 《{stk.top_card.name}》の下のカード{len(moved)}枚を墓地に置きブレイクを1つ防いだ')
                brk -= 1
            self._finish_effect_choice(pc)
            if brk > 0:
                self._break_shields(atk_p, def_p, brk, reason=reason, resume_meta=res_meta, attacker=atk_stk, allow_choose=allow_choose, skip_shield_saber=False)
            return
        if effect_id == 'OPP_ENTER_REPLACE_CHOICE':
            ent_owner = st.players[int(pc.meta['enter_owner_id'])]
            from_zone = str(pc.meta.get('from_zone', 'HAND'))
            card = pc.pool[0]
            if act['kind'] == 'PASS':
                self._finish_effect_choice(pc)
                self._enter_battle_zone(ent_owner, card, from_zone=from_zone, skip_replacement=True)
                return
            hs_id = pc.meta.get('hook_stack_id')
            hs = me.find_stack(int(hs_id)) if hs_id is not None else None
            if hs is not None:
                setattr(hs, 'used_opp_enter_repl_turn', st.global_turn)
            card.tapped = False
            ent_owner.graveyard.append(card)
            self._on_cards_put_to_grave(ent_owner, [card])
            st.event_log.append(f'  -> {pc.source_card_name}置換: 《{card.name}》は場に出るかわりに墓地へ')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_ATTACK_CHANCE':
            attacker_id = int(pc.meta.get('attacker_id') or -1)
            target_id = pc.meta.get('target_id')
            declared_uids = list(pc.meta.get('declared_ac_uids') or [])
            st.decision_player = me.player_id
            st.phase = 'ATTACK_DECLARE'
            attacker = me.find_stack(attacker_id)
            if act['kind'] == 'PASS':
                if not declared_uids:
                    st.event_log.append(f'[{me.name}] アタック・チャンス宣言なし')
                self._step_resolve_attack_triggers_ap(me, opp, attacker_id, target_id)
                return
            chosen = pc.candidates[act['index']]
            declared_uids.append(chosen.uid)
            st.event_log.append(f'[{me.name}] アタック・チャンス使用宣言: 《{chosen.name}》（待機状態）')
            self._enqueue_trigger(owner_id=me.player_id, trigger_type='ATTACK_CHANCE_RESOLVE', source_card=chosen, payload={'attacker_id': attacker_id})
            if attacker is not None:
                self._step_attack_chance(me, opp, attacker, target_id, declared_ac_uids=declared_uids)
            else:
                self._step_resolve_attack_triggers_ap(me, opp, attacker_id, target_id)
            return
        if effect_id == 'W03_ON_BREAK_SHIELDIZE_PICK':
            idx = int(act['index'])
            if idx == 0 and pc.meta.get('has_deck_top') and me.deck:
                c = me.deck.pop(0)
                c.tapped = False
                self._add_shield_card(me, c)
                st.event_log.append(f'  -> ブレイク時シールド化: 山札の上から1枚をシールド化')
            else:
                chosen = pc.candidates[idx]
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    self._add_shield_card(me, chosen)
                    st.event_log.append(f'  -> ブレイク時シールド化: 手札から《{chosen.name}》をシールド化')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_REV_CHANGE':
            attacker_id = int(pc.meta.get('attacker_id') or -1)
            target_id = pc.meta.get('target_id')
            st.decision_player = me.player_id
            st.phase = 'ATTACK_DECLARE'
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] 革命チェンジ宣言なし')
            else:
                chosen = pc.candidates[act['index']]
                st.event_log.append(f'[{me.name}] 革命チェンジ使用宣言: 《{chosen.name}》（待機状態）')
                self._enqueue_trigger(owner_id=me.player_id, trigger_type='REV_CHANGE_RESOLVE', source_card=chosen, payload={'attacker_id': attacker_id})
            attacker = me.find_stack(attacker_id)
            if attacker is not None:
                self._step_attack_chance(me, opp, attacker, target_id, declared_ac_uids=[])
            else:
                self._step_resolve_attack_triggers_ap(me, opp, attacker_id, target_id)
            return
        if effect_id == 'STAY_BURST_DISCARD':
            chosen = pc.candidates[act['index']]
            stack_id = pc.meta.get('stay_burst_stack_id')
            if chosen in me.hand:
                me.hand.remove(chosen)
                chosen.tapped = False
                me.graveyard.append(chosen)
                st.event_log.append(f'  -> ステイ・バーストコスト: 《{chosen.name}》を手札から捨てた')
            self._finish_effect_choice(pc)
            if stack_id is not None and chosen in me.graveyard:
                sb_stack = me.find_stack(int(stack_id))
                if sb_stack is not None:
                    self._cast_twinpact_spell_in_place(me, sb_stack)
            return
        if effect_id == 'INTERRUPT_COUNTERATTACK':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] 逆転撃宣言なし')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.hand:
                sp = get_compiled_spec(chosen.card_def)
                ca_cost = sp.counterattack_cost if sp.counterattack_cost is not None else chosen.card_def.cost
                ca_civs = sp.counterattack_civs
                if self._can_pay_mana(me, ca_cost, ca_civs):
                    self._begin_mana_payment(me, ca_cost, ca_civs, source_card_name=chosen.name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player if pc.return_decision_player is not None else st.turn_player, allow_cancel=False, payment_payload={'payment_kind': 'COUNTERATTACK', 'card_uid': chosen.uid, 'ca_cost': ca_cost, 'pc_return_phase': pc.return_phase, 'pc_return_dp': pc.return_decision_player})
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_NINJA_CHANGE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] ニンジャ・チェンジ宣言なし')
                self._finish_effect_choice(pc)
                return
            idx = act['index']
            chosen = pc.candidates[idx]
            swap_id = pc.target_instance_ids[idx]
            swap_stk = me.find_stack(swap_id) if swap_id is not None else None
            if chosen in me.hand and swap_stk is not None and (swap_stk in me.battle_zone):
                can_swap, block_reason = self._can_execute_swap(me, swap_stk, chosen, from_zone='NINJA_CHANGE', leave_dest='HAND', is_summon=False, paid_mana=False)
                if not can_swap:
                    st.event_log.append(f'[{me.name}] ニンジャ・チェンジ不発(CR 701.26b): 《{chosen.name}》（{block_reason}により入れ替え失敗・両クリーチャー状態変化なし）')
                    self._finish_effect_choice(pc)
                    return
                me.hand.remove(chosen)
                self._restore_copied_card(swap_stk)
                me.battle_zone.remove(swap_stk)
                me.cannot_leave_until.pop(swap_stk.instance_id, None)
                for sc in swap_stk.all_cards():
                    sc.tapped = False
                    me.hand.append(sc)
                st.ninja_strike_used_this_attack = True
                st.event_log.append(f'[{me.name}] ニンジャ・チェンジ発動: 《{swap_stk.top_card.name}》を手札に戻し《{chosen.name}》を出した')
                _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='NINJA_CHANGE', paid_mana=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta={k: pc.meta.get(k) for k in ('resume_stage', 'attacker_id', 'target_id', 'blocker_id') if pc.meta.get(k) is not None}, log_prefix='ニンジャ・チェンジ')
                if opened_neo:
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_NINJA_STRIKE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] ニンジャ・ストライク宣言なし')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.hand and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, chosen.card_def)):
                me.hand.remove(chosen)
                st.ninja_strike_used_this_attack = True
                st.event_log.append(f'[{me.name}] ウラ・ニンジャ・ストライク発動: 《{chosen.name}》を無料召喚')
                _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='HAND', from_ninja_strike=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta={k: pc.meta.get(k) for k in ('resume_stage', 'attacker_id', 'target_id', 'blocker_id') if pc.meta.get(k) is not None}, log_prefix='ニンジャ・ストライク')
                if opened_neo:
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SELECT_BREAK_SHIELD':
            defender_id = int(pc.meta.get('break_defender_id', 1 - me.player_id))
            defender = st.players[defender_id]
            picked_uids: list[int] = list(pc.meta.get('break_picked_uids') or [])
            rem = int(pc.meta.get('break_remaining', 1))
            chosen = pc.candidates[act['index']]
            if chosen.uid not in picked_uids:
                picked_uids.append(chosen.uid)
                rem -= 1
            avail = [(idx, sh) for idx, sh in enumerate(defender.shields) if sh.uid not in picked_uids]
            if rem > 0 and avail:
                cands = [sh for _, sh in avail]
                labels = [f'[ブレイク] シールド{idx + 1}（表向き: 《{sh.name}》）' if sh.uid in defender.face_up_shield_uids else f'[ブレイク] シールド{idx + 1}（裏向き）' for idx, sh in avail]
                next_meta = dict(pc.meta)
                next_meta['break_picked_uids'] = picked_uids
                next_meta['break_remaining'] = rem
                self._open_effect_choice(PendingChoice(effect_id='SELECT_BREAK_SHIELD', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'ブレイクする{defender.name}のシールドを選んでください（残り{rem}枚）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=False, return_phase=pc.return_phase, meta=next_meta, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            atk_id = pc.meta.get('break_attacker_id')
            attacker_stk = me.find_stack(int(atk_id)) if atk_id is not None else None
            reason = str(pc.meta.get('break_reason', ''))
            break_resume = dict(pc.meta.get('break_resume_meta') or {})
            st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
            st.phase = self._sanitize_return_phase(pc.return_phase)
            opened = self._execute_break_shields_by_uids(me, defender, picked_uids, reason=reason, resume_meta=break_resume, attacker=attacker_stk)
            if opened or self._has_active_choice_or_game_over():
                return
            if break_resume:
                self._run_continuation(break_resume)
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_SHIELD_BREAK':
            if st.shield_break_stack:
                frame = st.shield_break_stack[-1]
                remaining_broken: list[CardInstance] = frame['remaining_broken']
            else:
                remaining_broken = list(pc.pool)
                frame = {'defender_id': me.player_id, 'remaining_broken': remaining_broken, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'after_cont': {k: pc.meta.get(k) for k in ('resume_stage', 'attacker_id', 'target_id', 'remaining_yamata', 'prev_post_cont') if pc.meta.get(k) is not None}}
                st.shield_break_stack.append(frame)
            if act['kind'] == 'PASS':
                rem_copy = list(remaining_broken)
                remaining_broken.clear()
                for c in rem_copy:
                    c.tapped = False
                    me.hand.append(c)
                if rem_copy:
                    st.event_log.append(f'[{me.name}] ST/GS宣言終了（残り{len(rem_copy)}枚を手札へ）')
                self._resume_shield_break_stack()
                return
            chosen = pc.candidates[act['index']]
            choice_kind_tag = pc.meta.get('item_kinds', [])[act['index']]
            if chosen in remaining_broken:
                remaining_broken.remove(chosen)
            if choice_kind_tag == 'GS':
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'[{me.name}] G・ストライク宣言: 《{chosen.name}》')
                opp_creatures = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed) and (not self._is_untargetable(opp, s))]
                if opp_creatures:
                    gs_meta = dict(pc.meta)
                    gs_meta['interrupt_type'] = 'GUARD_STRIKE'
                    self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_GS_TARGET', choice_kind='TARGET_CREATURE', source_card_name=chosen.name, prompt='G・ストライク: このターン攻撃できなくする相手クリーチャーを1体選んでください', candidates=[s.top_card for s in opp_creatures], target_instance_ids=[s.instance_id for s in opp_creatures], candidate_labels=[f'[攻撃不可] {s.top_card.name}（P:{s.effective_power()}）' for s in opp_creatures], allow_pass=False, return_phase=frame['return_phase'], pool=list(remaining_broken), meta=gs_meta, owner_id=me.player_id, return_decision_player=frame['return_decision_player']))
                    return
                self._resume_shield_break_stack()
                return
            chosen.tapped = False
            if choice_kind_tag == 'ST_SPELL_SIDE':
                cd = chosen.card_def
                sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
                sp_civs = cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs
                sp_name = cd.spell_side_name or cd.name
                if not self._can_player_cast_spell(me, spell_cost=sp_cost):
                    me.hand.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー不発(呪文ロック): 《{sp_name}》を手札へ')
                else:
                    me.spells_cast_this_turn += 1
                    spell_view = CardDef(card_id=cd.card_id if get_trigger_handler(cd.card_id, 'SPELL_RESOLVE') is not None else f'{cd.card_id}__spell_side', numeric_id=cd.numeric_id, name=sp_name, card_type=CardType.SPELL, civs=sp_civs, cost=sp_cost, text=cd.spell_side_text or cd.text)
                    spell_inst = CardInstance(uid=chosen.uid, card_def=spell_view, tapped=False)
                    _st_sp_side = get_compiled_spec(spell_view)
                    _st_sp_base = get_compiled_spec(cd)
                    _has_sst = _st_sp_side.super_shield_trigger or _st_sp_base.super_shield_trigger
                    _has_stp = _st_sp_side.shield_trigger_plus or _st_sp_base.shield_trigger_plus
                    is_st_plus = _has_sst and len(me.shields) == 0 or (_has_stp and st.turn_player != me.player_id and (st.current_break_count >= 2))
                    self._begin_resolving_spell(me, chosen, spell_spec=_st_sp_side, in_shield_frame=True)
                    frame['resolving_spell_card'] = chosen
                    frame['resolving_spell_owner_id'] = me.player_id
                    frame['pending_st_plus_card'] = spell_inst if is_st_plus else None
                    st.event_log.append(f'[{me.name}] S・トリガー発動(呪文側): 《{sp_name}》')
                    st.phase = self._sanitize_return_phase(frame.get('return_phase'))
                    st.decision_player = frame['return_decision_player'] if frame['return_decision_player'] is not None else st.turn_player
                    execute_triggered_effects(self, me.player_id, spell_view, 'SPELL_RESOLVE', source_stack=None, source_card=spell_inst, return_phase=st.phase, return_decision_player=me.player_id)
                    if self._has_active_choice_or_game_over():
                        return
                    if any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)):
                        if self._drain_pending_triggers(spells_only=True):
                            return
                    if self._finalize_frame_resolving_spell(frame):
                        return
            elif chosen.card_def.card_type == CardType.SPELL:
                if not self._can_player_cast_spell(me, spell_cost=chosen.card_def.cost):
                    me.hand.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー不発(一音ロック): 《{chosen.name}》を手札へ')
                else:
                    me.spells_cast_this_turn += 1
                    self._begin_resolving_spell(me, chosen, in_shield_frame=True)
                    _st_sp = get_compiled_spec(chosen.card_def)
                    is_st_plus = _st_sp.super_shield_trigger and len(me.shields) == 0 or (_st_sp.shield_trigger_plus and st.turn_player != me.player_id and (st.current_break_count >= 2))
                    frame['resolving_spell_card'] = chosen
                    frame['resolving_spell_owner_id'] = me.player_id
                    frame['pending_st_plus_card'] = chosen if is_st_plus else None
                    st.event_log.append(f'[{me.name}] S・トリガー発動: 《{chosen.name}》')
                    st.phase = self._sanitize_return_phase(frame.get('return_phase'))
                    st.decision_player = frame['return_decision_player'] if frame['return_decision_player'] is not None else st.turn_player
                    self._apply_simple_card_effect(me, chosen, None)
                    if self._has_active_choice_or_game_over():
                        return
                    if any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)):
                        if self._drain_pending_triggers(spells_only=True):
                            return
                    if self._finalize_frame_resolving_spell(frame):
                        return
            elif chosen.card_def.card_type == CardType.CASTLE:
                st.event_log.append(f'[{me.name}] S・トリガー発動(G城): 《{chosen.name}》')
                me.shields.append(chosen)
                me.face_up_shield_uids.add(chosen.uid)
                if get_trigger_handler(chosen.card_id, 'ON_PLAY') is not None:
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen)
            elif len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, chosen.card_def):
                if chosen.card_def.card_type == CardType.CREATURE and (not self._can_player_play_creature(me)):
                    me.hand.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー不発(一音ロック): 《{chosen.name}》を手札へ')
                else:
                    st.event_log.append(f'[{me.name}] S・トリガー発動: 《{chosen.name}》')
                    _st_sp = get_compiled_spec(chosen.card_def)
                    is_st_plus = _st_sp.super_shield_trigger and len(me.shields) == 0 or (_st_sp.shield_trigger_plus and st.turn_player != me.player_id and (st.current_break_count >= 2))
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='HAND', is_st_plus=is_st_plus, return_phase=frame['return_phase'], return_decision_player=frame['return_decision_player'], resume_meta=None, log_prefix='S・トリガー')
                    if opened_neo:
                        return
            else:
                me.hand.append(chosen)
            self._resume_shield_break_stack()
            return
        if effect_id == 'INTERRUPT_GS_TARGET':
            if act['kind'] != 'PASS':
                tid = pc.target_instance_ids[act['index']]
                target = opp.find_stack(tid) if tid is not None else None
                if target is not None:
                    self._notify_creature_targeted_by_opp(opp, target)
                    target.cannot_attack_until_global_turn = st.global_turn
                    st.event_log.append(f'  -> G・ストライク効果: 《{target.top_card.name}》はこのターン攻撃できない')
            if st.shield_break_stack:
                self._resume_shield_break_stack()
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_OPP_TURN_END':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] 相手ターン終了時の手札宣言なし')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.hand:
                me.hand.remove(chosen)
                me.spells_cast_this_turn += 1
                self._begin_resolving_spell(me, chosen)
                st.event_log.append(f'[{me.name}] 相手ターン終了時宣言: 《{chosen.name}》をコストを支払わずに詠唱！')
                self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_HAND_TRIGGER':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.hand and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, chosen.card_def)):
                    me.hand.remove(chosen)
                    st.event_log.append(f'[{me.name}] 手札誘発: 《{chosen.name}》をコストを支払わずに出した')
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='HAND_TRIGGER', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix='手札誘発')
                    if opened_neo:
                        return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'JA_GANTEI_EOT_BOUNCE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'  -> {pc.source_card_name}終了時効果: 戻さない')
                self._finish_effect_choice(pc)
                return
            tid = pc.target_instance_ids[act['index']]
            target = me.find_stack(tid) if tid is not None else None
            if target is None or target not in me.battle_zone:
                self._finish_effect_choice(pc)
                return
            chosen_name = target.top_card.name
            if self._has_leave_immunity(me, target):
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen_name}》は離れない耐性で場にとどまる（名前《{chosen_name}》を参照）')
            elif target.top_card.card_def.is_g_neo and target.is_evolution:
                moved_under = list(target.under_cards)
                target.under_cards.clear()
                for uc in moved_under:
                    uc.tapped = False
                    me.hand.append(uc)
                st.event_log.append(f'  -> {pc.source_card_name}効果: G-NEO置換により《{chosen_name}》は場にとどまり下カードが手札へ（名前《{chosen_name}》を参照）')
                if moved_under and self._stack_has_dsl_trigger(me, target, 'ON_UNDER_LEAVE'):
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_UNDER_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
            else:
                self._restore_copied_card(target)
                me.battle_zone.remove(target)
                me.cannot_leave_until.pop(target.instance_id, None)
                for c in target.all_cards():
                    c.tapped = False
                    me.hand.append(c)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen_name}》を手札に戻した')
                if self._stack_has_dsl_trigger(me, target, 'ON_LEAVE'):
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)
            same_name_cands = [c for c in me.hand if c.card_def.card_type == CardType.CREATURE and c.name == chosen_name and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, c.card_def))]
            if same_name_cands and self._can_player_play_creature(me):
                self._open_effect_choice(PendingChoice(effect_id='JA_GANTEI_EOT_PLAY', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'～邪眼帝～終了時: 《{chosen_name}》と同名のクリーチャーを手札から1体出しますか？（任意）', candidates=same_name_cands, target_instance_ids=[None] * len(same_name_cands), candidate_labels=[f'[手札から出す] {c.name}（コスト{c.card_def.cost}）' for c in same_name_cands], allow_pass=True, pass_label='出さない', return_phase=pc.return_phase, meta={'chosen_name': chosen_name}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'JA_GANTEI_EOT_PLAY':
            if act['kind'] == 'PASS':
                st.event_log.append(f'  -> {pc.source_card_name}終了時効果: 同名クリーチャーを出さない')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.hand and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, chosen.card_def)):
                me.hand.remove(chosen)
                _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='HAND', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix='～邪眼帝～')
                if opened_neo:
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'AKANE_ASAGI_KOHAKU_LOOK2':
            step = pc.meta.get('step', 'PICK_DEST')
            chosen = pc.candidates[act['index']]
            if step == 'PICK_CARD':
                self._open_effect_choice(PendingChoice(effect_id='AKANE_ASAGI_KOHAKU_LOOK2', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt=f'《{chosen.name}》を手札に加えるか、マナゾーンに置くか選んでください', candidates=[chosen, chosen], target_instance_ids=[None, None], candidate_labels=[f'[手札に加える] {chosen.name}（コスト{chosen.card_def.cost}）', f'[マナゾーンに置く] {chosen.name}（コスト{chosen.card_def.cost}）'], allow_pass=False, return_phase=pc.return_phase, pool=list(pc.pool), meta={'step': 'PICK_DEST', 'dests': ['hand', 'mana']}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            dest = pc.meta.get('dests', ['hand'] * len(pc.candidates))[act['index']]
            chosen.tapped = False
            if dest == 'mana':
                self._put_to_mana(me, chosen)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》をマナゾーンに置き、残りを山札の下へ')
            else:
                me.hand.append(chosen)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を手札に加え、残りを山札の下へ')
            for rem in pc.pool:
                if rem is not chosen:
                    me.deck.append(rem)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'CANZONE_ON_DESTROY':
            under_uids = set(pc.meta.get('under_uids') or [])
            moved_u = [c for c in me.graveyard if c.uid in under_uids]
            if act['kind'] == 'PASS' or not moved_u:
                st.event_log.append(f'  -> カンツォーネ破壊時: 下にあったカードを墓地に置いたままにする')
                self._finish_effect_choice(pc)
                return
            modes = list(pc.meta.get('canzone_modes') or [])
            chosen_mode = modes[act['index']] if act['index'] < len(modes) else 'SHIELDIZE'
            names_str = '・'.join((f'《{u.name}》' for u in moved_u))
            if chosen_mode == 'UNDER_CREATURE':
                tid = pc.target_instance_ids[act['index']]
                host = me.find_stack(tid) if tid is not None else None
                if host is not None and host in me.battle_zone:
                    for u in moved_u:
                        me.graveyard.remove(u)
                        u.tapped = False
                    host.add_under_cards(moved_u)
                    st.event_log.append(f'  -> カンツォーネ破壊時: 下にあった{len(moved_u)}枚（{names_str}）を《{host.top_card.name}》の下へ（構成:{host.total_cards}枚）')
                else:
                    st.event_log.append('  -> カンツォーネ破壊時: 対象のクリーチャーが場から離れたため墓地に留まった')
            else:
                for u in moved_u:
                    me.graveyard.remove(u)
                    u.tapped = False
                self._on_cards_left_grave(me, moved_u)
                top_sh = moved_u[0]
                me.shields.append(top_sh)
                me.face_up_shield_uids.add(top_sh.uid)
                if len(moved_u) > 1:
                    me.shield_under_cards.setdefault(top_sh.uid, []).extend(moved_u[1:])
                st.event_log.append(f'  -> カンツォーネ破壊時: 下にあった{len(moved_u)}枚（{names_str}）を表向きの1つのシールドとしてシールド化')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'W03_DODONGA_SST_BURN':
            if act['kind'] != 'PASS':
                tgt_pid = int(pc.meta.get('target_owner_id', opp.player_id))
                tgt_pl = st.players[tgt_pid]
                idx = int(act.get('index', 0))
                if 0 <= idx < len(pc.candidates):
                    chosen_sh = pc.candidates[idx]
                    if chosen_sh in tgt_pl.shields:
                        sh_idx = tgt_pl.shields.index(chosen_sh)
                        popped = self._pop_shield_card(tgt_pl, sh_idx, to_hand=False, allow_st=False)
                        if popped is not None:
                            popped.tapped = False
                            tgt_pl.graveyard.append(popped)
                            self._on_cards_put_to_grave(tgt_pl, [popped])
                            st.event_log.append(f'  -> ドドンガ轟キャイエス(SST): 相手シールド《{popped.name}》を墓地へ')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'MAY_ENTER_TAPPED_REPL':
            t_owner = st.players[int(pc.meta.get('owner_id', me.player_id))]
            stk = t_owner.find_stack(pc.meta.get('stack_id'))
            if int(act.get('index', 1)) == 0 and stk is not None:
                stk.tapped = True
                st.event_log.append(f'  -> 置換効果({stk.top_card.name}): タップしてバトルゾーンに出た')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'ENGINE_DECK_BOTTOM_ORDER':
            idx = int(act.get('index', 0))
            if 0 <= idx < len(pc.candidates):
                chosen = pc.candidates[idx]
                chosen.tapped = False
                me.deck.append(chosen)
                remaining = [c for c in pc.pool if c is not chosen]
                if self._open_deck_bottom_order_choice(me, remaining, source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, on_done_meta=pc.meta):
                    return
            if pc.meta.get('after_bottom_order') == 'CANZONE_SHIELD':
                opened_shield = self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=pc.source_card_name, reason='カンツォーネ(出た時)', allow_pass=True, return_phase=pc.return_phase, include_elements=True)
                if not opened_shield:
                    self._finish_effect_choice(pc)
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'CANZONE_CHOKON_RAID':
            rem_cards: list[CardInstance] = []
            if act['kind'] == 'PASS':
                rem_cards = list(pc.pool)
                st.event_log.append(f'  -> 超魂レイド({pc.source_card_name}): 下に置かず{len(pc.pool)}枚すべて山札の下へ')
            else:
                chosen = pc.candidates[act['index']]
                target_id = pc.meta.get('chokon_stack_id')
                target_stack = next((s for s in me.battle_zone if s.instance_id == target_id), None)
                if target_stack is not None:
                    chosen.tapped = False
                    target_stack.add_under_cards([chosen])
                    rem_cards = [rem for rem in pc.pool if rem is not chosen]
                    st.event_log.append(f'  -> 超魂レイド({pc.source_card_name}): 《{chosen.name}》を下に置き、残り{len(rem_cards)}枚を山札の下へ（構成:{target_stack.total_cards}枚）')
                else:
                    rem_cards = list(pc.pool)
            if self._open_deck_bottom_order_choice(me, rem_cards, source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, on_done_meta={'after_bottom_order': 'CANZONE_SHIELD'}):
                return
            opened_shield = self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=pc.source_card_name, reason='カンツォーネ(出た時)', allow_pass=True, return_phase=pc.return_phase, include_elements=True)
            if not opened_shield:
                self._finish_effect_choice(pc)
            return
        if effect_id == 'GREAT_BLUE_VISION_LOOK3':
            if act['kind'] == 'PASS':
                if len(pc.pool) >= 2:
                    self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_BOTTOM_ORDER', choice_kind='CHOOSE_CARD', source_card_name=pc.source_card_name, prompt='山札の下に置く順番を選んでください（最初に選んだカードが上側）', candidates=list(pc.pool), target_instance_ids=[None] * len(pc.pool), candidate_labels=[f'[山札下へ] {c.name}（コスト{c.card_def.cost}）' for c in pc.pool], allow_pass=False, return_phase=pc.return_phase, pool=list(pc.pool), owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
                st.event_log.append(f'  -> {pc.source_card_name}効果: 残り{len(pc.pool)}枚を山札の下へ')
                if self._open_deck_bottom_order_choice(me, list(pc.pool), source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
                    return
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            me.hand.append(chosen)
            remaining = [c for c in pc.pool if c is not chosen]
            got_c = bool(pc.meta.get('got_creature')) or chosen.card_def.card_type == CardType.CREATURE
            got_nc = bool(pc.meta.get('got_noncreature')) or chosen.card_def.card_type != CardType.CREATURE
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を手札に加えた')
            next_cands: list[CardInstance] = []
            for c in remaining:
                if not got_c and c.card_def.card_type == CardType.CREATURE or (not got_nc and c.card_def.card_type != CardType.CREATURE):
                    next_cands.append(c)
            if next_cands:
                want_label = 'クリーチャー' if not got_c else 'クリーチャーではないカード'
                self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_LOOK3', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt=f'追加で手札に加える{want_label}を選んでください（任意）', candidates=next_cands, target_instance_ids=[None] * len(next_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in next_cands], allow_pass=True, pass_label='これ以上加えない（残りを山札の下へ）', return_phase=pc.return_phase, pool=remaining, meta={'got_creature': got_c, 'got_noncreature': got_nc}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            if len(remaining) >= 2:
                self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_BOTTOM_ORDER', choice_kind='CHOOSE_CARD', source_card_name=pc.source_card_name, prompt='山札の下に置く順番を選んでください（最初に選んだカードが上側）', candidates=list(remaining), target_instance_ids=[None] * len(remaining), candidate_labels=[f'[山札下へ] {c.name}（コスト{c.card_def.cost}）' for c in remaining], allow_pass=False, return_phase=pc.return_phase, pool=list(remaining), owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            if self._open_deck_bottom_order_choice(me, list(remaining), source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'BRAIZE_GRAVE_SAC':
            idx = int(act.get('index', 0))
            if 0 <= idx < len(pc.target_instance_ids):
                sac_stk = me.find_stack(pc.target_instance_ids[idx])
                if sac_stk is not None:
                    self._destroy_stack(me, sac_stk, reason='冥幽のU ブライゼジェネレイド墓地召喚コスト')
            pg_payload = dict(pc.meta.get('play_grave_payload') or {})
            pg_payload['braize_sac_done'] = True
            st.pending_choice = None
            st.phase = 'MAIN'
            st.decision_player = me.player_id
            self._finish_manual_payment_action(me, 'PLAY_GRAVE', pg_payload)
            return
        if effect_id == 'BE_TOGETHER_LOOK6':
            if act['kind'] == 'PASS':
                if pc.meta.get('step') == 'NEO':
                    fus_cands = [c for c in pc.pool if c.card_def.is_fusioner()]
                    if fus_cands:
                        self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='手札に加えるフュージョナーを1枚選んでください', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=False, return_phase=pc.return_phase, pool=list(pc.pool), meta={'step': 'FUSIONER'}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                        return
                if self._open_deck_bottom_order_choice(me, list(pc.pool), source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
                    return
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            me.hand.append(chosen)
            remaining = [c for c in pc.pool if c is not chosen]
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を手札に加えた')
            if pc.meta.get('step') == 'NEO':
                fus_cands = [c for c in remaining if c.card_def.is_fusioner()]
                if fus_cands:
                    self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='手札に加えるフュージョナーを1枚選んでください', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=False, return_phase=pc.return_phase, pool=remaining, meta={'step': 'FUSIONER'}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            if self._open_deck_bottom_order_choice(me, list(remaining), source_card_name=pc.source_card_name, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'HYPER_SELF_REVIVE_CHOICE':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果(ハイパー破壊時): 墓地からタップして場に出た')
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='GRAVE', tapped=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix=f'{pc.source_card_name}ハイパー復活')
                    if opened_neo:
                        return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'PERFECT_IGNITION_COUNT_CHOICE':
            ref_card = pc.candidates[0]
            if act['index'] == 0:
                st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): すべてを1回ずつ使うを選択')
                self._resolve_perfect_ignition_queue(me, pc.source_card_name, ref_card, ['UNTAP_AT_ATTACK_END', 'UNTAP_4_MANA', 'MILL3_RECOVER_CREATURE'], pc)
            else:
                st.event_log.append(f'  -> {pc.source_card_name}: 2回選ぶ（同じもの可）を選択')
                self._open_perfect_ignition_mode_pick(me, pc.source_card_name, ref_card, [], pc)
            return
        if effect_id == 'PERFECT_IGNITION_MODE_PICK':
            ref_card = pc.candidates[0]
            mode_keys = ['UNTAP_AT_ATTACK_END', 'UNTAP_4_MANA', 'MILL3_RECOVER_CREATURE']
            picked = mode_keys[act['index']]
            selected = list(pc.meta.get('selected_modes') or []) + [picked]
            if len(selected) < 2:
                self._open_perfect_ignition_mode_pick(me, pc.source_card_name, ref_card, selected, pc)
            else:
                _pi_order = {'UNTAP_AT_ATTACK_END': 0, 'UNTAP_4_MANA': 1, 'MILL3_RECOVER_CREATURE': 2}
                selected.sort(key=lambda m: _pi_order.get(m, 99))
                self._resolve_perfect_ignition_queue(me, pc.source_card_name, ref_card, selected, pc)
            return
        if effect_id == 'PERFECT_IGNITION_UNTAP_TARGET':
            if act['kind'] != 'PASS':
                tid = pc.target_instance_ids[act['index']]
                tgt = me.find_stack(tid) if tid is not None else None
                if tgt is not None:
                    tgt.attack_end_untap_global_turn = st.global_turn
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 《{tgt.top_card.name}》にこのターン最初の攻撃終了時アンタップを付与')
            rem = list(pc.meta.get('remaining_modes') or [])
            ref_card = pc.pool[0] if pc.pool else pc.candidates[0]
            self._resolve_perfect_ignition_queue(me, pc.source_card_name, ref_card, rem, pc)
            return
        if effect_id == 'PERFECT_IGNITION_GRAVE_RECOVER':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 墓地から《{chosen.name}》を手札へ回収')
            rem = list(pc.meta.get('remaining_modes') or [])
            ref_card = pc.pool[0] if pc.pool else pc.candidates[0]
            self._resolve_perfect_ignition_queue(me, pc.source_card_name, ref_card, rem, pc)
            return
        if effect_id == 'GOLGY_OGER_MANA_BOOST':
            k = min(int(act['index']), len(me.deck))
            for _ in range(k):
                c = me.deck.pop(0)
                self._put_to_mana(me, c)
            st.event_log.append(f'  -> {pc.source_card_name}効果: マナ+{k}' if k > 0 else f'  -> {pc.source_card_name}効果: ブーストしない（0枚）')
            if me.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_OGER_MANA_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='マナゾーンから手札に加えるカードを選んでください（最大3枚・任意）', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=True, pass_label='マナから手札に戻さない', return_phase=pc.return_phase, meta={'remaining_picks': 3}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'GOLGY_OGER_MANA_RECOVER':
            if act['kind'] == 'PASS':
                st.event_log.append(f'  -> {pc.source_card_name}効果: マナからの回収を終了')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.mana_zone:
                me.mana_zone.remove(chosen)
                me.face_down_mana_uids.discard(chosen.uid)
            chosen.tapped = False
            me.hand.append(chosen)
            st.event_log.append(f'  -> {pc.source_card_name}効果: マナから《{chosen.name}》を手札へ回収')
            rem_picks = int(pc.meta.get('remaining_picks', 1)) - 1
            if rem_picks > 0 and me.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_OGER_MANA_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt=f'マナゾーンから手札に加えるカードを選んでください（残り最大{rem_picks}枚・任意）', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=True, pass_label='これ以上戻さない', return_phase=pc.return_phase, meta={'remaining_picks': rem_picks}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'DIAS_Z_REVIVE':
            if act['kind'] != 'PASS' and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, pc.candidates[act['index']].card_def)):
                chosen = pc.candidates[act['index']]
                src_zone_tag = pc.meta.get('src_zones', [])[act['index']]
                if src_zone_tag == 'grave' and chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                    from_zone = '墓地'
                elif src_zone_tag == 'mana' and chosen in me.mana_zone:
                    me.mana_zone.remove(chosen)
                    from_zone = 'マナ'
                else:
                    from_zone = ''
                if from_zone:
                    chosen.tapped = False
                    st.event_log.append(f'  -> ディアスZ攻撃終了時: {from_zone}から《{chosen.name}》を出してSA付与')
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='GRAVE' if src_zone_tag == 'grave' else 'MANA', grant_sa=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix='ディアスZ攻撃終了時')
                    if opened_neo:
                        return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'DAGURA_JAPANIKAN_MANA_PLAY':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.mana_zone and len(me.battle_zone) < MAX_BZ_SLOTS:
                    me.mana_zone.remove(chosen)
                    me.face_down_mana_uids.discard(chosen.uid)
                    chosen.tapped = False
                    stk = self._enter_battle_zone(me, chosen, from_zone='MANA')
                    st.event_log.append(f'  -> ダグラジャパニカン攻撃終了時: マナから《{chosen.name}》を非進化で出した')
                    if stk.instance_id > 0:
                        self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'EVERLAST_SHIELDIZE_OR_DECK':
            if act['kind'] == 'PASS':
                if me.deck:
                    src_c = pc.candidates[0] if pc.candidates else me.deck[0]
                    self._open_everlast_deck_shield_opt(me, src_c, pc.return_phase, pc.return_decision_player)
                    return
            else:
                idx = act['index']
                tgt_id = pc.target_instance_ids[idx]
                owner_ids = pc.meta.get('target_owner_ids')
                tgt_owner_id = int(owner_ids[idx]) if owner_ids and idx < len(owner_ids) else int(pc.meta.get('opp_id', 1 - me.player_id))
                tgt_owner = st.players[tgt_owner_id]
                tgt = tgt_owner.find_stack(tgt_id) if tgt_id is not None else None
                if tgt is not None:
                    self._remove_specific_opp_element(me, tgt_owner, tgt, 'shield', '天V王 エバーラスト')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'PRESIDENT_GOLPHAN_PLAY':
            rem_civs = list(pc.meta.get('remaining_civs', []))
            src_card = pc.meta.get('source_card')
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.hand and self._can_player_play_creature(me):
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    st.event_log.append(f'  -> 竜社長 ゴルファウンデーション効果: 手札から《{chosen.name}》を出した')
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='EFFECT_HAND', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta={'neo_president_rem_civs': rem_civs, 'neo_president_source_card': src_card}, log_prefix='竜社長 ゴルファウンデーション')
                    if opened_neo:
                        return
            if src_card is not None and rem_civs:
                if self._open_president_golphan_choice(me, src_card, rem_civs, pc.return_phase):
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'DRACHE_TUCK_TAMASEED':
            if act['kind'] != 'PASS':
                tama_id = pc.meta.get('tamaseed_stack_id')
                host_id = pc.target_instance_ids[act['index']]
                tama_stk = me.find_stack(int(tama_id)) if tama_id is not None else None
                host_stk = me.find_stack(host_id) if host_id is not None else None
                if tama_stk is not None and host_stk is not None and (tama_stk in me.battle_zone) and (host_stk in me.battle_zone):
                    me.battle_zone.remove(tama_stk)
                    me.cannot_leave_until.pop(tama_stk.instance_id, None)
                    host_stk.add_under_cards(tama_stk.all_cards())
                    st.event_log.append(f"  -> 創世竜 Drache der'Zen効果: 《{tama_stk.top_card.name}》を《{host_stk.top_card.name}》の下へ置いた")
            self._finish_effect_choice(pc)
            return
        if effect_id in ('URU_JEWEL_EVOLVE', 'SVELNIR_EVOLVE'):
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                base_id = pc.meta.get('base_stack_id')
                base_stk = me.find_stack(int(base_id)) if base_id is not None else None
                src_list = me.hand if effect_id == 'URU_JEWEL_EVOLVE' else me.graveyard
                src_zone = 'HAND' if effect_id == 'URU_JEWEL_EVOLVE' else 'GRAVE'
                if chosen in src_list and base_stk is not None and (base_stk in me.battle_zone) and self._can_player_play_creature(me):
                    src_list.remove(chosen)
                    chosen.tapped = False
                    stk = self._enter_battle_zone(me, chosen, evo_target=base_stk, from_zone=src_zone)
                    if stk.instance_id > 0:
                        self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》をこの上に進化させた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'HYDRO_BISMARCK_TOPDECK':
            chosen = pc.candidates[act['index']]
            if chosen in me.hand:
                me.hand.remove(chosen)
            chosen.tapped = False
            me.deck.insert(0, chosen)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を山札の上へ置いた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SSX_EXEC_NONCREATURE_4':
            if act['kind'] != 'PASS':
                idx = act['index']
                chosen = pc.candidates[idx]
                mode = (pc.meta.get('exec_modes') or ['SPELL'])[idx]
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    if mode in ('SPELL', 'TWINPACT_SPELL'):
                        me.spells_cast_this_turn += 1
                        st.resolving_zone.append(chosen)
                        self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen, source_stack_id=None, payload={'as_spell_side': mode == 'TWINPACT_SPELL'})
                        st.event_log.append(f'  -> {pc.source_card_name}: 《{chosen.name}》を無料詠唱')
                    else:
                        stk = self._enter_battle_zone(me, chosen, from_zone='HAND')
                        if stk.instance_id > 0:
                            self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
                        st.event_log.append(f'  -> {pc.source_card_name}: 《{chosen.name}》を無料実行')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SSX_GRAVE_RETURN':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                    chosen.tapped = False
                    me.hand.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}: 《{chosen.name}》を墓地から手札へ戻した')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'ZENAKU_DISCARD':
            discarded = int(pc.meta.get('discarded_count', 0))
            max_disc = int(pc.meta.get('max_discards', 2))
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    me.graveyard.append(chosen)
                    self._on_cards_put_to_grave(me, [chosen])
                    discarded += 1
                    st.event_log.append(f'  -> 世紀末の善悪効果: 手札から《{chosen.name}》を捨てた（{discarded}/{max_disc}枚目）')
                if discarded < max_disc and me.hand:
                    self._open_effect_choice(PendingChoice(effect_id='ZENAKU_DISCARD', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'～世紀末の善悪～効果: もう1枚手札から捨てるカードを選んでください（現在{discarded}枚・終了可）', candidates=list(me.hand), target_instance_ids=[None] * len(me.hand), candidate_labels=[f'[捨てる] {c.name}（コスト{c.card_def.cost}）' for c in me.hand], allow_pass=True, pass_label=f'捨てるのを終了する（{discarded}枚で確定）', return_phase=pc.return_phase, meta={'discarded_count': discarded, 'max_discards': max_disc}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            opp_disc = 0
            for _ in range(min(discarded, len(opp.hand))):
                r_idx = random.Random(st.seed + st.global_turn * 131 + len(opp.hand)).randrange(len(opp.hand))
                oc = opp.hand.pop(r_idx)
                oc.tapped = False
                opp.graveyard.append(oc)
                opp_disc += 1
                self._on_opp_cards_discarded(me, opp, [oc])
                self._on_cards_put_to_grave(opp, [oc])
            st.event_log.append(f'  -> 世紀末の善悪効果: 3ドロー・{discarded}枚捨て・相手{opp_disc}ランダムハンデス')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'GOLGY_NEXT_DDD_REVEAL':
            idx = act['index']
            mode = (pc.meta.get('exec_modes') or ['TO_HAND'])[idx]
            if me.deck:
                chosen = me.deck.pop(0)
                chosen.tapped = False
                if mode == 'TO_HAND':
                    me.hand.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): 《{chosen.name}》を手札に加えた')
                elif mode == 'TO_MANA':
                    self._put_to_mana(me, chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): 《{chosen.name}》をマナゾーンに置いた')
                elif mode in ('SPELL', 'TWINPACT_SPELL'):
                    me.spells_cast_this_turn += 1
                    st.resolving_zone.append(chosen)
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen, source_stack_id=None, payload={'as_spell_side': mode == 'TWINPACT_SPELL'})
                    st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): 《{chosen.name}》を無料詠唱')
                elif mode == 'CREATURE':
                    st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): 《{chosen.name}》を無料召喚')
                    _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='DECK', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix=f'{pc.source_card_name}(D・D・D)')
                    if opened_neo:
                        return
                else:
                    stk = self._enter_battle_zone(me, chosen, from_zone='DECK')
                    if stk.instance_id > 0:
                        self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
                    st.event_log.append(f'  -> {pc.source_card_name}(D・D・D): 《{chosen.name}》を無料実行')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'GREAT_BLUE_VISION_BOTTOM_ORDER':
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            me.deck.append(chosen)
            remaining = [c for c in pc.pool if c is not chosen]
            if len(remaining) >= 2:
                self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_BOTTOM_ORDER', choice_kind='CHOOSE_CARD', source_card_name=pc.source_card_name, prompt='次に山札の下に置くカードを選んでください', candidates=remaining, target_instance_ids=[None] * len(remaining), candidate_labels=[f'[山札下へ] {c.name}（コスト{c.card_def.cost}）' for c in remaining], allow_pass=False, return_phase=pc.return_phase, pool=remaining, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            for r in remaining:
                r.tapped = False
                me.deck.append(r)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 残りを山札の下へ置いた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'HYDRO_BISMARCK_PEEK_CHOICE':
            if act['kind'] == 'PASS' or not me.deck:
                st.event_log.append(f'  -> {pc.source_card_name}効果: 山札の上を見ないことを選択')
                self._finish_effect_choice(pc)
                return
            top = me.deck[0]
            hand_n = len(me.hand)
            cd = top.card_def
            opts: list[CardInstance] = []
            labels: list[str] = []
            modes: list[str] = []
            if cd.cost <= hand_n:
                if cd.card_type == CardType.SPELL:
                    if self._can_player_cast_spell(me):
                        opts.append(top)
                        labels.append(f'[無料詠唱] {top.name}（コスト{cd.cost} <= 手札{hand_n}）')
                        modes.append('SPELL')
                elif cd.card_type == CardType.CREATURE:
                    if self._can_player_play_creature(me) and (len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, cd)):
                        opts.append(top)
                        labels.append(f'[無料召喚] {top.name}（コスト{cd.cost} <= 手札{hand_n}）')
                        modes.append('CREATURE')
                elif len(me.battle_zone) < MAX_BZ_SLOTS:
                    opts.append(top)
                    labels.append(f'[無料実行] {top.name}（コスト{cd.cost} <= 手札{hand_n}）')
                    modes.append('PERMANENT')
            if cd.card_type == CardType.CREATURE and cd.spell_side_cost is not None and (cd.spell_side_cost <= hand_n) and self._can_player_cast_spell(me):
                opts.append(top)
                labels.append(f'[呪文側無料詠唱] {cd.spell_side_name or top.name}（コスト{cd.spell_side_cost} <= 手札{hand_n}）')
                modes.append('TWINPACT_SPELL')
            if opts:
                self._open_effect_choice(PendingChoice(effect_id='HYDRO_BISMARCK_EXEC', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'～西方より来る激流の竜騎公～: 山札の上《{top.name}》をコストを支払わずに実行しますか？（実行しないなら手札へ）', candidates=opts, target_instance_ids=[None] * len(opts), candidate_labels=labels, allow_pass=True, pass_label='実行せず手札に加える', return_phase=pc.return_phase, meta={'exec_modes': modes}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                return
            pulled = me.deck.pop(0)
            me.hand.append(pulled)
            st.event_log.append(f'  -> ～西方より来る激流の竜騎公～効果: 山札の上《{pulled.name}》（コスト{cd.cost} > 手札{hand_n}）を実行せず手札に加えた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'UNTAP_MANA_SELECT':
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            rem = int(pc.meta.get('remaining', 1)) - 1
            tapped_left = [c for c in me.mana_zone if c.tapped]
            if rem > 0 and tapped_left:
                if len(tapped_left) <= rem:
                    for c in tapped_left:
                        c.tapped = False
                    st.event_log.append(f'  -> {pc.source_card_name}: 残りマナ{len(tapped_left)}枚をアンタップ')
                else:
                    self._open_effect_choice(PendingChoice(effect_id='UNTAP_MANA_SELECT', choice_kind='CHOOSE_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}: アンタップするマナを1枚選んでください（残り{rem}枚）', candidates=tapped_left, target_instance_ids=[None] * len(tapped_left), candidate_labels=[f'[アンタップ] {c.name}（コスト{c.card_def.cost}）' for c in tapped_left], allow_pass=False, return_phase=pc.return_phase, pool=list(pc.pool), meta={**dict(pc.meta), 'remaining': rem}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            rem_modes = pc.meta.get('remaining_modes')
            if rem_modes:
                ref_card = pc.pool[0] if pc.pool else chosen
                self._resolve_perfect_ignition_queue(me, pc.source_card_name, ref_card, list(rem_modes), pc)
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'DRACHE_MANA_TAMA_RAMP':
            tama_card = pc.pool[0] if pc.pool else None
            if act['kind'] != 'PASS' and me.deck:
                ramp_c = me.deck.pop(0)
                self._put_to_mana(me, ramp_c, force_tapped=True)
                st.event_log.append(f"  -> 創世竜 Drache der'Zen効果: 山札の上から《{ramp_c.name}》をタップしてマナへ")
            if tama_card is not None:
                stk = self._enter_battle_zone(me, tama_card, from_zone='MANA', paid_mana=True)
                if stk.instance_id > 0 and stk in me.battle_zone:
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=tama_card, source_stack_id=stk.instance_id)
                self._check_state_based_actions()
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SUPER_GUARDMAN_REPLACE':
            atk_p = st.players[int(pc.meta['attacker_player_id'])]
            def_p = st.players[int(pc.meta['defender_id'])]
            atk_stk = atk_p.find_stack(int(pc.meta['attacker_id']))
            tgt_stk = def_p.find_stack(int(pc.meta['target_id']))
            defer_d = bool(pc.meta.get('defer_drain', False))
            if act['kind'] != 'PASS' and atk_stk is not None:
                gid = pc.target_instance_ids[act['index']]
                g_stk = def_p.find_stack(int(gid)) if gid is not None else None
                if g_stk is not None and (not g_stk.tapped):
                    self._set_stack_tapped(def_p, g_stk, True)
                    tgt_stk = g_stk
                    st.event_log.append(f'  -> スーパーガードマン(QA 48917): 《{g_stk.top_card.name}》をタップして代わりにバトル')
            if atk_stk is not None and tgt_stk is not None:
                paused = self._resolve_creature_battle(atk_p, atk_stk, def_p, tgt_stk, defer_drain=defer_d, skip_super_guardman=True)
                if paused:
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'TIME_CHANGER_EOT':
            tid = pc.meta.get('stack_id')
            stk = me.find_stack(int(tid)) if tid is not None else None
            if act['kind'] != 'PASS' and stk is not None and (not stk.is_sealed) and me.deck:
                top_c = me.deck.pop(0)
                stk.add_under_cards([top_c])
                st.event_log.append(f'  -> 時空の工兵(EOT): 山札の上から《{top_c.name}》を下に置いた')
            done_ids = list(pc.meta.get('done_ids') or [])
            self._finish_effect_choice(pc)
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._advance_end_turn('EOT_TIME_CHANGER', time_changer_done_ids=done_ids)
            return
        if effect_id == 'HYDRO_BISMARCK_EXEC':
            if act['kind'] == 'PASS':
                if me.deck:
                    pulled = me.deck.pop(0)
                    me.hand.append(pulled)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 《{pulled.name}》を実行せず手札に加えた')
            else:
                idx = act['index']
                mode = (pc.meta.get('exec_modes') or ['SPELL'])[idx]
                if me.deck:
                    chosen = me.deck.pop(0)
                    chosen.tapped = False
                    if mode in ('SPELL', 'TWINPACT_SPELL'):
                        me.spells_cast_this_turn += 1
                        st.resolving_zone.append(chosen)
                        self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen, source_stack_id=None, payload={'as_spell_side': mode == 'TWINPACT_SPELL'})
                        st.event_log.append(f'  -> {pc.source_card_name}効果: 山札の上《{chosen.name}》を無料詠唱')
                    elif mode == 'CREATURE':
                        st.event_log.append(f'  -> {pc.source_card_name}効果: 山札の上《{chosen.name}》を無料召喚')
                        _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='DECK', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, log_prefix=f'{pc.source_card_name}無料召喚')
                        if opened_neo:
                            return
                    else:
                        stk = self._enter_battle_zone(me, chosen, from_zone='DECK')
                        if stk.instance_id > 0:
                            self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
                        st.event_log.append(f'  -> {pc.source_card_name}効果: 山札の上《{chosen.name}》を無料実行')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'MAGA_WARUDO_PEEP_DISCARD':
            chosen = pc.candidates[act['index']]
            if chosen in opp.hand:
                if self._discard_hand_card(opp, chosen, by_opp_of=me):
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 相手の手札を見て《{chosen.name}》を捨てさせた')
            src_sid = pc.meta.get('source_stack_id')
            src_stk = me.find_stack(int(src_sid)) if src_sid is not None else None
            self._finish_effect_choice(pc)
            if src_stk is not None and src_stk in me.battle_zone:
                self._open_maga_warudo_tuck(me, src_stk.top_card, src_stk, pc.return_phase)
            return
        if effect_id == 'MAGA_WARUDO_TUCK':
            if act['kind'] != 'PASS':
                host_id = pc.target_instance_ids[act['index']]
                tama_id = pc.meta.get('tamaseed_stack_id')
                tama_stk = me.find_stack(int(tama_id)) if tama_id is not None else None
                host_stk = me.find_stack(int(host_id)) if host_id is not None else None
                if tama_stk is not None and tama_stk in me.battle_zone and (host_stk is not None) and (host_stk in me.battle_zone):
                    me.battle_zone.remove(tama_stk)
                    me.cannot_leave_until.pop(tama_stk.instance_id, None)
                    host_stk.add_under_cards(tama_stk.all_cards())
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 《{tama_stk.top_card.name}》を《{host_stk.top_card.name}》の下へ置いた')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'SIXFALL_TUCK_PICK1':
            tgt_owner_id = int(pc.meta.get('target_owner_id', me.player_id))
            rest = list(pc.meta.get('remaining_owner_ids') or [])
            src_cost = int(pc.meta.get('source_card_cost', 4))
            if act['kind'] == 'PASS':
                self._finish_effect_choice(pc)
                if rest:
                    src_c = pc.meta.get('source_card')
                    if src_c is not None:
                        self._open_sixfall_tuck_step(me, src_c, rest, pc.return_phase)
                return
            first_id = pc.target_instance_ids[act['index']]
            tgt_owner = st.players[tgt_owner_id]
            if tgt_owner_id == me.player_id:
                hosts = [s for s in tgt_owner.battle_zone if s.instance_id != first_id and self._is_stack_creature(tgt_owner, s) and (not s.is_sealed)]
            else:
                hosts = [s for s in tgt_owner.battle_zone if s.instance_id != first_id and self._is_stack_creature(tgt_owner, s) and (not s.is_sealed) and (not self._is_untargetable(tgt_owner, s)) and (not ('ssx_cost_protection' in s.effective_super_soul_x() and src_cost < s.top_card.card_def.cost))]
            if hosts:
                who = '自分' if tgt_owner_id == me.player_id else '相手'
                self._open_effect_choice(PendingChoice(effect_id='SIXFALL_TUCK_PICK2', choice_kind='TARGET_CREATURE', source_card_name=pc.source_card_name, prompt=f'六番龍 シックスフォール Par滝: もう1体の{who}のクリーチャー（上に残す側）を選ぶ', candidates=[s.top_card for s in hosts], target_instance_ids=[s.instance_id for s in hosts], candidate_labels=[f'[上に残す/{who}] {s.top_card.name}' for s in hosts], allow_pass=False, return_phase=pc.return_phase, meta={'target_owner_id': tgt_owner_id, 'first_id': first_id, 'remaining_owner_ids': rest, 'source_card': pc.meta.get('source_card')}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
            else:
                self._finish_effect_choice(pc)
                if rest:
                    src_c = pc.meta.get('source_card')
                    if src_c is not None:
                        self._open_sixfall_tuck_step(me, src_c, rest, pc.return_phase)
            return
        if effect_id == 'SIXFALL_TUCK_PICK2':
            tgt_owner_id = int(pc.meta.get('target_owner_id', me.player_id))
            first_id = pc.meta.get('first_id')
            rest = list(pc.meta.get('remaining_owner_ids') or [])
            host_id = pc.target_instance_ids[act['index']]
            tgt_owner = st.players[tgt_owner_id]
            c1 = tgt_owner.find_stack(int(first_id)) if first_id is not None else None
            c2 = tgt_owner.find_stack(int(host_id)) if host_id is not None else None
            if c1 is not None and c2 is not None and (c1 in tgt_owner.battle_zone) and (c2 in tgt_owner.battle_zone) and (c1 is not c2):
                if tgt_owner_id != me.player_id:
                    self._notify_creature_targeted_by_opp(tgt_owner, c1)
                    self._notify_creature_targeted_by_opp(tgt_owner, c2)
                tgt_owner.battle_zone.remove(c1)
                tgt_owner.cannot_leave_until.pop(c1.instance_id, None)
                c2.add_under_cards(c1.all_cards())
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{c1.top_card.name}》を《{c2.top_card.name}》の下に置いた')
            self._finish_effect_choice(pc)
            if rest:
                src_c = pc.meta.get('source_card')
                if src_c is not None:
                    self._open_sixfall_tuck_step(me, src_c, rest, pc.return_phase)
            return
        if effect_id == 'PP_P_EOT_CHOICE':
            if act['kind'] != 'PASS':
                boosted = 0
                for _ in range(min(2, len(me.deck))):
                    c = me.deck.pop(0)
                    self._put_to_mana(me, c)
                    boosted += 1
                st.event_log.append(f'  -> [{me.name}] PP-「P」終了時効果: マナ+{boosted}')
                if boosted > 0 and me.mana_zone:
                    self._open_effect_choice(PendingChoice(effect_id='PP_P_EOT_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='PP-「P」効果: マナゾーンから手札に戻すカードを1枚選んでください', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=False, return_phase=pc.return_phase, meta=pc.meta, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'PP_P_EOT_RECOVER':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.mana_zone:
                    me.mana_zone.remove(chosen)
                me.face_down_mana_uids.discard(chosen.uid)
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'  -> [{me.name}] PP-「P」終了時効果: マナから《{chosen.name}》を手札へ回収')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'RRR_MODE_CHOICE':
            mode_idx = int(act.get('index', 0)) if act['kind'] != 'PASS' else 0
            opp_p = st.players[1 - me.player_id]
            if mode_idx == 0:
                untapped = [s for s in list(opp_p.battle_zone) if s.is_creature and (not s.is_sealed) and (not s.tapped)]
                for s in untapped:
                    self._remove_specific_opp_element(me, opp_p, s, 'hand', 'R・R・R(モード1)', is_targeted=False)
                st.event_log.append(f'  -> R・R・R(モード1): 相手のアンタップ獣{len(untapped)}体をバウンス')
            elif mode_idx == 1:
                added = 0
                if me.deck:
                    c1 = me.deck.pop(0)
                    c1.tapped = False
                    me.shields.append(c1)
                    added += 1
                if len(me.shields) <= 2 and me.deck:
                    c2 = me.deck.pop(0)
                    c2.tapped = False
                    me.shields.append(c2)
                    added += 1
                st.event_log.append(f'  -> R・R・R(モード2): シールド+{added}（現在{len(me.shields)}枚）')
            else:
                tapped_c = [s for s in list(opp_p.battle_zone) if s.is_creature and (not s.is_sealed) and s.tapped]
                for s in tapped_c:
                    self._remove_specific_opp_element(me, opp_p, s, 'mana', 'R・R・R(モード3)', is_targeted=False)
                st.event_log.append(f'  -> R・R・R(モード3): 相手のタップ獣{len(tapped_c)}体をマナ送り')
            self._finish_effect_choice(pc)
            return
        if effect_id == 'TARGET_OPP_CREATURE_REMOVE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'  -> {pc.source_card_name}効果: 対象を選ばない')
            else:
                tid = pc.target_instance_ids[act['index']]
                target = opp.find_stack(tid) if tid is not None else None
                if target is not None:
                    self._remove_specific_opp_element(me, opp, target, str(pc.meta.get('dest', 'shield')), str(pc.meta.get('reason', pc.source_card_name)))
            self._finish_effect_choice(pc)
            return
        self._finish_effect_choice(pc)

    def _resolve_choice(self, me: PlayerZoneState, act: dict[str, Any]) -> None:
        st = self.state
        effect = st.pending_effect
        ctx = dict(st.pending_effect_ctx)
        st.pending_effect = None
        st.pending_effect_ctx.clear()
        next_phase = self._sanitize_return_phase(st.return_phase)
        st.return_phase = 'MAIN'
        if effect == 'ROYAL_BEAR5_MANA':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: マナに置かない')
            else:
                chosen = me.hand.pop(act['index'])
                self._put_to_mana(me, chosen, force_tapped=True)
                st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: {chosen.name} をタップしてマナゾーンへ')
                if chosen.card_def.is_neo_creature():
                    self._draw(me, 1)
                    if self._has_active_choice_or_game_over():
                        return
                    st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: NEOクリーチャーのため1枚ドロー')
            if not self._has_active_choice_or_game_over():
                st.phase = next_phase
                if st.pending_triggers and self._drain_pending_triggers():
                    return
                if st.post_triggers_continuation:
                    cont = st.post_triggers_continuation
                    st.post_triggers_continuation = None
                    self._run_continuation(cont)
            return
        if effect == 'YAMATA_SNAKE_ATTACK':
            opp = st.players[1 - me.player_id]
            rem_triggers = int(ctx.get('remaining_yamata', 0))
            attacker_id = ctx.get('attacker_id', -1)
            target_id = ctx.get('target_id')
            if act['action'] == 'CHOICE:YAMATA_HANDES':
                if opp.hand:
                    rng = random.Random(st.seed + st.global_turn * 131 + len(opp.hand))
                    disc_idx = rng.randrange(len(opp.hand))
                    discarded = opp.hand[disc_idx]
                    if self._discard_hand_card(opp, discarded, by_opp_of=me):
                        st.event_log.append(f'[{me.name}] 堕チシ八叉ノ蛇神効果: 相手の手札《{discarded.name}》をランダムハンデス')
                else:
                    st.event_log.append(f'[{me.name}] 堕チシ八叉ノ蛇神効果: 相手の手札が0枚のためハンデスなし')
            elif act['action'] == 'CHOICE:YAMATA_BREAK' and opp.shields:
                ym_sid = ctx.get('yamata_stack_id')
                ym_stk = me.find_stack(ym_sid) if ym_sid is not None else None
                opened_st = self._break_shields(me, opp, 1, reason='堕チシ八叉ノ蛇神効果', attacker=ym_stk, resume_meta={'resume_stage': 'AFTER_YAMATA_BREAK', 'attacker_id': attacker_id, 'target_id': target_id, 'remaining_yamata': rem_triggers})
                if opened_st or st.phase == 'GAME_OVER':
                    return
            if rem_triggers > 0:
                st.pending_effect = 'YAMATA_SNAKE_ATTACK'
                st.pending_effect_ctx = {'attacker_id': attacker_id, 'remaining_yamata': rem_triggers - 1}
                if target_id is not None:
                    st.pending_effect_ctx['target_id'] = target_id
                st.return_phase = 'ATTACK_DECLARE'
                st.phase = 'RESOLVE_CHOICE'
                return
            if self._has_active_choice_or_game_over():
                return
            st.phase = 'ATTACK_DECLARE'
            ap_only_flag = bool(st.post_triggers_continuation and st.post_triggers_continuation.get('ap_only_triggers'))
            if st.pending_triggers and self._drain_pending_triggers(ap_only=ap_only_flag):
                return
            if st.post_triggers_continuation is not None:
                nxt_c = st.post_triggers_continuation
                st.post_triggers_continuation = None
                self._run_continuation(nxt_c)
                return
            self._after_ap_attack_triggers(me, opp, attacker_id, target_id)
            return
        if not self._has_active_choice_or_game_over():
            st.phase = next_phase

    def _apply_summon_cost_discounts(self, me: PlayerZoneState, card: CardInstance, use_gamma: bool, inro_stack: ElementStack | None, *, gamma_shield_uid: int | None=None) -> None:
        st = self.state
        if card.card_def.card_type == CardType.CREATURE and me.next_creature_cost_discount > 0:
            me.next_creature_cost_discount = 0
        if use_gamma and me.shields:
            sh_idx = 0
            if gamma_shield_uid is not None:
                found_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == gamma_shield_uid), None)
                if found_idx is not None:
                    sh_idx = found_idx
            sh = self._pop_shield_card(me, sh_idx, to_hand=False, allow_st=False)
            if sh is not None:
                sh.tapped = False
                me.graveyard.append(sh)
                me.gamma_discount_used_turn = me.turn_count
                st.event_log.append(f'  -> 邪具 ガンマ＝ガンマ効果: シールド《{sh.name}》を墓地に置き召喚コスト-2')
        if inro_stack is not None and inro_stack in me.battle_zone:
            st.event_log.append('  -> インロー＝ゼッテルロー効果: 自身を破壊してアビスの召喚コスト-2')
            self._destroy_stack(me, inro_stack, defer_triggers=True)

    def _begin_mana_payment(self, player: PlayerZoneState, cost: int, req_civs: Civ, *, source_card_name: str, return_phase: str, return_decision_player: int, crystal_soul: int=0, face_down_only: bool=False, exclude_uid: int | None=None, allow_cancel: bool=True, payment_payload: dict[str, Any]) -> None:
        if player.player_id not in self.manual_mana_players or (cost <= 0 and req_civs == Civ.NONE):
            if face_down_only:
                fd_untapped = [c for c in player.mana_zone if not c.tapped and player.is_mana_face_down(c) and (exclude_uid is None or c.uid != exclude_uid)]
                for c in fd_untapped[:cost]:
                    c.tapped = True
            else:
                self._auto_pay_mana(player, cost, req_civs, crystal_soul=crystal_soul, exclude_uid=exclude_uid)
            self._finalize_after_mana_payment(player, payment_payload)
            return
        self._open_next_mana_payment_choice(player, total_cost=cost, req_civs=req_civs, source_card_name=source_card_name, return_phase=return_phase, return_decision_player=return_decision_player, tapped_uids=[], tapped_civ_masks=[], paid_value=0, crystal_soul=crystal_soul, face_down_only=face_down_only, exclude_uid=exclude_uid, allow_cancel=allow_cancel, payment_payload=payment_payload)

    def _open_next_mana_payment_choice(self, player: PlayerZoneState, *, total_cost: int, req_civs: Civ, source_card_name: str, return_phase: str, return_decision_player: int, tapped_uids: list[int], tapped_civ_masks: list[int], paid_value: int, crystal_soul: int, face_down_only: bool, exclude_uid: int | None, allow_cancel: bool, payment_payload: dict[str, Any]) -> None:
        eff_req_civs = Civ.NONE if self._has_all_mana_all_civs(player) else req_civs
        rem_cost = max(0, total_cost - paid_value)
        if face_down_only and rem_cost <= 0 or (not face_down_only and is_mana_payment_satisfied(tapped_civ_masks, rem_cost, eff_req_civs)):
            self.state.decision_player = return_decision_player
            self.state.phase = return_phase
            self._finalize_after_mana_payment(player, payment_payload)
            return
        untapped_cards = [c for c in player.mana_zone if not c.tapped and (exclude_uid is None or c.uid != exclude_uid)]
        valid_cards = get_valid_next_mana_cards(untapped_cards, self._effective_mana_table(player), tapped_civ_masks, rem_cost, eff_req_civs, face_down_uids=player.face_down_mana_uids, crystal_soul=crystal_soul, face_down_only=face_down_only)
        if not valid_cards:
            self.state.decision_player = return_decision_player
            self.state.phase = return_phase
            self._finalize_after_mana_payment(player, payment_payload)
            return
        req_civs_ja = '裏向きマナのみ' if face_down_only else format_civs(req_civs, True) if req_civs != Civ.NONE else 'なし'
        can_cancel = bool(allow_cancel and len(tapped_uids) == 0)
        labels = [f"[タップ] {c.name} ({('裏向き' if player.is_mana_face_down(c) else format_civs(c.card_def.civs, True))})" for c in valid_cards]
        self._open_effect_choice(PendingChoice(effect_id='SELECT_MANA_PAYMENT', choice_kind='SELECT_MANA', source_card_name=source_card_name, prompt=f'マナ支払い選択（《{source_card_name}》 / 残り{rem_cost}マナ・必要文明:{req_civs_ja}）: タップするマナを選んでください', candidates=valid_cards, target_instance_ids=[c.uid for c in valid_cards], candidate_labels=labels, allow_pass=can_cancel, pass_label='支払いをキャンセル', return_phase=return_phase, meta={'mana_owner_id': player.player_id, 'total_cost': total_cost, 'remaining_cost': rem_cost, 'tapped_count': len(tapped_uids), 'required_civs_ja': req_civs_ja, 'tapped_uids': tapped_uids, 'tapped_civ_masks': tapped_civ_masks, 'paid_value': paid_value, 'req_civs_int': int(req_civs), 'crystal_soul': crystal_soul, 'face_down_only': face_down_only, 'exclude_uid': exclude_uid, 'allow_cancel': allow_cancel, 'payment_payload': payment_payload}, owner_id=player.player_id, return_decision_player=return_decision_player))

    def _finalize_after_mana_payment(self, me: PlayerZoneState, payload: dict[str, Any]) -> None:
        st = self.state
        pkind = str(payload.get('payment_kind', ''))
        if pkind == 'CROSS':
            gear = me.find_stack(payload.get('gear_stack_id'))
            tgt = me.find_stack(payload.get('target_stack_id'))
            if gear is not None and tgt is not None:
                gear.crossed_to_id = tgt.instance_id
                st.event_log.append(f'[{me.name}] クロス: 《{gear.top_card.name}》 → 《{tgt.top_card.name}》')
            return
        if pkind == 'PLAY_CARD':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.hand if c.uid == card_uid), None)
            if card is None:
                return
            me.hand.remove(card)
            evo_id = payload.get('evo_id')
            evo_target = me.find_stack(evo_id) if evo_id is not None else None
            use_gamma = bool(payload.get('use_gamma', False))
            inro_id = payload.get('inro_stack_id')
            inro_stack = me.find_stack(inro_id) if inro_id is not None else None
            cost = int(payload.get('cost', card.card_def.cost))
            spec = get_compiled_spec(card.card_def)
            self._apply_summon_cost_discounts(me, card, use_gamma, inro_stack, gamma_shield_uid=payload.get('gamma_shield_uid'))
            _sac_011_ids = list(payload.get('dm26rp3_011_sac_ids') or [])
            for _sid_011 in _sac_011_ids:
                _s_011 = me.find_stack(int(_sid_011))
                if _s_011 is not None and _s_011 in me.battle_zone:
                    st.event_log.append(f'  -> 黎悪銃と邪煉哀の決断(代替コスト): 《{_s_011.top_card.name}》を破壊')
                    self._destroy_stack(me, _s_011, defer_triggers=True)
            _sas_ids = list(payload.get('sasageru_stack_ids') or [])
            _decl_ids = set(payload.get('decline_opt_cost_ids') or [])
            self._decline_opt_cost_ids = set(_decl_ids)
            if _sas_ids and (not payload.get('skip_sasageru')):
                self._active_sasageru_uids = {int(x) for x in _sas_ids}
                self.consume_sasageru_elements(me, [int(x) for x in _sas_ids])
            else:
                self._active_sasageru_uids = set()
            cd = card.card_def
            st.event_log.append(f'[{me.name}] プレイ: {cd.name}（コスト{cost}）')
            if cd.card_type == CardType.SPELL:
                if self._check_opp_non_creature_exec_replace(me, card):
                    return
                me.spells_cast_this_turn += 1
                self._begin_resolving_spell(me, card, spell_spec=spec)
                self._apply_simple_card_effect(me, card, None)
                self._flush_resolving_spells()
                self._check_state_based_actions()
                if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._drain_pending_triggers()
                return
            if cd.card_type == CardType.CASTLE:
                self._place_g_castle_to_shields(me, card, from_zone='HAND')
                self._check_state_based_actions()
                if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._drain_pending_triggers()
                return
            extra_on_play: dict[str, Any] = {}
            if payload.get('used_bad'):
                extra_on_play['used_bad'] = True
            if payload.get('used_alt_cost'):
                extra_on_play['used_alt_cost'] = True
            if payload.get('buzzrender_count'):
                extra_on_play['buzzrender_count'] = int(payload['buzzrender_count'])
            if evo_target is None and cd.is_neo_creature():
                _, opened_neo = self._deploy_creature_with_neo_choice(me, card, from_zone='HAND', return_phase='MAIN', return_decision_player=me.player_id, paid_mana=True)
                if opened_neo:
                    return
                self._check_state_based_actions()
                if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._drain_pending_triggers()
                return
            stack = self._enter_battle_zone(me, card, evo_target=evo_target, from_zone='HAND', paid_mana=True)
            if stack in me.battle_zone:
                if payload.get('skip_sasageru'):
                    setattr(stack, '_skip_sasageru_destroy', True)
                if _decl_ids:
                    setattr(stack, '_decline_opt_cost_ids', set(_decl_ids))
                self._finalize_deployed_creature(me, card, stack, enqueue_on_play=True, extra_payload=extra_on_play)
            self._decline_opt_cost_ids = set()
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'PLAY_SPELL_SIDE':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.hand if c.uid == card_uid), None)
            if card is None:
                return
            me.hand.remove(card)
            cd = card.card_def
            sp_cost = int(payload.get('sp_cost', cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost))
            sp_civs = Civ(int(payload.get('sp_civs_int', int(cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs))))
            if self._check_opp_non_creature_exec_replace(me, card):
                return
            me.spells_cast_this_turn += 1
            sp_name = cd.spell_side_name or cd.name
            st.event_log.append(f'[{me.name}] 呪文側プレイ: {sp_name}（コスト{sp_cost}）')
            spell_view = CardDef(card_id=cd.card_id if get_trigger_handler(cd.card_id, 'SPELL_RESOLVE') is not None else f'{cd.card_id}__spell_side', numeric_id=cd.numeric_id, name=sp_name, card_type=CardType.SPELL, civs=sp_civs, cost=sp_cost, text=cd.spell_side_text or cd.text)
            spell_inst = CardInstance(uid=card.uid, card_def=spell_view, tapped=False)
            sp_spec = get_compiled_spec(spell_view)
            self._begin_resolving_spell(me, card, spell_spec=sp_spec)
            execute_triggered_effects(self, me.player_id, spell_view, 'SPELL_RESOLVE', source_stack=None, source_card=spell_inst, return_phase=st.phase, return_decision_player=me.player_id)
            self._flush_resolving_spells()
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'NIGHT_RUSH':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.graveyard if c.uid == card_uid), None)
            if card is None:
                return
            me.graveyard.remove(card)
            nr_cost = int(payload.get('nr_cost', card.card_def.cost))
            card.tapped = False
            st.event_log.append(f'[{me.name}] ナイトラッシュ: 墓地から《{card.name}》を召喚（コスト{nr_cost}・このターン攻撃可・ターン終了時山札下）')
            deployed_nr, opened_neo = self._deploy_creature_with_neo_choice(me, card, from_zone='GRAVE_SUMMON', grant_sa=True, return_to_deck_bottom_eot=True, return_phase='MAIN', return_decision_player=me.player_id, log_prefix='ナイトラッシュ', paid_mana=True)
            if deployed_nr is not None:
                setattr(deployed_nr, 'player_only_attack_turn', me.turn_count)
            if opened_neo:
                return
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'PLAY_MANA':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.mana_zone if c.uid == card_uid), None)
            if card is None:
                return
            me.mana_zone.remove(card)
            me.face_down_mana_uids.discard(card.uid)
            used_self_summon = bool(payload.get('used_self_summon', False))
            cost = int(payload.get('cost', card.card_def.cost))
            if not used_self_summon:
                use_gamma = bool(payload.get('use_gamma', False))
                inro_id = payload.get('inro_stack_id')
                inro_stack = me.find_stack(inro_id) if inro_id is not None else None
                self._apply_summon_cost_discounts(me, card, use_gamma, inro_stack)
                if card.uid in me.temp_summonable_uids:
                    me.temp_summonable_uids.discard(card.uid)
                else:
                    me.mana_summon_used_turn = me.turn_count
            card.tapped = False
            if card.card_def.card_type == CardType.SPELL:
                st.event_log.append(f'[{me.name}] マナ詠唱: 《{card.name}》（コスト{cost}）')
                if self._check_opp_non_creature_exec_replace(me, card):
                    self._check_state_based_actions()
                    if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                        self._drain_pending_triggers()
                    return
                me.spells_cast_this_turn += 1
                self._begin_resolving_spell(me, card, spell_spec=get_compiled_spec(card.card_def))
                self._apply_simple_card_effect(me, card, None)
                self._flush_resolving_spells()
                self._check_state_based_actions()
                if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._drain_pending_triggers()
                return
            if card.card_def.card_type == CardType.TAMASEED:
                st.event_log.append(f'[{me.name}] マナからタマシード実行: 《{card.name}》（コスト{cost}）')
                if me.deck and any((self._is_stack_creature(me, s) and (not s.is_sealed) and (canonical_card_id(s.top_card.card_id) == 'drache_der_zen') for s in me.battle_zone)):
                    self._open_effect_choice(PendingChoice(effect_id='DRACHE_MANA_TAMA_RAMP', choice_kind='MODE', source_card_name="創世竜 Drache der'Zen", prompt="創世竜 Drache der'Zen: 山札の上から1枚をタップしてマナゾーンに置きますか？（任意）", candidates=[me.deck[0]], target_instance_ids=[None], candidate_labels=['[マナに置く] 山札の上から1枚をタップしてマナゾーンに置く'], allow_pass=True, pass_label='置かない', return_phase='MAIN', pool=[card], owner_id=me.player_id, return_decision_player=me.player_id))
                    return
                stk = self._enter_battle_zone(me, card, from_zone='MANA', paid_mana=True)
                if stk.instance_id > 0 and stk in me.battle_zone:
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=card, source_stack_id=stk.instance_id)
                self._check_state_based_actions()
                if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._drain_pending_triggers()
                return
            st.event_log.append(f'[{me.name}] マナ召喚: 《{card.name}》（コスト{cost}）')
            _, opened_neo = self._deploy_creature_with_neo_choice(me, card, from_zone='MANA_SUMMON', return_phase='MAIN', return_decision_player=me.player_id, log_prefix='マナ召喚', paid_mana=True)
            if opened_neo:
                return
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'GALAXHIELD':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.hand if c.uid == card_uid), None)
            if card is None:
                return
            me.hand.remove(card)
            self._add_shield_card(me, card, face_up=True, from_zone='HAND')
            st.event_log.append(f'[{me.name}] ギャラクシールド: 《{card.name}》を表向きでシールド化')
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind in ('MUGEN_CLIMB', 'FUSHIGIVERSE'):
            card_uid = payload.get('card_uid')
            src_zone = str(payload.get('src_zone', 'GRAVE'))
            z_list = me.hand if src_zone == 'HAND' else me.graveyard
            card = next((c for c in z_list if c.uid == card_uid), None)
            if card is None:
                return
            z_list.remove(card)
            tag = 'ムゲンクライム' if pkind == 'MUGEN_CLIMB' else 'フシギバース'
            st.event_log.append(f"[{me.name}] {tag}: 《{card.name}》を召喚（コスト{payload.get('cost')}）")
            self._deploy_creature_with_neo_choice(me, card, from_zone=src_zone, return_phase='MAIN', return_decision_player=me.player_id, log_prefix=tag, paid_mana=True)
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'PLAY_GRAVE':
            card_uid = payload.get('card_uid')
            card = next((c for c in me.graveyard if c.uid == card_uid), None)
            if card is None:
                return
            spec = get_compiled_spec(card.card_def)
            if card.card_def.card_id == 'dm26rp1_s005' and (not payload.get('braize_sac_done')):
                sac_cands = [s for s in me.battle_zone if self._is_stack_creature(me, s)]
                if sac_cands:
                    self._open_effect_choice(PendingChoice(effect_id='BRAIZE_GRAVE_SAC', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt='冥幽のU ブライゼジェネレイド(墓地召喚コスト): 破壊する自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in sac_cands], target_instance_ids=[s.instance_id for s in sac_cands], candidate_labels=[f'[破壊して召喚] {s.top_card.name}' for s in sac_cands], allow_pass=False, return_phase='MAIN', meta={'play_grave_payload': dict(payload)}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
            cost = int(payload.get('cost', card.card_def.cost))
            use_gamma = bool(payload.get('use_gamma', False))
            inro_id = payload.get('inro_stack_id')
            inro_stack = me.find_stack(inro_id) if inro_id is not None else None
            was_temp_summonable = card.uid in me.temp_summonable_uids
            if not was_temp_summonable and (not spec.abyss_rush) and (not spec.summon_from_grave):
                for gs in me.battle_zone:
                    if not gs.is_sealed and any((bool(fn(self, me, me, gs)) for fn in get_static_hooks(gs.top_card.card_id, 'GRAVE_SUMMON_GRANT'))):
                        gs.used_once_per_turn['grave_summon_grant'] = st.global_turn
                        break
            me.graveyard.remove(card)
            me.temp_summonable_uids.discard(card.uid)
            self._apply_summon_cost_discounts(me, card, use_gamma, inro_stack)
            card.tapped = False
            if payload.get('braize_sac_done'):
                setattr(card, '_braize_sac_done', True)
            is_ar = spec.abyss_rush and (not was_temp_summonable)
            if is_ar:
                st.event_log.append(f'[{me.name}] アビスラッシュ: 墓地から《{card.name}》を召喚（コスト{cost}）')
            else:
                st.event_log.append(f'[{me.name}] 墓地召喚: 《{card.name}》（コスト{cost}）')
            deployed_gr, opened_neo = self._deploy_creature_with_neo_choice(me, card, from_zone='GRAVE_SUMMON', grant_sa=is_ar, return_to_deck_bottom_eot=is_ar, return_phase='MAIN', return_decision_player=me.player_id, log_prefix='アビスラッシュ' if is_ar else '墓地召喚', paid_mana=True)
            if payload.get('braize_sac_done') and deployed_gr is not None:
                setattr(deployed_gr, '_braize_sac_done', True)
            if is_ar and deployed_gr is not None:
                setattr(deployed_gr, 'player_only_attack_turn', me.turn_count)
            if opened_neo:
                return
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'DIMENSION_COMBINE':
            cell_uids = list(payload.get('cell_uids') or [])
            cells = [c for uid in cell_uids for c in me.graveyard if c.uid == uid]
            if len(cells) != 4:
                return
            for c in cells:
                me.graveyard.remove(c)
            kuon_def = make_kuon_geldo_card_def()
            kuon_inst = CardInstance(uid=cells[0].uid, card_def=kuon_def, tapped=False)
            stack = self._enter_battle_zone(me, kuon_inst, evo_target=None, from_zone='GRAVE_SUMMON', paid_mana=True)
            if stack.instance_id > 0 and stack in me.battle_zone:
                stack.under_cards.extend(cells[1:])
                st.event_log.append(f'[{me.name}] ディメンジョン・セル合体召喚: 墓地の4種を合体させ《境界主クゥオーン・ゲルド》を召喚！')
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if pkind == 'DDD':
            if payload.get('log_fd3'):
                st.event_log.append('  -> D・D・Dコスト: 裏向きマナ3枚をタップ')
            src_zone = str(payload.get('src_zone', 'hand'))
            zone_list = me.hand if src_zone == 'hand' else me.graveyard if src_zone == 'grave' else me.mana_zone
            card_uid = payload.get('card_uid')
            chosen = next((c for c in zone_list if c.uid == card_uid), None)
            if chosen is None:
                return
            zone_list.remove(chosen)
            cd = chosen.card_def
            st.event_log.append(f'[{me.name}] D・D・D解決: 《{chosen.name}》を実行')
            if cd.card_type == CardType.SPELL:
                if not self._check_opp_non_creature_exec_replace(me, chosen):
                    me.spells_cast_this_turn += 1
                    self._begin_resolving_spell(me, chosen, spell_spec=get_compiled_spec(cd))
                    self._apply_simple_card_effect(me, chosen, None, from_ddd=True)
                    self._flush_resolving_spells()
            else:
                _, opened_neo = self._deploy_creature_with_neo_choice(me, chosen, from_zone='DDD', return_phase='ATTACK_DECLARE', return_decision_player=me.player_id, from_ddd=True, log_prefix='D・D・D', paid_mana=True)
                if opened_neo:
                    return
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                if st.pending_triggers:
                    if self._drain_pending_triggers():
                        return
                if st.post_triggers_continuation is not None and (not st.pending_triggers):
                    cont = st.post_triggers_continuation
                    st.post_triggers_continuation = None
                    self._run_continuation(cont)
            return
        if pkind == 'COUNTERATTACK':
            card_uid = payload.get('card_uid')
            chosen = next((c for c in me.hand if c.uid == card_uid), None)
            ca_cost = int(payload.get('ca_cost', 0))
            if chosen is not None:
                me.hand.remove(chosen)
                st.counterattack_used_this_turn = True
                st.event_log.append(f'[{me.name}] 逆転撃発動: 《{chosen.name}》（コスト{ca_cost}）')
                if not self._check_opp_non_creature_exec_replace(me, chosen):
                    me.spells_cast_this_turn += 1
                    self._begin_resolving_spell(me, chosen, spell_spec=get_compiled_spec(chosen.card_def))
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen)
            ret_ph = self._sanitize_return_phase(str(payload.get('pc_return_phase', st.phase)))
            ret_dp = payload.get('pc_return_dp')
            st.phase = ret_ph
            st.decision_player = ret_dp if ret_dp is not None else st.turn_player
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                if st.pending_triggers:
                    if self._drain_pending_triggers():
                        return
                if st.post_triggers_continuation is not None and (not st.pending_triggers):
                    cont = st.post_triggers_continuation
                    st.post_triggers_continuation = None
                    self._run_continuation(cont)
            return

    def _resolve_play_card(self, me: PlayerZoneState, hand_idx: int, evo_id: int | None) -> None:
        card = me.hand[hand_idx]
        evo_target = me.find_stack(evo_id) if evo_id is not None else None
        base_cost, base_civs = self._compute_cost(me, card, evo_target)
        if card.card_def.card_type == CardType.CREATURE and me.next_creature_cost_discount > 0:
            base_cost = max(1, base_cost - me.next_creature_cost_discount)
            if base_civs != Civ.NONE:
                base_cost = max(base_cost, civ_count(base_civs))
        ctx_opt: dict[str, Any] = {'card_uid': card.uid, 'evo_id': evo_id, 'cost': base_cost, 'civs_int': int(base_civs), 'use_gamma': False, 'gamma_shield_uid': None, 'inro_stack_id': None, 'used_bad': False, 'used_alt_cost': False, 'buzzrender_count': 0, 'skip_sasageru': False, 'step_done': []}
        if canonical_card_id(card.card_id) == 'dm26rp4_020' and base_cost == 4 and (base_civs == Civ.LIGHT):
            if self._can_pay_mana(me, card.card_def.cost, card.card_def.civs):
                ctx_opt['cost'] = int(card.card_def.cost)
                ctx_opt['civs_int'] = int(card.card_def.civs)
            else:
                ctx_opt['used_alt_cost'] = True
                ctx_opt['step_done'].append('ENYASU')
        self._advance_summon_option_steps(me, card, evo_target, ctx_opt)

    def _advance_summon_option_steps(self, me: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, ctx_opt: dict[str, Any]) -> None:
        cd = card.card_def
        spec = get_compiled_spec(cd)
        done: list[str] = ctx_opt['step_done']
        cur_cost = int(ctx_opt['cost'])
        cur_civs = Civ(int(ctx_opt['civs_int']))
        can_pay_cur = self._can_pay_mana(me, cur_cost, cur_civs, crystal_soul=spec.crystal_soul)
        if 'BAD' not in done and spec.bad_cost_minus > 0:
            done.append('BAD')
            min_f = civ_count(cur_civs) if cur_civs != Civ.NONE else 1
            bad_c = max(min_f, cur_cost - spec.bad_cost_minus)
            can_pay_bad = self._can_pay_mana(me, bad_c, cur_civs, crystal_soul=spec.crystal_soul)
            if bad_c < cur_cost and can_pay_bad:
                if can_pay_cur:
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: B・A・D {spec.bad_cost_minus}を使いますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[通常召喚] コスト{cur_cost}', f'[B・A・D {spec.bad_cost_minus}] コスト{bad_c}（ターン終了時に破壊）'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'BAD', 'bad_cost': bad_c, **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
                ctx_opt['cost'] = bad_c
                ctx_opt['used_bad'] = True
                cur_cost = bad_c
                can_pay_cur = True
        if 'ENYASU' not in done and canonical_card_id(card.card_id) == 'dm26rp4_020':
            done.append('ENYASU')
            if can_pay_cur and self._can_pay_mana(me, 4, Civ.LIGHT):
                self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: 光(4)で召喚しますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[通常召喚] コスト{cur_cost}', '[代替召喚] 光(4)（出た時シールド1つ手札へ）'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'ENYASU', **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                return
        if 'DM26RP3_011_ALT' not in done and canonical_card_id(card.card_id) == 'dm26rp3_011':
            done.append('DM26RP3_011_ALT')
            own_els_011 = [s for s in me.battle_zone if not s.is_sealed]
            alt_civs_011 = Civ.LIGHT | Civ.DARKNESS | Civ.NATURE
            can_alt_011 = len(own_els_011) >= 2 and self._can_pay_mana(me, 5, alt_civs_011)
            if can_alt_011:
                if can_pay_cur:
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: 代替コスト（自分のエレメント2つ破壊＋光/闇/自然(5)）で唱えますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[通常詠唱] コスト{cur_cost}', '[代替コスト] 自分のエレメント2つ破壊＋光/闇/自然(5)'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'DM26RP3_011_ALT', **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
                ctx_opt['use_dm26rp3_011_alt'] = True
                ctx_opt['cost'] = 5
                ctx_opt['civs_int'] = int(alt_civs_011)
                cur_cost = 5
                cur_civs = alt_civs_011
                can_pay_cur = True
        if 'DM26RP3_011_SAC' not in done and ctx_opt.get('use_dm26rp3_011_alt'):
            done.append('DM26RP3_011_SAC')
            picked_011 = list(ctx_opt.get('dm26rp3_011_sac_ids') or [])
            rem_011 = [s for s in me.battle_zone if not s.is_sealed and s.instance_id not in picked_011]
            need_011 = 2 - len(picked_011)
            if need_011 > 0 and rem_011:
                if len(rem_011) > need_011:
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt=f'{card.name}: 代替コストで破壊する自分のエレメントを選んでください（残り{need_011}つ）', candidates=[s.top_card for s in rem_011], target_instance_ids=[s.instance_id for s in rem_011], candidate_labels=[f'[破壊] {s.top_card.name}' for s in rem_011], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'DM26RP3_011_SAC', **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
                for s in rem_011[:need_011]:
                    picked_011.append(s.instance_id)
                ctx_opt['dm26rp3_011_sac_ids'] = picked_011
        if 'G_ZERO' not in done and cd.card_type == CardType.CREATURE and (cur_cost == 0) and (cd.cost > 0):
            done.append('G_ZERO')
            prev_decl = set(getattr(self, '_decline_opt_cost_ids', set()) or set())
            prev_w10_gz = getattr(self.state, '_w10_decline_g_zero', False)
            try:
                self._decline_opt_cost_ids = prev_decl | {'G_ZERO'}
                setattr(self.state, '_w10_decline_g_zero', True)
                no_gz_cost, no_gz_civs = self._compute_cost(me, card, evo_target, skip_sasageru=bool(ctx_opt.get('skip_sasageru', False)))
            finally:
                self._decline_opt_cost_ids = prev_decl
                setattr(self.state, '_w10_decline_g_zero', prev_w10_gz)
            if no_gz_cost > 0 and self._can_pay_mana(me, no_gz_cost, no_gz_civs, crystal_soul=spec.crystal_soul):
                self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: G・ゼロでコストを支払わず召喚しますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=['[G・ゼロ使用] コスト0で召喚', f'[使わない] 通常コスト{no_gz_cost}'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'G_ZERO', 'no_gz_cost': no_gz_cost, 'no_gz_civs_int': int(no_gz_civs), **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                return
        if 'SENRITSU_ALT' not in done and canonical_card_id(card.card_id) == 'dm26rp4_047':
            done.append('SENRITSU_ALT')
            if cur_cost == 0 and getattr(card, '_w06_senritsu_alt_ready_turn', -1) == self.state.global_turn:
                prev_decl = set(getattr(self, '_decline_opt_cost_ids', set()) or set())
                try:
                    self._decline_opt_cost_ids = prev_decl | {'SENRITSU_ALT'}
                    no_sen_cost, no_sen_civs = self._compute_cost(me, card, evo_target)
                finally:
                    self._decline_opt_cost_ids = prev_decl
                if no_sen_cost > 0 and self._can_pay_mana(me, no_sen_cost, no_sen_civs, crystal_soul=spec.crystal_soul):
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: 代替コスト（墓地の呪文6枚を山札の下へ）で召喚しますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=['[代替コスト使用] 墓地の呪文6枚を山札の下へ（コスト0）', f'[使わない] 通常コスト{no_sen_cost}'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'SENRITSU_ALT', 'no_sen_cost': no_sen_cost, 'no_sen_civs_int': int(no_sen_civs), **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
        if 'GREEN_GRANDCROSS' not in done and cd.card_type == CardType.CREATURE:
            done.append('GREEN_GRANDCROSS')
            has_gg = me.used_once_per_turn.get('green_grandcross_cost') != self.state.global_turn and any((not s.is_sealed and canonical_card_id(s.top_card.card_id) == 'dm26rp1_024' for s in me.battle_zone))
            if has_gg and cur_cost > 0:
                prev_decl = set(getattr(self, '_decline_opt_cost_ids', set()) or set())
                try:
                    self._decline_opt_cost_ids = prev_decl | set(ctx_opt.get('decline_opt_cost_ids') or []) | {'GREEN_GRANDCROSS'}
                    no_gg_cost, no_gg_civs = self._compute_cost(me, card, evo_target, skip_sasageru=bool(ctx_opt.get('skip_sasageru', False)))
                finally:
                    self._decline_opt_cost_ids = prev_decl
                if cur_cost < no_gg_cost and self._can_pay_mana(me, no_gg_cost, no_gg_civs, crystal_soul=spec.crystal_soul):
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt='魂が休む庭園 グリーン・グランドクロス: 召喚コスト-1を使いますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[グリーン・グランドクロス使用] コスト{cur_cost}', f'[使わない] 通常コスト{no_gg_cost}'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'GREEN_GRANDCROSS', 'no_gg_cost': no_gg_cost, 'no_gg_civs_int': int(no_gg_civs), **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
        if 'YUPI' not in done and cd.card_type == CardType.CREATURE and bool(cd.civs & (Civ.LIGHT | Civ.FIRE | Civ.NATURE)):
            done.append('YUPI')
            has_yupi = any((not s.is_sealed and canonical_card_id(s.top_card.card_id) == 'dm25rp1_076' and (s.used_once_per_turn.get('w10_yupi_cost_mod') != self.state.global_turn) for s in me.battle_zone))
            if has_yupi and cur_cost > 0:
                prev_decl = set(getattr(self, '_decline_opt_cost_ids', set()) or set())
                prev_yupi = getattr(self.state, '_w10_yupi_decline', False)
                try:
                    self._decline_opt_cost_ids = prev_decl | set(ctx_opt.get('decline_opt_cost_ids') or []) | {'YUPI'}
                    setattr(self.state, '_w10_yupi_decline', True)
                    no_yupi_cost, no_yupi_civs = self._compute_cost(me, card, evo_target, skip_sasageru=bool(ctx_opt.get('skip_sasageru', False)))
                finally:
                    self._decline_opt_cost_ids = prev_decl
                    setattr(self.state, '_w10_yupi_decline', prev_yupi)
                if cur_cost < no_yupi_cost and self._can_pay_mana(me, no_yupi_cost, no_yupi_civs, crystal_soul=spec.crystal_soul):
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt='奇跡妖精ユピ: 召喚コスト-1を使いますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[奇跡妖精ユピ使用] コスト{cur_cost}', f'[使わない] 通常コスト{no_yupi_cost}'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'YUPI', 'no_yupi_cost': no_yupi_cost, 'no_yupi_civs_int': int(no_yupi_civs), **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
        if 'SASAGERU' not in done and cd.card_type == CardType.CREATURE and ('ディスペクター' in (cd.races or ())):
            done.append('SASAGERU')
            sas_cands = self._sasageru_candidates(me, evo_target)
            no_sas_cost, no_sas_civs = self._compute_cost(me, card, evo_target, skip_sasageru=True)
            if sas_cands and cur_cost < no_sas_cost:
                can_pay_no_sas = self._can_pay_mana(me, no_sas_cost, no_sas_civs, crystal_soul=spec.crystal_soul)
                if can_pay_no_sas or len(sas_cands) >= 2:
                    sas_labels = [f'[ササゲール使用] 《{s.top_card.name}》を破壊してコスト{cur_cost}' for s in sas_cands]
                    sas_cards = [s.top_card for s in sas_cands]
                    sas_tids: list[int | None] = [s.instance_id for s in sas_cands]
                    if can_pay_no_sas:
                        sas_labels.append(f'[使わない] 通常コスト{no_sas_cost}')
                        sas_cards.append(card)
                        sas_tids.append(None)
                    self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: ササゲールによるコスト軽減を使いますか？（任意）', candidates=sas_cards, target_instance_ids=sas_tids, candidate_labels=sas_labels, allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'SASAGERU', 'no_sas_cost': no_sas_cost, 'no_sas_civs_int': int(no_sas_civs), 'sas_cand_ids': [s.instance_id for s in sas_cands], **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                    return
                ctx_opt['sasageru_stack_ids'] = [sas_cands[0].instance_id]
        if 'GAMMA' not in done and cd.card_type == CardType.CREATURE:
            done.append('GAMMA')
            has_gamma = me.gamma_discount_used_turn < me.turn_count and len(me.shields) >= 1 and any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).once_per_turn_shield_to_grave_cost_minus > 0 for s in me.battle_zone))
            if has_gamma:
                c_g = max(civ_count(cur_civs) if cur_civs != Civ.NONE else 1, cur_cost - 2)
                if c_g < cur_cost and self._can_pay_mana(me, c_g, cur_civs, crystal_soul=spec.crystal_soul):
                    if can_pay_cur:
                        self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt='邪具 ガンマ＝ガンマ: シールド1つを墓地に置いてコスト-2しますか？（任意）', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=[f'[ガンマ＝ガンマ使用] コスト{c_g}（シールド1つ墓地）', f'[使わない] コスト{cur_cost}'], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'GAMMA', 'g_cost': c_g, **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                        return
                    ctx_opt['use_gamma'] = True
                    ctx_opt['cost'] = c_g
                    cur_cost = c_g
                    can_pay_cur = True
        if 'GAMMA_SHIELD' not in done and ctx_opt.get('use_gamma') and (len(me.shields) > 1):
            done.append('GAMMA_SHIELD')
            self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='SELECT_CARD', source_card_name='邪具 ガンマ＝ガンマ', prompt='ガンマ＝ガンマ: 墓地に置く自分のシールドを1つ選んでください', candidates=list(me.shields), target_instance_ids=[None] * len(me.shields), candidate_labels=[f'[シールド墓地] シールド#{i + 1}' for i in range(len(me.shields))], allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'GAMMA_SHIELD', **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
            return
        if 'INRO' not in done and cd.card_type == CardType.CREATURE and self._is_abyss_card(cd):
            done.append('INRO')
            inro_stacks = [s for s in me.battle_zone if not s.is_sealed and s is not evo_target and (get_compiled_spec(s.top_card.card_def).sacrifice_for_abyss_cost_minus > 0 or canonical_card_id(s.top_card.card_id) == 'dm26rp4_062')]
            if inro_stacks:
                c_i = max(civ_count(cur_civs) if cur_civs != Civ.NONE else 1, cur_cost - 2)
                if c_i < cur_cost and self._can_pay_mana(me, c_i, cur_civs, crystal_soul=spec.crystal_soul):
                    if can_pay_cur or len(inro_stacks) >= 2:
                        inro_labels = [f'[インロー使用] 《{s.top_card.name}》(#{s.instance_id})を破壊してコスト{c_i}' for s in inro_stacks]
                        inro_cards = [s.top_card for s in inro_stacks]
                        inro_tids: list[int | None] = [s.instance_id for s in inro_stacks]
                        if can_pay_cur:
                            inro_labels.append(f'[使わず通常コストで召喚] コスト{cur_cost}')
                            inro_cards.append(card)
                            inro_tids.append(None)
                        self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt='インロー＝ゼッテルロー: 自身を破壊してコスト-2しますか？（任意）', candidates=inro_cards, target_instance_ids=inro_tids, candidate_labels=inro_labels, allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'INRO', 'i_cost': c_i, 'inro_cand_id': inro_stacks[0].instance_id, 'inro_cand_ids': [s.instance_id for s in inro_stacks], **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                        return
                    ctx_opt['inro_stack_id'] = inro_stacks[0].instance_id
                    ctx_opt['cost'] = c_i
                    cur_cost = c_i
                    can_pay_cur = True
        if 'BUZZRENDER' not in done and spec.buzzrender_cost is not None and (spec.buzzrender_cost > 0):
            done.append('BUZZRENDER')
            b_civs = spec.buzzrender_civs if spec.buzzrender_civs is not None else Civ.NONE
            max_extra = 0
            for k in range(1, 6):
                if self._can_pay_mana(me, cur_cost + k * spec.buzzrender_cost, cur_civs | b_civs, crystal_soul=spec.crystal_soul):
                    max_extra = k
                else:
                    break
            if max_extra >= 1:
                labels = [f'[追加なし] 合計コスト{cur_cost}（1回発動）'] + [f'[バズレンダ+{k}回] 合計コスト{cur_cost + k * spec.buzzrender_cost}（計{k + 1}回発動）' for k in range(1, max_extra + 1)]
                self._open_effect_choice(PendingChoice(effect_id='SUMMON_OPT_CHOICE', choice_kind='MODE', source_card_name=card.name, prompt=f'{card.name}: バズレンダ追加コストを何回支払いますか？（任意）', candidates=[card] * len(labels), target_instance_ids=[None] * len(labels), candidate_labels=labels, allow_pass=False, return_phase='MAIN', meta={'opt_kind': 'BUZZRENDER', **ctx_opt}, owner_id=me.player_id, return_decision_player=me.player_id))
                return
        self._begin_mana_payment(me, cur_cost, cur_civs, source_card_name=card.name, return_phase='MAIN', return_decision_player=me.player_id, crystal_soul=spec.crystal_soul, allow_cancel=True, payment_payload={'payment_kind': 'PLAY_CARD', 'card_uid': card.uid, 'evo_id': evo_target.instance_id if evo_target is not None else None, 'use_gamma': bool(ctx_opt.get('use_gamma', False)), 'gamma_shield_uid': ctx_opt.get('gamma_shield_uid'), 'inro_stack_id': ctx_opt.get('inro_stack_id'), 'used_bad': bool(ctx_opt.get('used_bad', False)), 'used_alt_cost': bool(ctx_opt.get('used_alt_cost', False)), 'buzzrender_count': int(ctx_opt.get('buzzrender_count', 0)), 'skip_sasageru': bool(ctx_opt.get('skip_sasageru', False)), 'sasageru_stack_ids': list(ctx_opt.get('sasageru_stack_ids') or []), 'decline_opt_cost_ids': list(ctx_opt.get('decline_opt_cost_ids') or []), 'dm26rp3_011_sac_ids': list(ctx_opt.get('dm26rp3_011_sac_ids') or []), 'cost': cur_cost})

    def _resolve_play_spell_side(self, me: PlayerZoneState, hand_idx: int) -> None:
        card = me.hand[hand_idx]
        cd = card.card_def
        sp_cost, sp_civs = self._compute_effective_spell_side_cost(me, card)
        self._begin_mana_payment(me, sp_cost, sp_civs, source_card_name=cd.spell_side_name or cd.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=True, payment_payload={'payment_kind': 'PLAY_SPELL_SIDE', 'card_uid': card.uid, 'sp_cost': sp_cost, 'sp_civs_int': int(sp_civs)})

    def _resolve_night_rush(self, me: PlayerZoneState, grave_idx: int) -> None:
        card = me.graveyard[grave_idx]
        nr = self._effective_night_rush(me, card)
        if nr is None:
            return
        nr_cost, nr_civs = nr
        self._begin_mana_payment(me, nr_cost, nr_civs, source_card_name=card.name, return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=True, payment_payload={'payment_kind': 'NIGHT_RUSH', 'card_uid': card.uid, 'nr_cost': nr_cost})

    def _resolve_play_from_mana(self, me: PlayerZoneState, mana_idx: int) -> None:
        card = me.mana_zone[mana_idx]
        if card.card_def.card_type == CardType.SPELL:
            s_cost, s_civs = self._compute_cost(me, card, None)
            self._begin_mana_payment(me, s_cost, s_civs, source_card_name=card.name, return_phase='MAIN', return_decision_player=me.player_id, exclude_uid=card.uid, allow_cancel=True, payment_payload={'payment_kind': 'PLAY_MANA', 'card_uid': card.uid, 'used_self_summon': True, 'cost': s_cost})
            return
        spec = get_compiled_spec(card.card_def)
        used_self_summon = spec.self_mana_summon_min_grave is not None and spec.self_mana_summon_cost is not None and (len(me.graveyard) >= spec.self_mana_summon_min_grave) and self._can_pay_mana(me, spec.self_mana_summon_cost, spec.self_mana_summon_civs, exclude_uid=card.uid)
        if used_self_summon:
            cost = spec.self_mana_summon_cost
            civs = spec.self_mana_summon_civs
            use_gamma, inro_stack = (False, None)
            c_soul = 0
        else:
            cost, civs, use_gamma, inro_stack = self._compute_effective_summon_cost(me, card, None, exclude_mana_uid=card.uid)
            c_soul = spec.crystal_soul
        self._begin_mana_payment(me, cost, civs, source_card_name=card.name, return_phase='MAIN', return_decision_player=me.player_id, crystal_soul=c_soul, exclude_uid=card.uid, allow_cancel=True, payment_payload={'payment_kind': 'PLAY_MANA', 'card_uid': card.uid, 'used_self_summon': used_self_summon, 'use_gamma': use_gamma, 'inro_stack_id': inro_stack.instance_id if inro_stack is not None else None, 'cost': cost})

    def _resolve_play_from_grave(self, me: PlayerZoneState, grave_idx: int) -> None:
        card = me.graveyard[grave_idx]
        spec = get_compiled_spec(card.card_def)
        cost, civs, use_gamma, inro_stack = self._compute_effective_summon_cost(me, card, None)
        self._begin_mana_payment(me, cost, civs, source_card_name=card.name, return_phase='MAIN', return_decision_player=me.player_id, crystal_soul=spec.crystal_soul, allow_cancel=True, payment_payload={'payment_kind': 'PLAY_GRAVE', 'card_uid': card.uid, 'use_gamma': use_gamma, 'inro_stack_id': inro_stack.instance_id if inro_stack is not None else None, 'cost': cost})

    def _resolve_dimension_combine(self, me: PlayerZoneState) -> None:
        cells = self._has_dimension_cells_ready(me)
        if cells is None:
            return
        self._begin_mana_payment(me, 1, Civ.DARKNESS, source_card_name='境界主クゥオーン・ゲルド', return_phase='MAIN', return_decision_player=me.player_id, allow_cancel=True, payment_payload={'payment_kind': 'DIMENSION_COMBINE', 'cell_uids': [c.uid for c in cells]})

    def _cast_twinpact_spell_in_place(self, me: PlayerZoneState, stack: ElementStack) -> None:
        st = self.state
        cd = stack.top_card.card_def
        sp_name = cd.spell_side_name or cd.name
        sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
        sp_civs = cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs
        if not self._can_player_cast_spell(me, spell_cost=sp_cost):
            st.event_log.append(f'[{me.name}] 呪文ロックにより《{sp_name}》を唱えられない')
            return
        if self._check_opp_non_creature_exec_replace(me, stack.top_card, from_bz_stack=stack):
            return
        me.spells_cast_this_turn += 1
        st.event_log.append(f'[{me.name}] ステイ・バースト詠唱: 《{sp_name}》（バトルゾーンに置いたまま無料詠唱）')
        spell_view = CardDef(card_id=cd.card_id, numeric_id=cd.numeric_id, name=sp_name, card_type=CardType.SPELL, civs=sp_civs, cost=sp_cost, text=cd.spell_side_text or cd.text)
        spell_inst = CardInstance(uid=stack.top_card.uid, card_def=spell_view, tapped=False)
        execute_triggered_effects(self, me.player_id, spell_view, 'SPELL_RESOLVE', source_stack=stack, source_card=spell_inst, return_phase=st.phase, return_decision_player=me.player_id)
        self._check_state_based_actions()
        if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
            self._drain_pending_triggers()

    def _resolve_stay_burst(self, me: PlayerZoneState, bz_idx: int) -> None:
        st = self.state
        stack = me.battle_zone[bz_idx]
        self._set_stack_tapped(me, stack, True)
        if len(me.hand) == 1:
            discarded = me.hand.pop(0)
            discarded.tapped = False
            me.graveyard.append(discarded)
            st.event_log.append(f'  -> ステイ・バーストコスト: 《{discarded.name}》を手札から捨てた')
            self._cast_twinpact_spell_in_place(me, stack)
            return
        self._open_effect_choice(PendingChoice(effect_id='STAY_BURST_DISCARD', choice_kind='SELECT_CARD', source_card_name=stack.top_card.name, prompt=f'ステイ・バースト({stack.top_card.name}): 捨てる手札を1枚選んでください', candidates=list(me.hand), target_instance_ids=[None] * len(me.hand), candidate_labels=[f'[捨てる] {c.name}' for c in me.hand], allow_pass=False, return_phase='MAIN', meta={'stay_burst_stack_id': stack.instance_id}, owner_id=me.player_id, return_decision_player=me.player_id))

    def _find_counterattack_candidates(self, defender: PlayerZoneState) -> list[CardInstance]:
        if self.state.counterattack_used_this_turn or not self._can_player_cast_spell(defender):
            return []
        cands: list[CardInstance] = []
        for c in defender.hand:
            sp = get_compiled_spec(c.card_def)
            if sp.counterattack_cost is not None and can_pay_cost(defender.mana_zone, defender.mana_table, sp.counterattack_cost, sp.counterattack_civs):
                cands.append(c)
        return cands

    def _find_hand_trigger_candidates(self, me: PlayerZoneState) -> list[CardInstance]:
        st = self.state
        if st.elements_entered_this_turn[me.player_id] < 4:
            return []
        if not me.mana_civs() & Civ.LIGHT:
            return []
        if not self._can_player_play_creature(me):
            return []
        return [c for c in me.hand if canonical_card_id(c.card_id) == 'genesis_golphan' and (len(me.battle_zone) < MAX_BZ_SLOTS or bool(self._find_neo_evo_targets(me, c.card_def)))]

    def _is_stack_unblockable(self, stack: ElementStack) -> bool:
        sp = get_compiled_spec(stack.top_card.card_def)
        if sp.unblockable:
            return True
        return any((get_compiled_spec(uc.card_def).ssx_unblockable for uc in stack.under_cards))

    def _battle_power_for(self, owner: PlayerZoneState, s: ElementStack, *, attacking: bool=False, blocking: bool=False) -> int:
        pw = self._stack_effective_power(owner, s)
        sp = get_compiled_spec(s.top_card.card_def)
        pw += sp.battle_power_bonus
        if not s.is_sealed:
            for uc in s.under_cards:
                pw += get_compiled_spec(uc.card_def).battle_power_bonus
        if attacking:
            pw += sp.power_attacker
        if blocking:
            pw += sp.powered_blocker
        return pw

    def _has_meta_no_non_hand_enter(self, opp: PlayerZoneState) -> bool:
        return any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).meta_no_non_hand_enter for s in opp.battle_zone))

    def _is_blocked_by_no_non_hand_enter(self, owner: PlayerZoneState, *, from_zone: str='HAND', is_summon: bool | None=None, paid_mana: bool | None=None) -> bool:
        opp = self.state.players[1 - owner.player_id]
        if not self._has_meta_no_non_hand_enter(opp):
            return False
        if from_zone != 'HAND':
            return True
        has_non_exec_meta = any((not s.is_sealed and canonical_card_id(s.top_card.card_id) == 'dm26rp1_s008' for s in opp.battle_zone))
        if has_non_exec_meta and (is_summon is False or (is_summon is None and paid_mana is False)):
            return True
        return False

    def _is_grave_or_mana_leave_locked(self, player: PlayerZoneState) -> bool:
        opp = self.state.players[1 - player.player_id]
        return any((not s.is_sealed and canonical_card_id(s.top_card.card_id) == 'dm26rp4_s010' for s in opp.battle_zone))

    def _sasageru_candidates(self, me: PlayerZoneState, evo_target: ElementStack | None=None) -> list[ElementStack]:
        _w10_gs = getattr(self.state, '_w10_granted_sasageru2', None) or {}
        _gt = self.state.global_turn
        return [s for s in me.battle_zone if not s.is_sealed and s is not evo_target and (get_compiled_spec(s.top_card.card_def).sasageru > 0 or 'ササゲール' in (s.top_card.card_def.text or '') or _w10_gs.get((me.player_id, s.instance_id)) == _gt)]

    def consume_sasageru_elements(self, me: PlayerZoneState, stack_ids: list[int]) -> list[ElementStack]:
        destroyed: list[ElementStack] = []
        for sid in stack_ids:
            stk = me.find_stack(int(sid))
            if stk is not None and stk in me.battle_zone:
                self.state.event_log.append(f'  -> ササゲール消費: 《{stk.top_card.name}》を破壊してディスペクターの召喚コスト軽減')
                self._destroy_stack(me, stk, defer_triggers=True)
                destroyed.append(stk)
        return destroyed

    def _has_must_attack_creature(self, player: PlayerZoneState) -> bool:
        st = self.state
        w07_ma = getattr(self, '_w07_must_attack_until', {})
        fg_forced = getattr(st, '_w06_flame_grace_p_turn', -1) == st.global_turn and getattr(st, '_w06_flame_grace_p_owner', -1) == 1 - player.player_id
        return any((not s.is_sealed and (not s.tapped) and (st.global_turn > max(s.cannot_attack_until_global_turn, s.freeze_until_global_turn)) and self._can_stack_attack_normal(player, s) and (fg_forced or get_compiled_spec(s.top_card.card_def).must_attack or st.global_turn < int(w07_ma.get(s.instance_id, -1))) for s in player.battle_zone))

    def _must_be_attacked_targets(self, opp: PlayerZoneState) -> list[ElementStack]:
        return [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed) and s.tapped and (get_compiled_spec(s.top_card.card_def).must_be_attacked or self.state.global_turn <= getattr(s, 'w03_taunt_until_global_turn', -1))]

    def _can_use_shield_saber(self, defender: PlayerZoneState) -> ElementStack | None:
        has_all = any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).grant_shield_saber_all for s in defender.battle_zone))
        return next((s for s in defender.battle_zone if not s.is_sealed and self._is_stack_creature(defender, s) and (has_all or get_compiled_spec(s.top_card.card_def).shield_saber)), None)

    def _check_static_board_traits(self, me: PlayerZoneState, stack: ElementStack) -> None:
        sp = get_compiled_spec(stack.top_card.card_def)
        if sp.may_enter_tapped and (not stack.tapped):
            pass
        _ = (sp.peek_top_deck, sp.rinne_infinity, sp.space_charge_civs, sp.chokon_raid, sp.j_big, sp.j_change, sp.fushigiverse_cost, sp.fushigiverse_civs, sp.galaxhield_cost, sp.galaxhield_civs, sp.vividraw_cost, sp.vividraw_civs, sp.buzzrender_cost, sp.buzzrender_civs, sp.mugen_climb, sp.majik_bomber, sp.bad_cost_minus, sp.attack_chance_cond, sp.rev_zero_trigger, sp.shield_go, sp.eternal_omega, sp.soul_shift, sp.kizuna, sp.shield_force, sp.conditional_shield_trigger, sp.cast_from_mana, sp.win_all_battles, sp.must_be_chosen, sp.opp_cant_attack_player, sp.summon_from_deck_top, sp.opp_no_creature_on_attack, sp.conditional_leave_immunity, sp.grant_all_creatures_blocker, sp.grant_shield_st, sp.ssx_grant_mana_summon, sp.ssx_grant_grave_summon, sp.ssx_spell_untargetable, sp.ssx_leave_tap_replace, sp.ssx_leave_to_mana_replace, sp.ssx_leave_shield_to_hand, sp.ssx_grant_shield_st, sp.ssx_on_evolve_mach_fighter, sp.ssx_shield_leave_under_to_grave, sp.ssx_counter_non_creature_to_mana, sp.g_zero_cond, sp.alt_summon_cost, sp.alt_summon_civs, sp.opp_enters_tapped, sp.enters_tapped, sp.can_attack_untapped, sp.opp_must_attack, sp.indestructible_in_battle, sp.opp_trigger_lock, sp.opp_deck_lock, sp.opp_cost_tax, sp.opp_max_breakers, sp.opp_turn_power_bonus, sp.shield_burn_on_break, sp.mana_charge_from_grave, sp.grant_tapped_slayer, sp.grant_shield_saber_all, sp.evolve_any_civ, sp.double_mana_value, sp.draw_replacement, sp.discard_replacement_play, sp.opp_choice_steal, sp.battle_redirect_self, sp.summon_restriction, sp.shield_break_redirect, sp.opp_enter_replacement_dest, sp.power_mod_dynamic, sp.ddd_cost_reduction, sp.evo_cost_reduction)

    def _has_conditional_zero_power_immunity(self, owner: PlayerZoneState, stack: ElementStack) -> bool:
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for fn in get_static_hooks(hs.top_card.card_id, 'ZERO_POWER_IMMUNE'):
                    if fn(self, owner, stack, pl, hs):
                        return True
        sp = get_compiled_spec(stack.top_card.card_def)
        if not sp.conditional_leave_immunity:
            return False
        txt = stack.top_card.card_def.text or ''
        if 'パワーが0以下の間離れない' in txt or 'パワーが０以下の間離れない' in txt:
            return self._stack_raw_power(owner, stack) <= 0
        if 'このクリーチャーだけなら、このクリーチャーは離れない' in txt:
            creatures = [s for s in owner.battle_zone if self._is_stack_creature(owner, s) and (not s.is_sealed)]
            return len(creatures) == 1 and creatures[0] is stack
        return False

    def _has_leave_immunity(self, owner: PlayerZoneState, stack: ElementStack, *, by_opponent: bool=True) -> bool:
        if self._has_conditional_zero_power_immunity(owner, stack):
            return True
        if by_opponent and owner.turn_count < getattr(owner, '_w06_dogiragon_leave_immune_until', -1) and self._is_stack_creature(owner, stack):
            return True
        for pl in self.state.players:
            for hs in pl.battle_zone:
                if hs.is_sealed:
                    continue
                for fn in get_static_hooks(hs.top_card.card_id, 'LEAVE_IMMUNE'):
                    if fn(self, owner, stack, pl, hs):
                        return True
        until = owner.cannot_leave_until.get(stack.instance_id)
        return until is not None and owner.turn_count < until

    def _opp_mana_tap_source(self, owner: PlayerZoneState) -> str | None:
        opp = self.state.players[1 - owner.player_id]
        gt = self.state.global_turn
        for os in opp.battle_zone:
            if os.is_sealed:
                continue
            osp = get_compiled_spec(os.top_card.card_def)
            if osp.opp_mana_enters_tapped:
                return os.top_card.name
            if osp.hyper_opp_mana_enters_tapped and os.is_hyper_active(opp.turn_count, gt):
                return os.top_card.name
        return None

    def _check_opp_deck_to_non_hand_replace(self, owner: PlayerZoneState, card: CardInstance, dest_zone: str) -> bool:
        st_pre = self.state
        if st_pre.phase in ('INIT', 'GAME_OVER'):
            return False
        opp_pre = st_pre.players[1 - owner.player_id]
        for hs, fn in self._iter_plugin_replacement_hooks(opp_pre, 'ON_OPP_DECK_TO_NON_HAND'):
            if fn(self, owner, card, dest_zone, hs):
                return True
        return False

    def _mill_top_card(self, owner: PlayerZoneState) -> CardInstance | None:
        if not owner.deck:
            return None
        c = owner.deck.pop(0)
        if self._check_opp_deck_to_non_hand_replace(owner, c, 'GRAVE'):
            return None
        c.tapped = False
        owner.graveyard.append(c)
        self._on_cards_put_to_grave(owner, [c])
        self._on_card_milled(owner, c)
        return c

    def _put_to_mana(self, owner: PlayerZoneState, card: CardInstance, *, force_tapped: bool=False, from_deck: bool=False) -> None:
        if from_deck and self._check_opp_deck_to_non_hand_replace(owner, card, 'MANA'):
            return
        tap_src = self._opp_mana_tap_source(owner)
        card.tapped = force_tapped or card.card_def.is_multicolor() or tap_src is not None
        if not any((mc.uid == card.uid for mc in owner.mana_zone)):
            owner.mana_zone.append(card)
        st = self.state
        if st.phase not in ('INIT', 'GAME_OVER'):
            opp = st.players[1 - owner.player_id]
            for s in list(owner.battle_zone):
                if s.is_sealed or not s.is_creature:
                    continue
                sp = get_compiled_spec(s.top_card.card_def)
                if canonical_card_id(s.top_card.card_id) == 'death_wermut':
                    if bool(card.card_def.civs & (Civ.LIGHT | Civ.WATER | Civ.DARKNESS | Civ.FIRE)):
                        self._enqueue_trigger(owner_id=owner.player_id, trigger_type='DEATH_WERMUT_SPACE_CHARGE', source_card=s.top_card, source_stack_id=s.instance_id, payload={'civs': int(card.card_def.civs)})
            mana_pl = {'card_uid': card.uid, 'mana_owner_id': owner.player_id}
            for p_m in st.players:
                for sm in list(p_m.battle_zone):
                    if sm.is_sealed:
                        continue
                    if self._stack_has_dsl_trigger(p_m, sm, 'ON_MANA_PUT'):
                        self._enqueue_trigger(owner_id=p_m.player_id, trigger_type='ON_MANA_PUT', source_card=sm.top_card, source_stack_id=sm.instance_id, payload=mana_pl)

    def _enqueue_bz_to_grave_triggers(self, owner: PlayerZoneState, top: CardInstance, *, from_destroy: bool=False) -> None:
        if self.state.phase == 'GAME_OVER':
            return
        for ally in list(owner.battle_zone):
            if not ally.is_sealed and (self._stack_has_dsl_trigger(owner, ally, 'ON_BZ_TO_GRAVE') or get_trigger_handler(ally.top_card.card_id, 'ON_BZ_TO_GRAVE') is not None):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_BZ_TO_GRAVE', source_card=ally.top_card, source_stack_id=ally.instance_id, payload={'left_card_uid': top.uid})
        _has_destroy_handler = from_destroy and get_trigger_handler(top.card_id, 'ON_DESTROY') is not None
        if not _has_destroy_handler and get_trigger_handler(top.card_id, 'ON_BZ_TO_GRAVE') is not None:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_BZ_TO_GRAVE', source_card=top, source_stack_id=None, payload={'left_card_uid': top.uid})
        if not _has_destroy_handler and get_trigger_handler(top.card_id, 'ON_SELF_BZ_TO_GRAVE') is not None:
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SELF_BZ_TO_GRAVE', source_card=top, source_stack_id=None, payload={'left_card_uid': top.uid})

    def _on_cards_put_to_grave(self, grave_owner: PlayerZoneState, cards: list[CardInstance], *, from_seal: bool=False) -> None:
        if not cards or self.state.phase == 'GAME_OVER':
            return
        pl_data = {'card_uids': [c.uid for c in cards], 'grave_owner_id': grave_owner.player_id, 'from_seal': from_seal}
        for s in list(grave_owner.battle_zone):
            if s.is_sealed:
                continue
            if canonical_card_id(s.top_card.card_id) == 'venom_rumble':
                continue
            if self._stack_has_dsl_trigger(grave_owner, s, 'ON_GRAVE_PUT'):
                self._enqueue_trigger(owner_id=grave_owner.player_id, trigger_type='ON_GRAVE_PUT', source_card=s.top_card, source_stack_id=s.instance_id, payload=pl_data)
        opp = self.state.players[1 - grave_owner.player_id]
        for os in list(opp.battle_zone):
            if os.is_sealed:
                continue
            if self._stack_has_dsl_trigger(opp, os, 'ON_GRAVE_PUT'):
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_GRAVE_PUT', source_card=os.top_card, source_stack_id=os.instance_id, payload=pl_data)

    def _on_cards_left_grave(self, grave_owner: PlayerZoneState, cards: list[CardInstance]) -> None:
        if not cards or self.state.phase == 'GAME_OVER':
            return
        pl_data = {'card_uids': [c.uid for c in cards], 'grave_owner_id': grave_owner.player_id}
        for p in self.state.players:
            for s in list(p.battle_zone):
                if s.is_sealed:
                    continue
                if self._stack_has_dsl_trigger(p, s, 'ON_GRAVE_LEAVE'):
                    self._enqueue_trigger(owner_id=p.player_id, trigger_type='ON_GRAVE_LEAVE', source_card=s.top_card, source_stack_id=s.instance_id, payload=pl_data)

    def _try_discard_replacement(self, owner: PlayerZoneState, card: CardInstance) -> bool:
        if card not in owner.hand:
            return False
        for fn in get_replacement_hooks(card.card_id, 'ON_DISCARD'):
            if fn(self, owner, card):
                return True
        for hs, fn in self._iter_plugin_replacement_hooks(owner, 'ON_DISCARD'):
            if fn(self, owner, card, hs):
                return True
        return False

    def _discard_hand_card(self, owner: PlayerZoneState, card: CardInstance, *, by_opp_of: PlayerZoneState | None=None, notify: bool=True) -> bool:
        if card not in owner.hand:
            return False
        if self._try_discard_replacement(owner, card):
            return False
        if card in owner.hand:
            owner.hand.remove(card)
        card.tapped = False
        owner.graveyard.append(card)
        if notify:
            if by_opp_of is not None:
                self._on_opp_cards_discarded(by_opp_of, owner, [card])
            else:
                self._on_self_cards_discarded(owner, [card])
            self._on_cards_put_to_grave(owner, [card])
        return True

    def _on_self_cards_discarded(self, owner: PlayerZoneState, cards: list[CardInstance]) -> None:
        if not cards or self.state.phase == 'GAME_OVER':
            return
        pl_data = {'card_uids': [c.uid for c in cards], 'discarded_owner_id': owner.player_id}
        for s in list(owner.battle_zone):
            if s.is_sealed:
                continue
            if self._stack_has_dsl_trigger(owner, s, 'ON_SELF_DISCARD'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SELF_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload=pl_data)
        self._enqueue_face_up_g_castle_triggers(owner, 'ON_SELF_DISCARD', payload=pl_data)
        for dc in cards:
            if get_trigger_handler(dc.card_id, 'ON_SELF_DISCARD') is not None:
                if not any((t.trigger_type == 'ON_SELF_DISCARD' and t.source_card.uid == dc.uid for t in self.state.pending_triggers)):
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_SELF_DISCARD', source_card=dc, source_stack_id=None, payload=pl_data)

    def _on_opp_cards_discarded(self, actor: PlayerZoneState, opp: PlayerZoneState, cards: list[CardInstance]) -> None:
        if not cards or self.state.phase == 'GAME_OVER':
            return
        self._on_self_cards_discarded(opp, cards)
        for s in actor.battle_zone:
            if s.is_sealed or not s.is_creature:
                continue
            if canonical_card_id(s.top_card.card_id) == 'saga_in_zenaku' or self._stack_has_dsl_trigger(actor, s, 'ON_OPP_DISCARD'):
                for c in cards:
                    if (c.card_def.card_type == CardType.SPELL or c.card_def.spell_side_cost is not None) and c in opp.graveyard:
                        self._enqueue_trigger(owner_id=actor.player_id, trigger_type='ON_OPP_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload={'discarded_uid': c.uid})

    def _remove_specific_opp_element(self, actor: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, dest: str, reason: str, *, is_targeted: bool=True, skip_everlast: bool=False, skip_abyss_love: bool=False, by_replacement: bool=False) -> None:
        if is_targeted and actor.player_id != opp.player_id:
            self._notify_creature_targeted_by_opp(opp, target)
        if self._has_leave_immunity(opp, target, by_opponent=actor.player_id != opp.player_id):
            self.state.event_log.append(f'  -> コハク耐性: {target.top_card.name} は場を離れない（{reason}無効）')
            return
        if by_replacement:
            self._remove_specific_opp_element_direct(actor, opp, target, dest, reason)
            return
        leave_kind = {'hand': 'BOUNCE', 'mana': 'MANA', 'deck_bottom': 'DECK_BOTTOM', 'deck_top': 'DECK_TOP', 'shield': 'SHIELD'}.get(dest, 'DESTROY')
        setattr(self.state, '_active_leave_ctx', {'kind': leave_kind, 'to_top': dest == 'deck_top'})
        try:
            repl_hooks = ('ON_LEAVE_REPLACE', 'ON_LEAVE', 'ON_DESTROY') if leave_kind == 'DESTROY' else ('ON_LEAVE_REPLACE', 'ON_LEAVE')
            for hname in repl_hooks:
                for hs, fn in self._iter_plugin_replacement_hooks(opp, hname):
                    if fn(self, opp, target, hs):
                        return
        finally:
            setattr(self.state, '_active_leave_ctx', None)
        if self._try_ex_life_leave_replace(opp, target, reason=reason):
            return
        if not target.is_sealed and target.top_card.card_def.is_g_neo and target.is_evolution:
            moved = list(target.under_cards)
            target.under_cards.clear()
            if dest == 'shield':
                for c in moved:
                    c.tapped = False
                    opp.shields.append(c)
                dest_jp = 'シールドゾーン'
            elif dest == 'mana':
                for c in moved:
                    self._put_to_mana(opp, c)
                dest_jp = 'マナゾーン'
            elif dest == 'hand':
                for c in moved:
                    c.tapped = False
                    opp.hand.append(c)
                dest_jp = '手札'
            elif dest == 'deck_bottom':
                for c in moved:
                    c.tapped = False
                    opp.deck.append(c)
                dest_jp = '山札の下'
            else:
                for c in moved:
                    c.tapped = False
                    opp.graveyard.append(c)
                if moved:
                    self._on_cards_put_to_grave(opp, moved)
                dest_jp = '墓地'
            self.state.event_log.append(f'  -> G-NEO耐性: {target.top_card.name} は場にとどまり下のカード{len(moved)}枚が{dest_jp}へ（{reason}）')
            if moved and (not target.is_sealed) and self._stack_has_dsl_trigger(opp, target, 'ON_UNDER_LEAVE'):
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_UNDER_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
            return
        t_spec = get_compiled_spec(target.top_card.card_def)
        if not skip_everlast and self._try_everlast_mana_arms5_replace(opp, target, leave_kind='REMOVE', dest=dest, actor_id=actor.player_id, reason=reason):
            return
        if not target.is_sealed and t_spec.star_evolution and (not t_spec.s_max_evolution) and target.under_cards:
            top = target.top_card
            new_top = target.under_cards.pop(0)
            target.top_card = new_top
            top.tapped = False
            if dest == 'shield':
                opp.shields.append(top)
            elif dest == 'mana':
                self._put_to_mana(opp, top)
            elif dest == 'hand':
                opp.hand.append(top)
            elif dest == 'deck_bottom':
                opp.deck.append(top)
            else:
                opp.graveyard.append(top)
                self._on_cards_put_to_grave(opp, [top])
            self.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ移動し下の《{new_top.name}》が場に残る（{reason}）')
            return
        if t_spec.eternal_k:
            face_up_mana = [c for c in opp.mana_zone if not opp.is_mana_face_down(c)]
            if face_up_mana:
                flip_c = face_up_mana[-1]
                opp.face_down_mana_uids.add(flip_c.uid)
                self.state.event_log.append(f'  -> エターナル・Κ置換: マナ《{flip_c.name}》を裏向きにして《{target.top_card.name}》は場にとどまる（{reason}）')
                return
        if t_spec.leave_or_lose_replace_mana_to_grave > 0 and len(opp.mana_zone) >= t_spec.leave_or_lose_replace_mana_to_grave:
            n_m = t_spec.leave_or_lose_replace_mana_to_grave
            for _ in range(n_m):
                mc = opp.mana_zone.pop()
                opp.face_down_mana_uids.discard(mc.uid)
                mc.tapped = False
                opp.graveyard.append(mc)
            self.state.event_log.append(f'  -> {target.top_card.name}置換: マナ{n_m}枚を墓地に置き場にとどまる（{reason}）')
            return
        if t_spec.leave_or_lose_replace_grave_to_deck_bottom > 0 and len(opp.graveyard) >= t_spec.leave_or_lose_replace_grave_to_deck_bottom and (not getattr(target, '_skip_kuon_leave_repl', False)):
            n_g = t_spec.leave_or_lose_replace_grave_to_deck_bottom
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='KUON_LEAVE_REPL_OPT', choice_kind='MODE', source_card_name=target.top_card.name, prompt=f'{target.top_card.name}: 場から離れるかわりに墓地{n_g}枚を好きな順序で山札の下に置きますか？（任意）', candidates=[target.top_card], target_instance_ids=[target.instance_id], candidate_labels=[f'[場にとどまる] 墓地{n_g}枚を山札の下に置く'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, meta={'mode': 'remove_opp', 'remover_id': actor.player_id, 'opp_id': opp.player_id, 'target_stack_id': target.instance_id, 'dest': dest, 'reason': reason, 'need_n': n_g}, owner_id=opp.player_id, return_decision_player=ret_d))
            return
        if not skip_abyss_love and target.top_card.card_id == 'dm25rp4_or1' and (len(opp.deck) >= 5):
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='ABYSS_LOVE_LEAVE_REPL', choice_kind='MODE', source_card_name=target.top_card.name, prompt=f'{target.top_card.name}: 場から離れるかわりに山札の上から5枚を墓地に置きますか？（任意）', candidates=[target.top_card], target_instance_ids=[target.instance_id], candidate_labels=['[場にとどまる] 山札の上から5枚を墓地に置く'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, return_decision_player=ret_d, owner_id=opp.player_id, meta={'leave_kind': 'REMOVE', 'owner_id': opp.player_id, 'stack_id': target.instance_id, 'actor_id': actor.player_id, 'dest': dest, 'reason': reason}))
            return
        self._remove_specific_opp_element_direct(actor, opp, target, dest, reason)

    def _remove_specific_opp_element_direct(self, actor: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, dest: str, reason: str) -> None:
        if target in opp.battle_zone:
            was_hyper_leave = target.is_hyper_active(opp.turn_count, self.state.global_turn)
            has_on_leave = self._stack_has_dsl_trigger(opp, target, 'ON_LEAVE')
            self._restore_copied_card(target)
            opp.battle_zone.remove(target)
            opp.cannot_leave_until.pop(target.instance_id, None)
            if has_on_leave:
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None, payload={'was_hyper': was_hyper_leave})
            for g in opp.battle_zone:
                if g.is_cross_gear and g.crossed_to_id == target.instance_id:
                    g.crossed_to_id = None
                    self.state.event_log.append(f'  -> クロスギア(CR 303.5): 《{g.top_card.name}》は未クロス状態で場に残る')
            all_c = target.all_cards()
            if dest == 'shield':
                for c in all_c:
                    c.tapped = False
                    opp.shields.append(c)
                self.state.event_log.append(f'  -> {reason}: {target.top_card.name} をシールド化')
            elif dest == 'mana':
                for c in all_c:
                    self._put_to_mana(opp, c)
                self.state.event_log.append(f'  -> {reason}: {target.top_card.name} をマナゾーンへ')
            elif dest == 'hand':
                for c in all_c:
                    c.tapped = False
                    opp.hand.append(c)
                self.state.event_log.append(f'  -> {reason}: {target.top_card.name} を手札に戻した')
            elif dest == 'deck_bottom':
                for c in all_c:
                    c.tapped = False
                    opp.deck.append(c)
                self.state.event_log.append(f'  -> {reason}: {target.top_card.name} を山札の下に置いた')
            elif dest == 'grave':
                for c in all_c:
                    c.tapped = False
                    opp.graveyard.append(c)
                self._on_cards_put_to_grave(opp, all_c)
                self._enqueue_bz_to_grave_triggers(opp, target.top_card)
                self.state.event_log.append(f'  -> {reason}: {target.top_card.name} を墓地に置いた')

    def _remove_opp_element(self, actor: PlayerZoneState, opp: PlayerZoneState, dest: str, reason: str) -> None:
        st = self.state
        candidates = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed) and (not self._is_untargetable(opp, s))]
        if not candidates:
            return
        candidates.sort(key=lambda s: (-s.effective_power(), -s.total_cards))
        target = next((s for s in candidates if not self._has_leave_immunity(opp, s)), candidates[0])
        self._remove_specific_opp_element(actor, opp, target, dest, reason)

    def _start_target_opp_creature_choice(self, opp: PlayerZoneState, *, dest: str, source_card_name: str, reason: str, allow_pass: bool, return_phase: str, meta: dict[str, Any] | None=None, include_elements: bool=False, max_cost: int | None=None) -> bool:
        st = self.state
        creatures = [s for s in opp.battle_zone if not s.is_sealed and (include_elements or s.is_creature) and (not self._is_untargetable(opp, s)) and (max_cost is None or s.top_card.card_def.cost <= max_cost)]
        if not creatures:
            return False
        dest_jp = 'シールド化' if dest == 'shield' else 'マナ送り'
        noun = 'エレメントを1つ' if include_elements else 'クリーチャーを1体'
        full_meta: dict[str, Any] = {'dest': dest, 'reason': reason}
        if meta:
            full_meta.update(meta)
        self._open_effect_choice(PendingChoice(effect_id='TARGET_OPP_CREATURE_REMOVE', choice_kind='TARGET_CREATURE', source_card_name=source_card_name, prompt=f'{dest_jp}する相手の{noun}選んでください', candidates=[s.top_card for s in creatures], target_instance_ids=[s.instance_id for s in creatures], candidate_labels=[f'[{dest_jp}] {s.top_card.name}（P:{s.effective_power()}）' for s in creatures], allow_pass=allow_pass, pass_label=f'{dest_jp}しない', return_phase=return_phase, meta=full_meta, owner_id=1 - opp.player_id, return_decision_player=st.decision_player))
        return True

    def _destroy_opp_lowest_power(self, actor: PlayerZoneState, opp: PlayerZoneState, reason: str) -> None:
        creatures = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed)]
        if not creatures:
            return
        min_p = min((self._stack_effective_power(opp, s) for s in creatures))
        targets = [s for s in creatures if self._stack_effective_power(opp, s) == min_p]
        self.state.event_log.append(f'  -> {reason}: 相手最小パワー({min_p}) {len(targets)}体を破壊処理')
        for t in targets:
            self._destroy_stack(opp, t)

    def _open_perfect_ignition_mode_pick(self, me: PlayerZoneState, source_name: str, ref_card: CardInstance, selected_modes: list[str], prev_pc: PendingChoice | None) -> None:
        st = self.state
        step_num = len(selected_modes) + 1
        ret_phase = prev_pc.return_phase if prev_pc is not None else st.phase
        ret_dp = prev_pc.return_decision_player if prev_pc is not None else st.decision_player
        self._open_effect_choice(PendingChoice(effect_id='PERFECT_IGNITION_MODE_PICK', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt=f'モードを選択してください（{step_num}/2回目・同じもの選択可）', candidates=[ref_card, ref_card, ref_card], target_instance_ids=[None, None, None], candidate_labels=['[モード①] 自分のクリーチャー1体に最初の攻撃終了時アンタップ付与', '[モード②] 自分のマナゾーンのカードを4枚アンタップ', '[モード③] 山札上3枚を墓地へ→墓地からクリーチャー1体回収'], allow_pass=False, return_phase=ret_phase, meta={'selected_modes': list(selected_modes)}, owner_id=me.player_id, return_decision_player=ret_dp))

    def _resolve_perfect_ignition_queue(self, me: PlayerZoneState, source_name: str, ref_card: CardInstance, remaining_modes: list[str], prev_pc: PendingChoice) -> None:
        st = self.state
        queue = list(remaining_modes)
        while queue:
            mode = queue.pop(0)
            if mode == 'UNTAP_AT_ATTACK_END':
                own_crs = [s for s in me.battle_zone if self._is_stack_creature(me, s)]
                if own_crs:
                    self._open_effect_choice(PendingChoice(effect_id='PERFECT_IGNITION_UNTAP_TARGET', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt='このターン最初の攻撃の終わりにアンタップする自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in own_crs], target_instance_ids=[s.instance_id for s in own_crs], candidate_labels=[f'[攻撃終了時アンタップ付与] {s.top_card.name}（P:{self._stack_effective_power(me, s)}）' for s in own_crs], allow_pass=False, return_phase=prev_pc.return_phase, pool=[ref_card], meta={'remaining_modes': queue}, owner_id=me.player_id, return_decision_player=prev_pc.return_decision_player))
                    return
                st.event_log.append(f'  -> {source_name}効果: 対象となる自分のクリーチャーがいないためアンタップ付与なし')
            elif mode == 'UNTAP_4_MANA':
                if self._open_untap_mana_choice(me, 4, source_name, prev_pc.return_phase, prev_pc.return_decision_player, pool=[ref_card], meta={'remaining_modes': queue}):
                    return
            elif mode == 'MILL3_RECOVER_CREATURE':
                milled = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
                me.graveyard.extend(milled)
                if milled:
                    self._on_cards_put_to_grave(me, milled)
                st.event_log.append(f'  -> {source_name}効果: 山札の上から{len(milled)}枚を墓地へ')
                grave_creatures = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE]
                if grave_creatures:
                    self._open_effect_choice(PendingChoice(effect_id='PERFECT_IGNITION_GRAVE_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt='墓地から手札に戻すクリーチャーを1体選んでください', candidates=grave_creatures, target_instance_ids=[None] * len(grave_creatures), candidate_labels=[f'[墓地回収] {c.name}（コスト{c.card_def.cost}）' for c in grave_creatures], allow_pass=False, return_phase=prev_pc.return_phase, pool=[ref_card], meta={'remaining_modes': queue}, owner_id=me.player_id, return_decision_player=prev_pc.return_decision_player))
                    return
        self._finish_effect_choice(prev_pc)

    def _open_untap_mana_choice(self, me: PlayerZoneState, count: int, source_name: str, return_phase: str, return_decision_player: int | None, *, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None) -> bool:
        tapped_mana = [c for c in me.mana_zone if c.tapped]
        if not tapped_mana or count <= 0:
            return False
        if len(tapped_mana) <= count:
            for c in tapped_mana:
                c.tapped = False
            self.state.event_log.append(f'  -> {source_name}: マナ{len(tapped_mana)}枚アンタップ')
            return False
        self._open_effect_choice(PendingChoice(effect_id='UNTAP_MANA_SELECT', choice_kind='CHOOSE_CARD', source_card_name=source_name, prompt=f'{source_name}: アンタップするマナを1枚選んでください（残り{count}枚）', candidates=tapped_mana, target_instance_ids=[None] * len(tapped_mana), candidate_labels=[f'[アンタップ] {c.name}（コスト{c.card_def.cost}）' for c in tapped_mana], allow_pass=False, return_phase=return_phase, pool=list(pool or []), meta={**dict(meta or {}), 'remaining': count}, owner_id=me.player_id, return_decision_player=return_decision_player))
        return True

    def _apply_simple_card_effect(self, me: PlayerZoneState, card: CardInstance, stack: ElementStack | None, *, allow_final_revolution: bool=False, from_ddd: bool=False, force_hyper: bool=False) -> None:
        st = self.state
        opp = st.players[1 - me.player_id]
        cid = canonical_card_id(card.card_id)
        if cid in ('top_gija', 'fairy_re_life') and me.deck:
            c = me.deck.pop(0)
            self._put_to_mana(me, c, from_deck=True)
            st.event_log.append(f'  -> {card.name}効果: マナ+1（{c.name}）')
        elif cid == 'royal_bear5':
            if me.hand:
                st.pending_effect = 'ROYAL_BEAR5_MANA'
                st.return_phase = self._sanitize_return_phase(st.phase)
                st.phase = 'RESOLVE_CHOICE'
        elif cid in ('perfect_ignition', 'dm25rp3_011') or card.name == '弐闘路と轟点火の決断':
            if from_ddd:
                self._open_effect_choice(PendingChoice(effect_id='PERFECT_IGNITION_COUNT_CHOICE', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='D・D・Dで唱えました: すべてを1回ずつ使うか、2回選ぶ（同じもの可）か選んでください', candidates=[card, card], target_instance_ids=[None, None], candidate_labels=['[すべてを1回ずつ使う（D・D・D）] 3つのモードをすべて1回ずつ実行', '[2回選ぶ（同じもの可）] 3つのモードから2回選択'], allow_pass=False, return_phase=st.phase, meta={'from_ddd': True}, owner_id=me.player_id, return_decision_player=st.decision_player))
            else:
                self._open_perfect_ignition_mode_pick(me, card.name, card, [], None)
        elif cid == 'soul_sunlight_kohaku' and stack is not None:
            me.cannot_leave_until[stack.instance_id] = me.turn_count + 1
            st.event_log.append(f'  -> コハク効果: 次の自分ターン開始まで《{stack.top_card.name}》は場を離れない')
        elif cid == 'jado_redzone' and stack is not None:
            stack.tapped = False
            self._destroy_opp_lowest_power(me, opp, '轟く邪道 レッドゾーン(出た時)')
        elif cid == 'hole_in_land_hercules':
            self._draw(me, 2)
            untap_n = stack.total_cards if stack else 1
            self._open_untap_mana_choice(me, untap_n, 'ヘラクレス効果', st.phase, st.decision_player)
        elif cid == 'president_golphan':
            max_draw = min(3, len(me.deck))
            if max_draw > 0:
                self._open_effect_choice(PendingChoice(effect_id='PRESIDENT_GOLPHAN_DRAW', choice_kind='SELECT_CARD', source_card_name=card.name, prompt=f'竜社長 ゴルファウンデーション効果: ドローする枚数を選んでください（0〜{max_draw}枚・任意）', candidates=[card] * (max_draw + 1), target_instance_ids=[None] * (max_draw + 1), candidate_labels=['[0枚] ドローしない'] + [f'[{k}枚] {k}枚ドローする' for k in range(1, max_draw + 1)], allow_pass=False, return_phase=st.phase, return_decision_player=st.decision_player, owner_id=me.player_id, meta={'max_draw': max_draw}))
        elif cid == 'hydro_bismarck':
            self._draw(me, 3)
            if st.phase == 'GAME_OVER':
                return
            st.event_log.append('  -> 激流の竜騎公効果: 3ドロー')
            if me.hand:
                self._open_effect_choice(PendingChoice(effect_id='HYDRO_BISMARCK_TOPDECK', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='山札の上に置く手札を1枚選んでください', candidates=list(me.hand), target_instance_ids=[None] * len(me.hand), candidate_labels=[f'[山札の上へ] {c.name}（コスト{c.card_def.cost}）' for c in me.hand], allow_pass=False, return_phase=st.phase, owner_id=me.player_id))
        elif cid == 'saga_in_zenaku':
            self._draw(me, 3)
            if me.hand:
                self._open_effect_choice(PendingChoice(effect_id='ZENAKU_DISCARD', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='～世紀末の善悪～効果: 手札から捨てるカードを選んでください（2枚まで・終了可）', candidates=list(me.hand), target_instance_ids=[None] * len(me.hand), candidate_labels=[f'[捨てる] {c.name}（コスト{c.card_def.cost}）' for c in me.hand], allow_pass=True, pass_label='捨てるのを終了する（0枚）', return_phase=st.phase, meta={'discarded_count': 0, 'max_discards': 2}, owner_id=me.player_id, return_decision_player=st.decision_player))
            else:
                st.event_log.append('  -> 世紀末の善悪効果: 3ドロー・0枚捨て・相手0ランダムハンデス')
        elif cid == 'canzone' and stack is not None:
            if me.deck:
                rev = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
                rev_names = ' / '.join((f'《{r.name}》' for r in rev))
                cands = [r for r in rev if can_be_chokon_raid_source(stack.top_card.card_def, r.card_def)]
                if cands:
                    self._open_effect_choice(PendingChoice(effect_id='CANZONE_CHOKON_RAID', choice_kind='CHOOSE_CARD', source_card_name=card.name, prompt=f'超魂レイド：表向きにした{len(rev)}枚（{rev_names}）から進化元として下に置くカードを1枚選んでください（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[下に置く] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='下に置かない（すべて山札の下へ）', return_phase=st.phase, pool=rev, meta={'chokon_stack_id': stack.instance_id}, owner_id=me.player_id, return_decision_player=st.decision_player))
                    return
                for r in rev:
                    r.tapped = False
                    me.deck.append(r)
                st.event_log.append(f'  -> 超魂レイド({card.name}): 山札上{len(rev)}枚を表向き（{rev_names}）→ 進化元になれるカードなし（すべて山札の下へ）')
            self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=card.name, reason='カンツォーネ(出た時)', allow_pass=True, return_phase=st.phase, include_elements=True)
        elif cid == 'genesis_golphan':
            self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=card.name, reason='創世竜 ゴルファウンデーション(出た時)', allow_pass=True, return_phase=st.phase)
        elif cid == 'soul_scarlet_akane':
            self._start_target_opp_creature_choice(opp, dest='mana', source_card_name=card.name, reason='ソウルスカーレット アカネ(出た時)', allow_pass=False, return_phase=st.phase, include_elements=True)
        elif cid == 'rrr_spell':
            self._open_effect_choice(PendingChoice(effect_id='RRR_MODE_CHOICE', choice_kind='SELECT_MODE', source_card_name=card.name, prompt='R・R・R: 次のうちいずれか1つを選んでください', candidates=[card, card, card], target_instance_ids=[0, 1, 2], candidate_labels=['① 相手のアンタップしているクリーチャーをすべて手札に戻す', '② 山札上1枚をシールド化（シールド2つ以下ならもう1枚）', '③ 相手のタップしているクリーチャーをすべてマナゾーンに置く'], allow_pass=False, return_phase=st.phase, meta={}, owner_id=me.player_id, return_decision_player=st.decision_player))
        elif cid == 'sakusaku_utsubeshi_now':
            for _ in range(min(2, len(me.deck))):
                mc = me.deck.pop(0)
                self._put_to_mana(me, mc, force_tapped=True)
            if me.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='SAKUSAKU_MANA_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='サクサク打つべしナウ: 自分のマナゾーンから手札に戻すカードを1枚選んでください', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=False, return_phase=st.phase, return_decision_player=st.decision_player, owner_id=me.player_id, meta={'opp_id': opp.player_id}))
        elif cid == 'gindan_fairy' and stack is not None:
            tap_limit = stack.total_cards
            opp_c = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed) and (not self._is_untargetable(opp, s))]
            pick_n = min(tap_limit, len(opp_c))
            if pick_n > 0:
                until_t = st.global_turn + 1 if me.player_id == st.turn_player else st.global_turn
                self._open_effect_choice(PendingChoice(effect_id='GINDAN_FAIRY_TAP', choice_kind='TARGET_CREATURE', source_card_name=card.name, prompt=f'吟弾の妖精: タップして次自ターンまでアンタップ不可にする相手クリーチャーを選んでください（残り{pick_n}体）', candidates=[s.top_card for s in opp_c], target_instance_ids=[s.instance_id for s in opp_c], candidate_labels=[f'[タップ＆フリーズ] {s.top_card.name}' for s in opp_c], allow_pass=False, return_phase=st.phase, return_decision_player=st.decision_player, owner_id=me.player_id, meta={'opp_id': opp.player_id, 'remaining_picks': pick_n, 'picked_ids': [], 'until_t': until_t}))
        elif cid == 'hustle_castle_7th':
            if me.deck:
                mc = me.deck.pop(0)
                self._put_to_mana(me, mc, force_tapped=True)
                st.event_log.append(f'  -> {card.name}効果: 山札の上から1枚《{mc.name}》をタップしてマナゾーンに置いた')
        elif cid == 'golgy_next':
            if from_ddd and me.deck:
                rng = random.Random(st.seed + st.global_turn * 997 + len(me.deck))
                rng.shuffle(me.deck)
                me.clear_deck_knowledge()
                top = me.deck[0]
                cd_t = top.card_def
                opts_g: list[CardInstance] = []
                labels_g: list[str] = []
                modes_g: list[str] = []
                if cd_t.card_type == CardType.SPELL and self._can_player_cast_spell(me, spell_cost=cd_t.cost):
                    opts_g.append(top)
                    labels_g.append(f'[無料詠唱] {top.name}')
                    modes_g.append('SPELL')
                elif cd_t.card_type == CardType.CREATURE and self._can_player_play_creature(me, card_cost=cd_t.cost):
                    if len(me.battle_zone) < MAX_BZ_SLOTS or self._find_neo_evo_targets(me, cd_t):
                        opts_g.append(top)
                        labels_g.append(f'[無料召喚] {top.name}')
                        modes_g.append('CREATURE')
                elif cd_t.card_type != CardType.CREATURE and (not self._is_ooparts_cost_locked(me, cd_t.cost)) and (len(me.battle_zone) < MAX_BZ_SLOTS):
                    opts_g.append(top)
                    labels_g.append(f'[無料実行] {top.name}')
                    modes_g.append('PERMANENT')
                if cd_t.card_type == CardType.CREATURE and cd_t.spell_side_cost is not None and self._can_player_cast_spell(me, spell_cost=cd_t.spell_side_cost):
                    opts_g.append(top)
                    labels_g.append(f'[呪文側無料詠唱] {cd_t.spell_side_name or top.name}')
                    modes_g.append('TWINPACT_SPELL')
                opts_g.append(top)
                labels_g.append(f'[手札に加える] {top.name}')
                modes_g.append('TO_HAND')
                opts_g.append(top)
                labels_g.append(f'[マナゾーンに置く] {top.name}')
                modes_g.append('TO_MANA')
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_NEXT_DDD_REVEAL', choice_kind='SELECT_CARD', source_card_name=card.name, prompt=f'創世竜 ゴルギーネクスト(D・D・D): 山札上《{top.name}》を実行するか、手札/マナに置いてください', candidates=opts_g, target_instance_ids=[None] * len(opts_g), candidate_labels=labels_g, allow_pass=False, return_phase=st.phase, meta={'exec_modes': modes_g}, owner_id=me.player_id, return_decision_player=st.decision_player))
        elif cid == 'everlast_v':
            self._open_everlast_shieldize_choice(me, opp, card, st.phase)
        elif cid == 'miradante_spear':
            if allow_final_revolution:
                for os in opp.battle_zone:
                    if os.is_creature and (not os.is_sealed):
                        self._set_stack_tapped(opp, os, True)
                tapped_cnt = sum((1 for os in opp.battle_zone if os.is_creature and (not os.is_sealed) and os.tapped))
                max_draw = min(tapped_cnt, len(me.deck))
                st.event_log.append(f'  -> 時の団長 ミラダンテ槍(ファイナル革命): 相手クリーチャーをすべてタップ（タップ数{tapped_cnt}）')
                if max_draw > 0:
                    self._open_effect_choice(PendingChoice(effect_id='MIRADANTE_SPEAR_DRAW', choice_kind='SELECT_CARD', source_card_name=card.name, prompt=f'時の団長 ミラダンテ槍(ファイナル革命): ドローする枚数を選んでください（0〜{max_draw}枚・任意）', candidates=[card] * (max_draw + 1), target_instance_ids=[None] * (max_draw + 1), candidate_labels=['[0枚] ドローしない'] + [f'[{k}枚] {k}枚ドローする' for k in range(1, max_draw + 1)], allow_pass=False, return_phase=st.phase, return_decision_player=st.decision_player, owner_id=me.player_id, meta={'max_draw': max_draw}))
        elif cid == 'uru_jewel' and stack is not None:
            cands = [c for c in me.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 6 and (c.card_def.is_neo or c.card_def.is_g_neo) and stack.can_be_evolved_on(c.card_def, is_creature_override=self._is_stack_creature(me, stack))]
            if cands and self._can_player_play_creature(me):
                self._open_effect_choice(PendingChoice(effect_id='URU_JEWEL_EVOLVE', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='ウルの天宝: この上に重ねるコスト6以下のNEOクリーチャーを手札から選ぶ', candidates=list(cands), target_instance_ids=[None] * len(cands), candidate_labels=[f'[この上に進化] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='進化しない', return_phase=st.phase, meta={'base_stack_id': stack.instance_id}, owner_id=me.player_id, return_decision_player=st.decision_player))
        elif cid == 'maga_warudo_barom':
            if opp.hand:
                cands = list(opp.hand)
                self._open_effect_choice(PendingChoice(effect_id='MAGA_WARUDO_PEEP_DISCARD', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='邪心タル悪魔神ノ禍魂: 相手の手札を見て捨てさせるカードを1枚選ぶ', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[相手手札を捨てる] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=False, return_phase=st.phase, meta={'source_stack_id': stack.instance_id if stack is not None else None}, owner_id=me.player_id, return_decision_player=st.decision_player))
            else:
                self._open_maga_warudo_tuck(me, card, stack, st.phase)
        elif cid == 'sixfall_partaki':
            self._open_sixfall_tuck_step(me, card, [opp.player_id, me.player_id], st.phase)
        elif cid == 'svelnir' and stack is not None:
            cands = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5 and (c.card_def.is_neo or c.card_def.is_g_neo or c.card_def.is_pure_evolution()) and stack.can_be_evolved_on(c.card_def, is_creature_override=self._is_stack_creature(me, stack))]
            if cands and self._can_player_play_creature(me):
                self._open_effect_choice(PendingChoice(effect_id='SVELNIR_EVOLVE', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='至高の邪騎 スベルニル: この上に重ねるコスト5以下のNEO/進化クリーチャーを墓地から選ぶ', candidates=list(cands), target_instance_ids=[None] * len(cands), candidate_labels=[f'[墓地からこの上に進化] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='進化しない', return_phase=st.phase, meta={'base_stack_id': stack.instance_id}, owner_id=me.player_id, return_decision_player=st.decision_player))
        elif cid == 'shinfu_daimakuma':
            entered_opp = [s for s in list(opp.battle_zone) if s.is_creature and (not s.is_sealed) and (s.entered_global_turn == st.global_turn)]
            for t in entered_opp:
                self._remove_specific_opp_element(me, opp, t, 'hand', '～進封せし大悪魔～(出た時)', is_targeted=False)
        elif cid == 'great_blue_vision' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
            if rev:
                self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_LOOK3', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='山札の上3枚から手札に加えるカードを1枚選んでください（クリーチャー・非クリーチャー各最大1枚）', candidates=list(rev), target_instance_ids=[None] * len(rev), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in rev], allow_pass=True, pass_label='手札に加えない（すべて山札の下へ）', return_phase=st.phase, pool=list(rev), meta={'got_creature': False, 'got_noncreature': False}, owner_id=me.player_id))
        elif cid == 'be_together' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(6, len(me.deck)))]
            neo_cands = [c for c in rev if c.card_def.is_neo_creature()]
            fus_cands = [c for c in rev if c.card_def.is_fusioner()]
            if neo_cands:
                self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='手札に加えるNEOクリーチャーを1体選んでください', candidates=neo_cands, target_instance_ids=[None] * len(neo_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in neo_cands], allow_pass=False, return_phase=st.phase, pool=list(rev), meta={'step': 'NEO'}, owner_id=me.player_id))
            elif fus_cands:
                self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='手札に加えるフュージョナーを1枚選んでください', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=False, return_phase=st.phase, pool=list(rev), meta={'step': 'FUSIONER'}, owner_id=me.player_id))
            else:
                st.event_log.append('  -> 超魂設計図効果: 対象なし（6枚を山札の下へ）')
                self._open_deck_bottom_order_choice(me, list(rev), source_card_name='超魂設計図', return_phase=st.phase, return_decision_player=me.player_id)
        elif cid == 'golgy_oger' and stack is not None:
            max_boost = min(stack.total_cards, len(me.deck))
            if max_boost > 0:
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_OGER_MANA_BOOST', choice_kind='SELECT_CARD', source_card_name=card.name, prompt=f'ゴルギーオージャー効果: 山札の上からマナに置く枚数を選んでください（0〜{max_boost}枚・任意）', candidates=[card] * (max_boost + 1), target_instance_ids=[None] * (max_boost + 1), candidate_labels=['[0枚] ブーストしない'] + [f'[{k}枚] 山札の上から{k}枚をマナに置く' for k in range(1, max_boost + 1)], allow_pass=False, return_phase=st.phase, meta={'max_boost': max_boost}, owner_id=me.player_id))
            elif me.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_OGER_MANA_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='マナゾーンから手札に加えるカードを選んでください（最大3枚・任意）', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=True, pass_label='マナから手札に戻さない', return_phase=st.phase, meta={'remaining_picks': 3}, owner_id=me.player_id))
        elif cid == 'akane_asagi_kohaku' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(2, len(me.deck)))]
            if rev:
                self._open_effect_choice(PendingChoice(effect_id='AKANE_ASAGI_KOHAKU_LOOK2', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt=f'見た{len(rev)}枚から1枚を選んでください（次のステップで手札かマナを選択）', candidates=list(rev), target_instance_ids=[None] * len(rev), candidate_labels=[f'{c.name}（コスト{c.card_def.cost}）' for c in rev], allow_pass=False, return_phase=st.phase, pool=list(rev), meta={'step': 'PICK_CARD'}, owner_id=me.player_id))
        else:
            trig = 'SPELL_RESOLVE' if card.card_def.card_type == CardType.SPELL else 'ON_PLAY'
            execute_triggered_effects(self, me.player_id, card.card_def, trig, source_stack=stack, source_card=card, allow_final_revolution=allow_final_revolution, allow_ddd_only=from_ddd, force_hyper=force_hyper)

    def _check_opp_non_creature_exec_replace(self, owner: PlayerZoneState, card: CardInstance, *, from_bz_stack: ElementStack | None=None) -> bool:
        opp = self.state.players[1 - owner.player_id]
        for hs, fn in self._iter_plugin_replacement_hooks(opp, 'ON_OPP_NON_CREATURE_EXEC'):
            if fn(self, owner, card, hs):
                if from_bz_stack is not None and from_bz_stack in owner.battle_zone:
                    owner.battle_zone.remove(from_bz_stack)
                    owner.cannot_leave_until.pop(from_bz_stack.instance_id, None)
                return True
        return False

    def _begin_resolving_spell(self, owner: PlayerZoneState, card: CardInstance, *, dest_owner_id: int | None=None, dest: str | None=None, spell_spec: Any=None, in_shield_frame: bool=False) -> None:
        st = self.state
        if card not in st.resolving_zone:
            st.resolving_zone.append(card)
        resolved_dest = dest
        if resolved_dest is None:
            sp = spell_spec if spell_spec is not None else get_compiled_spec(card.card_def)
            if sp.charger:
                resolved_dest = 'MANA'
            elif sp.recycle:
                resolved_dest = 'DECK_BOTTOM'
            else:
                resolved_dest = 'GRAVE'
        st.resolving_spell_meta[card.uid] = {'owner_id': owner.player_id, 'dest_owner_id': dest_owner_id if dest_owner_id is not None else owner.player_id, 'dest': resolved_dest, 'in_shield_frame': in_shield_frame}
        for p in st.players:
            for s in list(p.battle_zone):
                if s.is_sealed:
                    continue
                if get_trigger_handler(s.top_card.card_id, 'ON_ANY_PLAY') is not None or any((get_trigger_handler(uc.card_id, 'ON_ANY_PLAY') is not None for uc in s.under_cards)):
                    self._enqueue_trigger(owner_id=p.player_id, trigger_type='ON_ANY_PLAY', source_card=s.top_card, source_stack_id=s.instance_id, payload={'cast_card_uid': card.uid, 'caster_id': owner.player_id})
                if self._stack_has_dsl_trigger(p, s, 'ON_CAST_SPELL'):
                    self._enqueue_trigger(owner_id=p.player_id, trigger_type='ON_CAST_SPELL', source_card=s.top_card, source_stack_id=s.instance_id, payload={'caster_id': owner.player_id, 'spell_uid': card.uid, 'spell_cost': card.card_def.cost})

    def _flush_resolving_spells(self) -> None:
        st = self.state
        if self._has_active_choice_or_game_over() or st.shield_break_stack:
            return
        if any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)):
            return
        for card in list(st.resolving_zone):
            meta = st.resolving_spell_meta.get(card.uid)
            if meta is None:
                continue
            st.resolving_spell_meta.pop(card.uid, None)
            if card not in st.resolving_zone:
                continue
            st.resolving_zone.remove(card)
            card.tapped = False
            dest_owner = st.players[int(meta.get('dest_owner_id', meta.get('owner_id', 0)))]
            dest = str(meta.get('dest', 'GRAVE'))
            if dest == 'MANA':
                self._put_to_mana(dest_owner, card)
                st.event_log.append(f'  -> チャージャー: 《{card.name}》をマナゾーンに置いた')
            elif dest == 'DECK_BOTTOM':
                dest_owner.deck.append(card)
                st.event_log.append(f'  -> リサイクル: 《{card.name}》を山札の下に置いた')
            elif all((existing.uid != card.uid for existing in dest_owner.graveyard)):
                dest_owner.graveyard.append(card)
                self._on_cards_put_to_grave(dest_owner, [card])

    def _finalize_frame_resolving_spell(self, frame: dict[str, Any]) -> bool:
        st = self.state
        sp_card: CardInstance | None = frame.get('resolving_spell_card')
        sp_owner_id: int | None = frame.get('resolving_spell_owner_id')
        st_plus_card: CardInstance | None = frame.get('pending_st_plus_card')
        if st_plus_card is not None and sp_owner_id is not None:
            frame['pending_st_plus_card'] = None
            execute_st_plus_actions(self, sp_owner_id, st_plus_card.card_def, source_stack=None, return_phase=self._sanitize_return_phase(frame.get('return_phase')), return_decision_player=frame['return_decision_player'])
            if self._has_active_choice_or_game_over():
                return True
        if sp_card is not None and sp_owner_id is not None:
            frame['resolving_spell_card'] = None
            frame['resolving_spell_owner_id'] = None
            meta = st.resolving_spell_meta.pop(sp_card.uid, None)
            if sp_card in st.resolving_zone:
                st.resolving_zone.remove(sp_card)
                sp_card.tapped = False
                dest = str(meta.get('dest', 'GRAVE')) if meta else 'GRAVE'
                sp_owner = st.players[sp_owner_id]
                if dest == 'MANA':
                    self._put_to_mana(sp_owner, sp_card)
                elif dest == 'DECK_BOTTOM':
                    sp_owner.deck.append(sp_card)
                elif all((existing.uid != sp_card.uid for existing in sp_owner.graveyard)):
                    sp_owner.graveyard.append(sp_card)
                    self._on_cards_put_to_grave(sp_owner, [sp_card])
        return False

    def _resume_shield_break_stack(self) -> bool:
        st = self.state
        while st.shield_break_stack and st.phase != 'GAME_OVER':
            frame = st.shield_break_stack[-1]
            if self._finalize_frame_resolving_spell(frame):
                return True
            if st.phase == 'GAME_OVER':
                return True
            defender = st.players[int(frame['defender_id'])]
            rem: list[CardInstance] = frame['remaining_broken']
            if rem:
                opened = self._open_next_shield_break_choice(defender, rem, resume_meta=frame.get('after_cont'), return_phase=frame['return_phase'], return_decision_player=frame['return_decision_player'])
                if opened:
                    return True
                rem.clear()
            done_frame = st.shield_break_stack.pop()
            if st.shield_break_stack:
                inner_cont = dict(done_frame.get('after_cont') or {})
                if inner_cont.get('resume_stage') in ('RESUME_DSL_ACTIONS', 'RESUME_MODE_SELECT'):
                    self._run_continuation(inner_cont)
                    return True
                continue
            st.phase = self._sanitize_return_phase(done_frame.get('return_phase'))
            st.decision_player = done_frame['return_decision_player'] if done_frame['return_decision_player'] is not None else st.turn_player
            after_cont = dict(done_frame.get('after_cont') or {})
            if after_cont.get('resume_stage') not in ('RESUME_DSL_ACTIONS', 'RESUME_MODE_SELECT'):
                self._flush_resolving_spells()
            prev_post = after_cont.get('prev_post_cont')
            ap_only_flag = bool(prev_post and prev_post.get('ap_only_triggers') or after_cont.get('ap_only_triggers'))
            if st.pending_triggers or st.pending_slayer_destroys:
                st.post_triggers_continuation = after_cont if after_cont else prev_post
                if self._drain_pending_triggers(ap_only=ap_only_flag):
                    return True
                st.post_triggers_continuation = None
            if after_cont.get('resume_stage') or after_cont.get('resume_attack') or after_cont.get('resume_end_turn') or after_cont.get('resume_eot_stage'):
                self._run_continuation(after_cont)
                return True
            if prev_post:
                self._run_continuation(prev_post)
                return True
            return False
        return st.phase == 'GAME_OVER'

    def _card_has_granted_st(self, defender: PlayerZoneState, c: CardInstance) -> tuple[bool, bool]:
        st = self.state
        cd = c.card_def
        if getattr(defender, 'shields_st_until_global_turn', -1) >= st.global_turn or st.global_turn <= getattr(defender, 'w03_all_shields_st_until_global_turn', -1):
            has_sp = cd.card_type != CardType.SPELL and cd.spell_side_cost is not None
            return (True, has_sp)
        main_g = False
        spell_g = False
        for fn in get_static_hooks(cd.card_id, 'CONDITIONAL_SHIELD_TRIGGER'):
            if fn(self, defender, c, defender, None):
                main_g = True
                break
        if canonical_card_id(cd.card_id) == 'dm26rp4_s011':
            opp_p = st.players[1 - defender.player_id]
            if getattr(opp_p, 'w03_free_creature_entered_turn', -1) == st.global_turn:
                main_g = True
        for s in defender.battle_zone:
            if s.is_sealed:
                continue
            cid = s.top_card.card_id
            sp = get_compiled_spec(s.top_card.card_def)
            if cid == 'dm25rp4_s06':
                is_knight = any(('ナイト' in r for r in cd.races))
                if cd.card_type == CardType.SPELL and cd.cost <= 9 or (is_knight and cd.cost <= 9):
                    main_g = True
                if cd.card_type != CardType.SPELL and cd.spell_side_cost is not None and (cd.spell_side_cost <= 9):
                    spell_g = True
            elif sp.grant_shield_st:
                _c_canon = canonical_card_id(cid)
                if _c_canon == 'dm25rp1_002':
                    if cd.is_neo or cd.is_g_neo or cd.is_pure_evolution():
                        main_g = True
                elif _c_canon == 'dm26rp3_s007':
                    _is_ex_sh = any((st_el.ex_life_shield_uid == c.uid or c.uid in (getattr(st_el, '_w06_extra_ex_life_uids', None) or ()) for st_el in defender.battle_zone))
                    if _is_ex_sh:
                        main_g = True
                        if cd.card_type != CardType.SPELL and cd.spell_side_cost is not None:
                            spell_g = True
                else:
                    main_g = True
                    if cd.card_type != CardType.SPELL and cd.spell_side_cost is not None:
                        spell_g = True
            for u in s.under_cards:
                if get_compiled_spec(u.card_def).ssx_grant_shield_st:
                    if canonical_card_id(u.card_id) == 'dm25rp1_002':
                        if cd.is_neo or cd.is_g_neo or cd.is_pure_evolution():
                            main_g = True
                    else:
                        main_g = True
                        if cd.card_type != CardType.SPELL and cd.spell_side_cost is not None:
                            spell_g = True
        return (main_g, spell_g)

    def _open_next_shield_break_choice(self, defender: PlayerZoneState, broken_cards: list[CardInstance], prev_pc: PendingChoice | None=None, resume_meta: dict[str, Any] | None=None, return_phase: str | None=None, return_decision_player: int | None=None) -> bool:
        st = self.state
        cands: list[CardInstance] = []
        labels: list[str] = []
        item_kinds: list[str] = []
        for c in broken_cards:
            spec = get_compiled_spec(c.card_def)
            grant_main_st, grant_spell_st = self._card_has_granted_st(defender, c)
            has_spell_side_st = c.card_def.card_type != CardType.SPELL and c.card_def.spell_side_cost is not None and ('S・トリガー' in (c.card_def.spell_side_text or '') or grant_spell_st)
            creature_has_st = spec.shield_trigger and (not (c.card_def.card_type != CardType.SPELL and 'S・トリガー' in (c.card_def.spell_side_text or '')) or 'S・トリガー' in (c.card_def.text or ''))
            if creature_has_st or grant_main_st:
                cands.append(c)
                labels.append(f'[S・トリガー] {c.name}（コスト{c.card_def.cost}）')
                item_kinds.append('ST')
            if has_spell_side_st:
                sp_name = c.card_def.spell_side_name or c.name
                cands.append(c)
                labels.append(f'[S・トリガー(呪文側)] {sp_name}（コスト{c.card_def.spell_side_cost}）')
                item_kinds.append('ST_SPELL_SIDE')
            if spec.guard_strike:
                cands.append(c)
                labels.append(f'[G・ストライク] {c.name}')
                item_kinds.append('GS')
        if not cands:
            for c in broken_cards:
                c.tapped = False
                defender.hand.append(c)
            if prev_pc is not None and (not st.shield_break_stack):
                self._finish_effect_choice(prev_pc)
            return False
        meta: dict[str, Any] = dict(prev_pc.meta) if prev_pc is not None else dict(resume_meta or {})
        meta['interrupt_type'] = 'SHIELD_TRIGGER' if 'ST' in item_kinds else 'GUARD_STRIKE'
        meta['item_kinds'] = item_kinds
        ret_phase = return_phase if return_phase is not None else prev_pc.return_phase if prev_pc is not None else 'ATTACK_DECLARE'
        ret_dp = return_decision_player if return_decision_player is not None else prev_pc.return_decision_player if prev_pc is not None else st.turn_player
        self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_SHIELD_BREAK', choice_kind='SELECT_CARD', source_card_name=cands[0].name, prompt='ブレイクされたシールドから使用するS・トリガー / G・ストライクを選んでください（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=True, pass_label='使わない（手札に加える）', return_phase=ret_phase, pool=list(broken_cards), meta=meta, owner_id=defender.player_id, return_decision_player=ret_dp))
        return True

    def _find_shield_saber_candidates(self, defender: PlayerZoneState) -> list[ElementStack]:
        has_all = any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).grant_shield_saber_all for s in defender.battle_zone))
        return [s for s in defender.battle_zone if not s.is_sealed and self._is_stack_creature(defender, s) and (has_all or get_compiled_spec(s.top_card.card_def).shield_saber)]

    def _break_shields(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, count: int, reason: str='', *, resume_meta: dict[str, Any] | None=None, attacker: ElementStack | None=None, allow_choose: bool=True, skip_shield_saber: bool=False) -> bool:
        st = self.state
        brk = min(len(defender.shields), max(0, count))
        if brk <= 0:
            return False
        if not skip_shield_saber:
            ssx_sh_cands = [s for s in defender.battle_zone if not s.is_sealed and s.under_cards and any((get_compiled_spec(uc.card_def).ssx_shield_leave_under_to_grave for uc in s.under_cards))]
            if ssx_sh_cands:
                src_name = reason or (attacker.top_card.name if attacker is not None else 'シールドブレイク')
                ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
                if ret_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                    ret_phase = 'ATTACK_DECLARE'
                self._open_effect_choice(PendingChoice(effect_id='SSX_SHIELD_LEAVE_REPL', choice_kind='TARGET_CREATURE', source_card_name=src_name, prompt=f'超魂X: シールドが離れるかわりに下にカードがあるクリーチャーの下のカードをすべて墓地に置きますか？（残りブレイク{brk}）', candidates=[s.top_card for s in ssx_sh_cands], target_instance_ids=[s.instance_id for s in ssx_sh_cands], candidate_labels=[f'[超魂X置換] 《{s.top_card.name}》の下のカードをすべて墓地へ' for s in ssx_sh_cands], allow_pass=True, pass_label='使わない', return_phase=ret_phase, return_decision_player=st.turn_player, owner_id=defender.player_id, meta={'attacker_player_id': attacker_player.player_id, 'defender_id': defender.player_id, 'break_count': brk, 'break_reason': reason, 'break_resume_meta': dict(resume_meta or {}), 'break_attacker_id': attacker.instance_id if attacker is not None else None, 'allow_choose': allow_choose}))
                return True
        if not skip_shield_saber:
            ss_cands = self._find_shield_saber_candidates(defender)
            if ss_cands:
                src_name = reason or (attacker.top_card.name if attacker is not None else 'シールドブレイク')
                ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
                if ret_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                    ret_phase = 'ATTACK_DECLARE'
                self._open_effect_choice(PendingChoice(effect_id='SHIELD_SABER_OPTIONAL_REPL', choice_kind='TARGET_CREATURE', source_card_name=src_name, prompt=f'シールド・セイバー: 自分のシールドがブレイクされるかわりにクリーチャーを破壊してブレイクを1つ防ぎますか？（残りブレイク{brk}）', candidates=[s.top_card for s in ss_cands], target_instance_ids=[s.instance_id for s in ss_cands], candidate_labels=[f'[シールド・セイバー] 《{s.top_card.name}》を破壊する' for s in ss_cands], allow_pass=True, pass_label='シールド・セイバーを使わない', return_phase=ret_phase, return_decision_player=st.turn_player, owner_id=defender.player_id, meta={'attacker_player_id': attacker_player.player_id, 'defender_id': defender.player_id, 'break_count': brk, 'break_reason': reason, 'break_resume_meta': dict(resume_meta or {}), 'break_attacker_id': attacker.instance_id if attacker is not None else None, 'allow_choose': allow_choose}))
                return True
        if allow_choose and brk < len(defender.shields):
            cands = list(defender.shields)
            labels = [f'[ブレイク] シールド{idx + 1}（表向き: 《{sh.name}》）' if sh.uid in defender.face_up_shield_uids else f'[ブレイク] シールド{idx + 1}（裏向き）' for idx, sh in enumerate(cands)]
            src_name = reason or (attacker.top_card.name if attacker is not None else 'シールドブレイク')
            ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
            if ret_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                ret_phase = 'ATTACK_DECLARE'
            self._open_effect_choice(PendingChoice(effect_id='SELECT_BREAK_SHIELD', choice_kind='SELECT_CARD', source_card_name=src_name, prompt=f'ブレイクする{defender.name}のシールドを選んでください（{brk}枚選択）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=False, return_phase=ret_phase, meta={'interrupt_type': 'SELECT_BREAK_SHIELD', 'break_attacker_id': attacker.instance_id if attacker is not None else None, 'break_defender_id': defender.player_id, 'break_remaining': brk, 'break_picked_uids': [], 'break_reason': reason, 'break_resume_meta': dict(resume_meta or {})}, owner_id=attacker_player.player_id, return_decision_player=st.turn_player))
            return True
        uids = [sh.uid for sh in defender.shields[:brk]]
        return self._execute_break_shields_by_uids(attacker_player, defender, uids, reason=reason, resume_meta=resume_meta, attacker=attacker)

    def _execute_break_shields_by_uids(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, shield_uids: list[int], reason: str='', *, resume_meta: dict[str, Any] | None=None, attacker: ElementStack | None=None, is_creature_attack: bool | None=None, skip_saint_castle: bool=False) -> bool:
        st = self.state
        effective_is_creature_attack = attacker is not None if is_creature_attack is None else bool(is_creature_attack)
        if effective_is_creature_attack and (not skip_saint_castle) and shield_uids and (attacker_player.player_id != defender.player_id):
            for sh in list(defender.shields):
                for fn in get_replacement_hooks(sh.card_id, 'ON_SHIELD_BREAK'):
                    if fn(self, defender, sh):
                        pc_now = st.pending_choice
                        if pc_now is not None and pc_now.effect_id == 'W01_SAINT_CASTLE_REPL':
                            resume_info = {'attacker_player_id': attacker_player.player_id, 'attacker_id': attacker.instance_id if attacker is not None else None, 'defender_id': defender.player_id, 'uids': list(shield_uids), 'shield_uids': list(shield_uids), 'allow_st': True, 'source_stack_uid': attacker.top_card.uid if attacker is not None else None, 'reason': reason, 'resume_meta': dict(resume_meta or {}), 'is_creature_attack': True}
                            pc_now.extra.update(resume_info)
                            pc_now.meta.update(resume_info)
                            return True
                        return False
        burn_mode = ''
        is_bolmeteus_rev_hyper = False
        if attacker is not None and (not attacker.is_sealed):
            atk_cd = attacker.top_card.card_def
            atk_sp = get_compiled_spec(atk_cd)
            _was_hyper_before_break = attacker.is_hyper_active(attacker_player.turn_count, st.global_turn)
            if canonical_card_id(atk_cd.card_id) == 'bolmeteus_reverse' and _was_hyper_before_break:
                burn_mode = 'DECK_BOTTOM'
                is_bolmeteus_rev_hyper = True
            elif atk_sp.shield_burn_on_break:
                if not atk_sp.z_rush or _was_hyper_before_break:
                    burn_mode = atk_sp.shield_burn_on_break
        if shield_uids:
            for p in st.players:
                for s in list(p.battle_zone):
                    if s.is_sealed:
                        continue
                    if self._stack_has_dsl_trigger(p, s, 'ON_BEFORE_BREAK'):
                        self._enqueue_trigger(owner_id=p.player_id, trigger_type='ON_BEFORE_BREAK', source_card=s.top_card, source_stack_id=s.instance_id, payload={'defender_id': defender.player_id, 'break_count': len(shield_uids)})
        broken_cards: list[CardInstance] = []
        face_up_castle_cards: list[CardInstance] = []
        for uid in shield_uids:
            idx = next((i for i, sh in enumerate(defender.shields) if sh.uid == uid), None)
            if idx is not None:
                is_face_up_castle = uid in defender.face_up_shield_uids and defender.shields[idx].card_def.card_type == CardType.CASTLE
                bc = self._pop_shield_card(defender, idx, to_hand=False, allow_st=True, defer_triggers=True)
                if bc is not None:
                    under_bundle = defender.shield_under_cards.pop(bc.uid, [])
                    if is_face_up_castle and (not burn_mode):
                        face_up_castle_cards.append(bc)
                        for uc in under_bundle:
                            broken_cards.append(uc)
                    else:
                        broken_cards.append(bc)
                        for uc in under_bundle:
                            broken_cards.append(uc)
        for fc in face_up_castle_cards:
            fc.tapped = False
            defender.graveyard.append(fc)
            st.event_log.append(f'  -> G城ブレイク(CR 822.3 / QA 48486): 《{fc.name}》は墓地に置かれた')
        if face_up_castle_cards:
            self._on_cards_put_to_grave(defender, face_up_castle_cards)
        if not broken_cards and (not face_up_castle_cards):
            return False
        prefix = f'（{reason}）' if reason else ''
        if burn_mode and broken_cards:
            for c in broken_cards:
                c.tapped = False
                if burn_mode == 'GRAVE':
                    defender.graveyard.append(c)
                else:
                    defender.deck.append(c)
            dest_jp = '墓地' if burn_mode == 'GRAVE' else '持ち主の山札の下'
            st.event_log.append(f'  -> シールド焼却({reason}): {defender.name} のシールド {len(broken_cards)} 枚を{dest_jp}に置いた（残盾:{len(defender.shields)}）')
            if is_bolmeteus_rev_hyper:
                self._draw(attacker_player, len(broken_cards))
                if st.phase != 'GAME_OVER':
                    self._draw(defender, len(broken_cards))
                st.event_log.append(f'  -> ボルメテウス・リバース(ハイパー): 各プレイヤーは{len(broken_cards)}枚ドロー')
            if st.phase == 'GAME_OVER':
                return True
            return False
        if broken_cards or face_up_castle_cards:
            attacker_player.broke_shield_this_turn = True
            if effective_is_creature_attack or st.pending_attacker_id is not None:
                attacker_player.broke_shield_this_attack = True
            attacker_player.turbo_rush_active = True
            st.current_break_count = len(broken_cards) + len(face_up_castle_cards)
            defender.shields_broken_this_turn += st.current_break_count
            if attacker is not None and getattr(attacker, 'w03_on_break_shieldize_turn', -1) == st.global_turn:
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='W03_ON_BREAK_SHIELDIZE', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if not broken_cards:
            return False
        st.event_log.append(f'  -> {defender.name} のシールドを {len(broken_cards)} 枚ブレイク{prefix}（残盾:{len(defender.shields)}）')
        if st.phase == 'GAME_OVER':
            return True
        special_broken: list[CardInstance] = []
        for c in broken_cards:
            sp = get_compiled_spec(c.card_def)
            grant_main_st, grant_spell_st = self._card_has_granted_st(defender, c)
            has_spell_side_st = c.card_def.card_type != CardType.SPELL and c.card_def.spell_side_cost is not None and ('S・トリガー' in (c.card_def.spell_side_text or '') or grant_spell_st)
            if sp.shield_trigger or sp.guard_strike or grant_main_st or has_spell_side_st:
                special_broken.append(c)
            else:
                c.tapped = False
                defender.hand.append(c)
        if attacker is not None:
            atk_spec = get_compiled_spec(attacker.top_card.card_def)
            if atk_spec.on_break_revive_abyss_max_cost is not None:
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BREAK_REVIVE_ABYSS', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'max_cost': atk_spec.on_break_revive_abyss_max_cost})
            elif self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_BREAK'):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BREAK', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        eff_resume = dict(resume_meta or {})
        if not st.shield_break_stack and st.post_triggers_continuation is not None and ('prev_post_cont' not in eff_resume):
            eff_resume['prev_post_cont'] = dict(st.post_triggers_continuation)
        ap_only_flag = bool(st.post_triggers_continuation and st.post_triggers_continuation.get('ap_only_triggers') or eff_resume.get('ap_only_triggers'))
        if not special_broken:
            if st.shield_break_stack:
                return False
            if st.pending_triggers:
                if eff_resume:
                    st.post_triggers_continuation = eff_resume
                return self._drain_pending_triggers(ap_only=ap_only_flag)
            return False
        if st.shield_break_stack:
            ret_phase = st.shield_break_stack[-1]['return_phase']
            ret_dp = st.shield_break_stack[-1]['return_decision_player']
            frame_after = dict(resume_meta or {})
        else:
            ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
            if ret_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                ret_phase = 'ATTACK_DECLARE'
            ret_dp = st.turn_player
            frame_after = eff_resume
            if st.post_triggers_continuation is not None and frame_after.get('prev_post_cont') == st.post_triggers_continuation:
                st.post_triggers_continuation = None
        st.shield_break_stack.append({'defender_id': defender.player_id, 'remaining_broken': list(special_broken), 'return_phase': ret_phase, 'return_decision_player': ret_dp, 'after_cont': frame_after})
        return self._resume_shield_break_stack()

    def _find_ddd_candidates(self, me: PlayerZoneState, *, excluded_uids: set[int] | None=None) -> list[tuple[CardInstance, str]]:
        excl = excluded_uids or set()
        mana_civs = me.mana_civs()
        cands: list[tuple[CardInstance, str]] = []
        zone_sources: list[tuple[list[CardInstance], str]] = [(me.hand, 'hand'), (me.graveyard, 'grave'), (me.mana_zone, 'mana')]
        for zone_cards, zone_tag in zone_sources:
            for c in zone_cards:
                if c.uid in excl:
                    continue
                cd = c.card_def
                spec = get_compiled_spec(cd)
                if zone_tag == 'grave' and (not spec.ddd_from_grave):
                    continue
                if zone_tag == 'mana' and (not spec.ddd_from_mana):
                    continue
                has_ddd = cd.ddd_cost is not None or spec.ddd_cost is not None or spec.ddd_alt_cost is not None
                if not has_ddd:
                    continue
                if spec.ddd_requires_mana_civs != Civ.NONE and mana_civs & spec.ddd_requires_mana_civs != spec.ddd_requires_mana_civs:
                    continue
                cands.append((c, zone_tag))
        return cands

    def _find_rev_change_candidates(self, me: PlayerZoneState, attacker: ElementStack) -> list[CardInstance]:
        if self._has_leave_immunity(me, attacker):
            return []
        cands: list[CardInstance] = []
        atk_civs = attacker.top_card.card_def.civs
        atk_power = attacker.effective_power()
        for c in me.hand:
            if c.card_def.is_dream and any((s is not attacker and s.top_card.card_id == c.card_id for s in me.battle_zone)):
                continue
            spec = get_compiled_spec(c.card_def)
            if not spec.has_rev_change:
                continue
            if spec.rev_change_civs != Civ.NONE and (not atk_civs & spec.rev_change_civs):
                continue
            if spec.rev_change_min_power is not None and atk_power < spec.rev_change_min_power:
                continue
            cands.append(c)
        return cands

    def _find_ninja_strike_candidates(self, defender: PlayerZoneState) -> list[CardInstance]:
        st = self.state
        if st.ninja_strike_used_this_attack or len(defender.battle_zone) >= MAX_BZ_SLOTS:
            return []
        mana_cnt = len(defender.mana_zone)
        mana_civs = defender.mana_civs()
        cands: list[CardInstance] = []
        for c in defender.hand:
            spec = get_compiled_spec(c.card_def)
            if spec.ninja_strike_mana is None:
                continue
            if mana_cnt < spec.ninja_strike_mana:
                continue
            if spec.ninja_strike_civ != Civ.NONE and (not mana_civs & spec.ninja_strike_civ):
                continue
            cands.append(c)
        return cands

    def _find_ninja_change_candidates(self, player: PlayerZoneState) -> list[tuple[CardInstance, ElementStack]]:
        if self.state.ninja_strike_used_this_attack:
            return []
        pairs: list[tuple[CardInstance, ElementStack]] = []
        for c in player.hand:
            spec = get_compiled_spec(c.card_def)
            if spec.ninja_change_cost is None:
                continue
            if c.card_def.is_dream and any((s.top_card.card_id == c.card_id for s in player.battle_zone)):
                continue
            for s in player.battle_zone:
                if not self._is_stack_creature(player, s) or s.is_sealed or self._has_leave_immunity(player, s):
                    continue
                if s.top_card.card_def.cost < spec.ninja_change_cost:
                    continue
                races_joined = ' '.join(s.top_card.card_def.races)
                if 'メカ' in races_joined or 'シノビ' in races_joined:
                    pairs.append((c, s))
        return pairs

    def _resolve_attack_declare(self, attacker_player: PlayerZoneState, bz_idx: int, target_id: int | None=None) -> None:
        st = self.state
        attacker = attacker_player.battle_zone[bz_idx]
        st.ninja_strike_used_this_attack = False
        attacker_player.broke_shield_this_attack = False
        st.pending_attacker_id = attacker.instance_id
        st.pending_attack_target_id = target_id
        defender = st.players[1 - attacker_player.player_id]
        target_stack = defender.find_stack(target_id) if target_id is not None else None
        if target_stack is not None:
            st.event_log.append(f'[{attacker_player.name}] クリーチャー攻撃: {attacker.top_card.name} → {target_stack.top_card.name}')
        else:
            st.event_log.append(f'[{attacker_player.name}] プレイヤー攻撃: {attacker.top_card.name}')
        attacker.attacks_this_turn += 1
        _prev_t, _prev_n = getattr(attacker_player, '_turn_attack_count_pair', (-1, 0))
        _turn_atk_cnt = _prev_n + 1 if _prev_t == attacker_player.turn_count else 1
        setattr(attacker_player, '_turn_attack_count_pair', (attacker_player.turn_count, _turn_atk_cnt))
        self._set_stack_tapped(attacker_player, attacker, True)
        atk_cid = canonical_card_id(attacker.top_card.card_id)
        atk_sp = get_compiled_spec(attacker.top_card.card_def)
        if attacker.original_card_def is None and atk_sp.smash_burst and (attacker.top_card.card_def.spell_side_text or attacker.top_card.card_def.spell_side_cost is not None):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='SMASH_BURST', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        if atk_cid in _HANDCRAFTED_ON_ATTACK_IDS or atk_sp.kuon_geldo_attack_bottom_3 or (atk_cid != 'yamata_snake' and self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_ATTACK')):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        self._enqueue_face_up_g_castle_triggers(attacker_player, 'ON_ATTACK', payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        if attacker.entered_turn == attacker_player.turn_count:
            for ys in attacker_player.battle_zone:
                if not ys.is_sealed and canonical_card_id(ys.top_card.card_id) == 'yamata_snake':
                    self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK_YAMATA', source_card=ys.top_card, source_stack_id=ys.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        for ssx_tag in attacker.effective_super_soul_x():
            if ssx_tag == 'ssx_exec_noncreature_4':
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='SSX_EXEC_NONCREATURE_4', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
            elif ssx_tag == 'ssx_grave_return_on_attack':
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='SSX_GRAVE_RETURN_ON_ATTACK', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        for ds in defender.battle_zone:
            if target_id is None and (not ds.is_sealed) and ds.is_creature and (canonical_card_id(ds.top_card.card_id) == 'hydro_bismarck') and (ds.used_once_per_turn.get('hydro_bismarck', -1) != st.global_turn):
                self._enqueue_trigger(owner_id=defender.player_id, trigger_type='HYDRO_BISMARCK_OPP_ATTACK', source_card=ds.top_card, source_stack_id=ds.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
            if canonical_card_id(ds.top_card.card_id) != 'hydro_bismarck' and self._stack_has_dsl_trigger(defender, ds, 'ON_OPP_ATTACK'):
                self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_OPP_ATTACK', source_card=ds.top_card, source_stack_id=ds.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        if getattr(st, '_w06_flame_grace_p_turn', -1) == st.global_turn and getattr(st, '_w06_flame_grace_p_owner', -1) == defender.player_id and (not any((not ds.is_sealed and canonical_card_id(ds.top_card.card_id) == 'dm26rp4_025' for ds in defender.battle_zone))):
            self._enqueue_trigger(owner_id=defender.player_id, trigger_type='W06_FLAME_GRACE_OPP_ATK_SAC', source_card=attacker.top_card, source_stack_id=None)
        for ally_a in list(attacker_player.battle_zone):
            if ally_a is not attacker and (not ally_a.is_sealed) and self._stack_has_dsl_trigger(attacker_player, ally_a, 'ON_ALLY_ATTACK'):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ALLY_ATTACK', source_card=ally_a.top_card, source_stack_id=ally_a.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        for mc in list(attacker_player.mana_zone):
            if get_trigger_handler(mc.card_id, 'ON_ALLY_ATTACK_MANA') is not None:
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ALLY_ATTACK_MANA', source_card=mc, source_stack_id=None, payload={'attacker_id': attacker.instance_id, 'target_id': target_id, 'attack_count_this_turn': _turn_atk_cnt})
        if target_id is None and len(defender.shields) == 0:
            for hc in list(defender.hand):
                if get_trigger_handler(hc.card_id, 'REV_ZERO_TRIGGER') is not None:
                    self._enqueue_trigger(owner_id=defender.player_id, trigger_type='REV_ZERO_TRIGGER', source_card=hc, source_stack_id=None, payload={'attacker_id': attacker.instance_id})
        self._step_attack_ddd(attacker_player, defender, attacker, target_id, declared_ddd_uids=[])

    def _step_attack_ddd(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None, *, declared_ddd_uids: list[int]) -> None:
        ddd_pairs = self._find_ddd_candidates(attacker_player, excluded_uids=set(declared_ddd_uids))
        if ddd_pairs:
            ddd_cands = [c for c, _ in ddd_pairs]
            src_zones = [z for _, z in ddd_pairs]
            zone_prefix = {'hand': '', 'grave': '[墓地]', 'mana': '[マナ]'}
            labels: list[str] = []
            for c, z in ddd_pairs:
                spec = get_compiled_spec(c.card_def)
                c_val = c.card_def.ddd_cost if c.card_def.ddd_cost is not None else spec.ddd_cost
                cost_txt = f'コスト{c_val}' if c_val is not None else '代替'
                labels.append(f"[D・D・D{zone_prefix.get(z, '')}] {c.name}（{cost_txt}）")
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_DDD', choice_kind='SELECT_CARD', source_card_name=ddd_cands[0].name, prompt='D・D・D使用宣言: 追加で宣言するカードを選んでください（任意）' if declared_ddd_uids else 'D・D・D使用宣言: 使用宣言するカードを選んでください（任意・複数宣言可）', candidates=ddd_cands, target_instance_ids=[None] * len(ddd_cands), candidate_labels=labels, allow_pass=True, pass_label='これ以上宣言しない' if declared_ddd_uids else 'D・D・Dを使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'DDD', 'attacker_id': attacker.instance_id, 'target_id': target_id, 'declared_ddd_uids': list(declared_ddd_uids), 'ddd_src_zones': src_zones}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
            return
        self._step_attack_rev_change(attacker_player, defender, attacker, target_id)

    def _step_attack_rev_change(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None) -> None:
        rc_cands = self._find_rev_change_candidates(attacker_player, attacker)
        if rc_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_REV_CHANGE', choice_kind='SELECT_CARD', source_card_name=rc_cands[0].name, prompt='革命チェンジ使用宣言: 攻撃中のクリーチャーと入れ替えるカードを選んでください（任意）', candidates=rc_cands, target_instance_ids=[None] * len(rc_cands), candidate_labels=[f'[革命チェンジ] {c.name}（P:{c.card_def.power}）' for c in rc_cands], allow_pass=True, pass_label='革命チェンジしない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'REV_CHANGE', 'attacker_id': attacker.instance_id, 'target_id': target_id}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
            return
        self._step_attack_chance(attacker_player, defender, attacker, target_id, declared_ac_uids=[])

    def _stack_effective_civs(self, owner: PlayerZoneState, stack: ElementStack) -> Civ:
        return stack.top_card.card_def.civs

    def _attacker_matches_attack_chance_cond(self, attacker_player: PlayerZoneState, attacker: ElementStack, cond: str) -> bool:
        if not cond:
            return False
        civ_map = {'光': Civ.LIGHT, '水': Civ.WATER, '闇': Civ.DARKNESS, '火': Civ.FIRE, '自然': Civ.NATURE}
        civs = self._stack_effective_civs(attacker_player, attacker)
        if 'または' in cond:
            or_civs = [c_flag for jp_c, c_flag in civ_map.items() if re.search(f'(?:^|[、・]|または){jp_c}(?:[、・の]|または|$)', cond)]
            if or_civs and (not any((bool(civs & cf) for cf in or_civs))):
                return False
        else:
            for jp_c, c_flag in civ_map.items():
                if f'{jp_c}の' in cond or cond.startswith(jp_c):
                    if not civs & c_flag:
                        return False
        m_pow = re.search('パワー(\\d+)以上', cond)
        if m_pow and self._stack_effective_power(attacker_player, attacker) < int(m_pow.group(1)):
            return False
        m_cost = re.search('コスト(\\d+)以上', cond)
        if m_cost and attacker.top_card.card_def.cost < int(m_cost.group(1)):
            return False
        return True

    def _find_attack_chance_candidates(self, attacker_player: PlayerZoneState, attacker: ElementStack, *, excluded_uids: set[int] | None=None) -> list[CardInstance]:
        excl = excluded_uids or set()
        if not self._can_player_cast_spell(attacker_player, spell_cost=0):
            return []
        cands: list[CardInstance] = []
        for c in attacker_player.hand:
            if c.uid in excl:
                continue
            sp = get_compiled_spec(c.card_def)
            if sp.attack_chance_cond and self._attacker_matches_attack_chance_cond(attacker_player, attacker, sp.attack_chance_cond):
                if self._can_player_cast_spell(attacker_player, spell_cost=c.card_def.cost):
                    cands.append(c)
        return cands

    def _step_attack_chance(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None, *, declared_ac_uids: list[int]) -> None:
        ac_cands = self._find_attack_chance_candidates(attacker_player, attacker, excluded_uids=set(declared_ac_uids))
        if ac_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_ATTACK_CHANCE', choice_kind='SELECT_CARD', source_card_name=ac_cands[0].name, prompt='アタック・チャンス使用宣言: 追加で宣言するカードを選んでください（任意）' if declared_ac_uids else 'アタック・チャンス使用宣言: コストを支払わずに唱えるカードを選んでください（任意）', candidates=ac_cands, target_instance_ids=[None] * len(ac_cands), candidate_labels=[f'[アタック・チャンス] {c.name}' for c in ac_cands], allow_pass=True, pass_label='これ以上宣言しない' if declared_ac_uids else 'アタック・チャンスを使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'ATTACK_CHANCE', 'attacker_id': attacker.instance_id, 'target_id': target_id, 'declared_ac_uids': list(declared_ac_uids)}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
            return
        self._step_resolve_attack_triggers_ap(attacker_player, defender, attacker.instance_id, target_id)

    def _step_resolve_attack_triggers_ap(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker_id: int, target_id: int | None) -> None:
        st = self.state
        st.post_triggers_continuation = {'resume_stage': 'AFTER_AP_ATTACK_TRIGGERS', 'attacker_id': attacker_id, 'target_id': target_id, 'ap_only_triggers': True}
        if self._drain_pending_triggers(ap_only=True):
            return
        st.post_triggers_continuation = None
        self._after_ap_attack_triggers(attacker_player, defender, attacker_id, target_id)

    def _after_ap_attack_triggers(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker_id: int, target_id: int | None) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        cur_atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else attacker_id
        attacker = attacker_player.find_stack(cur_atk_id)
        target_gone = target_id is not None and defender.find_stack(target_id) is None
        if attacker is None or target_gone:
            st.event_log.append('  -> 攻撃中止（攻撃クリーチャーまたは攻撃対象が離れたため、非ターン・プレイヤーの使用宣言は発生しない）')
            st.pending_attacker_id = None
            st.pending_attack_target_id = None
            st.phase = 'ATTACK_DECLARE'
            st.decision_player = attacker_player.player_id
            if st.pending_triggers:
                self._drain_pending_triggers()
            return
        self._continue_attack_after_triggers(attacker_player, defender, attacker, target_id)

    def _continue_attack_after_triggers(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None) -> None:
        st = self.state
        st.pending_attacker_id = attacker.instance_id
        st.pending_attack_target_id = target_id
        ns_cands = self._find_ninja_strike_candidates(defender)
        if ns_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_NINJA_STRIKE', choice_kind='SELECT_CARD', source_card_name=ns_cands[0].name, prompt='ウラ・ニンジャ・ストライク宣言: コストを支払わず召喚するシノビを選んでください（任意）', candidates=ns_cands, target_instance_ids=[None] * len(ns_cands), candidate_labels=[f'[ニンジャ・ストライク] {c.name}' for c in ns_cands], allow_pass=True, pass_label='使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'NINJA_STRIKE', 'resume_stage': 'AFTER_NS_PRE_BLOCK', 'attacker_id': attacker.instance_id, 'target_id': target_id}, owner_id=defender.player_id, return_decision_player=attacker_player.player_id))
            return
        nc_pairs = self._find_ninja_change_candidates(defender)
        if nc_pairs:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_NINJA_CHANGE', choice_kind='SELECT_CARD', source_card_name=nc_pairs[0][0].name, prompt='ニンジャ・チェンジ宣言: バトルゾーンのメカ/シノビと入れ替えるカードを選んでください（任意）', candidates=[c for c, _ in nc_pairs], target_instance_ids=[s.instance_id for _, s in nc_pairs], candidate_labels=[f'[ニンジャ・チェンジ] {c.name} ⇄ {s.top_card.name}' for c, s in nc_pairs], allow_pass=True, pass_label='ニンジャ・チェンジしない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'NINJA_CHANGE', 'resume_stage': 'AFTER_NS_PRE_BLOCK', 'attacker_id': attacker.instance_id, 'target_id': target_id}, owner_id=defender.player_id, return_decision_player=attacker_player.player_id))
            return
        ca_cands = self._find_counterattack_candidates(defender)
        if ca_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_COUNTERATTACK', choice_kind='SELECT_CARD', source_card_name=ca_cands[0].name, prompt='逆転撃宣言: コストを支払って唱える逆転撃呪文を選んでください（任意）', candidates=ca_cands, target_instance_ids=[None] * len(ca_cands), candidate_labels=[f'[逆転撃] {c.name}（コスト{get_compiled_spec(c.card_def).counterattack_cost}）' for c in ca_cands], allow_pass=True, pass_label='逆転撃を使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'COUNTERATTACK', 'resume_stage': 'AFTER_NS_PRE_BLOCK', 'attacker_id': attacker.instance_id, 'target_id': target_id}, owner_id=defender.player_id, return_decision_player=attacker_player.player_id))
            return
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_stage': 'AFTER_NAP_ATTACK_TRIGGERS', 'attacker_id': attacker.instance_id, 'target_id': target_id}
            if self._drain_pending_triggers():
                return
            st.post_triggers_continuation = None
            cur_atk = attacker_player.find_stack(attacker.instance_id)
            target_gone = target_id is not None and defender.find_stack(target_id) is None
            if cur_atk is None or target_gone or (not self._is_stack_creature(attacker_player, cur_atk)):
                return
        self._step_block_or_unblocked(attacker_player, defender, attacker, target_id)

    def _step_block_or_unblocked(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None) -> None:
        st = self.state
        if not self._is_stack_creature(attacker_player, attacker):
            return
        st.pending_attacker_id = attacker.instance_id
        st.pending_attack_target_id = target_id
        atk_unblockable = self._is_stack_unblockable(attacker)
        has_blocker = not atk_unblockable and any((self._is_stack_creature(defender, s) and (not s.is_sealed) and (not s.tapped) and (st.global_turn > s.freeze_until_global_turn) and self._can_stack_block_now(defender, s) for s in defender.battle_zone))
        has_guardman = target_id is not None and any((s.is_creature and (not s.is_sealed) and (not s.tapped) and (s.instance_id != target_id) and (get_compiled_spec(s.top_card.card_def).guardman or get_compiled_spec(s.top_card.card_def).super_guardman) for s in defender.battle_zone))
        if has_blocker or has_guardman:
            st.decision_player = defender.player_id
            st.phase = 'BLOCK_DECLARE'
            return
        self._resolve_unblocked_attack(attacker_player, defender, attacker, target_id)

    def _resolve_attack_end(self, attacker_player: PlayerZoneState, attacker: ElementStack | None) -> None:
        st = self.state
        st.ninja_strike_used_this_attack = False
        if st.phase == 'GAME_OVER':
            return
        if attacker is not None and attacker in attacker_player.battle_zone and (not attacker.is_sealed):
            atk_cid = canonical_card_id(attacker.top_card.card_id)
            atk_hyper = attacker.is_hyper_active(attacker_player.turn_count, st.global_turn)
            atk_spec = get_compiled_spec(attacker.top_card.card_def)
            if atk_cid in ('dias_z', 'dm25rp3_s11'):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='DIAS_Z_ATTACK_END', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
            elif atk_cid in ('dagura_japanikan', 'dm26rp1_s009') and atk_hyper:
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='DAGURA_JAPANIKAN_ATTACK_END', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
            elif atk_cid not in _HANDCRAFTED_ON_ATTACK_END_IDS and (self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_ATTACK_END') or (atk_hyper and any((a.trigger == 'ON_ATTACK_END' for a in atk_spec.hyper_actions)))):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK_END', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if attacker_player.broke_shield_this_attack:
            for hc in list(attacker_player.hand):
                if canonical_card_id(hc.card_id) == 'dm26rp3_dm001':
                    if self._can_pay_mana(attacker_player, 5, Civ.WATER | Civ.DARKNESS | Civ.FIRE):
                        self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='KIRIFUDASH_DM001', source_card=hc, source_stack_id=None)
                elif get_trigger_handler(hc.card_id, 'ON_ATTACK_END') is not None:
                    self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK_END', source_card=hc, source_stack_id=None)
        if getattr(st, 'w03_destroy_attacker_on_attack_end_turn', -1) == st.global_turn and attacker is not None and (attacker in attacker_player.battle_zone) and (not attacker.is_sealed):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='W03_DESTROY_ATTACKER_END', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if attacker is not None and attacker.attack_end_untap_global_turn == st.global_turn:
            attacker.attack_end_untap_global_turn = 0
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ATTACK_END_UNTAP', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if st.pending_attack_end_untap:
            st.pending_attack_end_untap = False
            ref_card = attacker.top_card if attacker is not None else attacker_player.battle_zone[0].top_card if attacker_player.battle_zone else None
            if ref_card is not None:
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ATTACK_END_UNTAP', source_card=ref_card)
        if st.pending_triggers:
            self._drain_pending_triggers()

    def _resolve_block(self, act: dict[str, Any]) -> None:
        st = self.state
        attacker_player = st.players[st.turn_player]
        defender = st.players[1 - st.turn_player]
        attacker = attacker_player.find_stack(st.pending_attacker_id or -1)
        target_id = st.pending_attack_target_id
        st.pending_attacker_id = None
        st.pending_attack_target_id = None
        st.decision_player = st.turn_player
        st.phase = 'ATTACK_DECLARE'
        if attacker is None:
            return
        if act['kind'] == 'PASS':
            self._resolve_unblocked_attack(attacker_player, defender, attacker, target_id)
            return
        if act['kind'] == 'GUARDMAN':
            guard = defender.battle_zone[act['index']]
            st.event_log.append(f'[{defender.name}] ガードマン(CR 507): 《{guard.top_card.name}》が攻撃先を変更')
            self._set_stack_tapped(defender, guard, True)
            paused = self._resolve_creature_battle(attacker_player, attacker, defender, guard)
            if paused:
                st.post_triggers_continuation = {'resume_stage': 'AFTER_BATTLE', 'attacker_id': attacker.instance_id}
                return
            self._resolve_attack_end(attacker_player, attacker)
            return
        blocker = defender.battle_zone[act['index']]
        st.event_log.append(f'[{defender.name}] ブロック: {blocker.top_card.name}')
        self._set_stack_tapped(defender, blocker, True)
        if self._stack_has_dsl_trigger(defender, blocker, 'ON_BLOCK'):
            self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_BLOCK', source_card=blocker.top_card, source_stack_id=blocker.instance_id)
        if self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_BLOCKED'):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BLOCKED', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        for atk_s in attacker_player.battle_zone:
            if self._stack_has_dsl_trigger(attacker_player, atk_s, 'ON_OPP_BLOCK'):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_OPP_BLOCK', source_card=atk_s.top_card, source_stack_id=atk_s.instance_id)
        atk_ns_cands = self._find_ninja_strike_candidates(attacker_player)
        if atk_ns_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_NINJA_STRIKE', choice_kind='SELECT_CARD', source_card_name=atk_ns_cands[0].name, prompt='ウラ・ニンジャ・ストライク宣言（相手ブロック時）: 無料召喚するシノビを選んでください（任意）', candidates=atk_ns_cands, target_instance_ids=[None] * len(atk_ns_cands), candidate_labels=[f'[ニンジャ・ストライク] {c.name}' for c in atk_ns_cands], allow_pass=True, pass_label='使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'NINJA_STRIKE', 'resume_stage': 'AFTER_NS_BLOCKED', 'attacker_id': attacker.instance_id, 'blocker_id': blocker.instance_id}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
            return
        atk_nc_pairs = self._find_ninja_change_candidates(attacker_player)
        if atk_nc_pairs:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_NINJA_CHANGE', choice_kind='SELECT_CARD', source_card_name=atk_nc_pairs[0][0].name, prompt='ニンジャ・チェンジ宣言（相手ブロック時）: 入れ替えるカードを選んでください（任意）', candidates=[c for c, _ in atk_nc_pairs], target_instance_ids=[s.instance_id for _, s in atk_nc_pairs], candidate_labels=[f'[ニンジャ・チェンジ] {c.name} ⇄ {s.top_card.name}' for c, s in atk_nc_pairs], allow_pass=True, pass_label='ニンジャ・チェンジしない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'NINJA_CHANGE', 'resume_stage': 'AFTER_NS_BLOCKED', 'attacker_id': attacker.instance_id, 'blocker_id': blocker.instance_id}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
            return
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_stage': 'AFTER_NS_BLOCKED', 'attacker_id': attacker.instance_id, 'blocker_id': blocker.instance_id}
            if self._drain_pending_triggers():
                return
            st.post_triggers_continuation = None
        if attacker not in attacker_player.battle_zone or blocker not in defender.battle_zone:
            if attacker in attacker_player.battle_zone:
                self._resolve_attack_end(attacker_player, attacker)
            return
        paused = self._resolve_creature_battle(attacker_player, attacker, defender, blocker)
        if paused:
            st.post_triggers_continuation = {'resume_stage': 'AFTER_BATTLE', 'attacker_id': attacker.instance_id}
            return
        self._resolve_attack_end(attacker_player, attacker)

    def _resolve_creature_battle(self, attacker_player: PlayerZoneState, attacker: ElementStack, defender: PlayerZoneState, target: ElementStack, *, defer_drain: bool=False, skip_super_guardman: bool=False, skip_battle_replace: bool=False) -> bool:
        if not skip_battle_replace:
            for _hs, _fn in self._iter_plugin_replacement_hooks(attacker_player, 'ON_BATTLE_REPLACE'):
                if _fn(self, attacker_player, attacker, defender, target, _hs, is_attacker=True, defer_drain=defer_drain):
                    return True
            for _hs, _fn in self._iter_plugin_replacement_hooks(defender, 'ON_BATTLE_REPLACE'):
                if _fn(self, defender, target, attacker_player, attacker, _hs, is_attacker=False, defer_drain=defer_drain):
                    return True
        if not skip_super_guardman:
            sg_cands = [s for s in defender.battle_zone if s is not target and s.is_creature and (not s.is_sealed) and (not s.tapped) and get_compiled_spec(s.top_card.card_def).super_guardman]
            if sg_cands:
                st = self.state
                ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase
                ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
                self._open_effect_choice(PendingChoice(effect_id='SUPER_GUARDMAN_REPLACE', choice_kind='TARGET_CREATURE', source_card_name=sg_cands[0].top_card.name, prompt=f'スーパーガードマン: 《{target.top_card.name}》のかわりにタップしてバトルさせるクリーチャーを選びますか？（任意）', candidates=[s.top_card for s in sg_cands], target_instance_ids=[s.instance_id for s in sg_cands], candidate_labels=[f'[スーパーガードマン] {s.top_card.name}（P:{self._stack_effective_power(defender, s)}）' for s in sg_cands], allow_pass=True, pass_label='使わない（そのままバトル）', return_phase=ret_p, return_decision_player=ret_d, owner_id=defender.player_id, meta={'attacker_player_id': attacker_player.player_id, 'attacker_id': attacker.instance_id, 'defender_id': defender.player_id, 'target_id': target.instance_id, 'defer_drain': defer_drain}))
                return True
        st = self.state
        atk_spec = get_compiled_spec(attacker.top_card.card_def)
        def_spec = get_compiled_spec(target.top_card.card_def)
        if atk_spec.battle_send_to_abyss and def_spec.battle_send_to_abyss:
            if attacker_player.player_id == st.turn_player:
                self._send_to_abyss(defender, target, f'{attacker.top_card.name}バトル置換')
            else:
                self._send_to_abyss(attacker_player, attacker, f'{target.top_card.name}バトル置換')
            return False if defer_drain else self._drain_pending_triggers()
        if atk_spec.battle_send_to_abyss:
            self._send_to_abyss(defender, target, f'{attacker.top_card.name}バトル置換')
            return False if defer_drain else self._drain_pending_triggers()
        if def_spec.battle_send_to_abyss:
            self._send_to_abyss(attacker_player, attacker, f'{target.top_card.name}バトル置換')
            return False if defer_drain else self._drain_pending_triggers()
        if attacker not in attacker_player.battle_zone or target not in defender.battle_zone:
            return False
        if self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_BATTLE'):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BATTLE', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if self._stack_has_dsl_trigger(defender, target, 'ON_BATTLE'):
            self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_BATTLE', source_card=target.top_card, source_stack_id=target.instance_id)
        self._enqueue_face_up_g_castle_triggers(attacker_player, 'ON_BATTLE', payload={'attacker_id': attacker.instance_id, 'target_id': target.instance_id})
        self._enqueue_face_up_g_castle_triggers(defender, 'ON_BATTLE', payload={'attacker_id': attacker.instance_id, 'target_id': target.instance_id})
        atk_p = self._battle_power_for(attacker_player, attacker, attacking=True)
        def_p = self._battle_power_for(defender, target, blocking=True)
        atk_has_tapped_slayer = attacker.tapped and any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).grant_tapped_slayer for s in attacker_player.battle_zone))
        def_has_tapped_slayer = target.tapped and any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).grant_tapped_slayer for s in defender.battle_zone))
        atk_slayer = self._stack_has_slayer(attacker, st.global_turn) or atk_has_tapped_slayer
        def_slayer = self._stack_has_slayer(target, st.global_turn) or def_has_tapped_slayer
        atk_name = attacker.top_card.name
        def_name = target.top_card.name
        st.event_log.append(f'  -> バトル: {atk_name}(P:{atk_p}) vs {def_name}(P:{def_p})')
        atk_win_all = atk_spec.win_all_battles or getattr(attacker, 'granted_win_all_battles_until_turn', -1) >= attacker_player.turn_count
        def_win_all = def_spec.win_all_battles or getattr(target, 'granted_win_all_battles_until_turn', -1) >= defender.turn_count
        if atk_win_all and (not def_win_all):
            atk_won, def_won = (True, False)
            def_loses, atk_loses = (True, False)
        elif def_win_all and (not atk_win_all):
            atk_won, def_won = (False, True)
            def_loses, atk_loses = (False, True)
        else:
            atk_won = atk_p > def_p
            def_won = def_p > atk_p
            def_loses = atk_p >= def_p
            atk_loses = def_p >= atk_p
        _w07_bi = getattr(st, '_w07_battle_indestructible_until', None) or {}
        def_bi = def_spec.indestructible_in_battle or (int(_w07_bi.get(target.instance_id, -1)) > st.global_turn and def_p > 0)
        atk_bi = atk_spec.indestructible_in_battle or (int(_w07_bi.get(attacker.instance_id, -1)) > st.global_turn and atk_p > 0)
        if def_loses and (not def_bi):
            self._destroy_stack(defender, target, defer_triggers=True, by_opponent=False)
            if atk_loses and (not atk_bi) and self._has_active_choice_or_game_over():
                if st.phase != 'GAME_OVER':
                    _tie_q = getattr(st, '_pending_battle_tie_destroys', None)
                    if _tie_q is None:
                        _tie_q = []
                        setattr(st, '_pending_battle_tie_destroys', _tie_q)
                    _tie_q.append((attacker_player.player_id, attacker.instance_id))
                    if atk_slayer and target in defender.battle_zone:
                        st.pending_slayer_destroys.append((defender.player_id, target.instance_id, atk_name))
                    if def_slayer and attacker in attacker_player.battle_zone:
                        st.pending_slayer_destroys.append((attacker_player.player_id, attacker.instance_id, def_name))
                return True
        if atk_loses and (not atk_bi):
            self._destroy_stack(attacker_player, attacker, defer_triggers=True, by_opponent=False)
        if atk_won and self._stack_has_dsl_trigger(attacker_player, attacker, 'ON_BATTLE_WIN'):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BATTLE_WIN', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if def_won and self._stack_has_dsl_trigger(defender, target, 'ON_BATTLE_WIN'):
            self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_BATTLE_WIN', source_card=target.top_card, source_stack_id=target.instance_id)
        if atk_slayer and target in defender.battle_zone:
            st.pending_slayer_destroys.append((defender.player_id, target.instance_id, atk_name))
        if def_slayer and attacker in attacker_player.battle_zone:
            st.pending_slayer_destroys.append((attacker_player.player_id, attacker.instance_id, def_name))
        return False if defer_drain else self._drain_pending_triggers()

    def _resolve_unblocked_attack(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None=None) -> None:
        st = self.state
        st.pending_attacker_id = None
        st.pending_attack_target_id = None
        if target_id is not None:
            target = defender.find_stack(target_id)
            if target is not None:
                paused = self._resolve_creature_battle(attacker_player, attacker, defender, target)
                if paused:
                    st.post_triggers_continuation = {'resume_stage': 'AFTER_BATTLE', 'attacker_id': attacker.instance_id}
                    return
            self._resolve_attack_end(attacker_player, attacker)
            return
        if len(defender.shields) == 0:
            if self._try_lose_replacement(defender, by_creature_attack=True):
                self._resolve_attack_end(attacker_player, attacker)
                return
            st.winner = attacker_player.player_id
            st.win_reason = 'DIRECT_ATTACK'
            st.phase = 'GAME_OVER'
            st.event_log.append(f'★ [{attacker_player.name}] ダイレクトアタック勝利！')
            return
        raw_brk = self._stack_breakers_for(attacker_player, attacker, attacking=True)
        brk = min(len(defender.shields), max(0, raw_brk))
        if brk <= 0:
            st.event_log.append(f'  -> ブレイク数0: 《{attacker.top_card.name}》はシールドをブレイクしない')
            self._resolve_attack_end(attacker_player, attacker)
            return
        opened_st = self._break_shields(attacker_player, defender, brk, resume_meta={'resume_stage': 'AFTER_SHIELD_BREAK', 'attacker_id': attacker.instance_id}, attacker=attacker)
        if opened_st or st.phase == 'GAME_OVER':
            return
        self._resolve_attack_end(attacker_player, attacker)

    def _open_canzone_on_destroy_choice(self, owner: PlayerZoneState, source_card: CardInstance, under_uids: list[int], *, return_phase: str) -> bool:
        uid_set = set(under_uids)
        moved_u = [u for u in owner.graveyard if u.uid in uid_set]
        if not moved_u:
            return False
        names_str = '・'.join((f'《{u.name}》' for u in moved_u))
        neo_hosts = [s for s in owner.battle_zone if not s.is_sealed and s.is_creature and (s.top_card.card_def.is_neo_creature() or s.is_evolution)]
        cands: list[CardInstance] = [moved_u[0]]
        tids: list[int | None] = [None]
        labels: list[str] = [f'[表向きシールド化] {names_str} を表向きの1つのシールドにする']
        modes: list[str] = ['SHIELDIZE']
        for host in neo_hosts:
            cands.append(host.top_card)
            tids.append(host.instance_id)
            labels.append(f'[クリーチャーの下へ] 《{host.top_card.name}》（構成:{host.total_cards}枚）の下に置く')
            modes.append('UNDER_CREATURE')
        self._open_effect_choice(PendingChoice(effect_id='CANZONE_ON_DESTROY', choice_kind='CHOOSE_CARD', source_card_name=source_card.name, prompt=f'カンツォーネ破壊時：下にあった{len(moved_u)}枚（{names_str}）をどうしますか？', candidates=cands, target_instance_ids=tids, candidate_labels=labels, allow_pass=False, return_phase=return_phase, meta={'under_uids': [u.uid for u in moved_u], 'canzone_modes': modes}, owner_id=owner.player_id, return_decision_player=self.state.decision_player))
        return True

    def _open_escape_choice(self, owner: PlayerZoneState, stack: ElementStack, *, defer_triggers: bool=False, ignore_opp_leave_immunity: bool=False, source_name: str | None=None) -> bool:
        if not owner.shields:
            return False
        st = self.state
        if st.pending_choice is not None:
            ret_phase = st.pending_choice.return_phase
            ret_dp = st.pending_choice.return_decision_player if st.pending_choice.return_decision_player is not None else st.turn_player
        else:
            ret_phase = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_dp = st.decision_player
        labels = [f'シールド{i + 1}: 《{sh.name}》（表向き）' if sh.uid in owner.face_up_shield_uids else f'シールド{i + 1}（裏向き）' for i, sh in enumerate(owner.shields)]
        self._open_effect_choice(PendingChoice(effect_id='ESCAPE_OPTIONAL_REPL', choice_kind='CARD', source_card_name=source_name or stack.top_card.name, prompt=f'エスケープ({stack.top_card.name}): 破壊のかわりに自分のシールドを1つ手札に加えますか？（S・トリガー不可）', candidates=list(owner.shields), target_instance_ids=[None] * len(owner.shields), candidate_labels=labels, allow_pass=True, pass_label='エスケープしない（破壊する）', return_phase=ret_phase, return_decision_player=ret_dp, owner_id=owner.player_id, meta={'escape_owner_id': owner.player_id, 'escape_stack_id': stack.instance_id, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
        return True

    def _try_ex_life_leave_replace(self, owner: PlayerZoneState, stack: ElementStack, *, reason: str='') -> bool:
        if stack.is_sealed:
            return False
        extra_uids: list[int] | None = getattr(stack, '_w06_extra_ex_life_uids', None)
        cand_uids: list[int] = []
        if extra_uids:
            for u in extra_uids:
                if u not in cand_uids:
                    cand_uids.append(u)
        if stack.ex_life_shield_uid is not None and stack.ex_life_shield_uid not in cand_uids:
            cand_uids.append(stack.ex_life_shield_uid)
        live_shields = [sh for sh in owner.shields if sh.uid in cand_uids]
        if len(live_shields) >= 2:
            st = self.state
            ret_p = st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
            if ret_p in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                ret_p = 'MAIN'
            ret_d = st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='W06_S007_EX_LIFE_PICK', choice_kind='SELECT_CARD', source_card_name=stack.top_card.name, prompt=f'エクストラEXライフ置換: 《{stack.top_card.name}》のかわりに墓地に置くEXライフシールドを選んでください', candidates=live_shields, target_instance_ids=[None] * len(live_shields), candidate_labels=[f'[EXライフ墓地へ] シールド#{owner.shields.index(sh) + 1}' for sh in live_shields], allow_pass=False, return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'owner_id': owner.player_id, 'stack_id': stack.instance_id, 'reason': reason}))
            return True
        if len(live_shields) == 1:
            chosen = live_shields[0]
            ex_idx = owner.shields.index(chosen)
            ex_card = self._pop_shield_card(owner, ex_idx, to_hand=False, allow_st=False, by_replacement=True)
            if ex_card is not None:
                ex_card.tapped = False
                owner.graveyard.append(ex_card)
                self._on_cards_put_to_grave(owner, [ex_card])
            if extra_uids and chosen.uid in extra_uids:
                extra_uids.remove(chosen.uid)
                stack.ex_life_shield_uid = extra_uids[0] if extra_uids else None
            else:
                stack.ex_life_shield_uid = None
            suffix = f'（{reason}）' if reason else ''
            self.state.event_log.append(f'  -> EXライフ置換: 《{stack.top_card.name}》は場にとどまる{suffix}')
            return True
        return False

    def _open_deck_bottom_order_choice(self, owner: PlayerZoneState, cards: list[CardInstance], *, source_card_name: str='', return_phase: str | None=None, return_decision_player: int | None=None, on_done_meta: dict[str, Any] | None=None) -> bool:
        if not cards:
            return False
        for c in cards:
            c.known_to_owner = True
        if len(cards) <= 1 or len({c.card_id for c in cards}) < 2:
            for c in cards:
                c.tapped = False
                owner.deck.append(c)
            return False
        st = self.state
        ret_p = return_phase if return_phase is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
        if ret_p in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            ret_p = 'MAIN'
        ret_dp = return_decision_player if return_decision_player is not None else st.decision_player
        self._open_effect_choice(PendingChoice(effect_id='ENGINE_DECK_BOTTOM_ORDER', choice_kind='SELECT_CARD', source_card_name=source_card_name or cards[0].name, prompt=f"{source_card_name or '効果'}: 山札の下に置くカードを順に選んでください（残り{len(cards)}枚・先に選んだカードが上側）", candidates=list(cards), target_instance_ids=[None] * len(cards), candidate_labels=[f'[山札の下へ] {c.name}（コスト{c.card_def.cost}）' for c in cards], allow_pass=False, return_phase=ret_p, pool=list(cards), meta=dict(on_done_meta or {}), owner_id=owner.player_id, return_decision_player=ret_dp))
        return True

    def _apply_single_destroy_replacement(self, owner: PlayerZoneState, stack: ElementStack, key: str, *, defer_triggers: bool=False, ignore_opp_leave_immunity: bool=False) -> bool:
        spec = get_compiled_spec(stack.top_card.card_def)
        if key == 'EX_LIFE':
            return self._try_ex_life_leave_replace(owner, stack, reason='破壊')
        if key == 'G_NEO' and (not stack.is_sealed) and stack.top_card.card_def.is_g_neo and stack.is_evolution:
            moved = list(stack.under_cards)
            stack.under_cards.clear()
            for c in moved:
                c.tapped = False
                owner.graveyard.append(c)
            if moved:
                self._on_cards_put_to_grave(owner, moved)
            self.state.event_log.append(f'  -> G-NEO耐性: {stack.top_card.name} は場にとどまる')
            if moved and self._stack_has_dsl_trigger(owner, stack, 'ON_UNDER_LEAVE'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=stack.top_card, source_stack_id=stack.instance_id, payload={'count': len(moved)})
            return True
        if key == 'STAR_EVO' and (not stack.is_sealed) and spec.star_evolution and (not spec.s_max_evolution) and stack.under_cards:
            top = stack.top_card
            new_top = stack.under_cards.pop(0)
            stack.top_card = new_top
            top.tapped = False
            owner.graveyard.append(top)
            self._on_cards_put_to_grave(owner, [top])
            self.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ墓地へ、下の《{new_top.name}》は場に残る')
            return True
        if key == 'SHIELD_GO' and (not stack.is_sealed) and spec.shield_go and (stack in owner.battle_zone):
            owner.battle_zone.remove(stack)
            owner.cannot_leave_until.pop(stack.instance_id, None)
            top = stack.top_card
            top.tapped = False
            owner.shields.append(top)
            owner.face_up_shield_uids.add(top.uid)
            moved_u = list(stack.under_cards)
            for uc in moved_u:
                uc.tapped = False
                owner.graveyard.append(uc)
            if moved_u:
                self._on_cards_put_to_grave(owner, moved_u)
            self.state.event_log.append(f'  -> シールド・ゴー: 《{top.name}》は破壊されるかわりに表向きでシールド化')
            return True
        if key == 'NAISHOEL' and stack.is_evolution and (stack in owner.battle_zone):
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='NAISHOEL_OPTIONAL_REPL', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'回転の精霊ナイッショエル: 進化クリーチャー《{stack.top_card.name}》が破壊されるかわりにシールド化しますか？（任意）', candidates=[stack.top_card], target_instance_ids=[stack.instance_id], candidate_labels=[f'[シールド化] 《{stack.top_card.name}》を墓地のかわりにシールド化'], allow_pass=True, pass_label='使わない（破壊する）', return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'naishoel_owner_id': owner.player_id, 'naishoel_stack_id': stack.instance_id, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
            return True
        if key == 'EVERLAST':
            return self._try_everlast_mana_arms5_replace(owner, stack, leave_kind='DESTROY', defer_triggers=defer_triggers, ignore_opp_leave_immunity=ignore_opp_leave_immunity)
        if key == 'ABYSS_GARD' and len(owner.hand) >= 2:
            disc = []
            for _ in range(2):
                dc = owner.hand.pop()
                dc.tapped = False
                owner.graveyard.append(dc)
                disc.append(dc)
            self._on_cards_put_to_grave(owner, disc)
            self._on_self_cards_discarded(owner, disc)
            self.state.event_log.append(f'  -> アビスガルド＝ジャシン帝置換: 手札を2枚捨てて《{stack.top_card.name}》は場にとどまる')
            return True
        if key == 'ETERNAL_K' and (not stack.is_sealed) and spec.eternal_k:
            face_up_mana = [c for c in owner.mana_zone if not owner.is_mana_face_down(c)]
            if face_up_mana:
                flip_c = face_up_mana[-1]
                owner.face_down_mana_uids.add(flip_c.uid)
                self.state.event_log.append(f'  -> エターナル・Κ置換: マナ《{flip_c.name}》を裏向きにして《{stack.top_card.name}》は場にとどまる')
                return True
        return False

    def _destroy_stack(self, owner: PlayerZoneState, stack: ElementStack, *, defer_triggers: bool=False, ignore_opp_leave_immunity: bool=False, skip_escape: bool=False, skip_naishoel: bool=False, skip_everlast: bool=False, skip_saber: bool=False, skip_abyss_love: bool=False, by_replacement: bool=False, by_opponent: bool=True) -> None:
        if not ignore_opp_leave_immunity and self._has_leave_immunity(owner, stack, by_opponent=by_opponent):
            self.state.event_log.append(f'  -> コハク耐性: {stack.top_card.name} は場を離れない')
            return
        if by_replacement:
            self._destroy_stack_direct(owner, stack, defer_triggers=defer_triggers)
            return
        spec = get_compiled_spec(stack.top_card.card_def)
        prev_skip_esc = getattr(self, '_skip_escape_active', False)
        self._skip_escape_active = skip_escape
        setattr(self.state, '_active_leave_ctx', {'kind': 'DESTROY', 'to_top': False})
        try:
            for hname in ('ON_DESTROY', 'ON_LEAVE_REPLACE', 'ON_LEAVE'):
                for hs, fn in self._iter_plugin_replacement_hooks(owner, hname):
                    if hs.top_card.card_id == 'dm25rp4_or1' and getattr(fn, '__name__', '') == '_abyss_love_repl_destroy':
                        continue
                    if fn(self, owner, stack, hs):
                        return
        finally:
            self._skip_escape_active = prev_skip_esc
            setattr(self.state, '_active_leave_ctx', None)
        applicable: list[tuple[str, str, bool]] = []
        if not stack.is_sealed:
            _ex_uids: list[int] = list(getattr(stack, '_w06_extra_ex_life_uids', None) or ())
            if stack.ex_life_shield_uid is not None and stack.ex_life_shield_uid not in _ex_uids:
                _ex_uids.append(stack.ex_life_shield_uid)
            if any((sh.uid in _ex_uids for sh in owner.shields)):
                applicable.append(('EX_LIFE', f'[EXライフ置換] 《{stack.top_card.name}》を場にとどめる', False))
            if stack.top_card.card_def.is_g_neo and stack.is_evolution:
                applicable.append(('G_NEO', f'[G-NEO耐性] 下のカードを墓地へ置き《{stack.top_card.name}》を残す', False))
            if spec.star_evolution and (not spec.s_max_evolution) and stack.under_cards:
                applicable.append(('STAR_EVO', f'[スター進化置換] 上の《{stack.top_card.name}》のみ墓地へ', False))
            if spec.shield_go and stack in owner.battle_zone:
                applicable.append(('SHIELD_GO', f'[シールド・ゴー] 《{stack.top_card.name}》を表向きシールド化', False))
        if not skip_naishoel and stack.is_evolution and (stack in owner.battle_zone) and any((s.is_creature and (not s.is_sealed) and (canonical_card_id(s.top_card.card_id) == 'naishoel') for s in owner.battle_zone)):
            applicable.append(('NAISHOEL', f'[ナイッショエル] 《{stack.top_card.name}》をシールド化（任意）', True))
        if not skip_everlast and stack.is_creature and (len(owner.shields) >= 2) and any((not s.is_sealed and s.is_creature and (canonical_card_id(s.top_card.card_id) == 'everlast_v') for s in owner.battle_zone)) and (sum((1 for mc in owner.mana_zone if mc.uid not in owner.face_down_mana_uids and bool(mc.card_def.civs & Civ.LIGHT))) >= 5):
            applicable.append(('EVERLAST', f'[エバーラスト] シールド2枚を手札に加え場にとどめる（任意）', True))
        if self._is_abyss_card(stack.top_card.card_def) and len(owner.hand) >= 2 and any((s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).abyss_leave_discard_2 for s in owner.battle_zone)):
            applicable.append(('ABYSS_GARD', f'[アビスガルド置換] 手札2枚を捨て《{stack.top_card.name}》を残す', True))
        if not stack.is_sealed and spec.eternal_k and any((not owner.is_mana_face_down(c) for c in owner.mana_zone)):
            applicable.append(('ETERNAL_K', f'[エターナル・Κ] マナ1枚を裏向きにして残す', False))
        if len(applicable) >= 2 and (not self._has_active_choice_or_game_over()):
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            all_optional = all((opt for _, _, opt in applicable))
            self._open_effect_choice(PendingChoice(effect_id='CR616_LEAVE_REPLACEMENT_CHOICE', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'置換効果の選択(CR 616.1): 《{stack.top_card.name}》の破壊に適用する置換効果を1つ選んでください', candidates=[stack.top_card] * len(applicable), target_instance_ids=[stack.instance_id] * len(applicable), candidate_labels=[lbl for _, lbl, _ in applicable], allow_pass=all_optional, pass_label='置換しない（破壊する）', return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'owner_id': owner.player_id, 'stack_id': stack.instance_id, 'repl_keys': [k for k, _, _ in applicable], 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
            return
        if len(applicable) == 1:
            if self._apply_single_destroy_replacement(owner, stack, applicable[0][0], defer_triggers=defer_triggers, ignore_opp_leave_immunity=ignore_opp_leave_immunity):
                return
        if stack.under_cards and any((get_compiled_spec(uc.card_def).ssx_leave_under_to_grave for uc in stack.under_cards)):
            owner.graveyard.extend(stack.under_cards)
            stack.under_cards.clear()
            self.state.event_log.append(f'  -> 超魂X耐性: 下のカードを墓地に置き《{stack.top_card.name}》は場にとどまる')
            return
        if not skip_saber:
            saber_allies = [s for s in owner.battle_zone if s is not stack and (not s.is_sealed) and (stgt := get_compiled_spec(s.top_card.card_def).saber_target) and (any((stgt in r for r in stack.top_card.card_def.races)) or (stgt == 'クリーチャー' and stack.is_creature))]
            if saber_allies:
                st = self.state
                ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
                ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
                self._open_effect_choice(PendingChoice(effect_id='SABER_OPTIONAL_REPL', choice_kind='TARGET_CREATURE', source_card_name=stack.top_card.name, prompt=f'セイバー: 《{stack.top_card.name}》が破壊されるかわりにセイバー持ちを破壊しますか？（任意）', candidates=[s.top_card for s in saber_allies], target_instance_ids=[s.instance_id for s in saber_allies], candidate_labels=[f'[セイバー] 《{s.top_card.name}》を代わりに破壊する' for s in saber_allies], allow_pass=True, pass_label='セイバーを使わない（破壊する）', return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'saber_owner_id': owner.player_id, 'saber_target_stack_id': stack.instance_id, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
                return
        if spec.leave_replacement_dest and stack in owner.battle_zone:
            owner.battle_zone.remove(stack)
            owner.cannot_leave_until.pop(stack.instance_id, None)
            for c in stack.all_cards():
                c.tapped = False
                if spec.leave_replacement_dest == 'MANA':
                    self._put_to_mana(owner, c)
                elif spec.leave_replacement_dest == 'HAND':
                    owner.hand.append(c)
                elif spec.leave_replacement_dest == 'SHIELD':
                    owner.shields.append(c)
            self.state.event_log.append(f'  -> 破壊置換: 《{stack.top_card.name}》を墓地のかわりに{spec.leave_replacement_dest}へ')
            return
        if spec.leave_or_lose_replace_mana_to_grave > 0 and len(owner.mana_zone) >= spec.leave_or_lose_replace_mana_to_grave:
            n_m = spec.leave_or_lose_replace_mana_to_grave
            for _ in range(n_m):
                mc = owner.mana_zone.pop()
                owner.face_down_mana_uids.discard(mc.uid)
                mc.tapped = False
                owner.graveyard.append(mc)
            self.state.event_log.append(f'  -> {stack.top_card.name}置換: マナ{n_m}枚を墓地に置き場にとどまる')
            return
        if spec.leave_or_lose_replace_grave_to_deck_bottom > 0 and len(owner.graveyard) >= spec.leave_or_lose_replace_grave_to_deck_bottom and (not getattr(stack, '_skip_kuon_leave_repl', False)):
            n_g = spec.leave_or_lose_replace_grave_to_deck_bottom
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='KUON_LEAVE_REPL_OPT', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'{stack.top_card.name}: 場から離れるかわりに墓地{n_g}枚を好きな順序で山札の下に置きますか？（任意）', candidates=[stack.top_card], target_instance_ids=[stack.instance_id], candidate_labels=[f'[場にとどまる] 墓地{n_g}枚を山札の下に置く'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, meta={'mode': 'destroy_stack', 'owner_id': owner.player_id, 'target_stack_id': stack.instance_id, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity, 'need_n': n_g}, owner_id=owner.player_id, return_decision_player=ret_d))
            return
        if not skip_abyss_love and stack.top_card.card_id == 'dm25rp4_or1' and (len(owner.deck) >= 5):
            st = self.state
            ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else 'MAIN'
            ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
            self._open_effect_choice(PendingChoice(effect_id='ABYSS_LOVE_LEAVE_REPL', choice_kind='MODE', source_card_name=stack.top_card.name, prompt=f'{stack.top_card.name}: 場から離れるかわりに山札の上から5枚を墓地に置きますか？（任意）', candidates=[stack.top_card], target_instance_ids=[stack.instance_id], candidate_labels=['[場にとどまる] 山札の上から5枚を墓地に置く'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, return_decision_player=ret_d, owner_id=owner.player_id, meta={'leave_kind': 'DESTROY', 'owner_id': owner.player_id, 'stack_id': stack.instance_id, 'defer_triggers': defer_triggers, 'ignore_opp_leave_immunity': ignore_opp_leave_immunity}))
            return
        has_escape = spec.escape or any((s is not stack and s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).grant_escape_others for s in owner.battle_zone))
        if not skip_escape and has_escape and owner.shields:
            if self._open_escape_choice(owner, stack, defer_triggers=defer_triggers, ignore_opp_leave_immunity=ignore_opp_leave_immunity):
                return
        self._destroy_stack_direct(owner, stack, defer_triggers=defer_triggers)

    def _destroy_stack_direct(self, owner: PlayerZoneState, stack: ElementStack, *, defer_triggers: bool=False) -> None:
        if stack in owner.battle_zone:
            lki_top = stack.top_card
            lki_has_on_leave = self._stack_has_dsl_trigger(owner, stack, 'ON_LEAVE') or get_trigger_handler(lki_top.card_id, 'ON_LEAVE') is not None
            self._restore_copied_card(stack)
            owner.battle_zone.remove(stack)
            owner.cannot_leave_until.pop(stack.instance_id, None)
            self.state.elements_destroyed_this_turn += 1
            for g in owner.battle_zone:
                if g.is_cross_gear and g.crossed_to_id == stack.instance_id:
                    g.crossed_to_id = None
                    self.state.event_log.append(f'  -> クロスギア(CR 303.5): 《{g.top_card.name}》は未クロス状態で場に残る')
            was_hyper = stack.is_hyper_active(owner.turn_count, self.state.global_turn)
            under = list(stack.under_cards)
            top = stack.top_card
            destroyed_cards = stack.all_cards()
            owner.graveyard.extend(destroyed_cards)
            self.state.event_log.append(f'  -> 破壊: {lki_top.name}')
            self._on_cards_put_to_grave(owner, destroyed_cards)
            _dp_store = getattr(self.state, '_w08_deathproof_targets', None)
            if _dp_store and top.uid in _dp_store:
                _dp_pid, _dp_turn = _dp_store[top.uid]
                if _dp_pid == owner.player_id and _dp_turn == self.state.global_turn:
                    _dp_store.pop(top.uid, None)
                    self._draw(owner, 2)
            if lki_has_on_leave:
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=lki_top, source_stack_id=None, payload={'was_hyper': was_hyper, 'reason': 'DESTROY'})
            for ally in list(owner.battle_zone):
                if not ally.is_sealed and self._stack_has_dsl_trigger(owner, ally, 'ON_OTHER_LEAVE'):
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_OTHER_LEAVE', source_card=ally.top_card, source_stack_id=ally.instance_id, payload={'left_card_uid': top.uid, 'reason': 'DESTROY'})
                if not ally.is_sealed and self._stack_has_dsl_trigger(owner, ally, 'ON_ALLY_DESTROY'):
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_ALLY_DESTROY', source_card=ally.top_card, source_stack_id=ally.instance_id)
            opp_d = self.state.players[1 - owner.player_id]
            for os in list(opp_d.battle_zone):
                if not os.is_sealed and self._stack_has_dsl_trigger(opp_d, os, 'ON_OPP_DESTROY'):
                    self._enqueue_trigger(owner_id=opp_d.player_id, trigger_type='ON_OPP_DESTROY', source_card=os.top_card, source_stack_id=os.instance_id, payload={'destroyed_card': top, 'destroyed_owner_id': owner.player_id})
            self._enqueue_face_up_g_castle_triggers(owner, 'ON_ALLY_DESTROY', payload={'destroyed_card': top})
            for pl_any in self.state.players:
                self._enqueue_face_up_g_castle_triggers(pl_any, 'ON_ANY_DESTROY', payload={'destroyed_card': top, 'destroyed_owner_id': owner.player_id})
            if was_hyper and get_compiled_spec(top.card_def).hyper_self_revive_tapped:
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='HYPER_SELF_REVIVE', source_card=top, source_stack_id=None)
            if canonical_card_id(top.card_id) == 'top_gija' and owner.mana_zone:
                if not defer_triggers and self.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._open_effect_choice(PendingChoice(effect_id='TOP_GIJA_DESTROY_MANA', choice_kind='SELECT_CARD', source_card_name=top.name, prompt='轟速奪取 トップギジャ(破壊時): 自分のマナゾーンから墓地に置くカードを1枚選んでください', candidates=list(owner.mana_zone), target_instance_ids=[None] * len(owner.mana_zone), candidate_labels=[f'[墓地へ] {c.name}（コスト{c.card_def.cost}）' for c in owner.mana_zone], allow_pass=False, return_phase=self.state.phase, return_decision_player=self.state.decision_player, owner_id=owner.player_id, meta={}))
                else:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='TOP_GIJA_DESTROY_MANA', source_card=top, source_stack_id=None)
            elif canonical_card_id(top.card_id) == 'time_changer' and under:
                for u in under:
                    if u in owner.graveyard:
                        owner.graveyard.remove(u)
                        u.tapped = False
                        owner.hand.append(u)
                self.state.event_log.append(f'  -> 時空の工兵破壊時: 下のカード {len(under)} 枚を手札へ回収')
            elif canonical_card_id(top.card_id) == 'canzone' and under:
                under_uids = [u.uid for u in under]
                if not defer_triggers and self.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._open_canzone_on_destroy_choice(owner, top, under_uids, return_phase=self.state.phase)
                else:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='CANZONE_ON_DESTROY', source_card=top, source_stack_id=None, payload={'under_uids': under_uids})
            self._enqueue_bz_to_grave_triggers(owner, top, from_destroy=True)
            _dod_map = getattr(self.state, 'w03_dodonga_sst_turn_by_player', None) or {}
            _opp_dod = self.state.players[1 - owner.player_id]
            if stack.is_creature and _dod_map.get(_opp_dod.player_id) == self.state.global_turn and owner.shields:
                if not defer_triggers and self.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                    self._open_effect_choice(PendingChoice(effect_id='W03_DODONGA_SST_BURN', choice_kind='SELECT_CARD', source_card_name='ドドンガ轟キャイエス', prompt='ドドンガ轟キャイエス(SST): 墓地に置く相手のシールドを1つ選んでください（任意）', candidates=list(owner.shields), target_instance_ids=[None] * len(owner.shields), candidate_labels=[f'[墓地へ] 相手シールド#{i + 1}' for i in range(len(owner.shields))], allow_pass=True, pass_label='置かない（スキップ）', return_phase=self.state.phase, return_decision_player=self.state.decision_player, owner_id=_opp_dod.player_id, meta={'target_owner_id': owner.player_id}))
                else:
                    self._enqueue_trigger(owner_id=_opp_dod.player_id, trigger_type='W03_DODONGA_SST_BURN', source_card=top, source_stack_id=None, payload={'target_owner_id': owner.player_id})
            if canonical_card_id(top.card_id) not in _HANDCRAFTED_ON_DESTROY_IDS:
                if defer_triggers:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_DESTROY', source_card=top, source_stack_id=None, payload={'was_hyper': was_hyper})
                else:
                    p_fn = get_trigger_handler(top.card_id, 'ON_DESTROY')
                    handled = False
                    if p_fn is not None:
                        handled = bool(p_fn(self, owner, top, None, {'allow_interactive': True, 'trigger': 'ON_DESTROY', 'was_hyper': was_hyper}))
                    if not handled:
                        execute_triggered_effects(self, owner.player_id, top.card_def, 'ON_DESTROY', source_stack=None, source_card=top, force_hyper=was_hyper)

    def _draw(self, player: PlayerZoneState, count: int, *, from_draw_step: bool=False) -> None:
        for _ in range(count):
            if not player.deck:
                if self._try_lose_replacement(player, by_creature_attack=False):
                    return
                self.state.winner = 1 - player.player_id
                self.state.win_reason = 'DECK_OUT'
                self.state.phase = 'GAME_OVER'
                self.state.event_log.append(f'★ {player.name} 山札切れ → 敗北')
                return
            replaced = False
            for hs in list(player.battle_zone):
                if hs.is_sealed:
                    continue
                for fn in get_replacement_hooks(hs.top_card.card_id, 'ON_DRAW'):
                    if fn(self, player, hs):
                        replaced = True
                        break
                if replaced:
                    break
            if replaced:
                continue
            c = player.deck.pop(0)
            c.tapped = False
            player.hand.append(c)
            if (self.state.phase == 'MAIN' or from_draw_step) and self.state.phase not in ('INIT', 'GAME_OVER') and (self.state.turn_player == player.player_id) and (get_compiled_spec(c.card_def).vividraw_cost is not None):
                vd_sp = get_compiled_spec(c.card_def)
                vd_ret_phase = 'MANA_CHARGE' if from_draw_step else 'MAIN'
                self._open_effect_choice(PendingChoice(effect_id='W06_VIVIDRAW_REVEAL', choice_kind='MODE', source_card_name=c.name, prompt=f'ビビッドロー: 《{c.name}》を公開してこのターン、コスト{vd_sp.vividraw_cost}にしますか？（任意）', candidates=[c, c], target_instance_ids=[None, None], candidate_labels=[f'[公開する] ビビッドロー（コスト{vd_sp.vividraw_cost}）', '[公開しない]'], allow_pass=False, return_phase=vd_ret_phase, meta={'card_uid': c.uid}, owner_id=player.player_id, return_decision_player=player.player_id if from_draw_step else self.state.decision_player))
            opp = self.state.players[1 - player.player_id]
            if self.state.phase not in ('INIT', 'GAME_OVER'):
                for hs in list(player.battle_zone):
                    if hs.is_sealed:
                        continue
                    if self._stack_has_dsl_trigger(player, hs, 'ON_DRAW'):
                        self._enqueue_trigger(owner_id=player.player_id, trigger_type='ON_DRAW', source_card=hs.top_card, source_stack_id=hs.instance_id, payload={'drawn_card_uid': c.uid})
            for s in list(player.battle_zone):
                if s.is_sealed or not self._is_stack_creature(player, s):
                    continue
                sp = get_compiled_spec(s.top_card.card_def)
                if sp.cc_on_draw_opp_discard and player.civil_count(sp.civil_count_civ) >= sp.civil_count_threshold and opp.hand:
                    opp_discard_immune = any((not os.is_sealed and get_compiled_spec(os.top_card.card_def).hand_discard_immune for os in opp.battle_zone))
                    if opp_discard_immune:
                        continue
                    if len(opp.hand) == 1:
                        dc = opp.hand[0]
                        if self._discard_hand_card(opp, dc, by_opp_of=player):
                            self.state.event_log.append(f'  -> シビルカウント{sp.civil_count_threshold}({s.top_card.name}): ドロー誘発で相手の手札《{dc.name}》を捨てさせた')
                    elif self.state.phase not in ('INIT', 'GAME_OVER', 'EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                        self._open_effect_choice(PendingChoice(effect_id='CC_ON_DRAW_OPP_DISCARD', choice_kind='CARD', source_card_name=s.top_card.name, prompt=f'シビルカウント{sp.civil_count_threshold}({s.top_card.name}): 捨てる自身の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, return_phase=self.state.phase, return_decision_player=self.state.decision_player, owner_id=opp.player_id, meta={'actor_id': player.player_id, 'threshold': sp.civil_count_threshold, 'source_name': s.top_card.name}))
                    elif self.state.phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
                        self._enqueue_trigger(owner_id=player.player_id, trigger_type='CC_ON_DRAW_OPP_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload={'threshold': sp.civil_count_threshold, 'source_name': s.top_card.name})

    def _find_opp_turn_end_free_cast_candidates(self, opp: PlayerZoneState) -> list[CardInstance]:
        st = self.state
        cands: list[CardInstance] = []
        for c in opp.hand:
            spec = get_compiled_spec(c.card_def)
            if spec.opp_turn_end_free_cast_min_creatures is not None and st.creatures_entered_this_turn >= spec.opp_turn_end_free_cast_min_creatures:
                cands.append(c)
        return cands

    def _end_turn(self) -> None:
        st = self.state
        cur = st.players[st.turn_player]
        opp = st.players[1 - st.turn_player]
        for s in list(cur.battle_zone):
            if s.tapped and (s.granted_untap_eot or get_compiled_spec(s.top_card.card_def).untap_end_of_turn):
                self._set_stack_tapped(cur, s, False)
            if canonical_card_id(s.top_card.card_id) in ('ja_gantei', 'dm25rp1_s06') and (not s.is_sealed) and s.tapped:
                self._enqueue_trigger(owner_id=cur.player_id, trigger_type='ON_TURN_END', source_card=s.top_card, source_stack_id=s.instance_id)
            elif canonical_card_id(s.top_card.card_id) not in _HANDCRAFTED_ON_TURN_END_IDS and self._stack_has_dsl_trigger(cur, s, 'ON_TURN_END'):
                self._enqueue_trigger(owner_id=cur.player_id, trigger_type='ON_TURN_END', source_card=s.top_card, source_stack_id=s.instance_id)
        self._enqueue_face_up_g_castle_triggers(cur, 'ON_TURN_END')
        for hc in list(cur.hand):
            if get_trigger_handler(hc.card_id, 'ON_TURN_END') is not None:
                self._enqueue_trigger(owner_id=cur.player_id, trigger_type='ON_TURN_END', source_card=hc, source_stack_id=None)
        for s in list(opp.battle_zone):
            if canonical_card_id(s.top_card.card_id) not in _HANDCRAFTED_ON_OPP_TURN_END_IDS and self._stack_has_dsl_trigger(opp, s, 'ON_OPP_TURN_END'):
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_OPP_TURN_END', source_card=s.top_card, source_stack_id=s.instance_id)
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_eot_stage': 'EOT_TIME_CHANGER'}
            if self._drain_pending_triggers():
                return
            st.post_triggers_continuation = None
        self._advance_end_turn('EOT_TIME_CHANGER')

    def _advance_end_turn(self, stage: str, *, pp_p_remaining: int=0, time_changer_done_ids: list[int] | None=None) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        cur = st.players[st.turn_player]
        opp = st.players[1 - st.turn_player]
        if stage == 'EOT_TIME_CHANGER':
            done_set = set(time_changer_done_ids or [])
            tc_cands = [s for s in cur.battle_zone if canonical_card_id(s.top_card.card_id) == 'time_changer' and (not s.is_sealed) and (s.instance_id not in done_set) and (len(cur.deck) >= 1)]
            if tc_cands:
                tc = tc_cands[0]
                done_set.add(tc.instance_id)
                self._open_effect_choice(PendingChoice(effect_id='TIME_CHANGER_EOT', choice_kind='MODE', source_card_name=tc.top_card.name, prompt=f'～時空の工兵～: 自分の山札の上から1枚目を《{tc.top_card.name}》の下に置きますか？（任意）', candidates=[tc.top_card], target_instance_ids=[tc.instance_id], candidate_labels=[f'[下に置く] 山札の上から1枚目を《{tc.top_card.name}》の下に置く'], allow_pass=True, pass_label='置かない', return_phase=st.phase, meta={'stack_id': tc.instance_id, 'done_ids': list(done_set), 'resume_eot_stage': 'EOT_TIME_CHANGER'}, owner_id=cur.player_id, return_decision_player=cur.player_id))
                return
            stage = 'EOT_PP_P'
        if stage == 'EOT_PP_P':
            cur_has_tapped = any((s.is_creature and s.tapped and (not s.is_sealed) for s in cur.battle_zone))
            pp_stacks = [s for s in opp.battle_zone if not s.is_sealed and (canonical_card_id(s.top_card.card_id) == 'pp_p' or (s.is_creature and any((canonical_card_id(uc.card_id) == 'pp_p' for uc in s.under_cards))))]
            total_pp_cards = sum(((1 if canonical_card_id(s.top_card.card_id) == 'pp_p' else 0) + (sum((1 for uc in s.under_cards if canonical_card_id(uc.card_id) == 'pp_p')) if s.is_creature else 0) for s in pp_stacks))
            rem_cnt = pp_p_remaining if pp_p_remaining > 0 else total_pp_cards
            if not cur_has_tapped and pp_stacks and (rem_cnt > 0) and (len(opp.deck) >= 1):
                next_stage = 'EOT_PP_P' if rem_cnt > 1 else 'EOT_OPP_FREE_CAST'
                self._open_effect_choice(PendingChoice(effect_id='PP_P_EOT_CHOICE', choice_kind='SELECT_CARD', source_card_name=pp_stacks[0].top_card.name, prompt='PP-「P」相手ターン終了時効果: 山札から2枚マナに置き1枚回収しますか？（任意）', candidates=[pp_stacks[0].top_card], target_instance_ids=[None], candidate_labels=['[発動する] 2ブースト＆1枚回収'], allow_pass=True, pass_label='発動しない', return_phase=st.phase, meta={'interrupt_type': 'YES_NO', 'resume_eot_stage': next_stage, 'pp_p_remaining': rem_cnt - 1}, owner_id=opp.player_id, return_decision_player=cur.player_id))
                return
            stage = 'EOT_OPP_FREE_CAST'
        if stage == 'EOT_OPP_FREE_CAST':
            opp_eot_cands = self._find_opp_turn_end_free_cast_candidates(opp)
            if opp_eot_cands:
                self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_OPP_TURN_END', choice_kind='SELECT_CARD', source_card_name=opp_eot_cands[0].name, prompt=f'相手ターン終了時宣言（登場{st.creatures_entered_this_turn}体）: 無料詠唱する呪文を選んでください（任意）', candidates=opp_eot_cands, target_instance_ids=[None] * len(opp_eot_cands), candidate_labels=[f'[無料詠唱] {c.name}' for c in opp_eot_cands], allow_pass=True, pass_label='唱えない', return_phase=st.phase, meta={'interrupt_type': 'TURN_END_DECLARE', 'resume_eot_stage': 'EOT_FINALIZE'}, owner_id=opp.player_id, return_decision_player=cur.player_id))
                return
        self._finalize_end_turn()

    def _finalize_end_turn(self) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        cur = st.players[st.turn_player]
        _mcmap = getattr(st, '_w07_memotta_copy_until', None)
        if _mcmap:
            for pl in st.players:
                for s_m in pl.battle_zone:
                    if s_m.original_card_def is not None and s_m.instance_id in _mcmap and (st.global_turn >= int(_mcmap[s_m.instance_id])):
                        self._restore_copied_card(s_m)
                        _mcmap.pop(s_m.instance_id, None)
                        st.event_log.append('  -> 《謎の存在 メモッタ》: ターン終了によりコピー解除')
        _mad_q = getattr(st, '_w06_madison_eot_revives', None)
        if _mad_q:
            _mad_rem = []
            for gturn, pid, uid in list(_mad_q):
                if gturn == st.global_turn:
                    p_m = st.players[pid]
                    c_m = next((x for x in p_m.graveyard if x.uid == uid), None)
                    if c_m is not None:
                        p_m.graveyard.remove(c_m)
                        self._enter_battle_zone(p_m, c_m, from_zone='GRAVE', tapped=False, paid_mana=False)
                else:
                    _mad_rem.append((gturn, pid, uid))
            setattr(st, '_w06_madison_eot_revives', _mad_rem)
        _hemo_d = getattr(st, '_w08_hemogro_eot', None)
        if _hemo_d:
            for uid in list(_hemo_d.keys()):
                rec = _hemo_d.get(uid)
                if rec and rec[1] == st.global_turn:
                    _hemo_d.pop(uid, None)
                    p_h = st.players[rec[0]]
                    c_h = next((x for x in p_h.graveyard if x.uid == uid), None)
                    if c_h is not None:
                        p_h.graveyard.remove(c_h)
                        self._enter_battle_zone(p_h, c_h, from_zone='GRAVE', tapped=False, paid_mana=False)
        _dj_map = getattr(st, '_w09_dramatic_joe_map', None)
        if _dj_map:
            for s_dj in list(cur.battle_zone):
                if s_dj.entered_global_turn != st.global_turn:
                    continue
                used_dj = getattr(s_dj, '_w09_dramatic_joe_used', None)
                if used_dj is False:
                    _dj_map.pop(s_dj.top_card.uid, None)
                    continue
                if used_dj is None:
                    rec_dj = _dj_map.get(s_dj.top_card.uid)
                    if rec_dj is None or rec_dj[0] != st.global_turn:
                        continue
                _dj_map.pop(s_dj.top_card.uid, None)
                if getattr(s_dj, '_w09_joe_used', False):
                    continue
                setattr(s_dj, '_w09_joe_used', True)
                if s_dj in cur.battle_zone:
                    self._remove_specific_opp_element(cur, cur, s_dj, 'deck_bottom', f'ドラマチック息子付与J・O・E2:{s_dj.top_card.name}', is_targeted=False)
                    if cur.deck:
                        self._draw(cur, 1)
        for p in st.players:
            if p.return_to_deck_bottom_eot_ids:
                for iid in list(p.return_to_deck_bottom_eot_ids):
                    stk = p.find_stack(iid)
                    if stk is not None and stk in p.battle_zone:
                        if self._has_leave_immunity(p, stk, by_opponent=False):
                            st.event_log.append(f'  -> コハク耐性: 《{stk.top_card.name}》は山札の下に戻らない')
                            continue
                        if stk.top_card.card_def.is_g_neo and stk.is_evolution:
                            for c in stk.under_cards:
                                c.tapped = False
                                p.deck.append(c)
                            stk.under_cards.clear()
                            st.event_log.append(f'  -> G-NEO耐性: 《{stk.top_card.name}》は場にとどまり下カードが山札の下へ')
                            continue
                        self._restore_copied_card(stk)
                        p.battle_zone.remove(stk)
                        p.cannot_leave_until.pop(stk.instance_id, None)
                        for c in stk.all_cards():
                            c.tapped = False
                            p.deck.append(c)
                        st.event_log.append(f'  -> ターン終了時: 《{stk.top_card.name}》を山札の下へ')
                p.return_to_deck_bottom_eot_ids.clear()
            for s in list(p.battle_zone):
                eot_m = getattr(s, 'w03_eot_mana_turn', -1)
                if eot_m is not None and 0 <= eot_m <= st.global_turn:
                    s.w03_eot_mana_turn = -1
                    if self._has_leave_immunity(p, s):
                        st.event_log.append(f'  -> 離れない耐性: 《{s.top_card.name}》はターン終了時マナ送りを回避')
                        continue
                    if s.top_card.card_def.is_g_neo and s.is_evolution:
                        moved_u = list(s.under_cards)
                        s.under_cards.clear()
                        for uc in moved_u:
                            self._put_to_mana(p, uc)
                        st.event_log.append(f'  -> G-NEO耐性: 《{s.top_card.name}》は場にとどまり下カードがマナへ')
                        continue
                    self._restore_copied_card(s)
                    if s in p.battle_zone:
                        p.battle_zone.remove(s)
                        p.cannot_leave_until.pop(s.instance_id, None)
                        for c in s.all_cards():
                            self._put_to_mana(p, c)
                        st.event_log.append(f'  -> ターン終了時: 《{s.top_card.name}》をマナゾーンへ')
            for s in list(p.battle_zone):
                eot_d = getattr(s, 'w03_eot_destroy_turn', -1)
                if eot_d is not None and 0 <= eot_d <= st.global_turn:
                    s.w03_eot_destroy_turn = -1
                    self.state.event_log.append(f'  -> ターン終了時破壊: 《{s.top_card.name}》')
                    self._destroy_stack(p, s, defer_triggers=True)
            for s in p.battle_zone:
                s.power_mod_turn = 0
                s.attacks_this_turn = 0
                s.can_attack_player_this_turn = False
                if getattr(s, 'extra_breakers_until_global_turn', -1) <= st.global_turn and s.extra_breakers_until_turn <= st.global_turn:
                    s.extra_breakers_value = 0
        prev_turn_plays = int(cur.creatures_played_this_turn) + int(cur.spells_cast_this_turn)
        cur.sa_granted_ids.clear()
        for p_reset in st.players:
            p_reset.creatures_played_this_turn = 0
            p_reset.non_creatures_played_this_turn = 0
            p_reset.spells_cast_this_turn = 0
            p_reset.broke_shield_this_turn = False
            p_reset.broke_shield_this_attack = False
            p_reset.shields_broken_this_turn = 0
            p_reset.turbo_rush_active = False
            p_reset.temp_summonable_uids.clear()
            p_reset.next_creature_cost_discount = 0
        st.creatures_entered_this_turn = 0
        st.elements_entered_this_turn = [0, 0]
        st.elements_destroyed_this_turn = 0
        st.ninja_strike_used_this_attack = False
        st.counterattack_used_this_turn = False
        st.final_revolution_used_this_turn = False
        st.pending_attack_end_untap = False
        st.post_triggers_continuation = None
        self._check_state_based_actions()
        if st.phase == 'GAME_OVER':
            return
        cur.prev_turn_plays = prev_turn_plays
        cur.prev_turn_charged_mana = bool(cur.this_turn_charged_mana)
        cur.prev_turn_attacked = bool(cur.this_turn_attacked)
        cur.this_turn_charged_mana = False
        cur.this_turn_attacked = False
        if getattr(cur, 'extra_turns_queued', 0) > 0:
            cur.extra_turns_queued -= 1
            st.event_log.append(f'  -> 追加ターン: {cur.name} が続けてターンを行う')
        else:
            st.turn_player = 1 - st.turn_player
        st.decision_player = st.turn_player
        st.global_turn += 1
        nxt = st.players[st.turn_player]
        nxt.turn_count += 1
        expired = [iid for iid, until in nxt.cannot_leave_until.items() if nxt.turn_count >= until]
        for iid in expired:
            nxt.cannot_leave_until.pop(iid, None)
        for c in nxt.mana_zone:
            if st.global_turn <= getattr(c, 'cannot_untap_until_global_turn', -1):
                continue
            c.tapped = False
        for s in list(nxt.battle_zone):
            if s.skip_next_untap_step:
                s.skip_next_untap_step = False
                if s.tapped:
                    st.event_log.append(f'  -> アンタップ不可: 《{s.top_card.name}》は次の相手のターンのはじめにアンタップしない')
                continue
            if st.global_turn <= s.cannot_untap_until_global_turn:
                if s.tapped:
                    st.event_log.append(f'  -> アンタップ不可: 《{s.top_card.name}》は次の相手のターンのはじめまでアンタップしない')
                continue
            self._set_stack_tapped(nxt, s, False)
        st.event_log.append(f'--- [Global Turn {st.global_turn}] {nxt.name} のターン ---')
        for s in list(nxt.battle_zone):
            if self._stack_has_dsl_trigger(nxt, s, 'ON_TURN_START'):
                self._enqueue_trigger(owner_id=nxt.player_id, trigger_type='ON_TURN_START', source_card=s.top_card, source_stack_id=s.instance_id)
        self._enqueue_face_up_g_castle_triggers(nxt, 'ON_TURN_START')
        for sh in list(nxt.shields):
            if sh.uid in nxt.face_up_shield_uids and get_compiled_spec(sh.card_def).galaxhield_cost is not None:
                self._enqueue_trigger(owner_id=nxt.player_id, trigger_type='GALAXHIELD_TURN_START', source_card=sh, source_stack_id=None, payload={'shield_uid': sh.uid})
        for mc in list(nxt.mana_zone):
            if get_trigger_handler(mc.card_id, 'ON_TURN_START') is not None:
                self._enqueue_trigger(owner_id=nxt.player_id, trigger_type='ON_TURN_START', source_card=mc, source_stack_id=None)
        other_p = st.players[1 - nxt.player_id]
        for os in list(other_p.battle_zone):
            if not os.is_sealed and (self._stack_has_dsl_trigger(other_p, os, 'ON_OPP_TURN_START') or get_trigger_handler(os.top_card.card_id, 'ON_OPP_TURN_START') is not None):
                self._enqueue_trigger(owner_id=other_p.player_id, trigger_type='ON_OPP_TURN_START', source_card=os.top_card, source_stack_id=os.instance_id)
        if st.pending_triggers:
            st.phase = 'MANA_CHARGE'
            st.post_triggers_continuation = {'resume_stage': 'TURN_START_DRAW'}
            paused = self._drain_pending_triggers()
            if paused or st.phase == 'GAME_OVER':
                return
            st.post_triggers_continuation = None
        _zoro_d = getattr(st, '_w10_zoro_delayed', None)
        if _zoro_d and _zoro_d.get(nxt.player_id):
            _to_dep = list(_zoro_d[nxt.player_id])
            _zoro_d[nxt.player_id].clear()
            for _idx_z, _cz in enumerate(_to_dep):
                _, _opened_z = self._deploy_creature_with_neo_choice(nxt, _cz, from_zone='HYPERSPATIAL', log_prefix='ゾロ・ア・スタート遅延着地')
                if _opened_z and _idx_z + 1 < len(_to_dep):
                    _zoro_d[nxt.player_id].extend(_to_dep[_idx_z + 1:])
                    break
        self._draw(nxt, 1, from_draw_step=True)
        if st.phase not in ('GAME_OVER', 'EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            st.phase = 'MANA_CHARGE'
            if st.pending_triggers:
                self._drain_pending_triggers()

    def to_client_dto(self, viewer_player: int=0) -> dict[str, Any]:
        st = self.state

        def ser_player(p: PlayerZoneState, hide_private: bool) -> dict[str, Any]:
            return {'player_id': p.player_id, 'name': p.name, 'deck_id': p.deck_id, 'deck_count': len(p.deck), 'shield_count': len(p.shields), 'hand_count': len(p.hand), 'hand': [] if hide_private else [self._serialize_card(c, slot=i) for i, c in enumerate(p.hand)], 'mana_zone': [self._serialize_card(c, include_tapped=True, face_down=p.is_mana_face_down(c)) for c in p.mana_zone], 'battle_zone': [self._serialize_stack(s, slot=j, owner=p) for j, s in enumerate(p.battle_zone)], 'graveyard': [self._serialize_card(c, include_tapped=True, force_untapped=True) for c in p.graveyard], 'graveyard_count': len(p.graveyard), 'abyss_count': len(p.abyss_zone), 'face_up_shield_uids': list(p.face_up_shield_uids), 'face_down_mana_uids': list(p.face_down_mana_uids), 'darkness_civil_count': p.darkness_civil_count(), 'mana_civs': format_civs(p.mana_civs(), True), 'untapped_mana': p.untapped_mana_count(), 'total_mana': len(p.mana_zone)}
        return {'global_turn': st.global_turn, 'turn_player': st.turn_player, 'decision_player': st.decision_player, 'phase': st.phase, 'winner': st.winner, 'win_reason': st.win_reason, 'pending_choice': self._serialize_pending_choice(viewer_player), 'human': ser_player(st.players[viewer_player], hide_private=False), 'ai': ser_player(st.players[1 - viewer_player], hide_private=True), 'legal_actions': self.get_legal_actions() if st.decision_player == viewer_player else [], 'event_log': st.event_log[-30:]}
