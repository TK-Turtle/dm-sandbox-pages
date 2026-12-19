from __future__ import annotations
from dataclasses import replace
import random
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice, PlayerZoneState, canonical_card_id
from src.battle.cards.registry import apply_spec_overrides, get_trigger_handler
from src.battle.effect_dsl import CardEffectSpec, EffectAction, compile_card_effect_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
from src.engine.state import MAX_BZ_SLOTS
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
_SPEC_CACHE: dict[tuple[str, str], CardEffectSpec] = {}

def get_compiled_spec(card_def: CardDef) -> CardEffectSpec:
    key = (card_def.card_id, card_def.text, card_def.hyper_text)
    spec = _SPEC_CACHE.get(key)
    if spec is None:
        sides = None
        if card_def.spell_side_cost is not None:
            sides = [{'name': card_def.name, 'card_type': card_def.card_type.value, 'text': card_def.text}, {'name': card_def.spell_side_name or card_def.name, 'card_type': 'SPELL', 'text': card_def.spell_side_text or ''}]
        elif card_def.hyper_text or card_def.hyper_power is not None:
            sides = [{'name': card_def.name, 'card_type': card_def.card_type.value, 'power': card_def.power, 'text': card_def.text}, {'name': card_def.name, 'card_type': card_def.card_type.value, 'power': card_def.hyper_power, 'text': card_def.hyper_text or ''}]
        spec = compile_card_effect_spec(name=card_def.name, card_type=card_def.card_type.value, text=card_def.text, sides=sides)
        spec = apply_spec_overrides(card_def, spec)
        _SPEC_CACHE[key] = spec
    return spec

def clear_spec_cache() -> None:
    _SPEC_CACHE.clear()

def _effective_action_count(action: EffectAction, source_stack: ElementStack | None) -> int:
    base = max(1, action.count)
    if getattr(action, 'per_stack_card', False):
        mult = source_stack.total_cards if source_stack is not None else 1
        return base * max(1, mult)
    return base

def can_be_chokon_raid_source(host_cd: CardDef, cand_cd: CardDef) -> bool:
    if not (host_cd.is_neo_creature() or host_cd.is_pure_evolution()):
        return False
    is_valid_type = cand_cd.card_type == CardType.CREATURE or (cand_cd.card_type == CardType.TAMASEED and cand_cd.has_sinkarize)
    if not is_valid_type:
        return False
    if host_cd.evo_civs != Civ.NONE and (not bool(cand_cd.civs & host_cd.evo_civs)):
        return False
    return True

def _matches_filter_kind(card: CardInstance, filter_kind: str) -> bool:
    if filter_kind == 'ST_CARD':
        return get_compiled_spec(card.card_def).shield_trigger
    if filter_kind == 'CREATURE':
        return card.card_def.card_type == CardType.CREATURE
    if filter_kind == 'SPELL':
        return card.card_def.card_type == CardType.SPELL
    if filter_kind == 'TAMASEED':
        return card.card_def.card_type == CardType.TAMASEED
    if filter_kind == 'NEO_CREATURE':
        return card.card_def.card_type == CardType.CREATURE and card.card_def.is_neo_creature()
    return True

def _matches_race_filter(card_def: CardDef, race_filter: str) -> bool:
    if not race_filter:
        return True
    tokens = [t for t in race_filter.split('|') if t]
    if not tokens:
        return True
    return any((tok in r for r in card_def.races for tok in tokens))

def _build_mekraid_candidates(engine: BattleEngine, me: PlayerZoneState, pool: list[CardInstance], race_filter: str, max_c: int) -> tuple[list[CardInstance], list[bool], list[str]]:
    can_play_cr = engine._can_player_play_creature(me)
    can_cast_sp = engine._can_player_cast_spell(me)
    bz_full = len(me.battle_zone) >= MAX_BZ_SLOTS
    cands: list[CardInstance] = []
    cast_flags: list[bool] = []
    labels: list[str] = []
    for c in pool:
        cd = c.card_def
        if not _matches_race_filter(cd, race_filter):
            continue
        if cd.cost <= max_c:
            if cd.card_type == CardType.SPELL:
                if can_cast_sp:
                    cands.append(c)
                    cast_flags.append(False)
                    labels.append(f'[メクレイド] {c.name}（コスト{cd.cost}）')
            elif cd.card_type == CardType.CREATURE:
                can_enter = not bz_full or bool(engine._find_neo_evo_targets(me, cd))
                if can_play_cr and can_enter:
                    cands.append(c)
                    cast_flags.append(False)
                    labels.append(f'[メクレイド] {c.name}（コスト{cd.cost}）')
            elif cd.card_type == CardType.CASTLE:
                cands.append(c)
                cast_flags.append(False)
                labels.append(f'[メクレイド] {c.name}（コスト{cd.cost}）')
            elif not bz_full:
                cands.append(c)
                cast_flags.append(False)
                labels.append(f'[メクレイド] {c.name}（コスト{cd.cost}）')
        if cd.spell_side_cost is not None and cd.spell_side_cost <= max_c and cd.spell_side_text:
            if can_cast_sp:
                cands.append(c)
                cast_flags.append(True)
                sp_name = cd.spell_side_name or c.name
                labels.append(f'[メクレイド・呪文面] {sp_name}（コスト{cd.spell_side_cost}）')
    return (cands, cast_flags, labels)

def _can_play_non_creature_from_grave(engine: BattleEngine, me: PlayerZoneState, card: CardInstance, max_c: int) -> tuple[bool, bool]:
    cd = card.card_def
    if cd.card_type == CardType.SPELL:
        return (cd.cost <= max_c and engine._can_player_cast_spell(me), False)
    if cd.card_type == CardType.CREATURE:
        if cd.spell_side_cost is not None and cd.spell_side_cost <= max_c and cd.spell_side_text:
            return (engine._can_player_cast_spell(me), True)
        return (False, False)
    if cd.cost <= max_c:
        if cd.card_type == CardType.CASTLE:
            return (True, False)
        return (len(me.battle_zone) < MAX_BZ_SLOTS, False)
    return (False, False)

def _find_pure_evo_targets(engine: BattleEngine, owner: PlayerZoneState, card_def: CardDef) -> list[ElementStack]:
    return [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(card_def, is_creature_override=engine._is_stack_creature(owner, s))]

def _deploy_creature_with_evo_or_neo_choice(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance, *, from_zone: str='HAND', tapped: bool=False, from_ninja_strike: bool=False, grant_sa: bool=False, return_to_deck_bottom_eot: bool=False, allow_final_revolution: bool=False, from_ddd: bool=False, enqueue_on_play: bool=True, is_st_plus: bool=False, allow_interactive: bool=True, return_phase: str | None=None, return_decision_player: int | None=None, resume_meta: dict[str, Any] | None=None, log_prefix: str='', paid_mana: bool | None=None) -> tuple[ElementStack | None, bool]:
    st = engine.state
    if card.card_def.is_pure_evolution():
        bases = _find_pure_evo_targets(engine, owner, card.card_def)
        if not bases:
            st.event_log.append(f'  -> {card.name}: 進化元がいないため出せない')
            return (None, False)
        if len(bases) == 1 or not allow_interactive:
            stack = engine._enter_battle_zone(owner, card, evo_target=bases[0], tapped=tapped, from_ninja_strike=from_ninja_strike, from_zone=from_zone, skip_replacement=True, paid_mana=paid_mana)
            engine._finalize_deployed_creature(owner, card, stack, grant_sa=grant_sa, return_to_deck_bottom_eot=return_to_deck_bottom_eot, allow_final_revolution=allow_final_revolution, from_ddd=from_ddd, enqueue_on_play=enqueue_on_play, is_st_plus=is_st_plus)
            return (stack, False)
        ret_ph = return_phase or (st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase)
        ret_dp = return_decision_player if return_decision_player is not None else st.decision_player
        meta: dict[str, Any] = dict(resume_meta or {})
        meta.update({'pure_evo_from_zone': from_zone, 'pure_evo_tapped': bool(tapped), 'pure_evo_from_ninja_strike': bool(from_ninja_strike), 'pure_evo_grant_sa': bool(grant_sa), 'pure_evo_return_eot': bool(return_to_deck_bottom_eot), 'pure_evo_allow_fr': bool(allow_final_revolution), 'pure_evo_from_ddd': bool(from_ddd), 'pure_evo_enqueue_on_play': bool(enqueue_on_play), 'pure_evo_is_st_plus': bool(is_st_plus), 'pure_evo_paid_mana': paid_mana})
        labels = [f'[進化] {card.name} → {s.top_card.name}の上（P:{engine._stack_effective_power(owner, s)}, 構成:{s.total_cards}枚）' for s in bases]
        engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_PURE_EVO_TARGET', choice_kind='TARGET_CREATURE', source_card_name=log_prefix or card.name, prompt=f'進化元選択: 《{card.name}》を進化させるクリーチャーを選んでください', candidates=[s.top_card for s in bases], target_instance_ids=[s.instance_id for s in bases], candidate_labels=labels, allow_pass=False, return_phase=ret_ph, pool=[card], meta=meta, owner_id=owner.player_id, return_decision_player=ret_dp))
        return (None, True)
    return engine._deploy_creature_with_neo_choice(owner, card, from_zone=from_zone, tapped=tapped, from_ninja_strike=from_ninja_strike, grant_sa=grant_sa, return_to_deck_bottom_eot=return_to_deck_bottom_eot, allow_final_revolution=allow_final_revolution, from_ddd=from_ddd, enqueue_on_play=enqueue_on_play, is_st_plus=is_st_plus, return_phase=return_phase, return_decision_player=return_decision_player, resume_meta=resume_meta, log_prefix=log_prefix, paid_mana=paid_mana)

def _open_deck_bottom_order_choice(engine: BattleEngine, me: PlayerZoneState, source_name: str, cards: list[CardInstance], *, return_phase: str, return_decision_player: int | None, resume_meta: dict[str, Any] | None=None, allow_interactive: bool=True, prev_succeeded: bool=True, bottom_any_order: bool=False) -> bool:
    if not cards:
        return False
    if not bottom_any_order or len(cards) <= 1 or len({c.card_id for c in cards}) < 2 or (not allow_interactive):
        for c in cards:
            c.tapped = False
            me.deck.append(c)
        return False
    meta = dict(resume_meta or {})
    meta['bottom_order_prev_succeeded'] = prev_succeeded
    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_DECK_BOTTOM_ORDER', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}効果: 山札の下に置くカードを順に選んでください（残り{len(cards)}枚）', candidates=list(cards), target_instance_ids=[None] * len(cards), candidate_labels=[f'[山札の下へ] {c.name}（コスト{c.card_def.cost}）' for c in cards], allow_pass=False, return_phase=return_phase, pool=list(cards), meta=meta, owner_id=me.player_id, return_decision_player=return_decision_player))
    return True

def _execute_free_card(engine: BattleEngine, me: PlayerZoneState, card: CardInstance, *, from_zone: str='DECK', spell_to_deck_bottom: bool=False, cast_spell_side: bool=False, allow_interactive: bool=True, return_phase: str | None=None, return_decision_player: int | None=None, resume_meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    cd = card.card_def
    if cast_spell_side and cd.spell_side_text:
        sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
        if not engine._can_player_cast_spell(me, spell_cost=sp_cost):
            st.event_log.append(f'  -> {cd.spell_side_name or cd.name}: 呪文詠唱制限により唱えられない')
            return False
        sp_cd = CardDef(card_id=f'{cd.card_id}__spell', numeric_id=cd.numeric_id, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, civs=cd.spell_side_civs or cd.civs, cost=sp_cost, text=cd.spell_side_text)
        sp_spec = get_compiled_spec(sp_cd)
        me.spells_cast_this_turn += 1
        st.event_log.append(f'  -> 無料詠唱: 《{sp_cd.name}》')
        dest_after = 'DECK_BOTTOM' if spell_to_deck_bottom else None
        engine._begin_resolving_spell(me, card, dest=dest_after, spell_spec=sp_spec)
        if allow_interactive:
            opened = execute_triggered_effects(engine, me.player_id, sp_cd, 'SPELL_RESOLVE', source_card=card, return_phase=return_phase, return_decision_player=return_decision_player, allow_interactive=True)
            if not opened:
                engine._flush_resolving_spells()
                if card in st.resolving_zone and card.uid in st.resolving_spell_meta:
                    meta = st.resolving_spell_meta.pop(card.uid, None)
                    st.resolving_zone.remove(card)
                    card.tapped = False
                    dest_owner = st.players[int(meta.get('dest_owner_id', meta.get('owner_id', me.player_id)))]
                    dest = str(meta.get('dest', 'GRAVE'))
                    if dest == 'MANA':
                        engine._put_to_mana(dest_owner, card)
                        st.event_log.append(f'  -> チャージャー: 《{card.name}》をマナゾーンに置いた')
                    elif dest == 'DECK_BOTTOM':
                        dest_owner.deck.append(card)
                        st.event_log.append(f'  -> リサイクル: 《{card.name}》を山札の下に置いた')
                    else:
                        dest_owner.graveyard.append(card)
                        engine._on_cards_put_to_grave(dest_owner, [card])
            return opened
        execute_triggered_effects(engine, me.player_id, sp_cd, 'SPELL_RESOLVE', source_card=card, allow_interactive=False)
        engine._flush_resolving_spells()
        return False
    if cd.card_type == CardType.SPELL:
        if not engine._can_player_cast_spell(me):
            st.event_log.append(f'  -> {cd.name}: 呪文詠唱制限により唱えられない')
            return False
        me.spells_cast_this_turn += 1
        st.event_log.append(f'  -> 無料詠唱: 《{cd.name}》')
        if allow_interactive:
            dest_after = 'DECK_BOTTOM' if spell_to_deck_bottom else 'GRAVE'
            st.resolving_zone.append(card)
            engine._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=card, source_stack_id=None, payload={'resolving_dest': dest_after})
            return False
        execute_triggered_effects(engine, me.player_id, cd, 'SPELL_RESOLVE', source_card=card, allow_interactive=False)
        card.tapped = False
        if spell_to_deck_bottom:
            me.deck.append(card)
        else:
            me.graveyard.append(card)
        return False
    if cd.card_type == CardType.CREATURE:
        if not engine._can_player_play_creature(me):
            st.event_log.append(f'  -> {cd.name}: クリーチャー召喚・登場制限により出せない')
            return False
        if cd.is_pure_evolution():
            if not _find_pure_evo_targets(engine, me, cd):
                st.event_log.append(f'  -> {cd.name}: 進化元がいないため出せない')
                return False
        elif len(me.battle_zone) >= MAX_BZ_SLOTS and (not engine._find_neo_evo_targets(me, cd)):
            st.event_log.append(f'  -> {cd.name}: バトルゾーン上限のため出せない')
            return False
    _, opened_neo = _deploy_creature_with_evo_or_neo_choice(engine, me, card, from_zone=from_zone, allow_interactive=allow_interactive, return_phase=return_phase, return_decision_player=return_decision_player, resume_meta=resume_meta)
    return bool(opened_neo)

def _filter_opp_creatures(opp: PlayerZoneState, *, global_turn: int, max_power: int | None=None, max_cost: int | None=None, untapped_only: bool=False, tapped_only: bool=False, element_target: bool=False, non_evo_only: bool=False, civ_filter: Civ=Civ.NONE, race_filter: str='', ignore_untargetable: bool=False, source_cost: int | None=None, engine: BattleEngine | None=None) -> list[ElementStack]:
    res: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if not element_target and (not s.is_creature):
            continue
        if not ignore_untargetable:
            if engine is not None and engine._is_untargetable(opp, s):
                continue
            if source_cost is not None and 'ssx_cost_protection' in s.effective_super_soul_x() and (source_cost < s.top_card.card_def.cost):
                continue
        if max_power is not None:
            if not s.is_creature:
                continue
            eff_pw = engine._stack_effective_power(opp, s) if engine is not None else s.effective_power()
            if eff_pw > max_power:
                continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if untapped_only and s.tapped:
            continue
        if tapped_only and (not s.tapped):
            continue
        if non_evo_only and s.is_evolution:
            continue
        if civ_filter != Civ.NONE and (not bool(s.top_card.card_def.civs & civ_filter)):
            continue
        if race_filter and (not _matches_race_filter(s.top_card.card_def, race_filter)):
            continue
        res.append(s)
    return res

def _collect_scoped_targets(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, action: EffectAction, *, untapped_only: bool=False, ignore_untargetable_all: bool=False) -> list[ElementStack]:
    st = engine.state
    scope = getattr(action, 'target_scope', 'OPP')
    targets: list[ElementStack] = []
    if scope in ('OPP', 'ANY'):
        targets.extend(_filter_opp_creatures(opp, global_turn=st.global_turn, max_power=action.max_power, max_cost=action.max_cost, untapped_only=untapped_only, tapped_only=action.tapped_only, element_target=action.element_target, non_evo_only=action.non_evo_only, civ_filter=action.civ_filter, race_filter=action.race_filter, ignore_untargetable=ignore_untargetable_all, engine=engine))
    if scope in ('SELF', 'ANY'):
        targets.extend(_filter_opp_creatures(me, global_turn=st.global_turn, max_power=action.max_power, max_cost=action.max_cost, untapped_only=untapped_only, tapped_only=action.tapped_only, element_target=action.element_target, non_evo_only=action.non_evo_only, civ_filter=action.civ_filter, race_filter=action.race_filter, ignore_untargetable=True, engine=engine))
    return targets

