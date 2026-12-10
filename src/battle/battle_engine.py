from __future__ import annotations
import random
from pathlib import Path
from typing import Any
from src.battle.battle_state import BattleState, PendingChoice, PlayerZoneState, TriggerEvent
from src.battle.effect_executor import execute_triggered_effects, get_compiled_spec, resolve_dsl_effect_choice
from src.engine.cost_solver import ManaProfileTable, can_pay_cost, get_valid_next_taps
from src.engine.models import CIV_LABEL_SHORT, CIV_ORDER, CardDef, CardInstance, CardType, Civ, ElementStack, civ_count, format_civs
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, MAX_BZ_SLOTS
_HANDCRAFTED_ON_ATTACK_IDS: frozenset[str] = frozenset({'golgy_oger', 'ja_red', 'jado_redzone', 'genesis_golphan'})
_HANDCRAFTED_ON_ATTACK_END_IDS: frozenset[str] = frozenset({'dias_z'})
_HANDCRAFTED_ON_DESTROY_IDS: frozenset[str] = frozenset({'top_gija', 'time_changer'})
_HANDCRAFTED_ON_TURN_END_IDS: frozenset[str] = frozenset({'time_changer'})
_HANDCRAFTED_ON_OPP_TURN_END_IDS: frozenset[str] = frozenset({'pp_p'})

def _civ_codes(civs: Civ) -> list[str]:
    return [CIV_LABEL_SHORT[c] for c in CIV_ORDER if civs & c]