def _apply_target_opp_op(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, op: str, source_name: str, *, untap_lock: str='', is_targeted: bool=True, amount: int=0, zero_kill: bool=True, filter_kind: str='') -> None:
    st = engine.state
    if is_targeted and me.player_id != opp.player_id and (op in ('DESTROY_OPP', 'TAP_OPP', 'FREEZE_OPP', 'SEND_TO_ABYSS', 'ADD_SEAL_OPP', 'POWER_MINUS_OPP')):
        engine._notify_creature_targeted_by_opp(opp, target)
    if op == 'DESTROY_OPP':
        engine._destroy_stack(opp, target)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》を破壊')
    elif op == 'BOUNCE_OPP':
        engine._remove_specific_opp_element(me, opp, target, 'hand', f'{source_name}効果', is_targeted=is_targeted)
    elif op == 'SEND_OPP_TO_MANA':
        engine._remove_specific_opp_element(me, opp, target, 'mana', f'{source_name}効果', is_targeted=is_targeted)
    elif op == 'SHIELDIZE_OPP':
        engine._remove_specific_opp_element(me, opp, target, 'shield', f'{source_name}効果', is_targeted=is_targeted)
    elif op == 'TAP_OPP':
        engine._set_stack_tapped(opp, target, True)
        if untap_lock == 'UNTIL_MY_NEXT_TURN':
            until_turn = st.global_turn + 1 if me.player_id == st.turn_player else st.global_turn
            target.cannot_untap_until_global_turn = max(target.cannot_untap_until_global_turn, until_turn)
            st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》をタップ（次の自分のターンのはじめまでアンタップしない）')
        elif untap_lock == 'SKIP_OPP_NEXT_UNTAP':
            target.skip_next_untap_step = True
            st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》をタップ（次の相手のターンのはじめにアンタップしない）')
        else:
            st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》をタップ')
    elif op == 'FREEZE_OPP':
        until_turn = st.global_turn + 1 if me.player_id == st.turn_player else st.global_turn
        target.freeze_until_global_turn = max(target.freeze_until_global_turn, until_turn)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》は攻撃もブロックもできない')
    elif op == 'SEND_TO_ABYSS':
        engine._send_to_abyss(opp, target, f'{source_name}効果')
    elif op == 'ADD_SEAL_OPP':
        engine._add_seals(opp, target, 1, reason=f'{source_name}効果')
    elif op == 'DECK_BOTTOM_OPP':
        engine._remove_specific_opp_element(me, opp, target, 'deck_bottom', f'{source_name}効果', is_targeted=is_targeted)
    elif op == 'POWER_MINUS_OPP':
        target.power_mod_turn -= amount
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワーを-{amount}')
        if zero_kill:
            engine._check_state_based_actions()
    elif op == 'POWER_PLUS_SELF_ONE':
        target.power_mod_turn += amount
        if filter_kind == 'POWERED_BREAKER':
            target.powered_breaker_until_turn = st.global_turn
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワー+{amount}')
    elif op == 'UNTAP_ALLY_CREATURE':
        engine._set_stack_tapped(opp, target, False)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》をアンタップ')

def _run_immediate_op(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, source_name: str, action: EffectAction, source_stack: ElementStack | None, source_card: CardInstance | None=None) -> bool:
    st = engine.state
    op = action.op
    if source_card is None and source_stack is not None:
        source_card = source_stack.top_card
    if op == 'DRAW':
        before = len(me.hand)
        engine._draw(me, _effective_action_count(action, source_stack))
        drawn = len(me.hand) - before
        if st.phase != 'GAME_OVER' and drawn > 0:
            st.event_log.append(f'  -> {source_name}効果: {drawn}枚ドロー')
        return drawn > 0
    if op == 'DISCARD_SELF':
        discarded_cards: list[CardInstance] = []
        replaced_any = False
        for _ in range(min(action.count, len(me.hand))):
            if not me.hand:
                break
            c = me.hand[-1]
            if hasattr(engine, '_try_discard_replacement') and engine._try_discard_replacement(me, c):
                replaced_any = True
                if engine._has_active_choice_or_game_over():
                    break
                continue
            if c in me.hand:
                me.hand.remove(c)
            c.tapped = False
            me.graveyard.append(c)
            discarded_cards.append(c)
        if discarded_cards:
            st.event_log.append(f'  -> {source_name}効果: 自分の手札を{len(discarded_cards)}枚捨てた')
            if hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(me, discarded_cards)
            if hasattr(engine, '_on_self_cards_discarded'):
                engine._on_self_cards_discarded(me, discarded_cards)
        return len(discarded_cards) > 0 or replaced_any
    if op == 'MANA_BOOST':
        boosted = 0
        for _ in range(min(action.count, len(me.deck))):
            c = me.deck.pop(0)
            engine._put_to_mana(me, c, force_tapped=action.tapped)
            boosted += 1
        if boosted > 0:
            tap_note = '（タップイン）' if action.tapped else ''
            st.event_log.append(f'  -> {source_name}効果: マナ+{boosted}{tap_note}')
        return boosted > 0
    if op == 'MILL':
        target_p = opp if action.target_opp else me
        milled_cards: list[CardInstance] = []
        for _ in range(min(action.count, len(target_p.deck))):
            c = target_p.deck.pop(0)
            c.tapped = False
            target_p.graveyard.append(c)
            milled_cards.append(c)
        if milled_cards:
            who = '相手の' if action.target_opp else ''
            st.event_log.append(f'  -> {source_name}効果: {who}山札から{len(milled_cards)}枚を墓地へ')
            for mc in milled_cards:
                if hasattr(engine, '_on_card_milled'):
                    engine._on_card_milled(target_p, mc)
            if hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(target_p, milled_cards)
        return len(milled_cards) > 0
    if op == 'ADD_SHIELD':
        added = 0
        for _ in range(min(action.count, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            me.shields.append(c)
            added += 1
        if added > 0:
            st.event_log.append(f'  -> {source_name}効果: シールド+{added}')
        return added > 0
    if op == 'DISCARD_OPP':
        if any((s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).hand_discard_immune for s in opp.battle_zone)):
            st.event_log.append(f'  -> {source_name}効果: 相手の手札は効果で捨てられない')
            return False
        discarded_cards: list[CardInstance] = []
        replaced_any = False
        for _ in range(min(action.count, len(opp.hand))):
            if not opp.hand:
                break
            idx = random.Random(st.seed + st.global_turn * 131 + len(opp.hand)).randrange(len(opp.hand)) if action.random_discard else 0
            c = opp.hand[idx]
            if hasattr(engine, '_try_discard_replacement') and engine._try_discard_replacement(opp, c):
                replaced_any = True
                if engine._has_active_choice_or_game_over():
                    break
                continue
            if c in opp.hand:
                opp.hand.remove(c)
            c.tapped = False
            opp.graveyard.append(c)
            discarded_cards.append(c)
        if discarded_cards:
            st.event_log.append(f'  -> {source_name}効果: 相手の手札を{len(discarded_cards)}枚捨てさせた')
            if hasattr(engine, '_on_opp_cards_discarded'):
                engine._on_opp_cards_discarded(me, opp, discarded_cards)
            if hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(opp, discarded_cards)
        return len(discarded_cards) > 0 or replaced_any
    if op == 'UNTAP_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            engine._set_stack_tapped(me, source_stack, False)
            st.event_log.append(f'  -> {source_name}効果: アンタップ')
            return True
        tapped_allies = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed) and s.tapped]
        if tapped_allies:
            untapped_n = 0
            for s in tapped_allies[:max(1, action.count)]:
                engine._set_stack_tapped(me, s, False)
                untapped_n += 1
            st.event_log.append(f'  -> {source_name}効果: 自分のクリーチャーを{untapped_n}体アンタップ')
            return True
        return False
    if op == 'UNTAP_MANA_N':
        tapped_mana = [c for c in me.mana_zone if c.tapped]
        cnt = min(action.count, len(tapped_mana))
        for c in tapped_mana[:cnt]:
            c.tapped = False
        if cnt > 0:
            st.event_log.append(f'  -> {source_name}効果: マナを{cnt}枚アンタップ')
        return cnt > 0
    if op == 'LOOK_TOP_VIEW':
        if len(me.deck) < action.look_n:
            st.event_log.append(f'  -> {source_name}効果: 山札が{action.look_n}枚未満のため見られない')
            return False
        top_names = '・'.join((c.name for c in me.deck[:action.look_n]))
        st.event_log.append(f'  -> {source_name}効果: 山札の上から{action.look_n}枚を見た（{top_names}）')
        return True
    if op == 'FLIP_MANA_FACE_DOWN':
        face_up = [c for c in me.mana_zone if c.uid not in me.face_down_mana_uids]
        flipped = 0
        for c in face_up[:action.count]:
            me.face_down_mana_uids.add(c.uid)
            flipped += 1
        if flipped > 0:
            st.event_log.append(f'  -> {source_name}効果: マナを{flipped}枚裏向きにした')
        return flipped > 0
    if op == 'REVEAL_TOP_ADD_ZENITH_OR_COLORLESS':
        if not me.deck:
            return False
        top = me.deck.pop(0)
        top.tapped = False
        is_zenith_or_colorless = top.card_def.civs == Civ.NONE or any(('ゼニス' in r for r in top.card_def.races))
        if is_zenith_or_colorless:
            me.hand.append(top)
            st.event_log.append(f'  -> {source_name}効果: 《{top.name}》を表向きにして手札へ')
            return True
        me.deck.append(top)
        st.event_log.append(f'  -> {source_name}効果: 《{top.name}》を表向きにして山札の下へ')
        return True
    if op == 'SEND_OPP_CREATURES_LE_FACE_DOWN_MANA_TO_MANA_FACEDOWN':
        fd_cnt = me.face_down_mana_count()
        targets = [s for s in list(opp.battle_zone) if engine._is_stack_creature(opp, s) and (not s.is_sealed) and (s.top_card.card_def.cost <= fd_cnt)]
        if not targets:
            return False
        for t in targets:
            engine._remove_specific_opp_element(me, opp, t, 'mana_facedown', source_name)
        return True
    if op == 'NEXT_CREATURE_COST_DISCOUNT':
        me.next_creature_cost_discount += max(0, action.amount)
        st.event_log.append(f'  -> {source_name}効果: 次に召喚する自分のクリーチャーのコスト-{action.amount}')
        return True
    if op == 'GRAVE_TO_MANA_TAPPED_ANY':
        if not me.graveyard:
            return False
        moved = list(me.graveyard)
        me.graveyard.clear()
        for c in moved:
            c.tapped = True
            me.mana_zone.append(c)
        st.event_log.append(f'  -> {source_name}効果: 墓地のカード{len(moved)}枚をタップしてマナゾーンへ')
        return True
    if op == 'MANA_TO_GRAVE_SELF':
        if not me.mana_zone:
            return False
        moved = 0
        for _ in range(min(action.count, len(me.mana_zone))):
            c = me.mana_zone.pop()
            me.face_down_mana_uids.discard(c.uid)
            c.tapped = False
            me.graveyard.append(c)
            moved += 1
        if moved > 0:
            st.event_log.append(f'  -> {source_name}効果: マナゾーンから{moved}枚を墓地へ')
        return moved > 0
    if op == 'POWER_MINUS_OPP_ALL':
        creatures = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed)]
        if not creatures:
            return False
        for s in creatures:
            s.power_mod_turn -= action.amount
        st.event_log.append(f'  -> {source_name}効果: 相手のクリーチャーすべてのパワー-{action.amount}')
        engine._check_state_based_actions()
        return True
    if op == 'POWER_PLUS_SELF_ALL':
        creatures = [s for s in me.battle_zone if s.is_creature]
        if not creatures:
            return False
        for s in creatures:
            s.power_mod_turn += action.amount
            if action.filter_kind == 'T_BREAKER':
                s.extra_breakers_until_turn = st.global_turn
                s.extra_breakers_value = max(s.extra_breakers_value, 3)
            elif action.filter_kind == 'POWERED_BREAKER':
                s.powered_breaker_until_turn = st.global_turn
        st.event_log.append(f'  -> {source_name}効果: 自軍{len(creatures)}体のパワー+{action.amount}')
        return True
    if op == 'POWER_PLUS_SELF_ONE':
        creatures = [s for s in me.battle_zone if s.is_creature]
        if not creatures:
            return False
        target = max(creatures, key=lambda s: s.effective_power())
        target.power_mod_turn += action.amount
        if action.filter_kind == 'POWERED_BREAKER':
            target.powered_breaker_until_turn = st.global_turn
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワー+{action.amount}')
        return True
    if op == 'BREAK_SELF_SHIELD':
        if not me.shields:
            return False
        cnt = max(1, action.count)
        engine._break_shields(me, me, cnt, reason=f'{source_name}効果', attacker=source_stack)
        return True
    if op == 'BREAK_OPP_SHIELD':
        if not opp.shields:
            return False
        cnt = max(1, action.count)
        engine._break_shields(me, opp, cnt, reason=f'{source_name}効果', attacker=source_stack)
        return True
    if op == 'ADD_SEAL_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            engine._add_seals(me, source_stack, action.count, reason=f'{source_name}効果')
            return True
        return False
    if op == 'BATTLE_SELF_AND_OPP':
        my_c = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed)]
        src_cost = source_card.card_def.cost if source_card is not None else source_stack.top_card.card_def.cost if source_stack is not None else None
        opp_c = _filter_opp_creatures(opp, global_turn=st.global_turn, engine=engine, source_cost=src_cost)
        if not my_c or not opp_c:
            return False
        if source_stack is not None and source_stack in my_c:
            fighter = source_stack
        else:
            fighter = max(my_c, key=lambda s: engine._stack_effective_power(me, s))
        fp = engine._stack_effective_power(me, fighter)
        winnable = [s for s in opp_c if engine._stack_effective_power(opp, s) < fp]
        if not winnable and action.optional:
            return False
        target = max(winnable, key=lambda s: engine._stack_effective_power(opp, s)) if winnable else min(opp_c, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, target)
        engine._resolve_creature_battle(me, fighter, opp, target, defer_drain=True)
        return True
    if op == 'GRANT_SA_ALL':
        granted = 0
        for s in me.battle_zone:
            if s.is_creature:
                me.sa_granted_ids.add(s.instance_id)
                granted += 1
        if granted > 0:
            st.event_log.append(f'  -> {source_name}効果: 自軍{granted}体にスピードアタッカー付与')
        return granted > 0
    if op == 'POWER_MINUS_OPP':
        creatures = _collect_scoped_targets(engine, me, opp, action)
        if not creatures:
            return False

        def _eff_p(s: ElementStack) -> int:
            return engine._stack_effective_power(opp if s in opp.battle_zone else me, s)
        killable = [s for s in creatures if _eff_p(s) - action.amount <= 0]
        target = max(killable, key=_eff_p) if killable else max(creatures, key=_eff_p)
        tgt_owner = opp if target in opp.battle_zone else me
        if tgt_owner.player_id != me.player_id:
            engine._notify_creature_targeted_by_opp(tgt_owner, target)
        target.power_mod_turn -= action.amount
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワーを-{action.amount}')
        if action.zero_kill:
            engine._check_state_based_actions()
        return True
    if op == 'PLAY_FROM_HAND_OR_GRAVE':
        zones: list[tuple[str, list[CardInstance]]] = []
        if action.source in ('HAND', 'HAND_OR_GRAVE'):
            zones.append(('手札', me.hand))
        if action.source in ('GRAVE', 'HAND_OR_GRAVE', 'MANA_OR_GRAVE'):
            zones.append(('墓地', me.graveyard))
        if action.source in ('MANA', 'MANA_OR_GRAVE'):
            zones.append(('マナゾーン', me.mana_zone))
        chosen_card: CardInstance | None = None
        chosen_zone: list[CardInstance] | None = None
        chosen_zone_label = ''
        allow_spell = action.filter_kind in ('ST_CARD', 'SPELL')
        for z_label, z_list in zones:
            cands = [c for c in z_list if (c.card_def.card_type == CardType.CREATURE and len(me.battle_zone) < MAX_BZ_SLOTS and engine._can_player_play_creature(me) or (allow_spell and c.card_def.card_type == CardType.SPELL and engine._can_player_cast_spell(me))) and _matches_filter_kind(c, action.filter_kind) and (action.max_cost is None or c.card_def.cost <= action.max_cost) and (not (c.card_def.is_dream and any((s.top_card.card_id == c.card_id for s in me.battle_zone))))]
            if cands:
                cands.sort(key=lambda c: (-c.card_def.cost, -c.card_def.power))
                chosen_card = cands[0]
                chosen_zone = z_list
                chosen_zone_label = z_label
                break
        if chosen_card is not None and chosen_zone is not None:
            chosen_zone.remove(chosen_card)
            chosen_card.tapped = False
            if chosen_card.card_def.card_type == CardType.SPELL:
                me.spells_cast_this_turn += 1
                st.event_log.append(f'  -> {source_name}効果: {chosen_zone_label}から《{chosen_card.name}》をコストを支払わず唱えた')
                dest_after = 'DECK_BOTTOM' if action.filter_kind == 'ST_CARD' and chosen_zone_label == '墓地' else 'GRAVE'
                st.resolving_zone.append(chosen_card)
                engine._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen_card, source_stack_id=None, payload={'resolving_dest': dest_after})
            else:
                st.event_log.append(f'  -> {source_name}効果: {chosen_zone_label}から《{chosen_card.name}》をコストを支払わずに出した')
                _, opened_neo = _deploy_creature_with_evo_or_neo_choice(engine, me, chosen_card, from_zone='HAND' if chosen_zone_label == '手札' else 'GRAVE' if chosen_zone_label == '墓地' else 'MANA', allow_interactive=False, log_prefix=source_name)
                if opened_neo:
                    return True
            return True
        return False
    if op == 'CHOKON_RAID':
        if source_stack is None or source_stack not in me.battle_zone or (not me.deck):
            return False
        ln = max(1, action.look_n or 3)
        rev = [me.deck.pop(0) for _ in range(min(ln, len(me.deck)))]
        top_cd = source_stack.top_card.card_def
        cands = [c for c in rev if can_be_chokon_raid_source(top_cd, c.card_def)]
        chosen = max(cands, key=lambda c: c.card_def.cost) if cands else None
        if chosen is not None:
            rev.remove(chosen)
            chosen.tapped = False
            source_stack.add_under_cards([chosen])
            st.event_log.append(f'  -> 超魂レイド({source_name}): 《{chosen.name}》を下に置いた')
        for c in rev:
            c.tapped = False
            me.deck.append(c)
        return chosen is not None
    if op == 'J_BIG':
        others = [s for s in me.battle_zone if s is not source_stack and (not s.is_sealed) and any(('ジョーカーズ' in r for r in s.top_card.card_def.races))]
        used = 0
        for o_s in others[:max(1, action.count)]:
            o_sp = get_compiled_spec(o_s.top_card.card_def)
            cand_acts = list(o_sp.actions)
            if o_sp.hyper_actions and o_s.is_hyper_active(me.turn_count, st.global_turn):
                cand_acts.extend(o_sp.hyper_actions)
            sub_acts = [a for a in cand_acts if a.trigger == 'ON_PLAY' and a.op != 'J_BIG']
            if sub_acts:
                st.event_log.append(f'  -> Jビッグ({source_name}): 《{o_s.top_card.name}》のCIP能力を発動')
                _execute_action_list(engine, me, o_s.top_card.name, sub_acts, o_s, source_card=o_s.top_card, allow_interactive=False, return_phase=st.phase)
                used += 1
        if used == 0:
            st.event_log.append(f'  -> Jビッグ({source_name}): 対象となる他のジョーカーズなし')
        return used > 0
    if op == 'J_CHANGE':
        if source_stack is None or source_stack not in me.battle_zone:
            return False
        mc = action.max_cost if action.max_cost is not None else 6
        cands = [c for c in me.mana_zone if not me.is_mana_face_down(c) and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= mc) and any(('ジョーカーズ' in r for r in c.card_def.races))]
        if not cands:
            return False
        pick = max(cands, key=lambda c: c.card_def.cost)
        me.mana_zone.remove(pick)
        me.battle_zone.remove(source_stack)
        me.cannot_leave_until.pop(source_stack.instance_id, None)
        for c in source_stack.all_cards():
            engine._put_to_mana(me, c)
        pick.tapped = True
        st.event_log.append(f'  -> Jチェンジ({source_name}): マナの《{pick.name}》と入れ替え')
        _deploy_creature_with_evo_or_neo_choice(engine, me, pick, from_zone='MANA', tapped=True, allow_interactive=False, log_prefix=f'Jチェンジ({source_name})')
        return True
    if op == 'SHIELD_TO_MANA_SELF':
        moved = 0
        for _ in range(min(max(1, action.count), len(me.shields))):
            top_sh = me.shields[0]
            was_face_up_g_castle = top_sh.uid in me.face_up_shield_uids and top_sh.card_def.card_type == CardType.CASTLE
            sc = engine._pop_shield_card(me, 0, to_hand=False, allow_st=False)
            if sc is not None:
                if was_face_up_g_castle:
                    sc.tapped = False
                    me.graveyard.append(sc)
                    if hasattr(engine, '_on_cards_put_to_grave'):
                        engine._on_cards_put_to_grave(me, [sc])
                    st.event_log.append(f'  -> CR 822.3: 表向き城《{sc.name}》はマナゾーンのかわりに墓地へ')
                else:
                    engine._put_to_mana(me, sc)
                moved += 1
        if moved > 0:
            st.event_log.append(f'  -> {source_name}効果: 自分のシールド{moved}つをマナゾーンに置いた')
        return moved > 0
    if op == 'SHIELD_TO_HAND_SELF':
        moved = 0
        for _ in range(min(max(1, action.count), len(me.shields))):
            sc = engine._pop_shield_card(me, 0, to_hand=True, allow_st=False)
            if sc is not None:
                moved += 1
        if moved > 0:
            st.event_log.append(f'  -> {source_name}効果: 自分のシールド{moved}つを手札に加えた')
        return moved > 0
    if op == 'HAND_TO_SHIELD_SELF':
        moved = 0
        for _ in range(min(max(1, action.count), len(me.hand))):
            c = me.hand.pop()
            c.tapped = False
            me.shields.append(c)
            moved += 1
        if moved > 0:
            st.event_log.append(f'  -> {source_name}効果: 手札{moved}枚をシールド化した')
        return moved > 0
    if op == 'DECK_BOTTOM_OPP':
        targets = _collect_scoped_targets(engine, me, opp, action)
        if not targets:
            return False
        moved = 0
        for t in targets[:max(1, action.count)]:
            tgt_owner = opp if t in opp.battle_zone else me
            engine._remove_specific_opp_element(me, tgt_owner, t, 'deck_bottom', source_name)
            moved += 1
        return moved > 0
    if op == 'GRANT_LEAVE_IMMUNITY_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            me.cannot_leave_until[source_stack.instance_id] = me.turn_count + 1
            st.event_log.append(f'  -> {source_name}効果: 次の自分のターンのはじめまで離れない')
            return True
        return False
    if op == 'EXTRA_WIN':
        if not engine._try_lose_replacement(opp, by_creature_attack=False):
            st.winner = me.player_id
            st.win_reason = 'EX_WIN'
            st.phase = 'GAME_OVER'
            st.event_log.append(f'  -> {source_name}効果: {me.name} が特殊勝利！')
        return True
    if op == 'EXTRA_TURN':
        me.extra_turns_queued = getattr(me, 'extra_turns_queued', 0) + 1
        st.event_log.append(f'  -> {source_name}効果: 追加ターンを獲得')
        return True
    if op == 'LOOK_TOP_MANA_AND_MILL':
        ln = max(1, action.look_n or 4)
        pn = max(1, action.pick_n or 1)
        rev = [me.deck.pop(0) for _ in range(min(ln, len(me.deck)))]
        if not rev:
            return False
        for c in rev[:pn]:
            engine._put_to_mana(me, c)
        for c in rev[pn:]:
            c.tapped = False
            me.graveyard.append(c)
        st.event_log.append(f'  -> {source_name}効果: 山札上{len(rev)}枚を見て{min(pn, len(rev))}枚をマナ、残りを墓地へ')
        return True
    if op == 'BURN_OPP_SHIELD':
        burned = 0
        for _ in range(min(max(1, action.count), len(opp.shields))):
            sc = engine._pop_shield_card(opp, 0, to_hand=False, allow_st=False)
            if sc is not None:
                sc.tapped = False
                opp.graveyard.append(sc)
                burned += 1
        if burned > 0:
            st.event_log.append(f'  -> {source_name}効果: 相手のシールド{burned}つを墓地に置いた')
        return burned > 0
    if op == 'CAST_OPP_GRAVE_SPELL':
        spells = [c for c in opp.graveyard if c.card_def.card_type == CardType.SPELL and (action.max_cost is None or c.card_def.cost <= action.max_cost)]
        if not spells:
            return False
        pick = max(spells, key=lambda c: c.card_def.cost)
        opp.graveyard.remove(pick)
        st.event_log.append(f'  -> {source_name}効果: 相手の墓地から《{pick.name}》を無料詠唱')
        execute_triggered_effects(engine, me.player_id, pick.card_def, 'SPELL_RESOLVE', source_card=pick, allow_interactive=False)
        pick.tapped = False
        opp.deck.append(pick)
        return True
    if op == 'PUT_UNDER_CREATURE':
        if len(me.battle_zone) >= 2:
            donor = next((s for s in me.battle_zone if s is not source_stack), None)
            host = source_stack if source_stack is not None and source_stack in me.battle_zone else me.battle_zone[0]
            if donor is not None and host is not None and (donor is not host):
                me.battle_zone.remove(donor)
                me.cannot_leave_until.pop(donor.instance_id, None)
                host.under_cards.extend(donor.all_cards())
                st.event_log.append(f'  -> {source_name}効果: 《{donor.top_card.name}》を《{host.top_card.name}》の下に置いた')
                return True
        return False
    if op == 'GACHINKO_JUDGE':
        if not me.deck or not opp.deck:
            return False
        my_c = me.deck.pop(0)
        opp_c = opp.deck.pop(0)
        my_c.tapped = False
        opp_c.tapped = False
        me.deck.append(my_c)
        opp.deck.append(opp_c)
        won = my_c.card_def.power >= opp_c.card_def.power
        st.event_log.append(f"  -> パワー・ガチンコ・ジャッジ({source_name}): 《{my_c.name}》({my_c.card_def.power}) vs 《{opp_c.name}》({opp_c.card_def.power}) -> {('勝利' if won else '敗北')}")
        return won
    if op == 'POWER_MINUS_PER_GRAVE':
        targets = _filter_opp_creatures(opp, global_turn=st.global_turn, engine=engine)
        if not targets:
            return False
        delta = max(1, action.amount or 1000) * len(me.graveyard)
        if delta <= 0:
            return False
        tgt = max(targets, key=lambda s: s.effective_power())
        engine._notify_creature_targeted_by_opp(opp, tgt)
        tgt.power_mod_turn -= delta
        st.event_log.append(f'  -> {source_name}効果: 《{tgt.top_card.name}》のパワー-{delta}（墓地{len(me.graveyard)}枚）')
        engine._check_state_based_actions()
        return True
    if op == 'DOUBLE_POWER_SELF':
        target = source_stack if source_stack is not None and source_stack in me.battle_zone else next((s for s in me.battle_zone if s.is_creature and (not s.is_sealed)), None)
        if target is None:
            return False
        cur = target.effective_power()
        target.power_mod_turn += cur
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワーを2倍(+{cur})')
        return True
    if op == 'WHEEL_SELF_PLUS_ONE':
        n = len(me.hand)
        discarded_cards: list[CardInstance] = []
        while me.hand:
            c = me.hand.pop()
            c.tapped = False
            me.graveyard.append(c)
            discarded_cards.append(c)
        if discarded_cards and hasattr(engine, '_on_cards_put_to_grave'):
            engine._on_cards_put_to_grave(me, discarded_cards)
        before = len(me.hand)
        engine._draw(me, n + 1)
        drawn = len(me.hand) - before
        st.event_log.append(f'  -> {source_name}効果: 手札{n}枚をすべて捨て、{drawn}枚ドロー')
        return True
    if op == 'RESET_PLAYER_TO_DECK':
        target_p = opp
        moved = 0
        for s in list(target_p.battle_zone):
            target_p.battle_zone.remove(s)
            target_p.cannot_leave_until.pop(s.instance_id, None)
            for c in s.all_cards():
                c.tapped = False
                target_p.deck.append(c)
                moved += 1
        while target_p.hand:
            c = target_p.hand.pop()
            c.tapped = False
            target_p.deck.append(c)
            moved += 1
        while target_p.graveyard:
            c = target_p.graveyard.pop()
            c.tapped = False
            target_p.deck.append(c)
            moved += 1
        random.Random(st.seed + st.global_turn * 1009 + moved).shuffle(target_p.deck)
        st.event_log.append(f'  -> {source_name}効果: {target_p.name} のBZ/手札/墓地{moved}枚を山札に戻してシャッフル')
        return True
    if op == 'LOCK_OPP_SPELL_TURN':
        until_gt = st.global_turn + (2 if st.turn_player == me.player_id else 1)
        opp.spell_locked_until_global_turn = max(opp.spell_locked_until_global_turn, until_gt)
        st.event_log.append(f'  -> {source_name}効果: 次の自分のターンのはじめまで相手は呪文を唱えられない')
        return True
    if op == 'TAP_OPP_MANA':
        untapped = [c for c in opp.mana_zone if not c.tapped]
        tapped_n = 0
        for c in untapped[:max(1, action.count)]:
            c.tapped = True
            tapped_n += 1
        st.event_log.append(f'  -> {source_name}効果: 相手のマナを{tapped_n}枚タップ')
        return tapped_n > 0
    if op == 'TAP_OR_UNTAP_CREATURE':
        targets = _filter_opp_creatures(opp, untapped_only=True, global_turn=st.global_turn)
        if targets:
            t = max(targets, key=lambda s: s.effective_power())
            engine._set_stack_tapped(opp, t, True)
            st.event_log.append(f'  -> {source_name}効果: 《{t.top_card.name}》をタップ')
            return True
        tapped_allies = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed) and s.tapped]
        if tapped_allies:
            engine._set_stack_tapped(me, tapped_allies[0], False)
            st.event_log.append(f'  -> {source_name}効果: 《{tapped_allies[0].top_card.name}》をアンタップ')
            return True
        return False
    if op == 'RETURN_GRAVE_ALL_TO_HAND':
        if not me.graveyard:
            return False
        n = len(me.graveyard)
        while me.graveyard:
            c = me.graveyard.pop()
            c.tapped = False
            me.hand.append(c)
        st.event_log.append(f'  -> {source_name}効果: 墓地のカード{n}枚をすべて手札に戻した')
        return True
    if op == 'OPP_HAND_TO_SHIELD':
        if not opp.hand:
            return False
        moved = 0
        for _ in range(min(max(1, action.count), len(opp.hand))):
            c = opp.hand.pop()
            c.tapped = False
            opp.shields.append(c)
            moved += 1
        st.event_log.append(f'  -> {source_name}効果: 相手の手札{moved}枚をシールド化した')
        return moved > 0
    if op == 'DESTROY_EACH_PLAYER':
        opp_c = _filter_opp_creatures(opp, global_turn=st.global_turn)
        if opp_c:
            engine._destroy_stack(opp, min(opp_c, key=lambda s: s.effective_power()))
        my_c = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed)]
        if my_c:
            engine._destroy_stack(me, min(my_c, key=lambda s: s.effective_power()))
        st.event_log.append(f'  -> {source_name}効果: 各プレイヤーは自身のクリーチャーを破壊')
        return True
    if op == 'UNTAP_ALLY_CREATURE':
        others = [s for s in me.battle_zone if s is not source_stack and s.is_creature and (not s.is_sealed) and s.tapped]
        cnt = 0
        for s in others[:max(1, action.count)]:
            engine._set_stack_tapped(me, s, False)
            cnt += 1
        if cnt > 0:
            st.event_log.append(f'  -> {source_name}効果: 自分の他のクリーチャーを{cnt}体アンタップ')
        return cnt > 0
    if op == 'GRANT_UNTAP_ON_ATTACK_END':
        target = next((s for s in me.battle_zone if s.is_creature and (not s.is_sealed)), None)
        if target is None:
            return False
        target.granted_untap_eot = True
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》に攻撃終了時アンタップを付与')
        return True
    if op == 'GRANT_TEMP_PROTECTION':
        for s in me.battle_zone:
            if s.is_creature and (not s.is_sealed):
                me.cannot_leave_until[s.instance_id] = max(me.cannot_leave_until.get(s.instance_id, 0), me.turn_count + 1)
        st.event_log.append(f'  -> {source_name}効果: 次の自分のターンのはじめまで保護効果を付与')
        return True
    if op == 'GRANT_KEYWORD_TURN':
        target = source_stack if source_stack is not None and source_stack in me.battle_zone and source_stack.is_creature else next((s for s in me.battle_zone if s.is_creature and (not s.is_sealed)), None)
        if target is None:
            return False
        kw = action.keyword
        if not kw:
            return False
        if kw == 'BLOCKER':
            target.granted_blocker = True
        elif kw == 'SPEED_ATTACKER':
            me.sa_granted_ids.add(target.instance_id)
        elif kw == 'MACH_FIGHTER':
            target.granted_mf_until_turn = max(target.granted_mf_until_turn, st.global_turn)
        elif kw == 'SLAYER':
            target.granted_slayer_until_turn = max(target.granted_slayer_until_turn, st.global_turn)
        elif kw == 'JUST_DIVER':
            target.just_diver_until_global_turn = max(target.just_diver_until_global_turn, st.global_turn + 2)
        elif kw == 'UNBLOCKABLE':
            target.granted_unblockable_until_turn = max(target.granted_unblockable_until_turn, st.global_turn)
        elif kw == 'WIN_ALL_BATTLES':
            target.granted_win_all_battles_until_turn = max(target.granted_win_all_battles_until_turn, st.global_turn)
        elif kw == 'HYPER_MODE':
            target.hyper_mode_until_turn = max(target.hyper_mode_until_turn, me.turn_count + 1)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》に一時能力({kw})を付与')
        return True
    if op == 'CANT_ATTACK_OPP_TURN':
        targets = _filter_opp_creatures(opp, global_turn=st.global_turn)
        if not targets:
            return False
        delta = 1 if action.duration_mode == 'THIS_TURN' else 2
        chosen_list = targets if action.target_all else [max(targets, key=lambda s: s.effective_power())]
        for t in chosen_list:
            t.cannot_attack_until_global_turn = max(t.cannot_attack_until_global_turn, st.global_turn + delta)
        names = '・'.join((f'《{t.top_card.name}》' for t in chosen_list))
        st.event_log.append(f'  -> {source_name}効果: {names}は攻撃できない')
        return True
    if op == 'PUT_SELF_UNDER_ALLY':
        if source_stack is not None and source_stack in me.battle_zone:
            hosts = [s for s in me.battle_zone if s is not source_stack and s.is_creature and (not s.is_sealed) and (not action.evo_only or s.is_evolution or s.top_card.card_def.is_neo_creature())]
            if hosts:
                host = hosts[0]
                me.battle_zone.remove(source_stack)
                me.cannot_leave_until.pop(source_stack.instance_id, None)
                host.under_cards.extend(source_stack.all_cards())
                st.event_log.append(f'  -> {source_name}効果: 《{host.top_card.name}》の下に置いた')
                return True
        return False
    if op == 'HAND_TO_MANA_SELF':
        if not me.hand:
            return False
        moved = 0
        for _ in range(min(max(1, action.count), len(me.hand))):
            c = me.hand.pop()
            engine._put_to_mana(me, c, force_tapped=True)
            moved += 1
        st.event_log.append(f'  -> {source_name}効果: 手札{moved}枚をマナゾーンに置いた')
        return moved > 0
    if op == 'REVIVE_SELF_FROM_GRAVE':
        if source_card is not None and source_card in me.graveyard and (len(me.battle_zone) < MAX_BZ_SLOTS or engine._find_neo_evo_targets(me, source_card.card_def)):
            me.graveyard.remove(source_card)
            source_card.tapped = True
            st.event_log.append(f'  -> {source_name}効果: 墓地からタップして復活')
            engine._deploy_creature_with_neo_choice(me, source_card, from_zone='GRAVE', tapped=True, log_prefix=source_name)
            return True
        return False
    if op == 'DESTROY_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            engine._destroy_stack(me, source_stack)
            return True
        return False
    if op == 'LOOK_TOP_SHIELD_AND_MANA':
        ln = max(1, action.look_n or 2)
        rev = [me.deck.pop(0) for _ in range(min(ln, len(me.deck)))]
        if not rev:
            return False
        sc = rev.pop(0)
        sc.tapped = False
        me.shields.append(sc)
        me.face_up_shield_uids.add(sc.uid)
        for mc in rev:
            engine._put_to_mana(me, mc)
        st.event_log.append(f'  -> {source_name}効果: 山札上{ln}枚からシールド化＆マナ加速')
        return True
    if op == 'REVEAL_TOP_PLAY_OR_BOTTOM':
        ln = max(1, action.look_n or 1)
        rev = [me.deck.pop(0) for _ in range(min(ln, len(me.deck)))]
        if not rev:
            return False
        played = False
        for c in list(rev):
            if not played and c.card_def.card_type == CardType.CREATURE and (len(me.battle_zone) < MAX_BZ_SLOTS) and (action.max_cost is None or c.card_def.cost <= action.max_cost):
                rev.remove(c)
                _execute_free_card(engine, me, c, from_zone='DECK')
                played = True
        for c in rev:
            c.tapped = False
            me.deck.append(c)
        st.event_log.append(f"  -> {source_name}効果: 山札{ln}枚を表向きにし、{('クリーチャーを出した' if played else '山札の下へ')}")
        return True
    if op == 'PLAY_SELF_FROM_HAND_OR_SHIELD':
        if source_card is not None and (len(me.battle_zone) < MAX_BZ_SLOTS or engine._find_neo_evo_targets(me, source_card.card_def)):
            if source_card in me.hand:
                me.hand.remove(source_card)
                st.event_log.append(f'  -> {source_name}効果: 手札から場に出た')
                _deploy_creature_with_evo_or_neo_choice(engine, me, source_card, from_zone='HAND', allow_interactive=False, log_prefix=source_name)
                return True
            if source_card in me.shields:
                sh_idx = me.shields.index(source_card)
                popped = engine._pop_shield_card(me, sh_idx, to_hand=False, allow_st=False)
                if popped is not None:
                    st.event_log.append(f'  -> {source_name}効果: シールドから召喚')
                    _deploy_creature_with_evo_or_neo_choice(engine, me, popped, from_zone='SHIELD', allow_interactive=False, log_prefix=source_name)
                    return True
        return False
    if op == 'COPY_CREATURE_OR_CIP':
        opp_cr = [s for s in opp.battle_zone if s.is_creature and (not s.is_sealed) and (not engine._is_untargetable(opp, s))]
        if source_stack is not None and opp_cr:
            best_opp = max(opp_cr, key=lambda s: engine._stack_effective_power(opp, s))
            engine._notify_creature_targeted_by_opp(opp, best_opp)
            target_pw = engine._stack_effective_power(opp, best_opp)
            cur_pw = engine._stack_effective_power(me, source_stack)
            if target_pw > cur_pw:
                source_stack.power_mod_turn += target_pw - cur_pw
            st.event_log.append(f'  -> {source_name}効果: 相手の《{best_opp.top_card.name}》をコピー（パワー{target_pw}）')
            return True
        st.event_log.append(f'  -> {source_name}効果: コピー/出た時能力参照を処理')
        return True
    if op == 'UNTAP_MANA_CARD':
        tapped_m = [c for c in me.mana_zone if c.tapped]
        if tapped_m:
            tapped_m[-1].tapped = False
            st.event_log.append(f'  -> {source_name}効果: マナのカードをアンタップ')
            return True
        return False
    if op == 'SHIELD_TO_MANA_ON_LEAVE':
        if not me.shields:
            return False
        top_sh = me.shields[0]
        was_face_up_g_castle = top_sh.uid in me.face_up_shield_uids and top_sh.card_def.card_type == CardType.CASTLE
        sc = engine._pop_shield_card(me, 0, to_hand=False, allow_st=False)
        if sc is None:
            return False
        if was_face_up_g_castle:
            sc.tapped = False
            me.graveyard.append(sc)
            if hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(me, [sc])
        else:
            engine._put_to_mana(me, sc)
        st.event_log.append(f'  -> {source_name}効果: シールド《{sc.name}》をマナゾーンに置いた')
        return True
    if op == 'SELF_TO_MANA':
        if source_stack is not None and source_stack in me.battle_zone:
            me.battle_zone.remove(source_stack)
            me.cannot_leave_until.pop(source_stack.instance_id, None)
            for c in source_stack.all_cards():
                engine._put_to_mana(me, c, force_tapped=True)
            st.event_log.append(f'  -> {source_name}効果: 自身をマナゾーンに置いた')
            return True
        return False
    if op == 'SHUFFLE_GRAVE_TO_DECK':
        target_p = opp if opp.graveyard else me
        if not target_p.graveyard:
            return False
        moved_cards: list[CardInstance] = []
        while target_p.graveyard:
            c = target_p.graveyard.pop()
            c.tapped = False
            moved_cards.append(c)
        random.Random(st.seed + st.global_turn * 1013 + len(moved_cards)).shuffle(moved_cards)
        target_p.deck.extend(moved_cards)
        st.event_log.append(f'  -> {source_name}効果: {target_p.name}の墓地{len(moved_cards)}枚をシャッフルして山札の下に戻した')
        return True
    if op == 'PUT_DECK_TOP_UNDER_SELF':
        if source_stack is None or source_stack not in me.battle_zone or (not me.deck):
            return False
        ln = max(1, action.look_n or 1)
        moved = 0
        for _ in range(min(ln, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            source_stack.under_cards.append(c)
            moved += 1
        st.event_log.append(f'  -> {source_name}効果: 山札上{moved}枚を下に置いた')
        return moved > 0
    if op == 'PUT_GRAVE_OR_MANA_UNDER_SELF':
        if source_stack is not None:
            host = source_stack if source_stack in me.battle_zone else None
        else:
            host = next((s for s in me.battle_zone if s.is_creature and (not s.is_sealed)), None)
        if host is None:
            return False
        src_zone = action.source
        if src_zone == 'HAND':
            if me.hand:
                c = me.hand.pop()
                c.tapped = False
                host.under_cards.append(c)
                st.event_log.append(f'  -> {source_name}効果: 手札から《{c.name}》を《{host.top_card.name}》の下に置いた')
                return True
            return False
        if src_zone == 'MANA':
            if me.mana_zone:
                c = me.mana_zone.pop()
                c.tapped = False
                me.face_down_mana_uids.discard(c.uid)
                host.under_cards.append(c)
                st.event_log.append(f'  -> {source_name}効果: マナゾーンから《{c.name}》を《{host.top_card.name}》の下に置いた')
                return True
            return False
        if me.graveyard:
            c = me.graveyard.pop()
            c.tapped = False
            host.under_cards.append(c)
            st.event_log.append(f'  -> {source_name}効果: 墓地から《{c.name}》を《{host.top_card.name}》の下に置いた')
            return True
        return False
    if op == 'BOUNCE_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            me.battle_zone.remove(source_stack)
            me.cannot_leave_until.pop(source_stack.instance_id, None)
            for c in source_stack.all_cards():
                c.tapped = False
                me.hand.append(c)
            st.event_log.append(f'  -> {source_name}効果: 自身を手札に戻した')
            return True
        return False
    if op == 'POWER_PLUS_SELF_TURN':
        if source_stack is not None and source_stack in me.battle_zone:
            source_stack.power_mod_turn += max(0, action.amount)
            st.event_log.append(f'  -> {source_name}効果: 自身のパワー+{action.amount}')
            return True
        return False
    if op == 'SKIP_REST_OF_TURN':
        st.event_log.append(f'  -> {source_name}効果: ターンの残りをとばす')
        if st.phase != 'GAME_OVER' and st.turn_player == me.player_id:
            engine._end_turn()
        return True
    if op == 'SWAP_BZ_AND_MANA':
        if me.battle_zone and me.mana_zone:
            bz_s = me.battle_zone[0]
            mc = next((c for c in me.mana_zone if not me.is_mana_face_down(c) and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost < bz_s.top_card.card_def.cost)), None)
            if mc is not None:
                me.mana_zone.remove(mc)
                me.battle_zone.remove(bz_s)
                me.cannot_leave_until.pop(bz_s.instance_id, None)
                for c in bz_s.all_cards():
                    engine._put_to_mana(me, c)
                st.event_log.append(f'  -> {source_name}効果: BZとマナを入れ替えた')
                engine._deploy_creature_with_neo_choice(me, mc, from_zone='MANA', log_prefix=source_name)
                return True
        return False
    if op == 'SACRIFICE_ALL_EXCEPT_ONE_TO_MANA':
        for pl in (me, opp):
            crs = [s for s in list(pl.battle_zone) if s.is_creature and (not s.is_sealed)]
            if len(crs) > 1:
                keep = max(crs, key=lambda s: s.effective_power())
                for s in crs:
                    if s is not keep and s in pl.battle_zone:
                        pl.battle_zone.remove(s)
                        pl.cannot_leave_until.pop(s.instance_id, None)
                        for c in s.all_cards():
                            engine._put_to_mana(pl, c)
        st.event_log.append(f'  -> {source_name}効果: 各プレイヤーは1体を残し残りをマナゾーンへ')
        return True
    if op == 'SHIELD_TO_GRAVE_SELF_AND_DRAW':
        if me.shields:
            sc = engine._pop_shield_card(me, 0, to_hand=False, allow_st=False)
            if sc is not None:
                sc.tapped = False
                me.graveyard.append(sc)
                if hasattr(engine, '_on_cards_put_to_grave'):
                    engine._on_cards_put_to_grave(me, [sc])
        before = len(me.hand)
        engine._draw(me, max(1, action.count))
        drawn = len(me.hand) - before
        st.event_log.append(f'  -> {source_name}効果: 自分のシールド1つを墓地に置き{drawn}枚ドロー')
        return True
    if op == 'PLAY_CREATURES_FROM_OPP_SHIELD_BURN':
        played = 0
        for _ in range(min(max(1, action.count), len(me.shields))):
            sc = engine._pop_shield_card(me, 0, to_hand=False, allow_st=False)
            if sc is not None:
                sc.tapped = False
                if sc.card_def.card_type == CardType.CREATURE and len(me.battle_zone) < MAX_BZ_SLOTS:
                    stk, _opened = engine._deploy_creature_with_neo_choice(me, sc, from_zone='SHIELD', log_prefix=source_name, paid_mana=False)
                    if stk is not None:
                        played += 1
                else:
                    me.graveyard.append(sc)
        st.event_log.append(f'  -> {source_name}効果: シールドを墓地に置きクリーチャー{played}体を出した')
        return True
    if op == 'GRAVE_TO_MANA_SELF':
        if not me.graveyard:
            return False
        c = me.graveyard.pop()
        engine._put_to_mana(me, c, force_tapped=True)
        st.event_log.append(f'  -> {source_name}効果: 墓地から《{c.name}》をタップしてマナへ')
        return True
    if op == 'UNTAP_ALL_EVOS':
        cnt = 0
        for s in me.battle_zone:
            if s.is_creature and s.is_evolution and s.tapped:
                engine._set_stack_tapped(me, s, False)
                cnt += 1
        if cnt > 0:
            st.event_log.append(f'  -> {source_name}効果: 自分の進化クリーチャー{cnt}体をアンタップ')
        return cnt > 0
    if op == 'TURBO_RUSH_DISCARD_ALL':
        if not me.broke_shield_this_turn:
            return False
        breaker_uids = getattr(me, 'shield_breaker_uids_this_turn', None)
        if breaker_uids is not None and source_stack is not None:
            if not any((u != source_stack.top_card.uid for u in breaker_uids)):
                return False
        if not opp.hand:
            return False
        if any((not s.is_sealed and s.is_creature and get_compiled_spec(s.top_card.card_def).hand_discard_immune for s in opp.battle_zone)):
            st.event_log.append(f'  -> {source_name}ターボラッシュ: 相手の手札捨て耐性により不発')
            return False
        discarded = list(opp.hand)
        opp.hand.clear()
        for c in discarded:
            c.tapped = False
            opp.graveyard.append(c)
        st.event_log.append(f'  -> {source_name}ターボラッシュ: 相手の手札{len(discarded)}枚をすべて捨てさせた')
        if hasattr(engine, '_on_opp_cards_discarded'):
            engine._on_opp_cards_discarded(me, opp, discarded)
        if hasattr(engine, '_on_cards_put_to_grave'):
            engine._on_cards_put_to_grave(opp, discarded)
        return True
    return False

def _execute_action_list(engine: BattleEngine, me: PlayerZoneState, source_name: str, actions: list[EffectAction], source_stack: ElementStack | None, *, source_card: CardInstance | None=None, allow_interactive: bool, return_phase: str, return_decision_player: int | None=None, resume_attack_ctx: dict[str, Any] | None=None, prev_succeeded: bool=True, mode_ctx: dict[str, Any] | None=None) -> bool:
    st = engine.state
    opp = st.players[1 - me.player_id]
    for idx, action in enumerate(actions):
        if st.phase == 'GAME_OVER':
            return False
        if action.require_prev_success and (not prev_succeeded):
            continue
        if action.require_prev_fail and prev_succeeded:
            continue
        remaining = actions[idx + 1:]
        op = action.op
        is_opt = action.optional or action.up_to
        once_key = f'{action.trigger}:{action.op}' if action.once_per_turn else ''
        if once_key and source_stack is not None and (source_stack.used_once_per_turn.get(once_key) == st.global_turn):
            continue
        base_meta: dict[str, Any] = {'op': op, 'effect_controller_id': me.player_id, 'remaining_actions': remaining, 'source_stack_id': source_stack.instance_id if source_stack is not None else None, 'source_card': source_card, 'return_phase': return_phase, 'prev_succeeded': prev_succeeded, 'once_per_turn_key': once_key}
        if resume_attack_ctx:
            base_meta.update(resume_attack_ctx)
        if mode_ctx:
            base_meta['mode_ctx'] = mode_ctx
        if op == 'UNTAP_MANA_N' and allow_interactive and (action.count > 0):
            tapped_mana = [c for c in me.mana_zone if c.tapped]
            if len(tapped_mana) > action.count:
                untap_meta = dict(base_meta)
                untap_meta['untap_remaining'] = action.count
                untap_meta['untap_up_to'] = bool(action.up_to)
                untap_meta['untap_any'] = False
                engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_UNTAP_MANA', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}効果: アンタップするマナを選んでください（残り{action.count}枚）', candidates=list(tapped_mana), target_instance_ids=[None] * len(tapped_mana), candidate_labels=[f'[アンタップ] {c.name}' for c in tapped_mana], allow_pass=is_opt, pass_label='アンタップしない', return_phase=return_phase, meta=untap_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
                return True
        if op in ('LOOK_TOP_VIEW', 'DRAW', 'MANA_BOOST', 'MILL', 'ADD_SHIELD', 'UNTAP_SELF', 'GRANT_SA_ALL', 'ADD_SEAL_SELF', 'FLIP_MANA_FACE_DOWN', 'REVEAL_TOP_ADD_ZENITH_OR_COLORLESS', 'SEND_OPP_CREATURES_LE_FACE_DOWN_MANA_TO_MANA_FACEDOWN', 'NEXT_CREATURE_COST_DISCOUNT', 'GRAVE_TO_MANA_TAPPED_ANY', 'UNTAP_MANA_N', 'POWER_MINUS_OPP_ALL', 'POWER_PLUS_SELF_ALL', 'BREAK_SELF_SHIELD', 'BREAK_OPP_SHIELD', 'J_BIG', 'J_CHANGE', 'SHIELD_TO_HAND_SELF', 'GRANT_LEAVE_IMMUNITY_SELF', 'EXTRA_WIN', 'EXTRA_TURN', 'LOOK_TOP_MANA_AND_MILL', 'BURN_OPP_SHIELD', 'CAST_OPP_GRAVE_SPELL', 'PUT_UNDER_CREATURE', 'GACHINKO_JUDGE', 'POWER_MINUS_PER_GRAVE', 'DOUBLE_POWER_SELF', 'WHEEL_SELF_PLUS_ONE', 'RESET_PLAYER_TO_DECK', 'LOCK_OPP_SPELL_TURN', 'TAP_OPP_MANA', 'TAP_OR_UNTAP_CREATURE', 'RETURN_GRAVE_ALL_TO_HAND', 'OPP_HAND_TO_SHIELD', 'DESTROY_EACH_PLAYER', 'GRANT_UNTAP_ON_ATTACK_END', 'GRANT_TEMP_PROTECTION', 'GRANT_KEYWORD_TURN', 'CANT_ATTACK_OPP_TURN', 'PUT_SELF_UNDER_ALLY', 'REVIVE_SELF_FROM_GRAVE', 'DESTROY_SELF', 'LOOK_TOP_SHIELD_AND_MANA', 'REVEAL_TOP_PLAY_OR_BOTTOM', 'PLAY_SELF_FROM_HAND_OR_SHIELD', 'COPY_CREATURE_OR_CIP', 'UNTAP_MANA_CARD', 'SHIELD_TO_MANA_ON_LEAVE', 'SELF_TO_MANA', 'SHUFFLE_GRAVE_TO_DECK', 'PUT_DECK_TOP_UNDER_SELF', 'BOUNCE_SELF', 'POWER_PLUS_SELF_TURN', 'SKIP_REST_OF_TURN', 'SWAP_BZ_AND_MANA', 'SACRIFICE_ALL_EXCEPT_ONE_TO_MANA', 'SHIELD_TO_GRAVE_SELF_AND_DRAW', 'PLAY_CREATURES_FROM_OPP_SHIELD_BURN', 'GRAVE_TO_MANA_SELF', 'UNTAP_ALL_EVOS', 'TURBO_RUSH_DISCARD_ALL'):
            if is_opt and allow_interactive and (source_card is not None):
                if op in ('DRAW', 'MANA_BOOST') and action.up_to:
                    eff_cnt = _effective_action_count(action, source_stack)
                    max_n = min(eff_cnt, len(me.deck))
                    if eff_cnt >= 2 and max_n >= 1:
                        up_to_meta = dict(base_meta)
                        up_to_meta['interrupt_type'] = 'UP_TO_COUNT'
                        up_to_meta['pending_action'] = action
                        up_to_meta['max_count'] = max_n
                        verb = 'ドローする' if op == 'DRAW' else '山札の上からマナゾーンに置く'
                        zero_lbl = '[0枚] ドローしない' if op == 'DRAW' else '[0枚] マナに置かない'
                        engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_UP_TO_COUNT', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}の任意効果：何枚{verb}？（0〜{max_n}枚）', candidates=[source_card] * (max_n + 1), target_instance_ids=[None] * (max_n + 1), candidate_labels=[zero_lbl] + [f'[{k}枚] {k}枚{verb}' for k in range(1, max_n + 1)], allow_pass=False, return_phase=return_phase, meta=up_to_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
                        return True
                op_desc_map = {'DRAW': f'{_effective_action_count(action, source_stack)}枚ドローする', 'DISCARD_SELF': f'手札を{action.count}枚捨てる', 'MANA_BOOST': f'山札上{action.count}枚をマナに置く', 'MILL': f'山札上{action.count}枚を墓地に置く', 'ADD_SHIELD': f'シールドを{action.count}枚追加する', 'DISCARD_OPP': f'相手の手札を{action.count}枚捨てさせる', 'UNTAP_SELF': 'アンタップする', 'GRANT_SA_ALL': 'スピードアタッカーを付与する', 'POWER_MINUS_OPP': f'相手クリーチャーのパワーを-{action.amount}する', 'FLIP_MANA_FACE_DOWN': f'マナを{action.count}枚まで裏向きにする', 'GRAVE_TO_MANA_TAPPED_ANY': '墓地のカードをすべてタップしてマナに置く', 'MANA_TO_GRAVE_SELF': f'マナから{action.count}枚を墓地に置く', 'BREAK_OPP_SHIELD': f'相手のシールドを{action.count}つブレイクする', 'DESTROY_SELF': 'このクリーチャーを破壊する', 'BOUNCE_SELF': 'このクリーチャーを手札に戻す', 'SELF_TO_MANA': 'このクリーチャーをマナゾーンに置く', 'SHIELD_TO_MANA_SELF': f'自分のシールドを{action.count}枚マナゾーンに置く', 'SHIELD_TO_HAND_SELF': f'自分のシールドを{action.count}枚手札に加える', 'HAND_TO_SHIELD_SELF': f'手札を{action.count}枚シールド化する', 'HAND_TO_MANA_SELF': f'手札を{action.count}枚マナゾーンに置く', 'GRAVE_TO_MANA_SELF': f'墓地から{action.count}枚をマナゾーンに置く', 'REVIVE_SELF_FROM_GRAVE': 'このクリーチャーを墓地から出す', 'BURN_OPP_SHIELD': f'相手のシールドを{action.count}枚墓地に置く', 'UNTAP_ALLY_CREATURE': f'自分のクリーチャーを{action.count}体アンタップする', 'UNTAP_MANA_N': f'自分のマナを{action.count}枚アンタップする', 'PUT_SELF_UNDER_ALLY': 'このクリーチャーを自分のクリーチャーの下に置く', 'PUT_UNDER_CREATURE': 'カードをクリーチャーの下に置く', 'GRANT_KEYWORD_TURN': 'このターン、能力を付与する', 'GRANT_LEAVE_IMMUNITY_SELF': 'バトルゾーンを離れない耐性を付与する', 'GRANT_TEMP_PROTECTION': '除去耐性・保護を付与する', 'EXTRA_TURN': '追加ターンを得る', 'WHEEL_SELF_PLUS_ONE': '手札をすべて捨てて引き直す', 'SHUFFLE_GRAVE_TO_DECK': '墓地をシャッフルして山札の下に置く'}
                desc = op_desc_map.get(op, '効果を発動する')
                yes_no_meta = dict(base_meta)
                yes_no_meta['interrupt_type'] = 'YES_NO'
                yes_no_meta['pending_action'] = action
                engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_YES_NO', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}の任意効果：{desc}？（任意）', candidates=[source_card], target_instance_ids=[None], candidate_labels=[f'[発動する] {desc}'], allow_pass=True, pass_label='発動しない', return_phase=return_phase, meta=yes_no_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
                return True
            prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack, source_card=source_card)
            if action.once_per_turn and source_stack is not None and prev_succeeded:
                source_stack.used_once_per_turn[f'{action.trigger}:{action.op}'] = st.global_turn
            if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                has_more = bool(remaining) or bool(mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0)
                if has_more:
                    resume_dsl = {'resume_stage': 'RESUME_DSL_ACTIONS', 'dsl_owner_id': me.player_id, 'dsl_source_name': source_name, 'dsl_actions': list(remaining), 'dsl_source_stack_id': source_stack.instance_id if source_stack is not None else None, 'dsl_source_card': source_card, 'dsl_return_phase': return_phase, 'dsl_return_decision_player': return_decision_player, 'dsl_resume_attack_ctx': resume_attack_ctx, 'dsl_prev_succeeded': prev_succeeded, 'dsl_mode_ctx': mode_ctx}
                    if st.pending_choice.effect_id == 'SELECT_BREAK_SHIELD':
                        brm = dict(st.pending_choice.meta.get('break_resume_meta') or {})
                        if not brm.get('resume_stage'):
                            brm.update(resume_dsl)
                            st.pending_choice.meta['break_resume_meta'] = brm
                    elif st.shield_break_stack:
                        top_f = st.shield_break_stack[-1]
                        if not (top_f.get('after_cont') or {}).get('resume_stage'):
                            top_f['after_cont'] = resume_dsl
                return True
            continue
        if op == 'PLAY_FROM_HAND_OR_GRAVE':
            zones: list[tuple[str, str, list[CardInstance]]] = []
            if action.source in ('HAND', 'HAND_OR_GRAVE'):
                zones.append(('手札', 'HAND', me.hand))
            if action.source in ('GRAVE', 'HAND_OR_GRAVE', 'MANA_OR_GRAVE'):
                zones.append(('墓地', 'GRAVE', me.graveyard))
            if action.source in ('MANA', 'MANA_OR_GRAVE'):
                zones.append(('マナゾーン', 'MANA', me.mana_zone))
            allow_spell = action.filter_kind in ('ST_CARD', 'SPELL')
            cand_entries: list[tuple[str, str, CardInstance]] = []
            for z_label, z_code, z_list in zones:
                for c in z_list:
                    if z_code == 'MANA' and me.is_mana_face_down(c):
                        continue
                    is_cre = c.card_def.card_type == CardType.CREATURE and engine._can_player_play_creature(me) and (not (action.non_evo_only and c.card_def.is_pure_evolution())) and (bool(_find_pure_evo_targets(engine, me, c.card_def)) if c.card_def.is_pure_evolution() else len(me.battle_zone) < MAX_BZ_SLOTS or bool(engine._find_neo_evo_targets(me, c.card_def)))
                    is_spl = allow_spell and c.card_def.card_type == CardType.SPELL and engine._can_player_cast_spell(me)
                    if not (is_cre or is_spl):
                        continue
                    if not _matches_filter_kind(c, action.filter_kind):
                        continue
                    if action.max_cost is not None and c.card_def.cost > action.max_cost:
                        continue
                    if action.race_filter and (not _matches_race_filter(c.card_def, action.race_filter)):
                        continue
                    if action.civ_filter != Civ.NONE and (not bool(c.card_def.civs & action.civ_filter)):
                        continue
                    if c.card_def.is_dream and any((s.top_card.card_id == c.card_id for s in me.battle_zone)):
                        continue
                    cand_entries.append((z_label, z_code, c))
            if not cand_entries:
                prev_succeeded = False
                continue
            if not allow_interactive:
                prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack, source_card=source_card)
                if action.once_per_turn and source_stack is not None and prev_succeeded:
                    source_stack.used_once_per_turn[f'{action.trigger}:{action.op}'] = st.global_turn
                if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                    return True
                continue
            zone_names = '・'.join(dict.fromkeys((zl for zl, _, _ in zones)))
            cost_txt = f'コスト{action.max_cost}以下の' if action.max_cost is not None else ''
            kind_txt = 'カード' if allow_spell else 'クリーチャー'
            opt_txt = '（任意）' if is_opt else ''
            play_meta = dict(base_meta)
            play_meta['play_zone_codes'] = [zc for _, zc, _ in cand_entries]
            play_meta['play_action'] = action
            play_meta['remaining_plays'] = max(0, action.count - 1)
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_PLAY_FROM_ZONE', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}効果: {zone_names}から出す{cost_txt}{kind_txt}を1体選んでください{opt_txt}', candidates=[c for _, _, c in cand_entries], target_instance_ids=[None] * len(cand_entries), candidate_labels=[f"[{zl}から{('唱える' if c.card_def.card_type == CardType.SPELL else '出す')}] {c.name}（コスト{c.card_def.cost}）" for zl, _, c in cand_entries], allow_pass=is_opt, pass_label='出さない', return_phase=return_phase, meta=play_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'CHOKON_RAID':
            if source_stack is None or source_stack not in me.battle_zone or (not me.deck):
                prev_succeeded = False
                continue
            ln = max(1, action.look_n or 3)
            rev = [me.deck.pop(0) for _ in range(min(ln, len(me.deck)))]
            rev_names = ' / '.join((f'《{c.name}》' for c in rev))
            top_cd = source_stack.top_card.card_def
            cands = [c for c in rev if can_be_chokon_raid_source(top_cd, c.card_def)]
            if not cands:
                for c in rev:
                    c.tapped = False
                    me.deck.append(c)
                st.event_log.append(f'  -> 超魂レイド({source_name}): 山札上{len(rev)}枚を表向き（{rev_names}）→ 進化元になれるカードなし（すべて山札の下へ）')
                prev_succeeded = False
                continue
            if not allow_interactive:
                chosen = max(cands, key=lambda c: c.card_def.cost)
                chosen.tapped = False
                source_stack.add_under_cards([chosen])
                for rem_c in rev:
                    if rem_c is not chosen:
                        rem_c.tapped = False
                        me.deck.append(rem_c)
                st.event_log.append(f'  -> 超魂レイド({source_name}): 山札上{len(rev)}枚（{rev_names}）から《{chosen.name}》を下に置いた')
                prev_succeeded = True
                continue
            chokon_meta = dict(base_meta)
            chokon_meta['chokon_stack_id'] = source_stack.instance_id
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_CHOKON_RAID', choice_kind='CHOOSE_CARD', source_card_name=source_name, prompt=f'超魂レイド：表向きにした{len(rev)}枚（{rev_names}）から進化元として下に置くカードを1枚選んでください（任意）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[下に置く] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='下に置かない（すべて山札の下へ）', return_phase=return_phase, pool=rev, meta=chokon_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'LOOK_TOP_ADD_HAND':
            if not me.deck or (not action.up_to and action.look_n > len(me.deck) and ('ロマノグリラ' in source_name)):
                st.event_log.append(f'  -> {source_name}効果: 山札が{action.look_n}枚未満のため不発')
                prev_succeeded = False
                continue
            look_n = min(max(1, action.look_n), len(me.deck))
            pool = [me.deck.pop(0) for _ in range(look_n)]
            cands = [c for c in pool if _matches_filter_kind(c, action.filter_kind)]
            if not cands:
                st.event_log.append(f'  -> {source_name}効果: 山札上{look_n}枚に対象なし（山札の下へ）')
                if _open_deck_bottom_order_choice(engine, me, source_name, pool, return_phase=return_phase, return_decision_player=return_decision_player, resume_meta=base_meta, allow_interactive=allow_interactive, prev_succeeded=False, bottom_any_order=action.bottom_any_order):
                    return True
                prev_succeeded = False
                continue
            if not allow_interactive:
                picked = cands[0]
                picked.tapped = False
                me.hand.append(picked)
                for rem_c in pool:
                    if rem_c is not picked:
                        me.deck.append(rem_c)
                st.event_log.append(f'  -> {source_name}効果: 《{picked.name}》を手札に加えた')
                prev_succeeded = True
                continue
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_LOOK_TOP_ADD_HAND', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt=f'山札の上{look_n}枚から手札に加えるカードを1枚選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=is_opt, pass_label='加えない（すべて山札の下へ）', return_phase=return_phase, pool=pool, meta={**base_meta, 'bottom_any_order': action.bottom_any_order}, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'RECOVER_GRAVE_TO_HAND':
            cands = [c for c in me.graveyard if _matches_filter_kind(c, action.filter_kind)]
            if not cands:
                prev_succeeded = False
                continue
            if not allow_interactive:
                picked = cands[-1]
                me.graveyard.remove(picked)
                picked.tapped = False
                me.hand.append(picked)
                st.event_log.append(f'  -> {source_name}効果: 墓地から《{picked.name}》を手札へ回収')
                prev_succeeded = True
                continue
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_RECOVER_GRAVE', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt='墓地から手札に加えるカードを1枚選んでください', candidates=list(cands), target_instance_ids=[None] * len(cands), candidate_labels=[f'[墓地回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=is_opt, pass_label='回収しない', return_phase=return_phase, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'MEKRAID':
            if action.min_destroyed_this_turn > 0 and st.elements_destroyed_this_turn < action.min_destroyed_this_turn:
                prev_succeeded = False
                continue
            if not me.deck:
                prev_succeeded = False
                continue
            n_look = min(action.look_n or 3, len(me.deck))
            pool = [me.deck.pop(0) for _ in range(n_look)]
            max_c = action.max_cost if action.max_cost is not None else 99
            cands, cand_cast_sp, cand_labels = _build_mekraid_candidates(engine, me, pool, action.race_filter, max_c)
            if not cands:
                st.event_log.append(f'  -> {source_name}メクレイド: 対象なし（{n_look}枚を山札の下へ）')
                if _open_deck_bottom_order_choice(engine, me, source_name, pool, return_phase=return_phase, return_decision_player=return_decision_player, resume_meta=base_meta, allow_interactive=allow_interactive, prev_succeeded=False, bottom_any_order=action.bottom_any_order):
                    return True
                prev_succeeded = False
                continue
            if not allow_interactive:
                picked_cnt = 0
                max_picks = max(1, action.pick_n)
                while picked_cnt < max_picks:
                    cur_cands, cur_cast_sp, _ = _build_mekraid_candidates(engine, me, pool, action.race_filter, max_c)
                    if not cur_cands:
                        break
                    best_i = max(range(len(cur_cands)), key=lambda i: cur_cands[i].card_def.spell_side_cost or 0 if cur_cast_sp[i] else cur_cands[i].card_def.cost)
                    picked = cur_cands[best_i]
                    cast_sp = cur_cast_sp[best_i]
                    pool.remove(picked)
                    _execute_free_card(engine, me, picked, from_zone='DECK', cast_spell_side=cast_sp, allow_interactive=False)
                    picked_cnt += 1
                me.deck.extend(pool)
                prev_succeeded = picked_cnt > 0
                continue
            mek_meta = dict(base_meta)
            mek_meta.update({'interrupt_type': 'MEKRAID', 'remaining_picks': max(1, action.pick_n), 'race_filter': action.race_filter, 'max_cost': max_c, 'picked_any': False, 'cand_cast_spell_side': cand_cast_sp, 'bottom_any_order': action.bottom_any_order})
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_MEKRAID', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'メクレイド: コストを支払わず実行するカードを選んでください（残り{max(1, action.pick_n)}枚）', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=cand_labels, allow_pass=True, pass_label='実行しない（残りを山札の下へ）', return_phase=return_phase, pool=pool, meta=mek_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'DECLARE_NAME_REVEAL_TOP':
            if not me.deck:
                prev_succeeded = False
                continue
            rep_card: dict[str, CardInstance] = {}
            all_owned: list[CardInstance] = list(me.deck) + list(me.hand) + list(me.mana_zone) + list(me.graveyard) + list(me.shields) + [c for s in me.battle_zone for c in s.all_cards()]
            for oc in all_owned:
                rep_card.setdefault(oc.name, oc)
            sorted_names = sorted(rep_card.keys())
            miss_label = '宣言を外す（該当なし）'
            if not allow_interactive:
                declared = sorted_names[0] if sorted_names else miss_label
                n_rev = min(action.look_n or 4, len(me.deck))
                revealed = [me.deck.pop(0) for _ in range(n_rev)]
                added = 0
                milled: list[CardInstance] = []
                for rc in revealed:
                    rc.tapped = False
                    if rc.name == declared:
                        me.hand.append(rc)
                        added += 1
                    else:
                        me.graveyard.append(rc)
                        milled.append(rc)
                if milled and hasattr(engine, '_on_cards_put_to_grave'):
                    engine._on_cards_put_to_grave(me, milled)
                st.event_log.append(f'  -> {source_name}効果: 《{declared}》を宣言、{n_rev}枚表向きにして{added}枚を手札へ・残りを墓地へ')
                prev_succeeded = True
                continue
            decl_names = [*sorted_names, '__MISS__']
            dummy_card = source_card if source_card is not None else all_owned[0]
            decl_cands = [rep_card[nm] for nm in sorted_names] + [dummy_card]
            decl_labels = [f'[名前宣言] {nm}' for nm in sorted_names] + [f'[名前宣言] {miss_label}']
            dn_meta = dict(base_meta)
            dn_meta.update({'interrupt_type': 'DECLARE_NAME', 'declared_names': decl_names, 'look_n': action.look_n or 4})
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_DECLARE_NAME', choice_kind='SELECT_CARD', source_card_name=source_name, prompt='宣言するカード名を選んでください（山札上4枚を表向き）', candidates=decl_cands, target_instance_ids=[None] * len(decl_names), candidate_labels=decl_labels, allow_pass=is_opt, pass_label='宣言しない', return_phase=return_phase, meta=dn_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'CHECK_SHIELD_PLAY_OR_HAND':
            if not me.shields:
                prev_succeeded = False
                continue
            sh_card = engine._pop_shield_card(me, 0, to_hand=False, allow_st=False)
            if sh_card is None:
                prev_succeeded = False
                continue
            max_c = action.max_cost if action.max_cost is not None else 3
            can_play_sh = sh_card.card_def.card_type == CardType.CREATURE and sh_card.card_def.cost <= max_c and (len(me.battle_zone) < 8)
            if not can_play_sh:
                sh_card.tapped = False
                me.hand.append(sh_card)
                st.event_log.append(f'  -> {source_name}効果: シールド《{sh_card.name}》を手札へ（ST不可）')
                prev_succeeded = True
                continue
            if not allow_interactive:
                _execute_free_card(engine, me, sh_card, from_zone='SHIELD')
                st.event_log.append(f'  -> {source_name}効果: シールドから《{sh_card.name}》を場に出した')
                prev_succeeded = True
                continue
            sh_meta = dict(base_meta)
            sh_meta['shield_card'] = sh_card
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_CHECK_SHIELD_PLAY', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'シールド《{sh_card.name}》を出しますか？（出さなければ手札へ）', candidates=[sh_card], target_instance_ids=[None], candidate_labels=[f'[場に出す] {sh_card.name}（コスト{sh_card.card_def.cost}）'], allow_pass=True, pass_label=f'手札に加える（{sh_card.name}）', return_phase=return_phase, meta=sh_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'PLAY_NON_CREATURE_FROM_GRAVE_SPELL_BOTTOM':
            max_c = action.max_cost if action.max_cost is not None else 6
            cands: list[CardInstance] = []
            cand_cast_sp: list[bool] = []
            for c in me.graveyard:
                ok, is_sp = _can_play_non_creature_from_grave(engine, me, c, max_c)
                if ok:
                    cands.append(c)
                    cand_cast_sp.append(is_sp)
            if not cands:
                prev_succeeded = False
                continue
            if not allow_interactive:
                best_i = max(range(len(cands)), key=lambda i: cands[i].card_def.spell_side_cost or 0 if cand_cast_sp[i] else cands[i].card_def.cost)
                picked = cands[best_i]
                me.graveyard.remove(picked)
                _execute_free_card(engine, me, picked, from_zone='GRAVE', spell_to_deck_bottom=True, cast_spell_side=cand_cast_sp[best_i], allow_interactive=False)
                prev_succeeded = True
                continue
            grave_meta = dict(base_meta)
            grave_meta['cand_cast_spell_side'] = cand_cast_sp
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_PLAY_GRAVE_NON_CREATURE', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'墓地からコスト{max_c}以下の非クリーチャーを1枚実行しますか？', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[墓地実行] {(c.card_def.spell_side_name if is_sp and c.card_def.spell_side_name else c.name)}（コスト{(c.card_def.spell_side_cost if is_sp else c.card_def.cost)}）' for c, is_sp in zip(cands, cand_cast_sp)], allow_pass=True, pass_label='実行しない', return_phase=return_phase, meta=grave_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'ALLOW_SUMMON_FROM_GRAVE_OR_MANA':
            cands = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE] + [c for c in me.mana_zone if c.card_def.card_type == CardType.CREATURE]
            if not cands:
                prev_succeeded = False
                continue
            if not allow_interactive:
                picked = max(cands, key=lambda x: x.card_def.cost)
                me.temp_summonable_uids.add(picked.uid)
                st.event_log.append(f'  -> {source_name}効果: 《{picked.name}》をこのターン召喚可能にした')
                prev_succeeded = True
                continue
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_ALLOW_SUMMON_GM', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f"このターン墓地またはマナから召喚可能にするクリーチャーを1体選んでください{('（任意）' if is_opt else '')}", candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f"[召喚許可] {c.name}（{('墓地' if c in me.graveyard else 'マナ')} / コスト{c.card_def.cost}）" for c in cands], allow_pass=is_opt, pass_label='選ばない', return_phase=return_phase, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'POWER_MINUS_OPP_UNTAPPED_BY_GRAVE':
            targets = [s for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed) and (not s.tapped) and (not engine._is_untargetable(opp, s))]
            minus_amt = action.amount * len(me.graveyard)
            if not targets or minus_amt <= 0:
                prev_succeeded = False
                continue
            if not allow_interactive:
                best = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
                engine._notify_creature_targeted_by_opp(opp, best)
                best.power_mod_turn -= minus_amt
                st.event_log.append(f'  -> {source_name}効果: 相手の《{best.top_card.name}》のパワー-{minus_amt}（墓地{len(me.graveyard)}枚）')
                engine._check_state_based_actions()
                prev_succeeded = True
                continue
            pm_meta = dict(base_meta)
            pm_meta['minus_amt'] = minus_amt
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_POWER_MINUS_UNTAPPED', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt=f"パワー-{minus_amt}する相手のアンタップ状態のクリーチャーを1体選んでください{('（任意）' if is_opt else '')}", candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[パワー-{minus_amt}] {s.top_card.name}（P:{engine._stack_effective_power(opp, s)}）' for s in targets], allow_pass=is_opt, pass_label='選ばない', return_phase=return_phase, meta=pm_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'RECOVER_MANA_TO_HAND':
            if not me.mana_zone:
                prev_succeeded = False
                continue
            cands = list(me.mana_zone)
            if not allow_interactive:
                picked = cands[-1]
                me.mana_zone.remove(picked)
                me.face_down_mana_uids.discard(picked.uid)
                picked.tapped = False
                me.hand.append(picked)
                st.event_log.append(f'  -> {source_name}効果: マナから《{picked.name}》を手札へ回収')
                prev_succeeded = True
                continue
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_RECOVER_MANA', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt='マナゾーンから手札に加えるカードを1枚選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=is_opt, pass_label='回収しない', return_phase=return_phase, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op in ('DISCARD_SELF', 'DISCARD_OPP', 'HAND_TO_SHIELD_SELF', 'HAND_TO_MANA_SELF', 'MANA_TO_GRAVE_SELF', 'SHIELD_TO_MANA_SELF', 'PUT_GRAVE_OR_MANA_UNDER_SELF'):
            if op == 'DISCARD_OPP' and action.random_discard:
                if is_opt and allow_interactive and (source_card is not None):
                    yes_no_meta = dict(base_meta)
                    yes_no_meta['interrupt_type'] = 'YES_NO'
                    yes_no_meta['pending_action'] = action
                    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_YES_NO', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}の任意効果：相手の手札を{action.count}枚捨てさせる？（任意）', candidates=[source_card], target_instance_ids=[None], candidate_labels=[f'[発動する] 相手の手札を{action.count}枚捨てさせる'], allow_pass=True, pass_label='発動しない', return_phase=return_phase, meta=yes_no_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
                    return True
                prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack, source_card=source_card)
                if action.once_per_turn and source_stack is not None and prev_succeeded:
                    source_stack.used_once_per_turn[f'{action.trigger}:{action.op}'] = st.global_turn
                continue
            if op == 'DISCARD_OPP' and any((s.is_creature and (not s.is_sealed) and get_compiled_spec(s.top_card.card_def).hand_discard_immune for s in opp.battle_zone)):
                st.event_log.append(f'  -> {source_name}効果: 相手の手札は効果で捨てられない')
                prev_succeeded = False
                continue
            z_owner = opp if op == 'DISCARD_OPP' else me
            if op in ('DISCARD_SELF', 'HAND_TO_SHIELD_SELF', 'HAND_TO_MANA_SELF'):
                z_code = 'HAND'
                z_list = me.hand
            elif op == 'DISCARD_OPP':
                z_code = 'HAND'
                z_list = opp.hand
            elif op == 'MANA_TO_GRAVE_SELF':
                z_code = 'MANA'
                z_list = me.mana_zone
            elif op == 'SHIELD_TO_MANA_SELF':
                z_code = 'SHIELD'
                z_list = me.shields
            else:
                host = (source_stack if source_stack in me.battle_zone else None) if source_stack is not None else next((s for s in me.battle_zone if s.is_creature and (not s.is_sealed)), None)
                if host is None:
                    prev_succeeded = False
                    continue
                z_code = action.source if action.source in ('HAND', 'MANA', 'GRAVE') else 'GRAVE'
                z_list = me.hand if z_code == 'HAND' else me.mana_zone if z_code == 'MANA' else me.graveyard
            cands = list(z_list)
            if not cands:
                prev_succeeded = False
                continue
            if not allow_interactive or (not is_opt and len(cands) <= 1 and (op in ('SHIELD_TO_MANA_SELF', 'DISCARD_SELF', 'DISCARD_OPP'))):
                prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack, source_card=source_card)
                if action.once_per_turn and source_stack is not None and prev_succeeded:
                    source_stack.used_once_per_turn[f'{action.trigger}:{action.op}'] = st.global_turn
                continue
            is_peeping = op == 'DISCARD_OPP' and action.filter_kind == 'PEEPING'
            chooser_id = opp.player_id if op == 'DISCARD_OPP' and (not is_peeping) else me.player_id
            pick_n = max(1, min(action.count, len(cands)))
            prompt_map = {'DISCARD_SELF': '捨てる自分の手札を1枚選んでください', 'DISCARD_OPP': '相手の手札から捨てさせるカードを1枚選んでください' if is_peeping else '捨てる自分の手札を1枚選んでください', 'HAND_TO_SHIELD_SELF': 'シールド化する手札を1枚選んでください', 'HAND_TO_MANA_SELF': 'マナゾーンに置く手札を1枚選んでください', 'MANA_TO_GRAVE_SELF': '墓地に置くマナゾーンのカードを1枚選んでください', 'SHIELD_TO_MANA_SELF': 'マナゾーンに置く自分のシールドを1つ選んでください', 'PUT_GRAVE_OR_MANA_UNDER_SELF': f"{('手札' if z_code == 'HAND' else 'マナゾーン' if z_code == 'MANA' else '墓地')}から下に置くカードを1枚選んでください"}
            tag_map = {'DISCARD_SELF': '捨てる', 'DISCARD_OPP': 'ハンデス', 'HAND_TO_SHIELD_SELF': 'シールド化', 'HAND_TO_MANA_SELF': 'マナ置き', 'MANA_TO_GRAVE_SELF': 'マナ墓地', 'SHIELD_TO_MANA_SELF': '盾マナ', 'PUT_GRAVE_OR_MANA_UNDER_SELF': '下に置く'}
            tag = tag_map[op]
            labels: list[str] = []
            for idx_c, c in enumerate(cands):
                if z_code == 'SHIELD':
                    if c.uid in z_owner.face_up_shield_uids:
                        labels.append(f'[{tag}] シールド#{idx_c + 1}（表: {c.name}）')
                    else:
                        labels.append(f'[{tag}] シールド#{idx_c + 1}（裏向き）')
                elif z_code == 'MANA' and z_owner.is_mana_face_down(c):
                    labels.append(f'[{tag}] マナ#{idx_c + 1}（裏向き）')
                else:
                    labels.append(f'[{tag}] {c.name}（コスト{c.card_def.cost}）')
            sel_meta = dict(base_meta)
            sel_meta['zone_select_op'] = op
            sel_meta['zone_select_owner_id'] = z_owner.player_id
            sel_meta['zone_select_code'] = z_code
            sel_meta['zone_select_remaining'] = max(0, pick_n - 1)
            sel_meta['zone_select_action'] = action
            if op == 'PUT_GRAVE_OR_MANA_UNDER_SELF':
                sel_meta['zone_select_host_id'] = host.instance_id
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_SELECT_ZONE_CARD', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=prompt_map[op] + ('（任意）' if is_opt else ''), candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=labels, allow_pass=is_opt, pass_label='選ばない', return_phase=return_phase, meta=sel_meta, owner_id=chooser_id, return_decision_player=return_decision_player))
            return True
        if op in ('POWER_PLUS_SELF_ONE', 'UNTAP_ALLY_CREATURE'):
            if op == 'POWER_PLUS_SELF_ONE':
                my_targets = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed)]
            else:
                my_targets = [s for s in me.battle_zone if s is not source_stack and s.is_creature and (not s.is_sealed) and s.tapped]
            if not my_targets:
                prev_succeeded = False
                continue
            if not allow_interactive or (not is_opt and len(my_targets) <= 1):
                prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack, source_card=source_card)
                if action.once_per_turn and source_stack is not None and prev_succeeded:
                    source_stack.used_once_per_turn[f'{action.trigger}:{action.op}'] = st.global_turn
                continue
            op_jp = f'パワー+{action.amount}' if op == 'POWER_PLUS_SELF_ONE' else 'アンタップ'
            eff_n = max(1, action.count)
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_TARGET_OPP', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt=f'{op_jp}する自分のクリーチャーを1体選んでください' + ('（任意）' if is_opt else ''), candidates=[s.top_card for s in my_targets], target_instance_ids=[s.instance_id for s in my_targets], candidate_labels=[f'[{op_jp}] {s.top_card.name}（P:{engine._stack_effective_power(me, s)}）' for s in my_targets], allow_pass=is_opt, pass_label=f'{op_jp}しない', return_phase=return_phase, meta={**base_meta, 'target_scope': 'SELF', 'remaining_targets': max(0, eff_n - 1), 'target_action': action}, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op in ('DESTROY_OPP', 'BOUNCE_OPP', 'SEND_OPP_TO_MANA', 'SHIELDIZE_OPP', 'TAP_OPP', 'FREEZE_OPP', 'SEND_TO_ABYSS', 'ADD_SEAL_OPP', 'POWER_MINUS_OPP', 'DECK_BOTTOM_OPP'):
            if action.target_all or (op in ('TAP_OPP', 'FREEZE_OPP') and action.count >= 5):
                all_targets = _collect_scoped_targets(engine, me, opp, action, ignore_untargetable_all=True)
                for s in list(all_targets):
                    tgt_owner = opp if s in opp.battle_zone else me if s in me.battle_zone else None
                    if tgt_owner is not None:
                        _apply_target_opp_op(engine, me, tgt_owner, s, op, source_name, untap_lock=action.untap_lock, is_targeted=False, amount=action.amount, zero_kill=action.zero_kill, filter_kind=action.filter_kind)
                prev_succeeded = bool(all_targets)
                continue
            if op == 'TAP_OPP' and (not action.untap_lock):
                targets = _collect_scoped_targets(engine, me, opp, action, untapped_only=True) or _collect_scoped_targets(engine, me, opp, action)
            else:
                targets = _collect_scoped_targets(engine, me, opp, action)
            if not targets:
                prev_succeeded = False
                continue
            eff_target_n = _effective_action_count(action, source_stack)
            if not allow_interactive:
                pick_n = max(1, min(eff_target_n, len(targets)))
                ordered = sorted(targets, key=lambda s: (0 if s in opp.battle_zone else 1, -engine._stack_effective_power(opp if s in opp.battle_zone else me, s) if not action.opp_chooses else engine._stack_effective_power(opp if s in opp.battle_zone else me, s)))
                for tgt in ordered[:pick_n]:
                    tgt_owner = opp if tgt in opp.battle_zone else me if tgt in me.battle_zone else None
                    if tgt_owner is not None:
                        _apply_target_opp_op(engine, me, tgt_owner, tgt, op, source_name, untap_lock=action.untap_lock, amount=action.amount, zero_kill=action.zero_kill, filter_kind=action.filter_kind)
                prev_succeeded = True
                continue
            op_jp_map = {'DESTROY_OPP': '破壊', 'BOUNCE_OPP': 'バウンス', 'SEND_OPP_TO_MANA': 'マナ送り', 'SHIELDIZE_OPP': 'シールド化', 'TAP_OPP': 'タップ', 'FREEZE_OPP': '攻撃・ブロック不可付与', 'SEND_TO_ABYSS': '深淵送り', 'ADD_SEAL_OPP': '封印付与', 'POWER_MINUS_OPP': f'パワー-{action.amount}', 'DECK_BOTTOM_OPP': '山札の下送り'}
            op_jp = op_jp_map[op]
            noun_jp = 'エレメントを1つ' if action.element_target else 'クリーチャーを1体'
            scope = getattr(action, 'target_scope', 'OPP')
            if scope == 'ANY':
                prompt_str = f'{op_jp}する{noun_jp}選んでください（自分・相手どちらでも可）'
                cand_labels = [f"[{op_jp}/{('相手' if s in opp.battle_zone else '自分')}] {s.top_card.name}（コスト:{s.top_card.card_def.cost}/P:{engine._stack_effective_power(opp if s in opp.battle_zone else me, s)}）" for s in targets]
            elif scope == 'SELF':
                prompt_str = f'{op_jp}する自分の{noun_jp}選んでください'
                cand_labels = [f'[{op_jp}/自分] {s.top_card.name}（P:{engine._stack_effective_power(me, s)}）' for s in targets]
            else:
                prompt_str = f'{op_jp}する相手の{noun_jp}選んでください'
                cand_labels = [f'[{op_jp}] {s.top_card.name}（P:{engine._stack_effective_power(opp, s)}）' for s in targets]
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_TARGET_OPP', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt=prompt_str, candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=cand_labels, allow_pass=is_opt, pass_label=f'{op_jp}しない', return_phase=return_phase, meta={**base_meta, 'untap_lock': action.untap_lock, 'opp_chooses': action.opp_chooses, 'target_scope': scope, 'remaining_targets': max(0, eff_target_n - 1), 'target_action': action}, owner_id=opp.player_id if action.opp_chooses else me.player_id, return_decision_player=return_decision_player))
            return True
        if op == 'BATTLE_SELF_AND_OPP':
            my_c = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed)]
            src_cost = source_card.card_def.cost if source_card is not None else source_stack.top_card.card_def.cost if source_stack is not None else None
            targets = _filter_opp_creatures(opp, global_turn=st.global_turn, engine=engine, source_cost=src_cost)
            if not my_c or not targets:
                prev_succeeded = False
                continue
            if source_stack is not None and source_stack in my_c:
                fighter = source_stack
            else:
                fighter = max(my_c, key=lambda s: engine._stack_effective_power(me, s))
            if not allow_interactive:
                prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, fighter)
                continue
            fp = engine._stack_effective_power(me, fighter)
            battle_meta = dict(base_meta)
            battle_meta['fighter_id'] = fighter.instance_id
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_BATTLE_OPP', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt=f'《{fighter.top_card.name}》(P:{fp})とバトルさせる相手のクリーチャーを1体選んでください' + ('（任意）' if is_opt else ''), candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[バトル] {s.top_card.name}（P:{engine._stack_effective_power(opp, s)}）' for s in targets], allow_pass=is_opt, pass_label='バトルしない', return_phase=return_phase, meta=battle_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
    if mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0:
        if any((t.trigger_type == 'SPELL_RESOLVE' for t in st.pending_triggers)):
            mode_cont = {'resume_stage': 'RESUME_MODE_SELECT', 'mode_owner_id': me.player_id, 'mode_source_name': source_name, 'mode_source_card': source_card, 'mode_source_stack_id': source_stack.instance_id if source_stack is not None else None, 'mode_ctx': mode_ctx, 'mode_return_phase': return_phase, 'mode_return_decision_player': return_decision_player, 'resume_attack_ctx': resume_attack_ctx}
            prev_post = st.post_triggers_continuation
            st.post_triggers_continuation = mode_cont
            if engine._drain_pending_triggers(spells_only=True):
                return True
            st.post_triggers_continuation = prev_post
        return _open_next_mode_choice(engine, me, source_name=source_name, source_card=source_card, source_stack=source_stack, mode_ctx=mode_ctx, return_phase=return_phase, return_decision_player=return_decision_player, resume_attack_ctx=resume_attack_ctx)
    return False