class BattleEngine:

    def __init__(self, human_deck_id: str='deari_ddd_v1', ai_deck_id: str='golgy_oger_v1', seed: int=42, *, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH) -> None:
        self.state = BattleState.create(human_deck_id=human_deck_id, ai_deck_id=ai_deck_id, seed=seed, cards_path=cards_path, decks_path=decks_path)

    @classmethod
    def from_card_defs(cls, p0_deck: list[CardDef], p1_deck: list[CardDef], *, seed: int=42, p0_name: str='あなた (先攻)', p1_name: str='AI (後攻)', p0_deck_id: str='custom_2block_p0', p1_deck_id: str='custom_2block_p1') -> BattleEngine:
        players: list[PlayerZoneState] = []
        for pid, (label, deck_id, deck_defs) in enumerate([(p0_name, p0_deck_id, p0_deck), (p1_name, p1_deck_id, p1_deck)]):
            rng = random.Random(seed + pid * 10007)
            instances = [CardInstance(uid=pid * 100 + i, card_def=cd) for i, cd in enumerate(deck_defs)]
            rng.shuffle(instances)
            players.append(PlayerZoneState(player_id=pid, name=label, deck_id=deck_id, mana_table=ManaProfileTable.from_deck_defs(deck_defs), shields=instances[:5], hand=instances[5:10], deck=instances[10:], turn_count=1 if pid == 0 else 0))
        inst = cls.__new__(cls)
        inst.state = BattleState(players=players, turn_player=0, decision_player=0, global_turn=1, phase='MANA_CHARGE', seed=seed)
        inst.state.event_log.append(f'[Turn 1] 対戦開始 ({p0_deck_id} vs {p1_deck_id} / Seed={seed})')
        return inst

    @staticmethod
    def _stack_has_blocker(s: ElementStack) -> bool:
        if s.is_sealed:
            return False
        return s.has_blocker() or get_compiled_spec(s.top_card.card_def).blocker

    @staticmethod
    def _stack_breakers(s: ElementStack, global_turn: int=0, owner_turn: int=0) -> int:
        if s.is_sealed:
            return 0
        spec = get_compiled_spec(s.top_card.card_def)
        if owner_turn > 0 and s.is_hyper_active(owner_turn) and (spec.hyper_breakers > 0):
            base = spec.hyper_breakers
        elif spec.world_breaker:
            return 99
        else:
            base = s.top_card.card_def.breakers if s.top_card.card_def.breakers > 0 else max(1, spec.breakers)
        if global_turn > 0 and s.extra_breakers_until_turn >= global_turn:
            base = max(base, s.extra_breakers_value)
        if spec.powered_breaker or (global_turn > 0 and s.powered_breaker_until_turn >= global_turn):
            base = max(base, 1 + max(0, s.effective_power() // 6000))
        return max(1, base)

    @staticmethod
    def _stack_has_slayer(s: ElementStack) -> bool:
        if s.is_sealed:
            return False
        if 'ssx_slayer' in s.effective_super_soul_x():
            return True
        return 'スレイヤー' in s.top_card.card_def.text or get_compiled_spec(s.top_card.card_def).slayer

    def _stack_effective_power(self, owner: PlayerZoneState, s: ElementStack) -> int:
        if s.is_sealed:
            return 0
        if s.is_hyper_active(owner.turn_count) and s.top_card.card_def.hyper_power is not None:
            return max(0, s.top_card.card_def.hyper_power + s.power_mod_turn)
        return s.effective_power()

    def _player_ignores_cannot_attack(self, player: PlayerZoneState) -> bool:
        for s in player.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            if s.top_card.card_id == 'jado_redzone' or get_compiled_spec(s.top_card.card_def).ignore_cannot_attack:
                return True
        return False

    def _stack_has_crossed_sa(self, player: PlayerZoneState, s: ElementStack) -> bool:
        for g in player.battle_zone:
            if g.is_cross_gear and (not g.is_sealed) and (g.crossed_to_id == s.instance_id):
                if get_compiled_spec(g.top_card.card_def).cross_gear_grant_sa:
                    return True
        return False

    def _can_stack_attack_normal(self, player: PlayerZoneState, s: ElementStack) -> bool:
        st = self.state
        if st.global_turn <= 1 or not s.is_creature or s.is_sealed or s.tapped:
            return False
        ignore_ca = self._player_ignores_cannot_attack(player)
        if not ignore_ca and st.global_turn <= max(s.cannot_attack_until_global_turn, s.freeze_until_global_turn):
            return False
        spec = get_compiled_spec(s.top_card.card_def)
        has_ssx_sa = 'ssx_speed_attacker' in s.effective_super_soul_x()
        return s.can_attack(player.turn_count, allow_first_turn_attack=True, global_turn=st.global_turn, ignore_cannot_attack=ignore_ca) or s.instance_id in player.sa_granted_ids or spec.speed_attacker or has_ssx_sa or self._stack_has_crossed_sa(player, s)

    def _can_player_play_creature(self, player: PlayerZoneState) -> bool:
        opp = self.state.players[1 - player.player_id]
        limit: int | None = None
        for s in opp.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if s.top_card.card_id == 'one_on_fairy' or sp.opp_max_creatures_per_turn == 1:
                if s.is_evolution:
                    limit = 1 if limit is None else min(limit, 1)
            elif sp.opp_max_creatures_per_turn is not None:
                limit = sp.opp_max_creatures_per_turn if limit is None else min(limit, sp.opp_max_creatures_per_turn)
        if limit is None:
            return True
        return player.creatures_played_this_turn < limit

    def _can_player_cast_spell(self, player: PlayerZoneState) -> bool:
        opp = self.state.players[1 - player.player_id]
        limit: int | None = None
        for s in opp.battle_zone:
            if not s.is_creature or s.is_sealed:
                continue
            sp = get_compiled_spec(s.top_card.card_def)
            if s.top_card.card_id == 'one_on_fairy' or sp.opp_max_spells_per_turn == 1:
                limit = 1 if limit is None else min(limit, 1)
            elif sp.opp_max_spells_per_turn is not None:
                limit = sp.opp_max_spells_per_turn if limit is None else min(limit, sp.opp_max_spells_per_turn)
        if limit is None:
            return True
        return player.spells_cast_this_turn < limit

    def _has_non_attack_loss_protection(self, player: PlayerZoneState) -> bool:
        for s in player.battle_zone:
            if s.is_sealed:
                continue
            if s.top_card.card_id == 'valhalla_jewel' or get_compiled_spec(s.top_card.card_def).opp_cant_win:
                return True
        return False

    def _try_lose_replacement(self, loser: PlayerZoneState, *, by_creature_attack: bool=False) -> bool:
        if not by_creature_attack and self._has_non_attack_loss_protection(loser):
            self.state.event_log.append(f'  -> ヴァルハラ効果: {loser.name} はクリーチャーの攻撃以外では敗北しない')
            return True
        smax_stacks = [s for s in list(loser.battle_zone) if s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).s_max_evolution]
        if smax_stacks:
            target = smax_stacks[0]
            loser.battle_zone.remove(target)
            loser.cannot_leave_until.pop(target.instance_id, None)
            loser.graveyard.extend(target.all_cards())
            self.state.event_log.append(f'  -> S-MAX進化敗北置換: 《{target.top_card.name}》を破壊して敗北を回避')
            return True
        for i, c in enumerate(loser.hand):
            if get_compiled_spec(c.card_def).s_max_evolution:
                loser.hand.pop(i)
                c.tapped = False
                loser.graveyard.append(c)
                self.state.event_log.append(f'  -> S-MAX進化敗北置換: 手札の《{c.name}》を捨てて敗北を回避')
                return True
        return False

    def _add_seals(self, owner: PlayerZoneState, stack: ElementStack, count: int, *, reason: str='') -> int:
        added = 0
        for _ in range(max(0, count)):
            if not owner.deck:
                break
            c = owner.deck.pop(0)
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
            if s.seals and s.top_card.card_def.civs & cmd_civs:
                removed = s.seals.pop()
                removed.tapped = False
                owner.graveyard.append(removed)
                self.state.event_log.append(f'  -> 封印解除(CR 703.4j): 《{s.top_card.name}》の封印を1つ墓地へ（残封印:{len(s.seals)}）')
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
        for s in owner.battle_zone:
            if s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).z_rush:
                if s.hyper_mode_until_turn < owner.turn_count + 1:
                    s.hyper_mode_until_turn = owner.turn_count + 1
                    self.state.event_log.append(f'  -> Zラッシュ解放: 《{s.top_card.name}》がハイパーモード化')

    def _pop_shield_card(self, owner: PlayerZoneState, index: int=0, *, to_hand: bool=True, allow_st: bool=False) -> CardInstance | None:
        if not owner.shields or index < 0 or index >= len(owner.shields):
            return None
        card = owner.shields.pop(index)
        is_face_up_castle = card.uid in owner.face_up_shield_uids and card.card_def.card_type == CardType.CASTLE
        owner.face_up_shield_uids.discard(card.uid)
        self._unlock_z_rush_on_shield_leave(owner)
        opp = self.state.players[1 - owner.player_id]
        rz_z_count = sum((1 for s in opp.battle_zone if not s.is_sealed and s.top_card.card_id == 'atsuki_redzone_z'))
        if rz_z_count > 0:
            draw_n = min(rz_z_count, max(0, len(opp.deck) - 1))
            if draw_n > 0:
                self._draw(opp, draw_n)
                self.state.event_log.append(f'  -> 熱き邪道 レッドゾーンZ効果: {draw_n}枚ドロー')
        if to_hand:
            card.tapped = False
            if is_face_up_castle:
                owner.graveyard.append(card)
                self.state.event_log.append(f'  -> G城離脱(QA 48486): 表向きの《{card.name}》は手札ではなく墓地へ')
            else:
                owner.hand.append(card)
        return card

    @staticmethod
    def _serialize_card(c: CardInstance, *, slot: int | None=None, include_tapped: bool=False, force_untapped: bool=False) -> dict[str, Any]:
        dto: dict[str, Any] = {}
        if slot is not None:
            dto['slot'] = slot
        dto.update({'name': c.name, 'cost': c.card_def.cost, 'power': c.card_def.power, 'breakers': c.card_def.breakers, 'card_type': c.card_def.card_type.value, 'civ_codes': _civ_codes(c.card_def.civs)})
        if include_tapped:
            tapped = False if force_untapped else c.tapped
            dto['tapped'] = tapped
            dto['orientation'] = 'TAPPED' if tapped else 'UNTAPPED'
        dto['text'] = c.card_def.text
        return dto

    def _serialize_stack(self, s: ElementStack, *, slot: int | None=None) -> dict[str, Any]:
        dto: dict[str, Any] = {}
        if slot is not None:
            dto['slot'] = slot
        dto.update({'instance_id': s.instance_id, 'name': s.top_card.name, 'cost': s.top_card.card_def.cost, 'power': s.effective_power(), 'breakers': BattleEngine._stack_breakers(s, self.state.global_turn), 'card_type': s.top_card.card_def.card_type.value, 'civ_codes': _civ_codes(s.top_card.card_def.civs), 'tapped': s.tapped, 'orientation': 'TAPPED' if s.tapped else 'UNTAPPED', 'is_evolution': s.is_evolution, 'total_cards': s.total_cards, 'under_cards': [u.name for u in s.under_cards], 'has_blocker': BattleEngine._stack_has_blocker(s), 'seals_count': len(s.seals), 'is_sealed': s.is_sealed, 'is_cross_gear': s.is_cross_gear, 'is_castle': s.is_castle, 'is_field': s.is_field, 'crossed_to_id': s.crossed_to_id, 'is_hyper_active': s.is_hyper_active(self.state.global_turn), 'text': s.top_card.card_def.text})
        return dto

    def _build_pending_choice_candidates(self, pc: PendingChoice) -> list[dict[str, Any]]:
        st = self.state
        opp = st.players[1 - st.decision_player]
        opp_stack_by_id = {s.instance_id: (j, s) for j, s in enumerate(opp.battle_zone)}
        items: list[dict[str, Any]] = []
        for idx, card in enumerate(pc.candidates):
            tid = pc.target_instance_ids[idx] if idx < len(pc.target_instance_ids) else None
            label = pc.candidate_labels[idx] if idx < len(pc.candidate_labels) else f'[選択] {card.name}'
            if pc.choice_kind == 'TARGET_CREATURE' and tid is not None and (tid in opp_stack_by_id):
                slot_idx, stack = opp_stack_by_id[tid]
                card_dto = self._serialize_stack(stack, slot=slot_idx)
            else:
                card_dto = self._serialize_card(card, slot=idx)
            items.append({'action': f'CHOOSE:{idx}', 'label': label, 'target_instance_id': tid, 'card': card_dto})
        return items

    def _serialize_pending_choice(self, viewer_player: int) -> dict[str, Any] | None:
        st = self.state
        pc = st.pending_choice
        if st.phase != 'EFFECT_CHOICE' or pc is None or st.decision_player != viewer_player:
            return None
        return {'choice_kind': pc.choice_kind, 'source_card_name': pc.source_card_name, 'prompt': pc.prompt, 'candidates': self._build_pending_choice_candidates(pc), 'allow_pass': pc.allow_pass}

    def _compute_cost(self, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None) -> tuple[int, Civ]:
        cd = card.card_def
        cost = cd.cost
        req_civs = cd.civs
        if cd.card_type == CardType.TAMASEED:
            cost = max(1, cost - player.drache_tamaseed_discount())
        if cd.is_neo_creature():
            cost = max(1, cost - player.neo_cost_reduction())
        if cd.card_id == 'hydro_bismarck' and evo_target is not None:
            cost = max(1, cost - 3)
        if cd.card_id == 'golgy_oger' and evo_target is not None:
            cost = max(2, cost - 2 * evo_target.total_cards)
        if cd.card_id == 'akane_asagi_kohaku':
            lwn = Civ.LIGHT | Civ.WATER | Civ.NATURE
            if player.mana_civs() & lwn == lwn:
                cost = 2
                req_civs = Civ.NONE
        if req_civs != Civ.NONE:
            cost = max(cost, civ_count(req_civs))
        return (cost, req_civs)

    def _auto_pay_mana(self, player: PlayerZoneState, cost: int, req_civs: Civ) -> None:
        tapped_masks: list[int] = []
        rem = cost
        while rem > 0:
            valid = get_valid_next_taps(player.mana_zone, player.mana_table, tapped_masks, rem, req_civs)
            if not valid:
                raise RuntimeError('Failed to auto-pay mana despite can_pay_cost check')
            p_idx = valid[0]
            for c in player.mana_zone:
                if not c.tapped and player.mana_table.index_of(c) == p_idx:
                    c.tapped = True
                    tapped_masks.append(player.mana_table.civ_mask_of(p_idx))
                    rem -= 1
                    break

    def get_legal_actions(self) -> list[dict[str, Any]]:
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
                allowed_by_lock = can_cast_spell if is_spell else can_play_creature if is_creature else True
                if allowed_by_lock and (is_spell or is_castle or len(me.battle_zone) < MAX_BZ_SLOTS):
                    cost, civs = self._compute_cost(me, c, None)
                    if can_pay_cost(me.mana_zone, me.mana_table, cost, civs):
                        actions.append({'action': f'PLAY:{i}:NONE', 'kind': 'PLAY_CARD', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[プレイ] {c.name}（コスト{cost}）'})
                if cd.spell_side_cost is not None and can_cast_spell:
                    sp_cost = cd.spell_side_cost
                    sp_civs = cd.spell_side_civs
                    if can_pay_cost(me.mana_zone, me.mana_table, sp_cost, sp_civs):
                        actions.append({'action': f'PLAY_SPELL:{i}', 'kind': 'PLAY_SPELL', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': None, 'target_kind': None, 'target_instance_id': None, 'label': f'[呪文側] {cd.spell_side_name or c.name}（コスト{sp_cost}）'})
                if cd.is_neo_creature() and can_play_creature:
                    for s in me.battle_zone:
                        if not s.is_sealed and s.can_be_evolved_on(cd):
                            cost, civs = self._compute_cost(me, c, s)
                            if can_pay_cost(me.mana_zone, me.mana_table, cost, civs):
                                actions.append({'action': f'PLAY:{i}:{s.instance_id}', 'kind': 'PLAY_CARD', 'index': i, 'source_index': i, 'source_instance_id': None, 'evolve_target_id': s.instance_id, 'target_kind': 'MY_CREATURE', 'target_instance_id': s.instance_id, 'label': f'[進化] {c.name} → {s.top_card.name}の上（コスト{cost}）'})
            for gi, gear in enumerate(me.battle_zone):
                if gear.is_cross_gear and (not gear.is_sealed):
                    g_cost = gear.top_card.card_def.cost
                    g_civs = gear.top_card.card_def.civs
                    if can_pay_cost(me.mana_zone, me.mana_table, g_cost, g_civs):
                        for tgt in me.battle_zone:
                            if tgt.is_creature and (not tgt.is_sealed) and (gear.crossed_to_id != tgt.instance_id):
                                actions.append({'action': f'CROSS:{gi}:{tgt.instance_id}', 'kind': 'CROSS', 'index': gi, 'target_instance_id': tgt.instance_id, 'evolve_target_id': tgt.instance_id, 'label': f'[クロス] {gear.top_card.name} → {tgt.top_card.name}（コスト{g_cost}）'})
            for hi, hstack in enumerate(me.battle_zone):
                if hstack.is_creature and (not hstack.is_sealed) and (not hstack.is_hyper_active(me.turn_count)):
                    h_spec = get_compiled_spec(hstack.top_card.card_def)
                    if h_spec.hyper_mode and (not h_spec.z_rush):
                        for tap_s in me.battle_zone:
                            if tap_s is not hstack and tap_s.is_creature and (not tap_s.is_sealed) and (not tap_s.tapped):
                                actions.append({'action': f'HYPER:{hi}:{tap_s.instance_id}', 'kind': 'HYPER', 'index': hi, 'target_instance_id': tap_s.instance_id, 'evolve_target_id': tap_s.instance_id, 'label': f'[ハイパー化] {hstack.top_card.name}（{tap_s.top_card.name}をタップ）'})
        elif st.phase == 'ATTACK_DECLARE':
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ターン終了'})
            opp = st.players[1 - st.decision_player]
            ignore_ca = self._player_ignores_cannot_attack(me)
            for j, s in enumerate(me.battle_zone):
                if not s.is_creature or s.is_sealed or s.tapped:
                    continue
                if not ignore_ca and st.global_turn <= max(s.cannot_attack_until_global_turn, s.freeze_until_global_turn):
                    continue
                spec = get_compiled_spec(s.top_card.card_def)
                can_atk_normal = self._can_stack_attack_normal(me, s)
                is_mf_enter_turn = st.global_turn > 1 and (s.top_card.card_def.has_mf or spec.mach_fighter) and (s.entered_turn == me.turn_count)
                if can_atk_normal and (not spec.cant_attack_players):
                    actions.append({'action': f'ATTACK:{j}', 'kind': 'ATTACK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'evolve_target_id': None, 'target_id': None, 'target_kind': 'OPPONENT_PLAYER', 'target_instance_id': None, 'label': f'[プレイヤー攻撃] {s.top_card.name}（打点:{self._stack_breakers(s, st.global_turn, me.turn_count)} / 枚数:{s.total_cards}）'})
                if can_atk_normal or is_mf_enter_turn:
                    for opp_s in opp.battle_zone:
                        if not opp_s.is_creature or opp_s.is_sealed:
                            continue
                        if not ignore_ca and opp_s.has_just_diver(st.global_turn):
                            continue
                        if opp_s.tapped or is_mf_enter_turn:
                            mf_tag = ' [MF]' if is_mf_enter_turn and (not opp_s.tapped) else ''
                            actions.append({'action': f'ATTACK:{j}:CREATURE:{opp_s.instance_id}', 'kind': 'ATTACK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'evolve_target_id': None, 'target_id': opp_s.instance_id, 'target_kind': 'OPPONENT_CREATURE', 'target_instance_id': opp_s.instance_id, 'label': f'[クリーチャー攻撃{mf_tag}] {s.top_card.name}(P:{s.effective_power()}) → {opp_s.top_card.name}(P:{opp_s.effective_power()})'})
        elif st.phase == 'BLOCK_DECLARE':
            actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ブロックしない'})
            for j, s in enumerate(me.battle_zone):
                if s.is_creature and (not s.is_sealed) and (not s.tapped) and (st.global_turn > s.freeze_until_global_turn):
                    if self._stack_has_blocker(s):
                        actions.append({'action': f'BLOCK:{j}', 'kind': 'BLOCK', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'target_kind': None, 'target_instance_id': None, 'label': f'[ブロック] {s.top_card.name}（P:{self._stack_effective_power(me, s)}）'})
                    if st.pending_attack_target_id is not None and s.instance_id != st.pending_attack_target_id and get_compiled_spec(s.top_card.card_def).guardman:
                        actions.append({'action': f'GUARDMAN:{j}', 'kind': 'GUARDMAN', 'index': j, 'source_index': j, 'source_instance_id': s.instance_id, 'target_kind': None, 'target_instance_id': None, 'label': f'[ガードマン] {s.top_card.name}（P:{self._stack_effective_power(me, s)}）'})
        elif st.phase == 'RESOLVE_CHOICE':
            if st.pending_effect == 'ROYAL_BEAR5_MANA':
                actions.append({'action': 'PASS', 'kind': 'PASS', 'label': 'ROYAL-減亜5: マナに置かない'})
                for i, c in enumerate(me.hand):
                    neo_note = '（NEO→1ドロー）' if c.card_def.is_neo_creature() else ''
                    actions.append({'action': f'CHOICE:{i}', 'kind': 'RESOLVE_CHOICE', 'index': i, 'label': f'[減亜5効果] {c.name} をタップしてマナへ{neo_note}'})
            elif st.pending_effect == 'YAMATA_SNAKE_ATTACK':
                opp = st.players[1 - me.player_id]
                if opp.hand:
                    actions.append({'action': 'CHOICE:YAMATA_HANDES', 'kind': 'RESOLVE_CHOICE', 'index': 0, 'label': f'[八叉ノ蛇神] 相手の手札を1枚ランダムハンデス（相手手札:{len(opp.hand)}）'})
                if opp.shields:
                    actions.append({'action': 'CHOICE:YAMATA_BREAK', 'kind': 'RESOLVE_CHOICE', 'index': 1, 'label': f'[八叉ノ蛇神] 相手のシールドを1枚ブレイク（残盾:{len(opp.shields)}）'})
                if not actions:
                    actions.append({'action': 'PASS', 'kind': 'PASS', 'label': '[八叉ノ蛇神] 対象なし（続行）'})
        elif st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
            pc = st.pending_choice
            cands = self._build_pending_choice_candidates(pc)
            is_target = pc.choice_kind == 'TARGET_CREATURE'
            for idx, cand in enumerate(cands):
                act_entry: dict[str, Any] = {'action': cand['action'], 'kind': 'TARGET_EFFECT' if is_target else 'CHOOSE_CARD', 'index': idx, 'label': cand['label'], 'target_instance_id': cand['target_instance_id'], 'card': cand['card']}
                if is_target:
                    act_entry['target_kind'] = 'OPPONENT_CREATURE'
                actions.append(act_entry)
            if pc.allow_pass or not cands:
                actions.append({'action': 'PASS', 'kind': 'PASS', 'label': pc.pass_label})
        return actions

    def step(self, action_key: str) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        legal = {a['action']: a for a in self.get_legal_actions()}
        if action_key not in legal:
            raise ValueError(f"Illegal action '{action_key}' in phase {st.phase}")
        act = legal[action_key]
        me = st.players[st.decision_player]
        if st.phase == 'MANA_CHARGE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] マナチャージしない')
            else:
                card = me.hand.pop(act['index'])
                opp = st.players[1 - me.player_id]
                opp_has_gotsunma = any((s.top_card.card_id == 'gotsunma_danma' for s in opp.battle_zone))
                card.tapped = card.card_def.is_multicolor() or opp_has_gotsunma
                me.mana_zone.append(card)
                tap_note = '（ゴツンマ効果でタップイン）' if opp_has_gotsunma and (not card.card_def.is_multicolor()) else ''
                st.event_log.append(f'[{me.name}] マナチャージ: {card.name}{tap_note}')
            st.phase = 'MAIN'
        elif st.phase == 'MAIN':
            if act['kind'] == 'PASS':
                if st.global_turn == 1:
                    self._end_turn()
                else:
                    st.phase = 'ATTACK_DECLARE'
                return
            if act['kind'] == 'PLAY_SPELL':
                self._resolve_play_spell_side(me, act['index'])
                return
            if act['kind'] == 'CROSS':
                gear = me.battle_zone[act['index']]
                tgt = me.find_stack(act['target_instance_id'])
                if tgt is not None:
                    self._auto_pay_mana(me, gear.top_card.card_def.cost, gear.top_card.card_def.civs)
                    gear.crossed_to_id = tgt.instance_id
                    st.event_log.append(f'[{me.name}] クロス: 《{gear.top_card.name}》 → 《{tgt.top_card.name}》')
                return
            if act['kind'] == 'HYPER':
                hstack = me.battle_zone[act['index']]
                tap_s = me.find_stack(act['target_instance_id'])
                if tap_s is not None:
                    self._set_stack_tapped(me, tap_s, True)
                    hstack.hyper_mode_until_turn = me.turn_count + 1
                    st.event_log.append(f'[{me.name}] ハイパー化: 《{hstack.top_card.name}》（《{tap_s.top_card.name}》をタップ）')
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
        for _ in range(16):
            changed = False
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
                    if s.is_field:
                        all_fields.append((p, s))
            if len(all_fields) >= 2:
                for p, old_f in all_fields[:-1]:
                    if old_f in p.battle_zone:
                        p.battle_zone.remove(old_f)
                        p.graveyard.extend(old_f.all_cards())
                        st.event_log.append(f'  -> 状況起因処理(D2フィールド): 《{old_f.top_card.name}》を墓地へ')
                        changed = True
            for p in st.players:
                zero_stacks = [s for s in list(p.battle_zone) if s.is_creature and (not s.is_sealed) and (s.raw_power() <= 0) and ((p.player_id, s.instance_id) not in skipped_ids)]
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

    def _enter_battle_zone(self, owner: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None=None, *, tapped: bool=False, from_ninja_strike: bool=False) -> ElementStack:
        st = self.state
        if evo_target is not None:
            evo_target.evolve_with(card)
            stack = evo_target
        else:
            stack = ElementStack(instance_id=owner.next_instance_id, top_card=card, entered_turn=owner.turn_count, tapped=tapped)
            owner.next_instance_id += 1
            owner.battle_zone.append(stack)
        st.elements_entered_this_turn[owner.player_id] += 1
        if stack.is_creature:
            st.creatures_entered_this_turn += 1
            owner.creatures_played_this_turn += 1
        self._check_unseal_on_command(owner, card)
        if stack.is_creature:
            opp = st.players[1 - owner.player_id]
            for gear in owner.battle_zone:
                if gear.is_cross_gear and (not gear.is_sealed) and get_compiled_spec(gear.top_card.card_def).cross_gear_free_cross_on_etb:
                    gear.crossed_to_id = stack.instance_id
                    st.event_log.append(f'  -> {gear.top_card.name}効果: 《{card.name}》に無料クロス')
                    untapped_opp = [os for os in opp.battle_zone if os.is_creature and (not os.is_sealed) and (not os.tapped)]
                    if untapped_opp:
                        self._set_stack_tapped(opp, untapped_opp[0], True)
                        st.event_log.append(f'  -> {gear.top_card.name}効果: 相手の《{untapped_opp[0].top_card.name}》をタップ')
        if (spec_check := get_compiled_spec(card.card_def)):
            if spec_check.ex_life and owner.deck:
                ex_c = owner.deck.pop(0)
                ex_c.tapped = False
                owner.shields.append(ex_c)
                stack.ex_life_shield_uid = ex_c.uid
                st.event_log.append(f'  -> EXライフ: 《{card.name}》にシールドを1つ追加')
        spec = get_compiled_spec(card.card_def)
        if spec.just_diver:
            stack.just_diver_until_global_turn = st.global_turn + 1 if owner.player_id == st.turn_player else st.global_turn
            st.event_log.append(f'  -> ジャストダイバー: 《{card.name}》は次の自分ターンはじめまで選ばれず攻撃されない')
        if from_ninja_strike:
            owner.return_to_deck_bottom_eot_ids.append(stack.instance_id)
        if self._find_hand_trigger_candidates(owner):
            already_queued = any((t.owner_id == owner.player_id and t.trigger_type == 'HAND_TRIGGER' for t in st.pending_triggers))
            if not already_queued:
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='HAND_TRIGGER', source_card=card, source_stack_id=stack.instance_id)
        return stack

    def _enqueue_trigger(self, *, owner_id: int, trigger_type: str, source_card: CardInstance, source_stack_id: int | None=None, payload: dict[str, Any] | None=None) -> None:
        st = self.state
        st.pending_triggers.append(TriggerEvent(trigger_id=st.next_trigger_id, owner_id=owner_id, trigger_type=trigger_type, source_card=source_card, source_stack_id=source_stack_id, payload=dict(payload or {})))
        st.next_trigger_id += 1

    @staticmethod
    def _has_dsl_trigger(card_def: CardDef, trigger_type: str) -> bool:
        return any((a.trigger == trigger_type for a in get_compiled_spec(card_def).actions))

    def _set_stack_tapped(self, owner: PlayerZoneState, stack: ElementStack, tapped: bool) -> None:
        prev = stack.tapped
        stack.tapped = tapped
        if not prev and tapped:
            if self._has_dsl_trigger(stack.top_card.card_def, 'ON_TAP'):
                self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_TAP', source_card=stack.top_card, source_stack_id=stack.instance_id)
        elif prev and (not tapped):
            if self._has_dsl_trigger(stack.top_card.card_def, 'ON_UNTAP'):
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
        if cd.card_type != CardType.SPELL and len(owner.battle_zone) >= MAX_BZ_SLOTS:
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
            if not can_pay_cost(owner.mana_zone, owner.mana_table, eff_cost, req_civs):
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（マナコストを支払えないため手札にとどまる）')
                return
            self._auto_pay_mana(owner, eff_cost, req_civs)
        elif spec.ddd_alt_cost == 'GRAVE_13':
            if len(owner.graveyard) < 13:
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（墓地13枚未満のため不発）')
                return
            for _ in range(13):
                owner.deck.append(owner.graveyard.pop())
        elif spec.ddd_alt_cost and spec.ddd_alt_cost.startswith('DISCARD_'):
            req_n = int(spec.ddd_alt_cost.split('_')[1])
            disc_cands = [c for c in owner.hand if c is not chosen and (req_civs == Civ.NONE or c.card_def.civs & req_civs)]
            if len(disc_cands) < req_n:
                st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》（捨てる手札が不足しているため不発）')
                return
            for dc in disc_cands[:req_n]:
                owner.hand.remove(dc)
                owner.graveyard.append(dc)
        else:
            st.event_log.append(f'[{owner.name}] D・D・D不発: 《{chosen.name}》')
            return
        zone_list.remove(chosen)
        st.event_log.append(f'[{owner.name}] D・D・D解決: 《{chosen.name}》を実行')
        if cd.card_type == CardType.SPELL:
            owner.graveyard.append(chosen)
            self._apply_simple_card_effect(owner, chosen, None)
        else:
            new_stack = self._enter_battle_zone(owner, chosen, evo_target=None)
            self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id)

    def _resolve_rev_change_trigger(self, owner: PlayerZoneState, trig: TriggerEvent) -> None:
        st = self.state
        chosen = trig.source_card
        atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else trig.payload.get('attacker_id')
        attacker = owner.find_stack(int(atk_id)) if atk_id is not None else None
        if chosen not in owner.hand or attacker is None or attacker not in owner.battle_zone or self._has_leave_immunity(owner, attacker) or (chosen.card_def.is_dream and any((s is not attacker and s.top_card.card_id == chosen.card_id for s in owner.battle_zone))):
            st.event_log.append(f'[{owner.name}] 革命チェンジ不発: 《{chosen.name}》（入れ替え条件を満たさないため手札にとどまる）')
            return
        owner.hand.remove(chosen)
        owner.battle_zone.remove(attacker)
        owner.cannot_leave_until.pop(attacker.instance_id, None)
        for c in attacker.all_cards():
            c.tapped = False
            owner.hand.append(c)
        new_stack = self._enter_battle_zone(owner, chosen, evo_target=None, tapped=True)
        st.pending_attacker_id = new_stack.instance_id
        if st.post_triggers_continuation is not None and 'attacker_id' in st.post_triggers_continuation:
            st.post_triggers_continuation['attacker_id'] = new_stack.instance_id
        st.event_log.append(f'[{owner.name}] 革命チェンジ解決: 《{attacker.top_card.name}》を手札に戻し《{chosen.name}》が攻撃を引き継ぐ')
        spec = get_compiled_spec(chosen.card_def)
        allow_fr = False
        if spec.final_revolution and (not st.final_revolution_used_this_turn):
            st.final_revolution_used_this_turn = True
            allow_fr = True
        self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id, payload={'allow_final_revolution': allow_fr})

    def _resolve_on_attack_trigger(self, owner: PlayerZoneState, trig: TriggerEvent, ret_phase: str) -> None:
        st = self.state
        defender = st.players[1 - owner.player_id]
        stack = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
        cid = trig.source_card.card_id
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
                if gear.is_cross_gear and (not gear.is_sealed) and (gear.crossed_to_id == stack.instance_id):
                    if get_compiled_spec(gear.top_card.card_def).cross_gear_recross_on_attack:
                        others = [s for s in owner.battle_zone if s is not stack and s.is_creature and (not s.is_sealed)]
                        if others:
                            gear.crossed_to_id = others[0].instance_id
                            st.event_log.append(f'  -> クロスギア攻撃時能力: 《{gear.top_card.name}》を《{others[0].top_card.name}》に無料クロス')
        if cid == 'golgy_oger':
            if stack is not None and stack.total_cards >= 10:
                if not self._try_lose_replacement(defender, by_creature_attack=False):
                    st.winner = owner.player_id
                    st.win_reason = 'GOLGY_EXWIN'
                    st.phase = 'GAME_OVER'
                    st.event_log.append(f'★ [{owner.name}] ゴルギーオージャー10枚 EXWIN!')
            return
        if cid == 'ja_red':
            n = 4
            for c in owner.mana_zone:
                if n <= 0:
                    break
                if c.tapped:
                    c.tapped = False
                    n -= 1
            st.event_log.append('  -> ジャ・レッド攻撃時: マナ4枚アンタップ')
            return
        if cid == 'jado_redzone':
            self._destroy_opp_lowest_power(owner, defender, '轟く邪道 レッドゾーン(攻撃時)')
            return
        if cid == 'genesis_golphan':
            self._start_target_opp_creature_choice(defender, dest='shield', source_card_name=trig.source_card.name, reason='創世竜 ゴルファウンデーション(攻撃時)', allow_pass=True, return_phase=ret_phase)
            return
        execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, 'ON_ATTACK', source_stack=stack, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player)

    def _execute_single_trigger(self, trig: TriggerEvent, ret_phase: str) -> None:
        st = self.state
        owner = st.players[trig.owner_id]
        stack = owner.find_stack(trig.source_stack_id) if trig.source_stack_id is not None else None
        if trig.trigger_type == 'HAND_TRIGGER':
            hand_trigs = self._find_hand_trigger_candidates(owner)
            if hand_trigs:
                self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_HAND_TRIGGER', choice_kind='SELECT_CARD', source_card_name=hand_trigs[0].name, prompt='手札誘発: バトルゾーンに出すカードを選んでください（任意）', candidates=hand_trigs, target_instance_ids=[None] * len(hand_trigs), candidate_labels=[f'[手札誘発] {c.name}' for c in hand_trigs], allow_pass=True, pass_label='宣言しない', return_phase=ret_phase, meta={'interrupt_type': 'HAND_TRIGGER'}, owner_id=owner.player_id, return_decision_player=st.decision_player))
        elif trig.trigger_type == 'DDD_RESOLVE':
            self._resolve_ddd_trigger(owner, trig)
        elif trig.trigger_type == 'REV_CHANGE_RESOLVE':
            self._resolve_rev_change_trigger(owner, trig)
        elif trig.trigger_type == 'ON_ATTACK':
            self._resolve_on_attack_trigger(owner, trig, ret_phase)
        elif trig.trigger_type == 'ON_ATTACK_YAMATA':
            defender = st.players[1 - owner.player_id]
            if defender.hand or defender.shields:
                atk_id = st.pending_attacker_id if st.pending_attacker_id is not None else trig.payload.get('attacker_id', -1)
                st.pending_effect = 'YAMATA_SNAKE_ATTACK'
                st.pending_effect_ctx = {'attacker_id': int(atk_id), 'remaining_yamata': 0}
                if trig.payload.get('target_id') is not None:
                    st.pending_effect_ctx['target_id'] = trig.payload['target_id']
                st.return_phase = ret_phase
                st.phase = 'RESOLVE_CHOICE'
                st.event_log.append('  -> 堕チシ八叉ノ蛇神(攻撃時)解決: ハンデス or 1ブレイクを選択')
        elif trig.trigger_type == 'ON_PLAY':
            allow_fr = bool(trig.payload.get('allow_final_revolution', False))
            self._apply_simple_card_effect(owner, trig.source_card, stack, allow_final_revolution=allow_fr)
        elif trig.trigger_type == 'SPELL_RESOLVE':
            self._apply_simple_card_effect(owner, trig.source_card, None)
            if trig.source_card in st.resolving_zone:
                st.resolving_zone.remove(trig.source_card)
                trig.source_card.tapped = False
                dest = trig.payload.get('resolving_dest', 'GRAVE')
                if dest == 'DECK_BOTTOM':
                    owner.deck.append(trig.source_card)
                else:
                    owner.graveyard.append(trig.source_card)
        elif trig.trigger_type == 'ON_DESTROY':
            execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, 'ON_DESTROY', source_stack=None, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player)
        elif trig.trigger_type in ('ON_ATTACK_END', 'ON_TURN_START', 'ON_TURN_END', 'ON_OPP_TURN_END', 'ON_TAP', 'ON_UNTAP', 'ON_BLOCK', 'ON_BREAK', 'ON_OPP_ATTACK', 'ON_OPP_BLOCK'):
            execute_triggered_effects(self, owner.player_id, trig.source_card.card_def, trig.trigger_type, source_stack=stack, source_card=trig.source_card, return_phase=ret_phase, return_decision_player=st.decision_player)

    def _drain_pending_triggers(self, *, ap_only: bool=False) -> bool:
        st = self.state
        while st.pending_triggers and st.phase != 'GAME_OVER':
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

    def _open_effect_choice(self, pc: PendingChoice) -> None:
        st = self.state
        if len(pc.candidates) > 17:
            pc.candidates = pc.candidates[:17]
            if len(pc.target_instance_ids) > 17:
                pc.target_instance_ids = pc.target_instance_ids[:17]
            if len(pc.candidate_labels) > 17:
                pc.candidate_labels = pc.candidate_labels[:17]
            for list_key in ('dests', 'item_kinds', 'src_zones', 'avail_mode_indices', 'trigger_ids', 'ddd_src_zones'):
                if isinstance(pc.meta.get(list_key), list) and len(pc.meta[list_key]) > 17:
                    pc.meta[list_key] = pc.meta[list_key][:17]
        if pc.return_decision_player is None:
            pc.return_decision_player = st.decision_player
        if pc.owner_id is not None:
            st.decision_player = pc.owner_id
        else:
            pc.owner_id = st.decision_player
        st.pending_choice = pc
        st.phase = 'EFFECT_CHOICE'

    def _finish_effect_choice(self, pc: PendingChoice) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
        st.phase = pc.return_phase
        self._check_state_based_actions()
        if st.phase == 'GAME_OVER':
            return
        cont_keys = ('resume_attack', 'resume_stage', 'attacker_id', 'target_id', 'blocker_id', 'resume_end_turn', 'resume_eot_stage', 'pp_p_remaining', 'remaining_yamata', 'remaining_broken', 'after_shield_break_cont')
        local_cont = {k: pc.meta.get(k) for k in cont_keys if pc.meta.get(k) is not None}
        if st.pending_triggers:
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
        if stage == 'CONTINUE_SHIELD_BREAK':
            defender = st.players[1 - st.turn_player]
            rem_broken = list(cont.get('remaining_broken') or [])
            after_cont = cont.get('after_shield_break_cont') or {}
            if rem_broken:
                opened = self._open_next_shield_break_choice(defender, rem_broken, resume_meta=after_cont)
                if opened:
                    return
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
            rem_yamata = int(cont.get('remaining_yamata') or 0)
            if rem_yamata > 0 and (defender.hand or defender.shields):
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
            if attacker is not None:
                self._resolve_attack_end(attacker_player, attacker)
            return

    def _resolve_effect_choice(self, me: PlayerZoneState, act: dict[str, Any]) -> None:
        st = self.state
        pc = st.pending_choice
        if pc is None:
            st.phase = 'MAIN'
            return
        st.pending_choice = None
        opp = st.players[1 - me.player_id]
        effect_id = pc.effect_id
        if effect_id.startswith('AUTO_DSL_'):
            resolve_dsl_effect_choice(self, me, pc, act)
            return
        if effect_id == 'SELECT_TRIGGER_ORDER':
            trig_ids = list(pc.meta.get('trigger_ids') or [])
            chosen_tid = trig_ids[act['index']]
            match_idx = next((i for i, t in enumerate(st.pending_triggers) if t.trigger_id == chosen_tid), None)
            st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
            st.phase = pc.return_phase
            if match_idx is not None:
                trig = st.pending_triggers.pop(match_idx)
                self._execute_single_trigger(trig, ret_phase=pc.return_phase)
                self._check_state_based_actions()
                if st.phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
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
            self._step_resolve_attack_triggers_ap(me, opp, attacker_id, target_id)
            return
        if effect_id == 'INTERRUPT_NINJA_STRIKE':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] ニンジャ・ストライク宣言なし')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            if chosen in me.hand and len(me.battle_zone) < MAX_BZ_SLOTS:
                me.hand.remove(chosen)
                st.ninja_strike_used_this_attack = True
                new_stack = self._enter_battle_zone(me, chosen, evo_target=None, from_ninja_strike=True)
                st.event_log.append(f'[{me.name}] ウラ・ニンジャ・ストライク発動: 《{chosen.name}》を無料召喚')
                self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_SHIELD_BREAK':
            remaining_broken: list[CardInstance] = list(pc.pool)
            if act['kind'] == 'PASS':
                for c in remaining_broken:
                    c.tapped = False
                    me.hand.append(c)
                if remaining_broken:
                    st.event_log.append(f'[{me.name}] ST/GS宣言終了（残り{len(remaining_broken)}枚を手札へ）')
                self._finish_effect_choice(pc)
                return
            chosen = pc.candidates[act['index']]
            choice_kind_tag = pc.meta.get('item_kinds', [])[act['index']]
            if chosen in remaining_broken:
                remaining_broken.remove(chosen)
            if choice_kind_tag == 'GS':
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'[{me.name}] G・ストライク宣言: 《{chosen.name}》')
                opp_creatures = [s for s in opp.battle_zone if s.is_creature and (not s.has_just_diver(st.global_turn))]
                if opp_creatures:
                    gs_meta = dict(pc.meta)
                    gs_meta['interrupt_type'] = 'GUARD_STRIKE'
                    gs_meta['remaining_broken'] = remaining_broken
                    self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_GS_TARGET', choice_kind='TARGET_CREATURE', source_card_name=chosen.name, prompt='G・ストライク: このターン攻撃できなくする相手クリーチャーを1体選んでください', candidates=[s.top_card for s in opp_creatures], target_instance_ids=[s.instance_id for s in opp_creatures], candidate_labels=[f'[攻撃不可] {s.top_card.name}（P:{s.effective_power()}）' for s in opp_creatures], allow_pass=True, pass_label='選ばない', return_phase=pc.return_phase, pool=remaining_broken, meta=gs_meta, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
                self._open_next_shield_break_choice(me, remaining_broken, pc)
                return
            chosen.tapped = False
            if chosen.card_def.card_type == CardType.SPELL:
                if not self._can_player_cast_spell(me):
                    me.hand.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー不発(一音ロック): 《{chosen.name}》を手札へ')
                else:
                    me.spells_cast_this_turn += 1
                    st.resolving_zone.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー発動: 《{chosen.name}》')
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen)
            elif chosen.card_def.card_type == CardType.CASTLE:
                st.event_log.append(f'[{me.name}] S・トリガー発動(G城): 《{chosen.name}》')
                me.shields.append(chosen)
                me.face_up_shield_uids.add(chosen.uid)
                self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen)
            elif len(me.battle_zone) < MAX_BZ_SLOTS:
                if chosen.card_def.card_type == CardType.CREATURE and (not self._can_player_play_creature(me)):
                    me.hand.append(chosen)
                    st.event_log.append(f'[{me.name}] S・トリガー不発(一音ロック): 《{chosen.name}》を手札へ')
                else:
                    st.event_log.append(f'[{me.name}] S・トリガー発動: 《{chosen.name}》')
                    new_stack = self._enter_battle_zone(me, chosen, evo_target=None)
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id)
            else:
                me.hand.append(chosen)
            if remaining_broken:
                st.decision_player = pc.return_decision_player if pc.return_decision_player is not None else st.turn_player
                st.phase = pc.return_phase
                after_cont = {k: pc.meta.get(k) for k in ('resume_stage', 'attacker_id', 'target_id', 'remaining_yamata') if pc.meta.get(k) is not None}
                if not after_cont and st.post_triggers_continuation is not None:
                    after_cont = dict(st.post_triggers_continuation)
                st.post_triggers_continuation = {'resume_stage': 'CONTINUE_SHIELD_BREAK', 'remaining_broken': remaining_broken, 'after_shield_break_cont': after_cont}
                if self._drain_pending_triggers():
                    return
                nxt_cont = st.post_triggers_continuation
                st.post_triggers_continuation = None
                if nxt_cont is not None:
                    self._run_continuation(nxt_cont)
                return
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_GS_TARGET':
            if act['kind'] != 'PASS':
                tid = pc.target_instance_ids[act['index']]
                target = opp.find_stack(tid) if tid is not None else None
                if target is not None:
                    target.cannot_attack_until_global_turn = st.global_turn
                    st.event_log.append(f'  -> G・ストライク効果: 《{target.top_card.name}》はこのターン攻撃できない')
            remaining_broken = list(pc.meta.get('remaining_broken') or [])
            if remaining_broken:
                self._open_next_shield_break_choice(me, remaining_broken, pc)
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
                me.graveyard.append(chosen)
                st.event_log.append(f'[{me.name}] 相手ターン終了時宣言: 《{chosen.name}》をコストを支払わずに詠唱！')
                self._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'INTERRUPT_HAND_TRIGGER':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.hand and len(me.battle_zone) < MAX_BZ_SLOTS:
                    me.hand.remove(chosen)
                    new_stack = self._enter_battle_zone(me, chosen, evo_target=None)
                    st.event_log.append(f'[{me.name}] 手札誘発: 《{chosen.name}》をコストを支払わずに出した')
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'AKANE_ASAGI_KOHAKU_LOOK2':
            chosen = pc.candidates[act['index']]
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
        if effect_id == 'GREAT_BLUE_VISION_LOOK3':
            if act['kind'] == 'PASS':
                me.deck.extend(pc.pool)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 残り{len(pc.pool)}枚を山札の下へ')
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
            me.deck.extend(remaining)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'BE_TOGETHER_LOOK6':
            if act['kind'] == 'PASS':
                if pc.meta.get('step') == 'NEO':
                    fus_cands = [c for c in pc.pool if c.card_def.is_fusioner()]
                    if fus_cands:
                        self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='手札に加えるフュージョナーを1枚選んでください（任意）', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=True, pass_label='加えない（残りを山札の下へ）', return_phase=pc.return_phase, pool=list(pc.pool), meta={'step': 'FUSIONER'}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                        return
                me.deck.extend(pc.pool)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 残り{len(pc.pool)}枚を山札の下へ')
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
                    self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=pc.source_card_name, prompt='手札に加えるフュージョナーを1枚選んでください（任意）', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=True, pass_label='加えない（残りを山札の下へ）', return_phase=pc.return_phase, pool=remaining, meta={'step': 'FUSIONER'}, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            me.deck.extend(remaining)
            self._finish_effect_choice(pc)
            return
        if effect_id == 'PERFECT_IGNITION_GRAVE_RECOVER':
            if act['kind'] != 'PASS':
                chosen = pc.candidates[act['index']]
                if chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 墓地から《{chosen.name}》を手札へ回収')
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
            if act['kind'] != 'PASS' and len(me.battle_zone) < MAX_BZ_SLOTS:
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
                    new_stack = self._enter_battle_zone(me, chosen, evo_target=None)
                    me.sa_granted_ids.add(new_stack.instance_id)
                    st.event_log.append(f'  -> ディアスZ攻撃終了時: {from_zone}から《{chosen.name}》を出してSA付与')
                    self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=new_stack.instance_id)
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
                chosen.tapped = False
                me.hand.append(chosen)
                st.event_log.append(f'  -> [{me.name}] PP-「P」終了時効果: マナから《{chosen.name}》を手札へ回収')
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
        next_phase = st.return_phase
        st.return_phase = 'MAIN'
        if effect == 'ROYAL_BEAR5_MANA':
            if act['kind'] == 'PASS':
                st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: マナに置かない')
            else:
                chosen = me.hand.pop(act['index'])
                chosen.tapped = True
                me.mana_zone.append(chosen)
                st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: {chosen.name} をタップしてマナゾーンへ')
                if chosen.card_def.is_neo_creature():
                    self._draw(me, 1)
                    if st.phase == 'GAME_OVER':
                        return
                    st.event_log.append(f'[{me.name}] ROYAL-減亜5効果: NEOクリーチャーのため1枚ドロー')
            if st.phase != 'GAME_OVER':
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
            if act['action'] == 'CHOICE:YAMATA_HANDES' and opp.hand:
                rng = random.Random(st.seed + st.global_turn * 131 + len(opp.hand))
                disc_idx = rng.randrange(len(opp.hand))
                discarded = opp.hand.pop(disc_idx)
                opp.graveyard.append(discarded)
                st.event_log.append(f'[{me.name}] 堕チシ八叉ノ蛇神効果: 相手の手札《{discarded.name}》をランダムハンデス')
            elif act['action'] == 'CHOICE:YAMATA_BREAK' and opp.shields:
                opened_st = self._break_shields(me, opp, 1, reason='堕チシ八叉ノ蛇神効果', resume_meta={'resume_stage': 'AFTER_YAMATA_BREAK', 'attacker_id': attacker_id, 'target_id': target_id, 'remaining_yamata': rem_triggers})
                if opened_st or st.phase == 'GAME_OVER':
                    return
            if rem_triggers > 0 and (opp.hand or opp.shields):
                st.pending_effect = 'YAMATA_SNAKE_ATTACK'
                st.pending_effect_ctx = {'attacker_id': attacker_id, 'remaining_yamata': rem_triggers - 1}
                if target_id is not None:
                    st.pending_effect_ctx['target_id'] = target_id
                st.return_phase = 'ATTACK_DECLARE'
                st.phase = 'RESOLVE_CHOICE'
                return
            if st.phase == 'GAME_OVER':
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
        if st.phase != 'GAME_OVER':
            st.phase = next_phase

    def _resolve_play_card(self, me: PlayerZoneState, hand_idx: int, evo_id: int | None) -> None:
        st = self.state
        card = me.hand[hand_idx]
        evo_target = me.find_stack(evo_id) if evo_id is not None else None
        cost, civs = self._compute_cost(me, card, evo_target)
        self._auto_pay_mana(me, cost, civs)
        me.hand.pop(hand_idx)
        cd = card.card_def
        st.event_log.append(f'[{me.name}] プレイ: {cd.name}（コスト{cost}）')
        if cd.card_type == CardType.SPELL:
            me.spells_cast_this_turn += 1
            st.resolving_zone.append(card)
            self._apply_simple_card_effect(me, card, None)
            if card in st.resolving_zone:
                st.resolving_zone.remove(card)
                card.tapped = False
                me.graveyard.append(card)
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        if cd.card_type == CardType.CASTLE:
            card.tapped = False
            me.shields.append(card)
            me.face_up_shield_uids.add(card.uid)
            st.event_log.append(f'  -> G城(CR 305 / QA 48486): 《{cd.name}》を表向きシールドとしてシールドゾーンに置いた')
            self._apply_simple_card_effect(me, card, None)
            self._check_state_based_actions()
            if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                self._drain_pending_triggers()
            return
        stack = self._enter_battle_zone(me, card, evo_target=evo_target)
        if any((t.trigger_type == 'HAND_TRIGGER' for t in st.pending_triggers)):
            self._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=card, source_stack_id=stack.instance_id)
            self._drain_pending_triggers()
            return
        self._apply_simple_card_effect(me, card, stack)
        self._check_state_based_actions()
        if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
            self._drain_pending_triggers()

    def _resolve_play_spell_side(self, me: PlayerZoneState, hand_idx: int) -> None:
        st = self.state
        card = me.hand[hand_idx]
        cd = card.card_def
        sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
        sp_civs = cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs
        self._auto_pay_mana(me, sp_cost, sp_civs)
        me.hand.pop(hand_idx)
        me.spells_cast_this_turn += 1
        sp_name = cd.spell_side_name or cd.name
        st.event_log.append(f'[{me.name}] 呪文側プレイ: {sp_name}（コスト{sp_cost}）')
        spell_view = CardDef(card_id=cd.card_id, numeric_id=cd.numeric_id, name=sp_name, card_type=CardType.SPELL, civs=sp_civs, cost=sp_cost, text=cd.spell_side_text or cd.text)
        spell_inst = CardInstance(uid=card.uid, card_def=spell_view, tapped=False)
        st.resolving_zone.append(card)
        execute_triggered_effects(self, me.player_id, spell_view, 'SPELL_RESOLVE', source_stack=None, source_card=spell_inst, return_phase=st.phase, return_decision_player=me.player_id)
        if card in st.resolving_zone:
            st.resolving_zone.remove(card)
            card.tapped = False
            me.graveyard.append(card)
        self._check_state_based_actions()
        if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
            self._drain_pending_triggers()

    def _find_hand_trigger_candidates(self, me: PlayerZoneState) -> list[CardInstance]:
        st = self.state
        if st.elements_entered_this_turn[me.player_id] < 4:
            return []
        if not me.mana_civs() & Civ.LIGHT:
            return []
        if len(me.battle_zone) >= MAX_BZ_SLOTS:
            return []
        return [c for c in me.hand if c.card_id == 'genesis_golphan']

    def _has_leave_immunity(self, owner: PlayerZoneState, stack: ElementStack) -> bool:
        until = owner.cannot_leave_until.get(stack.instance_id)
        return until is not None and owner.turn_count < until

    def _put_to_mana(self, owner: PlayerZoneState, card: CardInstance, *, force_tapped: bool=False) -> None:
        opp = self.state.players[1 - owner.player_id]
        opp_has_gotsunma = any((s.top_card.card_id == 'gotsunma_danma' for s in opp.battle_zone))
        card.tapped = force_tapped or card.card_def.is_multicolor() or opp_has_gotsunma
        owner.mana_zone.append(card)

    def _remove_specific_opp_element(self, actor: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, dest: str, reason: str) -> None:
        if self._has_leave_immunity(opp, target):
            self.state.event_log.append(f'  -> コハク耐性: {target.top_card.name} は場を離れない（{reason}無効）')
            return
        if target.top_card.card_def.is_g_neo and target.is_evolution:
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
            else:
                for c in moved:
                    c.tapped = False
                    opp.graveyard.append(c)
                dest_jp = '墓地'
            self.state.event_log.append(f'  -> G-NEO耐性: {target.top_card.name} は場にとどまり下のカード{len(moved)}枚が{dest_jp}へ（{reason}）')
            return
        t_spec = get_compiled_spec(target.top_card.card_def)
        if t_spec.star_evolution and (not t_spec.s_max_evolution) and target.under_cards:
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
            else:
                opp.graveyard.append(top)
            self.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ移動し下の《{new_top.name}》が場に残る（{reason}）')
            return
        if target.top_card.card_id == 'dm25rp4_or1' and len(opp.deck) >= 5:
            milled = [opp.deck.pop(0) for _ in range(5)]
            opp.graveyard.extend(milled)
            self.state.event_log.append(f'  -> {target.top_card.name}置換: 山札上5枚を墓地に置き場にとどまる（{reason}）')
            return
        if target in opp.battle_zone:
            opp.battle_zone.remove(target)
            opp.cannot_leave_until.pop(target.instance_id, None)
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

    def _remove_opp_element(self, actor: PlayerZoneState, opp: PlayerZoneState, dest: str, reason: str) -> None:
        st = self.state
        candidates = [s for s in opp.battle_zone if s.is_creature and (not s.has_just_diver(st.global_turn))]
        if not candidates:
            return
        candidates.sort(key=lambda s: (-s.effective_power(), -s.total_cards))
        target = next((s for s in candidates if not self._has_leave_immunity(opp, s)), candidates[0])
        self._remove_specific_opp_element(actor, opp, target, dest, reason)

    def _start_target_opp_creature_choice(self, opp: PlayerZoneState, *, dest: str, source_card_name: str, reason: str, allow_pass: bool, return_phase: str, meta: dict[str, Any] | None=None) -> bool:
        st = self.state
        creatures = [s for s in opp.battle_zone if s.is_creature and (not s.has_just_diver(st.global_turn))]
        if not creatures:
            return False
        dest_jp = 'シールド化' if dest == 'shield' else 'マナ送り'
        full_meta: dict[str, Any] = {'dest': dest, 'reason': reason}
        if meta:
            full_meta.update(meta)
        self._open_effect_choice(PendingChoice(effect_id='TARGET_OPP_CREATURE_REMOVE', choice_kind='TARGET_CREATURE', source_card_name=source_card_name, prompt=f'{dest_jp}する相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in creatures], target_instance_ids=[s.instance_id for s in creatures], candidate_labels=[f'[{dest_jp}] {s.top_card.name}（P:{s.effective_power()}）' for s in creatures], allow_pass=allow_pass, pass_label=f'{dest_jp}しない', return_phase=return_phase, meta=full_meta, owner_id=1 - opp.player_id, return_decision_player=st.decision_player))
        return True

    def _destroy_opp_lowest_power(self, actor: PlayerZoneState, opp: PlayerZoneState, reason: str) -> None:
        creatures = [s for s in opp.battle_zone if s.is_creature]
        if not creatures:
            return
        min_p = min((s.effective_power() for s in creatures))
        targets = [s for s in creatures if s.effective_power() == min_p]
        self.state.event_log.append(f'  -> {reason}: 相手最小パワー({min_p}) {len(targets)}体を破壊処理')
        for t in targets:
            self._destroy_stack(opp, t)

    def _apply_simple_card_effect(self, me: PlayerZoneState, card: CardInstance, stack: ElementStack | None, *, allow_final_revolution: bool=False) -> None:
        st = self.state
        opp = st.players[1 - me.player_id]
        cid = card.card_id
        if cid in ('top_gija', 'fairy_re_life') and me.deck:
            c = me.deck.pop(0)
            self._put_to_mana(me, c)
            st.event_log.append(f'  -> {card.name}効果: マナ+1（{c.name}）')
        elif cid == 'royal_bear5':
            if me.hand:
                st.pending_effect = 'ROYAL_BEAR5_MANA'
                st.return_phase = st.phase
                st.phase = 'RESOLVE_CHOICE'
        elif cid == 'perfect_ignition':
            untap_n = 4
            for c in me.mana_zone:
                if untap_n <= 0:
                    break
                if c.tapped:
                    c.tapped = False
                    untap_n -= 1
            milled = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
            me.graveyard.extend(milled)
            st.event_log.append(f'  -> {card.name}効果: マナアンタップ＆山札から{len(milled)}枚を墓地へ')
            grave_creatures = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE]
            if grave_creatures:
                self._open_effect_choice(PendingChoice(effect_id='PERFECT_IGNITION_GRAVE_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='墓地から手札に加えるクリーチャーを1体選んでください', candidates=grave_creatures, target_instance_ids=[None] * len(grave_creatures), candidate_labels=[f'[墓地回収] {c.name}（コスト{c.card_def.cost}）' for c in grave_creatures], allow_pass=False, return_phase=st.phase, owner_id=me.player_id))
        elif cid == 'soul_sunlight_kohaku' and stack is not None:
            me.cannot_leave_until[stack.instance_id] = me.turn_count + 1
            st.event_log.append(f'  -> コハク効果: 次の自分ターン開始まで《{stack.top_card.name}》は場を離れない')
        elif cid == 'jado_redzone' and stack is not None:
            stack.tapped = False
            self._destroy_opp_lowest_power(me, opp, '轟く邪道 レッドゾーン(出た時)')
        elif cid == 'hole_in_land_hercules':
            self._draw(me, 2)
            untap_n = stack.total_cards if stack else 1
            for c in me.mana_zone:
                if untap_n <= 0:
                    break
                if c.tapped:
                    c.tapped = False
                    untap_n -= 1
            st.event_log.append(f'  -> ヘラクレス効果: 2ドロー＆マナ{(stack.total_cards if stack else 1)}枚アンタップ')
        elif cid == 'president_golphan':
            self._draw(me, 3)
            st.event_log.append('  -> 竜社長 ゴルファウンデーション効果: 3ドロー')
        elif cid == 'hydro_bismarck':
            self._draw(me, 3)
            if st.phase == 'GAME_OVER':
                return
            st.event_log.append('  -> 激流の竜騎公効果: 3ドロー')
            if me.hand:
                self._open_effect_choice(PendingChoice(effect_id='HYDRO_BISMARCK_TOPDECK', choice_kind='SELECT_CARD', source_card_name=card.name, prompt='山札の上に置く手札を1枚選んでください', candidates=list(me.hand), target_instance_ids=[None] * len(me.hand), candidate_labels=[f'[山札の上へ] {c.name}（コスト{c.card_def.cost}）' for c in me.hand], allow_pass=False, return_phase=st.phase, owner_id=me.player_id))
        elif cid == 'saga_in_zenaku':
            self._draw(me, 3)
            discarded = 0
            for _ in range(min(2, len(me.hand))):
                c = me.hand.pop()
                me.graveyard.append(c)
                discarded += 1
            opp_disc = 0
            for _ in range(min(discarded, len(opp.hand))):
                oc = opp.hand.pop(0)
                opp.graveyard.append(oc)
                opp_disc += 1
            st.event_log.append(f'  -> 世紀末の善悪効果: 3ドロー・{discarded}枚捨て・相手{opp_disc}ハンデス')
        elif cid == 'canzone' and stack is not None:
            if me.deck:
                rev = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
                picked = None
                for r in rev:
                    if picked is None and r.card_def.card_type == CardType.CREATURE and r.card_def.civs & (Civ.LIGHT | Civ.WATER | Civ.NATURE):
                        picked = r
                    else:
                        me.deck.append(r)
                if picked is not None:
                    stack.add_under_cards([picked])
                    st.event_log.append(f'  -> カンツォーネ超魂レイド: {picked.name} を下へ')
            self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=card.name, reason='カンツォーネ(出た時)', allow_pass=True, return_phase=st.phase)
        elif cid == 'genesis_golphan':
            self._start_target_opp_creature_choice(opp, dest='shield', source_card_name=card.name, reason='創世竜 ゴルファウンデーション(出た時)', allow_pass=True, return_phase=st.phase)
        elif cid == 'soul_scarlet_akane':
            self._start_target_opp_creature_choice(opp, dest='mana', source_card_name=card.name, reason='ソウルスカーレット アカネ(出た時)', allow_pass=False, return_phase=st.phase)
        elif cid == 'great_blue_vision' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
            if rev:
                self._open_effect_choice(PendingChoice(effect_id='GREAT_BLUE_VISION_LOOK3', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='山札の上3枚から手札に加えるカードを1枚選んでください（クリーチャー・非クリーチャー各最大1枚）', candidates=list(rev), target_instance_ids=[None] * len(rev), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in rev], allow_pass=True, pass_label='手札に加えない（すべて山札の下へ）', return_phase=st.phase, pool=list(rev), meta={'got_creature': False, 'got_noncreature': False}, owner_id=me.player_id))
        elif cid == 'be_together' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(6, len(me.deck)))]
            neo_cands = [c for c in rev if c.card_def.is_neo_creature()]
            fus_cands = [c for c in rev if c.card_def.is_fusioner()]
            if neo_cands:
                self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='手札に加えるNEOクリーチャーを1体選んでください（任意）', candidates=neo_cands, target_instance_ids=[None] * len(neo_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in neo_cands], allow_pass=True, pass_label='加えない（すべて山札の下へ）', return_phase=st.phase, pool=list(rev), meta={'step': 'NEO'}, owner_id=me.player_id))
            elif fus_cands:
                self._open_effect_choice(PendingChoice(effect_id='BE_TOGETHER_LOOK6', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='手札に加えるフュージョナーを1枚選んでください（任意）', candidates=fus_cands, target_instance_ids=[None] * len(fus_cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in fus_cands], allow_pass=True, pass_label='加えない（すべて山札の下へ）', return_phase=st.phase, pool=list(rev), meta={'step': 'FUSIONER'}, owner_id=me.player_id))
            else:
                me.deck.extend(rev)
                st.event_log.append('  -> 超魂設計図効果: 対象なし（6枚を山札の下へ）')
        elif cid == 'golgy_oger' and stack is not None:
            boosted = 0
            for _ in range(min(stack.total_cards, max(0, len(me.deck) - 1))):
                c = me.deck.pop(0)
                self._put_to_mana(me, c)
                boosted += 1
            st.event_log.append(f'  -> ゴルギーオージャー効果: マナ+{boosted}')
            if me.mana_zone:
                self._open_effect_choice(PendingChoice(effect_id='GOLGY_OGER_MANA_RECOVER', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='マナゾーンから手札に加えるカードを選んでください（最大3枚・任意）', candidates=list(me.mana_zone), target_instance_ids=[None] * len(me.mana_zone), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in me.mana_zone], allow_pass=True, pass_label='マナから手札に戻さない', return_phase=st.phase, meta={'remaining_picks': 3}, owner_id=me.player_id))
        elif cid == 'akane_asagi_kohaku' and me.deck:
            rev = [me.deck.pop(0) for _ in range(min(2, len(me.deck)))]
            if rev:
                cands: list[CardInstance] = []
                labels: list[str] = []
                dests: list[str] = []
                for c in rev:
                    cands.append(c)
                    labels.append(f'[手札へ] {c.name}（コスト{c.card_def.cost}）')
                    dests.append('hand')
                for c in rev:
                    cands.append(c)
                    labels.append(f'[マナへ] {c.name}（コスト{c.card_def.cost}）')
                    dests.append('mana')
                self._open_effect_choice(PendingChoice(effect_id='AKANE_ASAGI_KOHAKU_LOOK2', choice_kind='ADD_TO_HAND', source_card_name=card.name, prompt='見た2枚から1枚を選び、手札に加えるかマナゾーンに置いてください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=False, return_phase=st.phase, pool=list(rev), meta={'dests': dests}, owner_id=me.player_id))
        else:
            trig = 'SPELL_RESOLVE' if card.card_def.card_type == CardType.SPELL else 'ON_PLAY'
            execute_triggered_effects(self, me.player_id, card.card_def, trig, source_stack=stack, source_card=card, allow_final_revolution=allow_final_revolution)

    def _open_next_shield_break_choice(self, defender: PlayerZoneState, broken_cards: list[CardInstance], prev_pc: PendingChoice | None=None, resume_meta: dict[str, Any] | None=None) -> bool:
        st = self.state
        cands: list[CardInstance] = []
        labels: list[str] = []
        item_kinds: list[str] = []
        for c in broken_cards:
            spec = get_compiled_spec(c.card_def)
            if spec.shield_trigger:
                cands.append(c)
                labels.append(f'[S・トリガー] {c.name}（コスト{c.card_def.cost}）')
                item_kinds.append('ST')
            if spec.guard_strike:
                cands.append(c)
                labels.append(f'[G・ストライク] {c.name}')
                item_kinds.append('GS')
        if not cands:
            for c in broken_cards:
                c.tapped = False
                defender.hand.append(c)
            if prev_pc is not None:
                self._finish_effect_choice(prev_pc)
            return False
        meta: dict[str, Any] = dict(prev_pc.meta) if prev_pc is not None else dict(resume_meta or {})
        meta['interrupt_type'] = 'SHIELD_TRIGGER' if 'ST' in item_kinds else 'GUARD_STRIKE'
        meta['item_kinds'] = item_kinds
        ret_phase = prev_pc.return_phase if prev_pc is not None else 'ATTACK_DECLARE'
        ret_dp = prev_pc.return_decision_player if prev_pc is not None else st.turn_player
        self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_SHIELD_BREAK', choice_kind='SELECT_CARD', source_card_name=cands[0].name, prompt='ブレイクされたシールドから使用するS・トリガー / G・ストライクを選んでください（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=True, pass_label='使わない（手札に加える）', return_phase=ret_phase, pool=list(broken_cards), meta=meta, owner_id=defender.player_id, return_decision_player=ret_dp))
        return True

    def _break_shields(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, count: int, reason: str='', *, resume_meta: dict[str, Any] | None=None, attacker: ElementStack | None=None) -> bool:
        st = self.state
        brk = min(len(defender.shields), max(0, count))
        if brk <= 0:
            return False
        broken_cards: list[CardInstance] = []
        for _ in range(brk):
            bc = self._pop_shield_card(defender, 0, to_hand=False, allow_st=True)
            if bc is not None:
                broken_cards.append(bc)
        if broken_cards:
            attacker_player.broke_shield_this_turn = True
            attacker_player.turbo_rush_active = True
        prefix = f'（{reason}）' if reason else ''
        st.event_log.append(f'  -> {defender.name} のシールドを {len(broken_cards)} 枚ブレイク{prefix}（残盾:{len(defender.shields)}）')
        if st.phase == 'GAME_OVER':
            return True
        special_broken: list[CardInstance] = []
        for c in broken_cards:
            sp = get_compiled_spec(c.card_def)
            if sp.shield_trigger or sp.guard_strike:
                special_broken.append(c)
            else:
                c.tapped = False
                defender.hand.append(c)
        if attacker is not None and self._has_dsl_trigger(attacker.top_card.card_def, 'ON_BREAK'):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_BREAK', source_card=attacker.top_card, source_stack_id=attacker.instance_id)
        if not special_broken:
            if st.pending_triggers:
                if resume_meta:
                    st.post_triggers_continuation = dict(resume_meta)
                return self._drain_pending_triggers()
            return False
        return self._open_next_shield_break_choice(defender, special_broken, resume_meta=resume_meta)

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
                if spec.ddd_requires_mana_civs != Civ.NONE:
                    if mana_civs & spec.ddd_requires_mana_civs != spec.ddd_requires_mana_civs:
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

    def _resolve_attack_declare(self, attacker_player: PlayerZoneState, bz_idx: int, target_id: int | None=None) -> None:
        st = self.state
        attacker = attacker_player.battle_zone[bz_idx]
        st.ninja_strike_used_this_attack = False
        st.pending_attacker_id = attacker.instance_id
        st.pending_attack_target_id = target_id
        defender = st.players[1 - attacker_player.player_id]
        target_stack = defender.find_stack(target_id) if target_id is not None else None
        if target_stack is not None:
            st.event_log.append(f'[{attacker_player.name}] クリーチャー攻撃: {attacker.top_card.name} → {target_stack.top_card.name}')
        else:
            st.event_log.append(f'[{attacker_player.name}] プレイヤー攻撃: {attacker.top_card.name}')
        self._set_stack_tapped(attacker_player, attacker, True)
        atk_cid = attacker.top_card.card_id
        if atk_cid in _HANDCRAFTED_ON_ATTACK_IDS or (atk_cid != 'yamata_snake' and self._has_dsl_trigger(attacker.top_card.card_def, 'ON_ATTACK')):
            self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK', source_card=attacker.top_card, source_stack_id=attacker.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        if attacker.entered_turn == attacker_player.turn_count:
            for ys in attacker_player.battle_zone:
                if ys.top_card.card_id == 'yamata_snake':
                    self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_ATTACK_YAMATA', source_card=ys.top_card, source_stack_id=ys.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
        for ds in defender.battle_zone:
            if self._has_dsl_trigger(ds.top_card.card_def, 'ON_OPP_ATTACK'):
                self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_OPP_ATTACK', source_card=ds.top_card, source_stack_id=ds.instance_id, payload={'attacker_id': attacker.instance_id, 'target_id': target_id})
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
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_stage': 'AFTER_NAP_ATTACK_TRIGGERS', 'attacker_id': attacker.instance_id, 'target_id': target_id}
            if self._drain_pending_triggers():
                return
            st.post_triggers_continuation = None
            cur_atk = attacker_player.find_stack(attacker.instance_id)
            target_gone = target_id is not None and defender.find_stack(target_id) is None
            if cur_atk is None or target_gone:
                return
        self._step_block_or_unblocked(attacker_player, defender, attacker, target_id)

    def _step_block_or_unblocked(self, attacker_player: PlayerZoneState, defender: PlayerZoneState, attacker: ElementStack, target_id: int | None) -> None:
        st = self.state
        st.pending_attacker_id = attacker.instance_id
        st.pending_attack_target_id = target_id
        has_blocker = any((s.is_creature and (not s.is_sealed) and (not s.tapped) and self._stack_has_blocker(s) for s in defender.battle_zone))
        has_guardman = target_id is not None and any((s.is_creature and (not s.is_sealed) and (not s.tapped) and (s.instance_id != target_id) and get_compiled_spec(s.top_card.card_def).guardman for s in defender.battle_zone))
        if has_blocker or has_guardman:
            st.decision_player = defender.player_id
            st.phase = 'BLOCK_DECLARE'
            return
        self._resolve_unblocked_attack(attacker_player, defender, attacker, target_id)

    def _resolve_attack_end(self, attacker_player: PlayerZoneState, attacker: ElementStack) -> None:
        st = self.state
        st.ninja_strike_used_this_attack = False
        if st.phase == 'GAME_OVER':
            return
        if attacker not in attacker_player.battle_zone:
            return
        if attacker.top_card.card_id == 'dias_z' and len(attacker_player.battle_zone) < MAX_BZ_SLOTS:
            cands: list[CardInstance] = []
            labels: list[str] = []
            src_zones: list[str] = []
            for c in attacker_player.graveyard:
                if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5:
                    cands.append(c)
                    labels.append(f'[墓地から出す] {c.name}（コスト{c.card_def.cost}）')
                    src_zones.append('grave')
            for c in attacker_player.mana_zone:
                if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5:
                    cands.append(c)
                    labels.append(f'[マナから出す] {c.name}（コスト{c.card_def.cost}）')
                    src_zones.append('mana')
            if cands:
                self._open_effect_choice(PendingChoice(effect_id='DIAS_Z_REVIVE', choice_kind='SELECT_CARD', source_card_name=attacker.top_card.name, prompt='ディアスZ攻撃終了時: 墓地またはマナから出すコスト5以下のクリーチャーを選んでください（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=True, pass_label='出さない', return_phase='ATTACK_DECLARE', meta={'src_zones': src_zones}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
                return
        if attacker.top_card.card_id not in _HANDCRAFTED_ON_ATTACK_END_IDS:
            execute_triggered_effects(self, attacker_player.player_id, attacker.top_card.card_def, 'ON_ATTACK_END', source_stack=attacker, source_card=attacker.top_card, return_phase='ATTACK_DECLARE', return_decision_player=attacker_player.player_id)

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
        if self._has_dsl_trigger(blocker.top_card.card_def, 'ON_BLOCK'):
            self._enqueue_trigger(owner_id=defender.player_id, trigger_type='ON_BLOCK', source_card=blocker.top_card, source_stack_id=blocker.instance_id)
        for atk_s in attacker_player.battle_zone:
            if self._has_dsl_trigger(atk_s.top_card.card_def, 'ON_OPP_BLOCK'):
                self._enqueue_trigger(owner_id=attacker_player.player_id, trigger_type='ON_OPP_BLOCK', source_card=atk_s.top_card, source_stack_id=atk_s.instance_id)
        atk_ns_cands = self._find_ninja_strike_candidates(attacker_player)
        if atk_ns_cands:
            self._open_effect_choice(PendingChoice(effect_id='INTERRUPT_NINJA_STRIKE', choice_kind='SELECT_CARD', source_card_name=atk_ns_cands[0].name, prompt='ウラ・ニンジャ・ストライク宣言（相手ブロック時）: 無料召喚するシノビを選んでください（任意）', candidates=atk_ns_cands, target_instance_ids=[None] * len(atk_ns_cands), candidate_labels=[f'[ニンジャ・ストライク] {c.name}' for c in atk_ns_cands], allow_pass=True, pass_label='使わない', return_phase='ATTACK_DECLARE', meta={'interrupt_type': 'NINJA_STRIKE', 'resume_stage': 'AFTER_NS_BLOCKED', 'attacker_id': attacker.instance_id, 'blocker_id': blocker.instance_id}, owner_id=attacker_player.player_id, return_decision_player=attacker_player.player_id))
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

    def _resolve_creature_battle(self, attacker_player: PlayerZoneState, attacker: ElementStack, defender: PlayerZoneState, target: ElementStack) -> bool:
        sg_cands = [s for s in defender.battle_zone if s is not target and s.is_creature and (not s.is_sealed) and (not s.tapped) and get_compiled_spec(s.top_card.card_def).super_guardman]
        if sg_cands:
            guard = max(sg_cands, key=lambda s: self._stack_effective_power(defender, s))
            self._set_stack_tapped(defender, guard, True)
            target = guard
            self.state.event_log.append(f'  -> スーパーガードマン(QA 48917): 《{guard.top_card.name}》をタップして代わりにバトル')
        atk_p = self._stack_effective_power(attacker_player, attacker)
        def_p = self._stack_effective_power(defender, target)
        atk_slayer = self._stack_has_slayer(attacker)
        def_slayer = self._stack_has_slayer(target)
        st = self.state
        st.event_log.append(f'  -> バトル: {attacker.top_card.name}(P:{atk_p}) vs {target.top_card.name}(P:{def_p})')
        destroy_target = atk_p >= def_p or atk_slayer
        destroy_attacker = def_p >= atk_p or def_slayer
        if destroy_target:
            self._destroy_stack(defender, target, defer_triggers=True)
        if destroy_attacker:
            self._destroy_stack(attacker_player, attacker, defer_triggers=True)
        return self._drain_pending_triggers()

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
        brk = min(len(defender.shields), max(1, self._stack_breakers(attacker, st.global_turn, attacker_player.turn_count)))
        opened_st = self._break_shields(attacker_player, defender, brk, resume_meta={'resume_stage': 'AFTER_SHIELD_BREAK', 'attacker_id': attacker.instance_id}, attacker=attacker)
        if opened_st or st.phase == 'GAME_OVER':
            return
        self._resolve_attack_end(attacker_player, attacker)

    def _destroy_stack(self, owner: PlayerZoneState, stack: ElementStack, *, defer_triggers: bool=False, ignore_opp_leave_immunity: bool=False) -> None:
        if not ignore_opp_leave_immunity and self._has_leave_immunity(owner, stack):
            self.state.event_log.append(f'  -> コハク耐性: {stack.top_card.name} は場を離れない')
            return
        spec = get_compiled_spec(stack.top_card.card_def)
        if stack.ex_life_shield_uid is not None:
            ex_idx = next((i for i, sc in enumerate(owner.shields) if sc.uid == stack.ex_life_shield_uid), None)
            if ex_idx is not None:
                ex_card = self._pop_shield_card(owner, ex_idx, to_hand=False, allow_st=False)
                if ex_card is not None:
                    ex_card.tapped = False
                    owner.graveyard.append(ex_card)
                stack.ex_life_shield_uid = None
                self.state.event_log.append(f'  -> EXライフ置換: 《{stack.top_card.name}》は場にとどまる')
                return
        if stack.top_card.card_def.is_g_neo and stack.is_evolution:
            owner.graveyard.extend(stack.under_cards)
            stack.under_cards.clear()
            self.state.event_log.append(f'  -> G-NEO耐性: {stack.top_card.name} は場にとどまる')
            return
        if spec.star_evolution and (not spec.s_max_evolution) and stack.under_cards:
            top = stack.top_card
            new_top = stack.under_cards.pop(0)
            stack.top_card = new_top
            top.tapped = False
            owner.graveyard.append(top)
            self.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ墓地へ、下の《{new_top.name}》は場に残る')
            return
        if stack.top_card.card_id == 'dm25rp4_or1' and len(owner.deck) >= 5:
            milled = [owner.deck.pop(0) for _ in range(5)]
            owner.graveyard.extend(milled)
            self.state.event_log.append(f'  -> {stack.top_card.name}置換: 山札上5枚を墓地に置き場にとどまる')
            return
        has_escape = spec.escape or any((s is not stack and s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).grant_escape_others for s in owner.battle_zone))
        if has_escape and owner.shields:
            sh = self._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
            if sh is not None:
                self.state.event_log.append(f'  -> エスケープ置換(CR 702): シールド《{sh.name}》を手札に加え破壊を回避')
                return
        if stack in owner.battle_zone:
            owner.battle_zone.remove(stack)
            owner.cannot_leave_until.pop(stack.instance_id, None)
            for g in owner.battle_zone:
                if g.is_cross_gear and g.crossed_to_id == stack.instance_id:
                    g.crossed_to_id = None
                    self.state.event_log.append(f'  -> クロスギア(CR 303.5): 《{g.top_card.name}》は未クロス状態で場に残る')
            under = list(stack.under_cards)
            top = stack.top_card
            owner.graveyard.extend(stack.all_cards())
            self.state.event_log.append(f'  -> 破壊: {top.name}')
            if top.card_id == 'top_gija' and owner.mana_zone:
                m_card = owner.mana_zone.pop()
                owner.graveyard.append(m_card)
                self.state.event_log.append(f'  -> トップギジャ破壊時: マナから《{m_card.name}》を墓地へ')
            elif top.card_id == 'time_changer' and under:
                for u in under:
                    if u in owner.graveyard:
                        owner.graveyard.remove(u)
                        u.tapped = False
                        owner.hand.append(u)
                self.state.event_log.append(f'  -> 時空の工兵破壊時: 下のカード {len(under)} 枚を手札へ回収')
            elif top.card_id not in _HANDCRAFTED_ON_DESTROY_IDS:
                if defer_triggers:
                    self._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_DESTROY', source_card=top, source_stack_id=None)
                else:
                    execute_triggered_effects(self, owner.player_id, top.card_def, 'ON_DESTROY', source_stack=None, source_card=top)

    def _draw(self, player: PlayerZoneState, count: int) -> None:
        for _ in range(count):
            if not player.deck:
                if self._try_lose_replacement(player, by_creature_attack=False):
                    return
                self.state.winner = 1 - player.player_id
                self.state.win_reason = 'DECK_OUT'
                self.state.phase = 'GAME_OVER'
                self.state.event_log.append(f'★ {player.name} 山札切れ → 敗北')
                return
            c = player.deck.pop(0)
            c.tapped = False
            player.hand.append(c)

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
            if s.top_card.card_id == 'time_changer' and len(cur.deck) > 1:
                s.add_under_cards([cur.deck.pop(0)])
            if s.tapped and get_compiled_spec(s.top_card.card_def).untap_end_of_turn:
                self._set_stack_tapped(cur, s, False)
            if s.top_card.card_id not in _HANDCRAFTED_ON_TURN_END_IDS and self._has_dsl_trigger(s.top_card.card_def, 'ON_TURN_END'):
                self._enqueue_trigger(owner_id=cur.player_id, trigger_type='ON_TURN_END', source_card=s.top_card, source_stack_id=s.instance_id)
        for s in list(opp.battle_zone):
            if s.top_card.card_id not in _HANDCRAFTED_ON_OPP_TURN_END_IDS and self._has_dsl_trigger(s.top_card.card_def, 'ON_OPP_TURN_END'):
                self._enqueue_trigger(owner_id=opp.player_id, trigger_type='ON_OPP_TURN_END', source_card=s.top_card, source_stack_id=s.instance_id)
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_eot_stage': 'EOT_PP_P'}
            if self._drain_pending_triggers():
                return
            st.post_triggers_continuation = None
        self._advance_end_turn('EOT_PP_P')

    def _advance_end_turn(self, stage: str, *, pp_p_remaining: int=0) -> None:
        st = self.state
        if st.phase == 'GAME_OVER':
            return
        cur = st.players[st.turn_player]
        opp = st.players[1 - st.turn_player]
        if stage == 'EOT_PP_P':
            cur_has_tapped = any((s.is_creature and s.tapped for s in cur.battle_zone))
            pp_stacks = [s for s in opp.battle_zone if s.top_card.card_id == 'pp_p']
            rem_cnt = pp_p_remaining if pp_p_remaining > 0 else len(pp_stacks)
            if not cur_has_tapped and pp_stacks and (rem_cnt > 0) and (len(opp.deck) >= 2):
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
        for p in st.players:
            if p.return_to_deck_bottom_eot_ids:
                for iid in list(p.return_to_deck_bottom_eot_ids):
                    stk = p.find_stack(iid)
                    if stk is not None and stk in p.battle_zone:
                        if self._has_leave_immunity(p, stk):
                            st.event_log.append(f'  -> コハク耐性: 《{stk.top_card.name}》は山札の下に戻らない')
                            continue
                        if stk.top_card.card_def.is_g_neo and stk.is_evolution:
                            for c in stk.under_cards:
                                c.tapped = False
                                p.deck.append(c)
                            stk.under_cards.clear()
                            st.event_log.append(f'  -> G-NEO耐性: 《{stk.top_card.name}》は場にとどまり下カードが山札の下へ')
                            continue
                        p.battle_zone.remove(stk)
                        p.cannot_leave_until.pop(stk.instance_id, None)
                        for c in stk.all_cards():
                            c.tapped = False
                            p.deck.append(c)
                        st.event_log.append(f'  -> ニンジャ・ストライク終了時: 《{stk.top_card.name}》を山札の下へ')
                p.return_to_deck_bottom_eot_ids.clear()
            for s in p.battle_zone:
                s.power_mod_turn = 0
        cur.sa_granted_ids.clear()
        for p_reset in st.players:
            p_reset.creatures_played_this_turn = 0
            p_reset.spells_cast_this_turn = 0
            p_reset.broke_shield_this_turn = False
            p_reset.turbo_rush_active = False
        st.creatures_entered_this_turn = 0
        st.elements_entered_this_turn = [0, 0]
        st.ninja_strike_used_this_attack = False
        st.final_revolution_used_this_turn = False
        st.post_triggers_continuation = None
        st.turn_player = 1 - st.turn_player
        st.decision_player = st.turn_player
        st.global_turn += 1
        nxt = st.players[st.turn_player]
        nxt.turn_count += 1
        expired = [iid for iid, until in nxt.cannot_leave_until.items() if nxt.turn_count >= until]
        for iid in expired:
            nxt.cannot_leave_until.pop(iid, None)
        for c in nxt.mana_zone:
            c.tapped = False
        for s in list(nxt.battle_zone):
            self._set_stack_tapped(nxt, s, False)
        for s in list(nxt.battle_zone):
            if self._has_dsl_trigger(s.top_card.card_def, 'ON_TURN_START'):
                self._enqueue_trigger(owner_id=nxt.player_id, trigger_type='ON_TURN_START', source_card=s.top_card, source_stack_id=s.instance_id)
        self._draw(nxt, 1)
        if st.phase != 'GAME_OVER':
            st.phase = 'MANA_CHARGE'
            st.event_log.append(f'--- [Global Turn {st.global_turn}] {nxt.name} のターン ---')
            if st.pending_triggers:
                self._drain_pending_triggers()

    def to_client_dto(self, viewer_player: int=0) -> dict[str, Any]:
        st = self.state

        def ser_player(p: PlayerZoneState, hide_private: bool) -> dict[str, Any]:
            return {'player_id': p.player_id, 'name': p.name, 'deck_id': p.deck_id, 'deck_count': len(p.deck), 'shield_count': len(p.shields), 'hand_count': len(p.hand), 'hand': [] if hide_private else [self._serialize_card(c, slot=i) for i, c in enumerate(p.hand)], 'mana_zone': [self._serialize_card(c, include_tapped=True) for c in p.mana_zone], 'battle_zone': [self._serialize_stack(s, slot=j) for j, s in enumerate(p.battle_zone)], 'graveyard': [self._serialize_card(c, include_tapped=True, force_untapped=True) for c in p.graveyard], 'graveyard_count': len(p.graveyard), 'abyss_count': len(p.abyss_zone), 'face_up_shield_uids': list(p.face_up_shield_uids), 'mana_civs': format_civs(p.mana_civs(), True), 'untapped_mana': p.untapped_mana_count(), 'total_mana': len(p.mana_zone)}
        return {'global_turn': st.global_turn, 'turn_player': st.turn_player, 'decision_player': st.decision_player, 'phase': st.phase, 'winner': st.winner, 'win_reason': st.win_reason, 'pending_choice': self._serialize_pending_choice(viewer_player), 'human': ser_player(st.players[viewer_player], hide_private=False), 'ai': ser_player(st.players[1 - viewer_player], hide_private=True), 'legal_actions': self.get_legal_actions() if st.decision_player == viewer_player else [], 'event_log': st.event_log[-30:]}