def _open_next_mode_choice(engine: BattleEngine, me: PlayerZoneState, *, source_name: str, source_card: CardInstance | None, source_stack: ElementStack | None, mode_ctx: dict[str, Any], return_phase: str, return_decision_player: int | None, resume_attack_ctx: dict[str, Any] | None) -> bool:
    modes: tuple[tuple[str, tuple[EffectAction, ...]], ...] = mode_ctx['modes']
    allow_repeat: bool = bool(mode_ctx.get('allow_repeat', False))
    selected_indices: list[int] = list(mode_ctx.get('selected_indices', []))
    modes_remaining: int = int(mode_ctx.get('modes_remaining', 0))
    if modes_remaining <= 0 or not modes or source_card is None:
        return False
    avail_indices = [i for i in range(len(modes)) if allow_repeat or i not in selected_indices]
    if not avail_indices:
        return False
    disabled_indices = [i for i in range(len(modes)) if i not in avail_indices]
    mode_effect_cats: list[list[float]] = []
    for m_label, m_actions in modes:
        ops = ' '.join((str(getattr(a, 'op', '')) for a in m_actions or ())).upper()
        lbl = str(m_label or '')
        cats = [1.0 if 'DESTROY' in ops or 'POWER_MINUS' in ops or '破壊' in lbl else 0.0, 1.0 if 'BOUNCE' in ops or ('HAND' in ops and 'OPP' in ops) or '手札に戻' in lbl else 0.0, 1.0 if 'MANA' in ops or 'BOOST' in ops or 'マナ' in lbl else 0.0, 1.0 if 'TAP' in ops or 'FREEZE' in ops or 'タップ' in lbl or ('フリーズ' in lbl) else 0.0, 1.0 if 'DRAW' in ops or 'LOOK_TOP' in ops or 'SEARCH' in ops or ('引' in lbl) or ('手札に加' in lbl) else 0.0, 1.0 if 'SHIELD' in ops or 'シールド' in lbl else 0.0, 1.0 if 'PLAY' in ops or 'SUMMON' in ops or 'EVO' in ops or ('出' in lbl) else 0.0, 1.0]
        mode_effect_cats.append(cats)
    meta: dict[str, Any] = {'interrupt_type': 'MODE_SELECT', 'fixed_mode_slots': True, 'disabled_choice_indices': disabled_indices, 'mode_effect_cats': mode_effect_cats, 'mode_ctx': {'modes': modes, 'allow_repeat': allow_repeat, 'selected_indices': selected_indices, 'modes_remaining': modes_remaining}, 'avail_mode_indices': avail_indices, 'source_stack_id': source_stack.instance_id if source_stack is not None else None, 'source_card': source_card, 'return_phase': return_phase}
    if resume_attack_ctx:
        meta.update(resume_attack_ctx)
    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_MODE_SELECT', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}: モードを選択してください（残り{modes_remaining}回）', candidates=[source_card for _ in range(len(modes))], target_instance_ids=[None] * len(modes), candidate_labels=[f'[モード{i + 1}] {modes[i][0]}' for i in range(len(modes))], allow_pass=False, return_phase=return_phase, meta=meta, owner_id=me.player_id, return_decision_player=return_decision_player))
    return True

def execute_triggered_effects(engine: BattleEngine, player_id: int, card_def: CardDef, trigger: str, source_stack: ElementStack | None=None, *, source_card: CardInstance | None=None, resume_attack_ctx: dict[str, Any] | None=None, return_phase: str | None=None, return_decision_player: int | None=None, allow_interactive: bool | None=None, allow_final_revolution: bool=False, allow_ddd_only: bool=False, force_hyper: bool=False) -> bool:
    st = engine.state
    if st.phase == 'GAME_OVER':
        return False
    spec = get_compiled_spec(card_def)
    me = st.players[player_id]
    eff_return_phase = return_phase or ('ATTACK_DECLARE' if resume_attack_ctx else st.phase)
    eff_return_dp = st.decision_player if return_decision_player is None else return_decision_player
    eff_interactive = allow_interactive if allow_interactive is not None else True
    reg_handler = get_trigger_handler(card_def.card_id, trigger)
    if reg_handler is not None:
        handled = bool(reg_handler(engine, me, source_card, source_stack, {'trigger': trigger, 'return_phase': eff_return_phase, 'return_decision_player': eff_return_dp, 'resume_attack_ctx': resume_attack_ctx, 'allow_interactive': eff_interactive, 'allow_final_revolution': allow_final_revolution, 'allow_ddd_only': allow_ddd_only, 'force_hyper': force_hyper}))
        if handled:
            return st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None
    _expected_mode_trig = spec.mode_trigger or ('SPELL_RESOLVE' if card_def.card_type == CardType.SPELL else 'ON_PLAY')
    if trigger == _expected_mode_trig and spec.mode_count > 0 and spec.modes and (source_card is not None):
        mode_ctx = {'modes': spec.modes, 'allow_repeat': spec.mode_allow_repeat, 'selected_indices': [], 'modes_remaining': spec.mode_count}
        if eff_interactive:
            return _open_next_mode_choice(engine, me, source_name=card_def.name, source_card=source_card, source_stack=source_stack, mode_ctx=mode_ctx, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)
        all_acts: list[EffectAction] = []
        for i in range(min(spec.mode_count, len(spec.modes))):
            all_acts.extend(spec.modes[i][1])
        return _execute_action_list(engine, me, card_def.name, all_acts, source_stack, source_card=source_card, allow_interactive=False, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)
    matching = [a for a in spec.actions if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution) and (not a.is_ddd_only or allow_ddd_only)]
    is_hyper_now = force_hyper or (source_stack is not None and source_stack.is_hyper_active(me.turn_count, st.global_turn))
    if is_hyper_now:
        for a in spec.hyper_actions:
            if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution) and (not a.is_ddd_only or allow_ddd_only) and (a not in matching):
                matching.append(a)
    for a in spec.ssx_actions:
        if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution) and (not a.is_ddd_only or allow_ddd_only) and (a not in matching):
            matching.append(a)
    if source_stack is not None and source_stack.under_cards:
        for uc in source_stack.under_cards:
            uc_spec = get_compiled_spec(uc.card_def)
            for a in uc_spec.ssx_actions:
                if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution) and (not a.is_ddd_only or allow_ddd_only):
                    matching.append(a)
    if not matching:
        return False
    return _execute_action_list(engine, me, card_def.name, matching, source_stack, source_card=source_card, allow_interactive=eff_interactive, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)

def resolve_dsl_effect_choice(engine: BattleEngine, me: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> None:
    st = engine.state
    if st.pending_choice is pc:
        st.pending_choice = None
    chooser = me
    ctrl_id = pc.meta.get('effect_controller_id')
    me = st.players[int(ctrl_id)] if ctrl_id is not None else chooser
    opp = st.players[1 - me.player_id]
    effect_id = pc.effect_id
    src_stack_id = pc.meta.get('source_stack_id')
    src_stack = me.find_stack(int(src_stack_id)) if src_stack_id is not None else None
    opt_key = pc.meta.get('once_per_turn_key') or ''
    src_txt = src_stack.top_card.card_def.text or '' if src_stack is not None else ''
    is_first_time_window = 'はじめて' in src_txt or '初めて' in src_txt
    if opt_key and src_stack is not None and (act.get('kind') != 'PASS' or is_first_time_window):
        src_stack.used_once_per_turn[opt_key] = st.global_turn
    src_card: CardInstance | None = pc.meta.get('source_card')
    mode_ctx: dict[str, Any] | None = pc.meta.get('mode_ctx')
    prev_succeeded = bool(pc.meta.get('prev_succeeded', True))
    resume_attack_ctx: dict[str, Any] | None = None
    if pc.meta.get('resume_attack'):
        resume_attack_ctx = {'resume_attack': True, 'attacker_id': pc.meta.get('attacker_id'), 'target_id': pc.meta.get('target_id')}
    if effect_id == 'AUTO_DSL_MODE_SELECT':
        if act['kind'] == 'PASS':
            engine._finish_effect_choice(pc)
            return
        avail_indices: list[int] = list(pc.meta.get('avail_mode_indices') or [])
        if pc.meta.get('fixed_mode_slots'):
            chosen_mode_idx = int(act['index'])
        else:
            chosen_mode_idx = avail_indices[act['index']]
        assert mode_ctx is not None
        modes = mode_ctx['modes']
        label, _ = modes[chosen_mode_idx]
        new_selected = [*mode_ctx.get('selected_indices', []), chosen_mode_idx]
        rem_modes = int(mode_ctx.get('modes_remaining', 1)) - 1
        next_mode_ctx = {'modes': modes, 'allow_repeat': mode_ctx.get('allow_repeat', False), 'selected_indices': new_selected, 'modes_remaining': rem_modes}
        st.event_log.append(f'  -> {pc.source_card_name}モード選択: {label}')
        if rem_modes > 0:
            opened = _open_next_mode_choice(engine, me, source_name=pc.source_card_name, source_card=src_card, source_stack=src_stack, mode_ctx=next_mode_ctx, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx)
            if opened or st.phase == 'GAME_OVER':
                return
            engine._finish_effect_choice(pc)
            return
        ordered_actions: list[EffectAction] = []
        for m_idx in sorted(new_selected):
            ordered_actions.extend(modes[m_idx][1])
        opened = _execute_action_list(engine, me, pc.source_card_name, ordered_actions, src_stack, source_card=src_card, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx, prev_succeeded=True, mode_ctx=None)
        if opened or st.phase == 'GAME_OVER':
            return
        engine._finish_effect_choice(pc)
        return
    once_key = str(pc.meta.get('once_per_turn_key') or '')
    if effect_id == 'AUTO_DSL_UP_TO_COUNT':
        chosen_n = 0 if act['kind'] == 'PASS' else int(act['index'])
        pending_act: EffectAction | None = pc.meta.get('pending_action')
        op_name = str(pc.meta.get('op') or (pending_act.op if pending_act is not None else ''))
        if chosen_n <= 0:
            st.event_log.append(f'  -> {pc.source_card_name}任意効果: 0枚選択')
            prev_succeeded = False
        elif op_name == 'DRAW':
            engine._draw(me, chosen_n)
            st.event_log.append(f'  -> {pc.source_card_name}効果: {chosen_n}枚ドロー')
            prev_succeeded = True
        elif op_name == 'MANA_BOOST':
            actual_n = 0
            force_tap = bool(pending_act.tapped) if pending_act is not None else False
            for _ in range(min(chosen_n, len(me.deck))):
                mc = me.deck.pop(0)
                engine._put_to_mana(me, mc, force_tapped=force_tap)
                actual_n += 1
            st.event_log.append(f'  -> {pc.source_card_name}効果: 山札の上から{actual_n}枚をマナゾーンに置いた')
            prev_succeeded = actual_n > 0
        else:
            prev_succeeded = False
        if once_key and src_stack is not None and prev_succeeded:
            src_stack.used_once_per_turn[once_key] = st.global_turn
        if st.pending_choice is not None or st.pending_effect is not None or st.phase == 'GAME_OVER':
            return
    elif effect_id == 'AUTO_DSL_YES_NO':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}任意効果: 発動しない')
            prev_succeeded = False
            if once_key and src_stack is not None and (once_key.startswith('ON_GRAVE_PUT:') or canonical_card_id(src_stack.top_card.card_id) == 'venom_rumble'):
                src_stack.used_once_per_turn[once_key] = st.global_turn
        else:
            pending_act = pc.meta.get('pending_action')
            if pending_act is not None:
                prev_succeeded = _run_immediate_op(engine, me, opp, pc.source_card_name, pending_act, src_stack, source_card=src_card)
                if once_key and src_stack is not None and prev_succeeded:
                    src_stack.used_once_per_turn[once_key] = st.global_turn
                if st.pending_choice is not None or st.pending_effect is not None or st.phase == 'GAME_OVER':
                    return
            else:
                prev_succeeded = True
                if once_key and src_stack is not None:
                    src_stack.used_once_per_turn[once_key] = st.global_turn
    elif effect_id == 'AUTO_DSL_PLAY_FROM_ZONE':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: 出さない')
            prev_succeeded = False
        else:
            idx = int(act['index'])
            chosen = pc.candidates[idx]
            z_codes = pc.meta.get('play_zone_codes') or []
            z_code = z_codes[idx] if 0 <= idx < len(z_codes) else 'GRAVE'
            p_act: EffectAction | None = pc.meta.get('play_action')
            zone_map = {'HAND': ('手札', me.hand), 'GRAVE': ('墓地', me.graveyard), 'MANA': ('マナゾーン', me.mana_zone)}
            z_label, z_list = zone_map.get(z_code, ('墓地', me.graveyard))
            if chosen in z_list:
                z_list.remove(chosen)
                chosen.tapped = bool(p_act.tapped) if p_act is not None else False
                if chosen.card_def.card_type == CardType.SPELL:
                    me.spells_cast_this_turn += 1
                    st.event_log.append(f'  -> {pc.source_card_name}効果: {z_label}から《{chosen.name}》をコストを支払わず唱えた')
                    dest_after = 'DECK_BOTTOM' if p_act is not None and p_act.filter_kind == 'ST_CARD' and (z_code == 'GRAVE') else 'GRAVE'
                    st.resolving_zone.append(chosen)
                    engine._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=chosen, source_stack_id=None, payload={'resolving_dest': dest_after})
                    prev_succeeded = True
                else:
                    st.event_log.append(f'  -> {pc.source_card_name}効果: {z_label}から《{chosen.name}》をコストを支払わずに出した')
                    rem_plays = int(pc.meta.get('remaining_plays', 0))
                    rem_actions_after = list(pc.meta.get('remaining_actions') or [])
                    if rem_plays > 0 and p_act is not None:
                        next_play_act = replace(p_act, count=rem_plays)
                        rem_actions_after = [next_play_act, *rem_actions_after]
                    neo_resume: dict[str, Any] | None = None
                    if rem_actions_after or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
                        neo_resume = {'resume_stage': 'RESUME_DSL_ACTIONS', 'dsl_owner_id': me.player_id, 'dsl_source_name': pc.source_card_name, 'dsl_actions': rem_actions_after, 'dsl_source_stack_id': src_stack.instance_id if src_stack is not None else None, 'dsl_source_card': src_card, 'dsl_return_phase': pc.return_phase, 'dsl_return_decision_player': pc.return_decision_player, 'dsl_resume_attack_ctx': resume_attack_ctx, 'dsl_prev_succeeded': True, 'dsl_mode_ctx': mode_ctx}
                    _, opened_neo = _deploy_creature_with_evo_or_neo_choice(engine, me, chosen, from_zone=z_code, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=neo_resume, log_prefix=pc.source_card_name)
                    if opened_neo:
                        return
                    prev_succeeded = True
                    if rem_plays > 0 and p_act is not None and (st.phase != 'GAME_OVER'):
                        next_play_act = replace(p_act, count=rem_plays)
                        next_actions = [next_play_act, *list(pc.meta.get('remaining_actions') or [])]
                        opened_more = _execute_action_list(engine, me, pc.source_card_name, next_actions, src_stack, source_card=src_card, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx, prev_succeeded=True, mode_ctx=mode_ctx)
                        if opened_more or st.phase == 'GAME_OVER':
                            return
                        engine._finish_effect_choice(pc)
                        return
                if p_act is not None and p_act.once_per_turn and (src_stack is not None) and prev_succeeded:
                    src_stack.used_once_per_turn[f'{p_act.trigger}:{p_act.op}'] = st.global_turn
            else:
                prev_succeeded = False
    elif effect_id == 'AUTO_DSL_CHOKON_RAID':
        rem_for_bottom: list[CardInstance] = []
        if act['kind'] == 'PASS':
            rem_for_bottom = list(pc.pool)
            st.event_log.append(f'  -> 超魂レイド({pc.source_card_name}): 下に置かず{len(pc.pool)}枚すべて山札の下へ')
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            target_id = pc.meta.get('chokon_stack_id')
            target_stack = next((s for s in me.battle_zone if s.instance_id == target_id), None)
            if target_stack is not None:
                chosen.tapped = False
                target_stack.add_under_cards([chosen])
                rem_for_bottom = [rem for rem in pc.pool if rem is not chosen]
                st.event_log.append(f'  -> 超魂レイド({pc.source_card_name}): 《{chosen.name}》を下に置き、残り{len(rem_for_bottom)}枚を山札の下へ（構成:{target_stack.total_cards}枚）')
                prev_succeeded = True
            else:
                rem_for_bottom = list(pc.pool)
                st.event_log.append(f'  -> 超魂レイド({pc.source_card_name}): 対象クリーチャーが場から離れたためすべて山札の下へ')
                prev_succeeded = False
        if rem_for_bottom and _open_deck_bottom_order_choice(engine, me, pc.source_card_name, rem_for_bottom, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=pc.meta, prev_succeeded=prev_succeeded, bottom_any_order=True):
            return
    elif effect_id == 'AUTO_DSL_LOOK_TOP_ADD_HAND':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: 加えず山札の下へ戻した')
            if _open_deck_bottom_order_choice(engine, me, pc.source_card_name, list(pc.pool), return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=pc.meta, allow_interactive=True, prev_succeeded=False, bottom_any_order=bool(pc.meta.get('bottom_any_order', False))):
                return
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            me.hand.append(chosen)
            rem_cards = [rem for rem in pc.pool if rem is not chosen]
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を手札に加え、残りを山札の下へ')
            if _open_deck_bottom_order_choice(engine, me, pc.source_card_name, rem_cards, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=pc.meta, allow_interactive=True, prev_succeeded=True, bottom_any_order=bool(pc.meta.get('bottom_any_order', False))):
                return
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_RECOVER_GRAVE':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
            chosen.tapped = False
            me.hand.append(chosen)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 墓地から《{chosen.name}》を手札へ回収')
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_RECOVER_MANA':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            if chosen in me.mana_zone:
                me.mana_zone.remove(chosen)
                me.face_down_mana_uids.discard(chosen.uid)
            chosen.tapped = False
            me.hand.append(chosen)
            st.event_log.append(f'  -> {pc.source_card_name}効果: マナから《{chosen.name}》を手札へ回収')
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_MEKRAID':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}メクレイド: 残り{len(pc.pool)}枚を山札の下へ')
            picked_any = bool(pc.meta.get('picked_any', False))
            if _open_deck_bottom_order_choice(engine, me, pc.source_card_name, list(pc.pool), return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=pc.meta, allow_interactive=True, prev_succeeded=picked_any, bottom_any_order=bool(pc.meta.get('bottom_any_order', True))):
                return
            prev_succeeded = picked_any
        else:
            idx_m = int(act['index'])
            chosen = pc.candidates[idx_m]
            if chosen in pc.pool:
                pc.pool.remove(chosen)
            max_c = int(pc.meta.get('max_cost', 99))
            cand_cast_list = pc.meta.get('cand_cast_spell_side')
            if cand_cast_list and idx_m < len(cand_cast_list):
                cast_sp = bool(cand_cast_list[idx_m])
            else:
                cast_sp = chosen.card_def.cost > max_c and chosen.card_def.spell_side_cost is not None and (chosen.card_def.spell_side_cost <= max_c)
            rem_actions_after = list(pc.meta.get('remaining_actions') or [])
            mek_resume: dict[str, Any] | None = None
            if rem_actions_after or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
                mek_resume = {'resume_stage': 'RESUME_DSL_ACTIONS', 'dsl_owner_id': me.player_id, 'dsl_source_name': pc.source_card_name, 'dsl_actions': rem_actions_after, 'dsl_source_stack_id': src_stack.instance_id if src_stack is not None else None, 'dsl_source_card': src_card, 'dsl_return_phase': pc.return_phase, 'dsl_return_decision_player': pc.return_decision_player, 'dsl_resume_attack_ctx': resume_attack_ctx, 'dsl_prev_succeeded': True, 'dsl_mode_ctx': mode_ctx}
            opened_sub = _execute_free_card(engine, me, chosen, from_zone='DECK', cast_spell_side=cast_sp, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=mek_resume)
            rem_picks = int(pc.meta.get('remaining_picks', 1)) - 1
            if opened_sub:
                if pc.pool:
                    me.deck.extend(pc.pool)
                    pc.pool.clear()
                return
            race_filter = str(pc.meta.get('race_filter', ''))
            if rem_picks > 0 and st.phase != 'GAME_OVER':
                next_cands, next_cast_sp, next_labels = _build_mekraid_candidates(engine, me, pc.pool, race_filter, max_c)
                if next_cands:
                    next_meta = dict(pc.meta)
                    next_meta['remaining_picks'] = rem_picks
                    next_meta['picked_any'] = True
                    next_meta['cand_cast_spell_side'] = next_cast_sp
                    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_MEKRAID', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'メクレイド: 追加で実行するカードを選んでください（残り{rem_picks}枚）', candidates=next_cands, target_instance_ids=[None] * len(next_cands), candidate_labels=next_labels, allow_pass=True, pass_label='実行しない（残りを山札の下へ）', return_phase=pc.return_phase, pool=pc.pool, meta=next_meta, owner_id=me.player_id, return_decision_player=pc.return_decision_player))
                    return
            if _open_deck_bottom_order_choice(engine, me, pc.source_card_name, list(pc.pool), return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=pc.meta, allow_interactive=True, prev_succeeded=True, bottom_any_order=bool(pc.meta.get('bottom_any_order', True))):
                return
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_DECLARE_NAME':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            names = list(pc.meta.get('declared_names') or [])
            declared = names[act['index']] if act['index'] < len(names) else pc.candidates[act['index']].name
            n_rev = min(int(pc.meta.get('look_n', 4)), len(me.deck))
            revealed = [me.deck.pop(0) for _ in range(n_rev)]
            added = 0
            milled: list[CardInstance] = []
            for rc in revealed:
                rc.tapped = False
                if rc.name == declared:
                    me.hand.append(rc)
                    added += 1
                else:
                    me.graveyard.append(rc)
                    milled.append(rc)
            if milled and hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(me, milled)
            disp_decl = '該当なし' if declared == '__MISS__' else declared
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{disp_decl}》を宣言、{n_rev}枚表向きにして{added}枚を手札へ・残りを墓地へ')
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_CHECK_SHIELD_PLAY':
        sh_card: CardInstance | None = pc.meta.get('shield_card')
        if sh_card is not None:
            if act['kind'] == 'PASS':
                sh_card.tapped = False
                me.hand.append(sh_card)
                st.event_log.append(f'  -> {pc.source_card_name}効果: 《{sh_card.name}》を手札へ（ST不可）')
            else:
                rem_actions_after = list(pc.meta.get('remaining_actions') or [])
                sh_resume: dict[str, Any] | None = None
                if rem_actions_after or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
                    sh_resume = {'resume_stage': 'RESUME_DSL_ACTIONS', 'dsl_owner_id': me.player_id, 'dsl_source_name': pc.source_card_name, 'dsl_actions': rem_actions_after, 'dsl_source_stack_id': src_stack.instance_id if src_stack is not None else None, 'dsl_source_card': src_card, 'dsl_return_phase': pc.return_phase, 'dsl_return_decision_player': pc.return_decision_player, 'dsl_resume_attack_ctx': resume_attack_ctx, 'dsl_prev_succeeded': True, 'dsl_mode_ctx': mode_ctx}
                opened_sub = _execute_free_card(engine, me, sh_card, from_zone='SHIELD', allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=sh_resume)
                st.event_log.append(f'  -> {pc.source_card_name}効果: シールドから《{sh_card.name}》を場に出した')
                if opened_sub:
                    return
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_PLAY_GRAVE_NON_CREATURE':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            idx_g = int(act['index'])
            chosen = pc.candidates[idx_g]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
            cand_cast_list = pc.meta.get('cand_cast_spell_side')
            if cand_cast_list and idx_g < len(cand_cast_list):
                cast_sp = bool(cand_cast_list[idx_g])
            else:
                cast_sp = chosen.card_def.card_type == CardType.CREATURE and chosen.card_def.spell_side_cost is not None
            rem_actions_after = list(pc.meta.get('remaining_actions') or [])
            grave_resume: dict[str, Any] | None = None
            if rem_actions_after or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
                grave_resume = {'resume_stage': 'RESUME_DSL_ACTIONS', 'dsl_owner_id': me.player_id, 'dsl_source_name': pc.source_card_name, 'dsl_actions': rem_actions_after, 'dsl_source_stack_id': src_stack.instance_id if src_stack is not None else None, 'dsl_source_card': src_card, 'dsl_return_phase': pc.return_phase, 'dsl_return_decision_player': pc.return_decision_player, 'dsl_resume_attack_ctx': resume_attack_ctx, 'dsl_prev_succeeded': True, 'dsl_mode_ctx': mode_ctx}
            opened_sub = _execute_free_card(engine, me, chosen, from_zone='GRAVE', spell_to_deck_bottom=True, cast_spell_side=cast_sp, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_meta=grave_resume)
            if opened_sub:
                return
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_ALLOW_SUMMON_GM':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            me.temp_summonable_uids.add(chosen.uid)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》をこのターン召喚可能にした')
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_POWER_MINUS_UNTAPPED':
        if act['kind'] == 'PASS':
            prev_succeeded = False
        else:
            tid = pc.target_instance_ids[act['index']]
            target = opp.find_stack(tid) if tid is not None else None
            minus_amt = int(pc.meta.get('minus_amt', 0))
            if target is not None and minus_amt > 0:
                engine._notify_creature_targeted_by_opp(opp, target)
                target.power_mod_turn -= minus_amt
                st.event_log.append(f'  -> {pc.source_card_name}効果: 相手の《{target.top_card.name}》のパワー-{minus_amt}')
                engine._check_state_based_actions()
                prev_succeeded = True
            else:
                prev_succeeded = False
    elif effect_id == 'AUTO_DSL_TARGET_OPP':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: 対象を選ばない')
            prev_succeeded = False
        else:
            tid = pc.target_instance_ids[act['index']]
            scope = pc.meta.get('target_scope', 'OPP')
            if scope == 'SELF':
                target = me.find_stack(tid) if tid is not None else None
                tgt_owner = me
            elif scope == 'ANY':
                target = opp.find_stack(tid) if tid is not None else None
                tgt_owner = opp
                if target is None and tid is not None:
                    target = me.find_stack(tid)
                    tgt_owner = me
            else:
                target = opp.find_stack(tid) if tid is not None else None
                tgt_owner = opp
            if target is not None:
                op_str = str(pc.meta.get('op', 'DESTROY_OPP'))
                t_act_cur = pc.meta.get('target_action')
                _apply_target_opp_op(engine, me, tgt_owner, target, op_str, pc.source_card_name, untap_lock=str(pc.meta.get('untap_lock', '')), amount=int(t_act_cur.amount) if t_act_cur is not None else 0, zero_kill=bool(t_act_cur.zero_kill) if t_act_cur is not None else True, filter_kind=str(t_act_cur.filter_kind) if t_act_cur is not None else '')
                prev_succeeded = True
                rem_t = int(pc.meta.get('remaining_targets', 0))
                t_act = pc.meta.get('target_action')
                if rem_t > 0 and t_act is not None and (st.phase != 'GAME_OVER'):
                    if op_str == 'UNTAP_ALLY_CREATURE':
                        next_targets = [s for s in me.battle_zone if s is not src_stack and s.is_creature and (not s.is_sealed) and s.tapped]
                    elif op_str == 'POWER_PLUS_SELF_ONE':
                        next_targets = [s for s in me.battle_zone if s.is_creature and (not s.is_sealed)]
                    elif op_str == 'TAP_OPP' and (not t_act.untap_lock):
                        next_targets = _collect_scoped_targets(engine, me, opp, t_act, untapped_only=True) or _collect_scoped_targets(engine, me, opp, t_act)
                    else:
                        next_targets = _collect_scoped_targets(engine, me, opp, t_act)
                    if op_str == 'TAP_OPP':
                        untapped_next = [s for s in next_targets if not s.tapped]
                        if untapped_next:
                            next_targets = untapped_next
                    if next_targets:
                        next_meta = dict(pc.meta)
                        next_meta['remaining_targets'] = rem_t - 1
                        engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_TARGET_OPP', choice_kind='TARGET_CREATURE', source_card_name=pc.source_card_name, prompt=f"{pc.prompt.split('（残り')[0]}（残り{rem_t}体）", candidates=[s.top_card for s in next_targets], target_instance_ids=[s.instance_id for s in next_targets], candidate_labels=[f'[選択] {s.top_card.name}（P:{engine._stack_effective_power(opp if s in opp.battle_zone else me, s)}）' for s in next_targets], allow_pass=bool(pc.allow_pass), pass_label=pc.pass_label, return_phase=pc.return_phase, meta=next_meta, owner_id=opp.player_id if pc.meta.get('opp_chooses') else me.player_id, return_decision_player=pc.return_decision_player))
                        return
            else:
                prev_succeeded = False
    elif effect_id == 'AUTO_DSL_SELECT_ZONE_CARD':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: 選ばない')
            prev_succeeded = False
        else:
            sel_op = str(pc.meta.get('zone_select_op', ''))
            z_owner = st.players[int(pc.meta.get('zone_select_owner_id', me.player_id))]
            z_code = str(pc.meta.get('zone_select_code', 'HAND'))
            idx_sel = int(act['index'])
            chosen = pc.candidates[idx_sel]
            did_move = False
            if sel_op == 'DISCARD_SELF':
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    me.graveyard.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 手札から《{chosen.name}》を捨てた')
                    if hasattr(engine, '_on_cards_put_to_grave'):
                        engine._on_cards_put_to_grave(me, [chosen])
                    did_move = True
            elif sel_op == 'DISCARD_OPP':
                if chosen in opp.hand:
                    opp.hand.remove(chosen)
                    chosen.tapped = False
                    opp.graveyard.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 相手の手札から《{chosen.name}》を捨てさせた')
                    if hasattr(engine, '_on_opp_cards_discarded'):
                        engine._on_opp_cards_discarded(me, opp, [chosen])
                    if hasattr(engine, '_on_cards_put_to_grave'):
                        engine._on_cards_put_to_grave(opp, [chosen])
                    did_move = True
            elif sel_op == 'HAND_TO_SHIELD_SELF':
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    chosen.tapped = False
                    me.shields.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 手札から《{chosen.name}》をシールド化した')
                    did_move = True
            elif sel_op == 'HAND_TO_MANA_SELF':
                if chosen in me.hand:
                    me.hand.remove(chosen)
                    engine._put_to_mana(me, chosen, force_tapped=True)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 手札から《{chosen.name}》をマナゾーンに置いた')
                    did_move = True
            elif sel_op == 'MANA_TO_GRAVE_SELF':
                if chosen in me.mana_zone:
                    me.mana_zone.remove(chosen)
                    me.face_down_mana_uids.discard(chosen.uid)
                    chosen.tapped = False
                    me.graveyard.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: マナゾーンから《{chosen.name}》を墓地に置いた')
                    if hasattr(engine, '_on_cards_put_to_grave'):
                        engine._on_cards_put_to_grave(me, [chosen])
                    did_move = True
            elif sel_op == 'SHIELD_TO_MANA_SELF':
                if chosen in me.shields:
                    sh_idx = me.shields.index(chosen)
                    was_face_up_g_castle = chosen.uid in me.face_up_shield_uids and chosen.card_def.card_type == CardType.CASTLE
                    sc = engine._pop_shield_card(me, sh_idx, to_hand=False, allow_st=False)
                    if sc is not None:
                        if was_face_up_g_castle:
                            sc.tapped = False
                            me.graveyard.append(sc)
                            if hasattr(engine, '_on_cards_put_to_grave'):
                                engine._on_cards_put_to_grave(me, [sc])
                            st.event_log.append(f'  -> CR 822.3: 表向き城《{sc.name}》はマナゾーンのかわりに墓地へ')
                        else:
                            engine._put_to_mana(me, sc)
                            st.event_log.append(f'  -> {pc.source_card_name}効果: シールドから《{sc.name}》をマナゾーンに置いた')
                        did_move = True
            elif sel_op == 'PUT_GRAVE_OR_MANA_UNDER_SELF':
                host_id = pc.meta.get('zone_select_host_id')
                host = me.find_stack(int(host_id)) if host_id is not None else src_stack
                z_list = me.hand if z_code == 'HAND' else me.mana_zone if z_code == 'MANA' else me.graveyard
                if host is not None and chosen in z_list:
                    z_list.remove(chosen)
                    if z_code == 'MANA':
                        me.face_down_mana_uids.discard(chosen.uid)
                    chosen.tapped = False
                    host.under_cards.append(chosen)
                    st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を《{host.top_card.name}》の下に置いた')
                    did_move = True
            prev_succeeded = did_move
            rem_sel = int(pc.meta.get('zone_select_remaining', 0))
            if did_move and rem_sel > 0 and (st.phase != 'GAME_OVER'):
                z_list_next = z_owner.hand if z_code == 'HAND' else z_owner.mana_zone if z_code == 'MANA' else z_owner.shields if z_code == 'SHIELD' else z_owner.graveyard
                next_cands = list(z_list_next)
                if next_cands:
                    next_meta = dict(pc.meta)
                    next_meta['zone_select_remaining'] = rem_sel - 1
                    next_labels: list[str] = []
                    for idx_c, c in enumerate(next_cands):
                        if z_code == 'SHIELD':
                            if c.uid in z_owner.face_up_shield_uids:
                                next_labels.append(f'[選択] シールド#{idx_c + 1}（表: {c.name}）')
                            else:
                                next_labels.append(f'[選択] シールド#{idx_c + 1}（裏向き）')
                        elif z_code == 'MANA' and z_owner.is_mana_face_down(c):
                            next_labels.append(f'[選択] マナ#{idx_c + 1}（裏向き）')
                        else:
                            next_labels.append(f'[選択] {c.name}（コスト{c.card_def.cost}）')
                    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_SELECT_ZONE_CARD', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f"{pc.prompt.split('（残り')[0]}（残り{rem_sel}枚）", candidates=next_cands, target_instance_ids=[None] * len(next_cands), candidate_labels=next_labels, allow_pass=bool(pc.allow_pass), pass_label=pc.pass_label, return_phase=pc.return_phase, meta=next_meta, owner_id=pc.owner_id, return_decision_player=pc.return_decision_player))
                    return
    elif effect_id == 'AUTO_DSL_BATTLE_OPP':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: バトルしない')
            prev_succeeded = False
        else:
            tid = pc.target_instance_ids[act['index']]
            fid = pc.meta.get('fighter_id')
            fighter = me.find_stack(fid) if fid is not None else None
            target = opp.find_stack(tid) if tid is not None else None
            if fighter is not None and target is not None:
                engine._notify_creature_targeted_by_opp(opp, target)
                engine._resolve_creature_battle(me, fighter, opp, target, defer_drain=True)
                prev_succeeded = True
            else:
                prev_succeeded = False
    elif effect_id == 'AUTO_DSL_PURE_EVO_TARGET':
        idx = int(act['index'])
        tid = pc.target_instance_ids[idx] if 0 <= idx < len(pc.target_instance_ids) else None
        target = me.find_stack(int(tid)) if tid is not None else None
        card = pc.pool[0] if pc.pool else None
        if card is not None and target is not None:
            stack = engine._enter_battle_zone(me, card, evo_target=target, tapped=bool(pc.meta.get('pure_evo_tapped', False)), from_ninja_strike=bool(pc.meta.get('pure_evo_from_ninja_strike', False)), from_zone=str(pc.meta.get('pure_evo_from_zone', 'HAND')), skip_replacement=True, paid_mana=pc.meta.get('pure_evo_paid_mana'))
            engine._finalize_deployed_creature(me, card, stack, grant_sa=bool(pc.meta.get('pure_evo_grant_sa', False)), return_to_deck_bottom_eot=bool(pc.meta.get('pure_evo_return_eot', False)), allow_final_revolution=bool(pc.meta.get('pure_evo_allow_fr', False)), from_ddd=bool(pc.meta.get('pure_evo_from_ddd', False)), enqueue_on_play=bool(pc.meta.get('pure_evo_enqueue_on_play', True)), is_st_plus=bool(pc.meta.get('pure_evo_is_st_plus', False)))
            st.event_log.append(f'  -> 進化: 《{card.name}》を《{target.top_card.name}》の上に置いた')
            prev_succeeded = True
        else:
            prev_succeeded = False
    elif effect_id == 'AUTO_DSL_UNTAP_MANA':
        if act['kind'] == 'PASS':
            prev_succeeded = bool(pc.meta.get('untap_any', False))
        else:
            idx = int(act['index'])
            chosen = pc.candidates[idx]
            if chosen in me.mana_zone and chosen.tapped:
                chosen.tapped = False
                st.event_log.append(f'  -> {pc.source_card_name}効果: マナ《{chosen.name}》をアンタップ')
            rem = int(pc.meta.get('untap_remaining', 1)) - 1
            rem_cands = [c for c in me.mana_zone if c.tapped]
            if rem > 0 and rem_cands:
                next_meta = dict(pc.meta)
                next_meta['untap_remaining'] = rem
                next_meta['untap_any'] = True
                engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_UNTAP_MANA', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}効果: アンタップするマナを選んでください（残り{rem}枚）', candidates=rem_cands, target_instance_ids=[None] * len(rem_cands), candidate_labels=[f'[アンタップ] {c.name}' for c in rem_cands], allow_pass=bool(pc.meta.get('untap_up_to', False)), pass_label='これ以上アンタップしない', return_phase=pc.return_phase, meta=next_meta, owner_id=pc.owner_id, return_decision_player=pc.return_decision_player))
                return
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_DECK_BOTTOM_ORDER':
        idx = int(act['index'])
        chosen = pc.candidates[idx]
        chosen.tapped = False
        me.deck.append(chosen)
        rem_cards = [c for c in pc.pool if c is not chosen]
        if len(rem_cards) >= 2:
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_DECK_BOTTOM_ORDER', choice_kind='SELECT_CARD', source_card_name=pc.source_card_name, prompt=f'{pc.source_card_name}効果: 山札の下に置くカードを順に選んでください（残り{len(rem_cards)}枚）', candidates=rem_cards, target_instance_ids=[None] * len(rem_cards), candidate_labels=[f'[山札の下へ] {c.name}（コスト{c.card_def.cost}）' for c in rem_cards], allow_pass=False, return_phase=pc.return_phase, pool=rem_cards, meta=dict(pc.meta), owner_id=pc.owner_id, return_decision_player=pc.return_decision_player))
            return
        if len(rem_cards) == 1:
            rem_cards[0].tapped = False
            me.deck.append(rem_cards[0])
        prev_succeeded = bool(pc.meta.get('bottom_order_prev_succeeded', True))
    if st.phase == 'GAME_OVER':
        return
    remaining: list[EffectAction] = list(pc.meta.get('remaining_actions') or [])
    if remaining or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
        opened = _execute_action_list(engine, me, pc.source_card_name, remaining, src_stack, source_card=src_card, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx, prev_succeeded=prev_succeeded, mode_ctx=mode_ctx)
        if opened or st.phase == 'GAME_OVER':
            return
    engine._finish_effect_choice(pc)

def execute_st_plus_actions(engine: BattleEngine, owner_id: int, card_def: CardDef, *, source_stack: ElementStack | None=None, return_phase: str='MAIN', return_decision_player: int | None=None) -> bool:
    spec = get_compiled_spec(card_def)
    if not spec.shield_trigger_plus:
        return False
    me = engine.state.players[owner_id]
    from src.battle.cards.registry import get_trigger_handler
    plugin_fn = get_trigger_handler(card_def.card_id, 'ST_PLUS_RESOLVE')
    if plugin_fn is not None:
        engine.state.event_log.append(f'  -> S・トリガー・プラス発動: 《{card_def.name}》')
        ctx = {'trigger': 'ST_PLUS_RESOLVE', 'allow_interactive': True, 'return_phase': return_phase, 'return_decision_player': return_decision_player if return_decision_player is not None else owner_id}
        if plugin_fn(engine, me, source_stack.top_card if source_stack else None, source_stack, ctx):
            return engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None
    if not spec.st_plus_actions:
        return False
    engine.state.event_log.append(f'  -> S・トリガー・プラス発動: 《{card_def.name}》')
    return _execute_action_list(engine=engine, me=me, source_name=f'{card_def.name}(P-)', actions=list(spec.st_plus_actions), source_stack=source_stack, allow_interactive=True, return_phase=return_phase, return_decision_player=return_decision_player if return_decision_player is not None else owner_id)
