from __future__ import annotations
import random
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import mark_once_per_turn, patch_spec, register_card_meta, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import _execute_free_card, execute_triggered_effects, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W05_evo_neo_gneo'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _det_rng(engine: 'BattleEngine') -> random.Random:
    rng = getattr(engine, '_w05_rng', None)
    if rng is None:
        rng = random.Random(int(getattr(engine.state, 'seed', 0)) ^ 22277)
        setattr(engine, '_w05_rng', rng)
    return rng

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_abyss(cd: CardDef) -> bool:
    return _is_race(cd, 'アビス')

def _is_jokers(cd: CardDef) -> bool:
    return _is_race(cd, 'ジョーカーズ')

def _is_dragon(cd: CardDef) -> bool:
    return _is_race(cd, 'ドラゴン')

def _is_demon_command(cd: CardDef) -> bool:
    return _is_race(cd, 'デーモン・コマンド')

def _is_knight(cd: CardDef) -> bool:
    return _is_race(cd, 'ナイト')

def _is_element_card(cd: CardDef) -> bool:
    return cd.card_type in _ELEMENT_TYPES

def _is_non_creature_playable(cd: CardDef, max_cost: int | None=None) -> tuple[bool, bool]:
    if cd.card_type != CardType.CREATURE:
        if max_cost is None or cd.cost <= max_cost:
            return (True, False)
        return (False, False)
    if cd.spell_side_text and cd.spell_side_cost is not None:
        if max_cost is None or cd.spell_side_cost <= max_cost:
            return (True, True)
    return (False, False)

def _lki_store(engine: 'BattleEngine') -> dict[int, dict[str, Any]]:
    store = getattr(engine.state, '_w05_lki', None)
    if store is None:
        store = {}
        setattr(engine.state, '_w05_lki', store)
    return store

def _record_lki(engine: 'BattleEngine', stack: ElementStack) -> None:
    _lki_store(engine)[stack.top_card.uid] = {'is_evolution': stack.is_evolution, 'total_cards': stack.total_cards, 'under_count': len(stack.under_cards), 'had_cost9_creature_under': any((u.card_def.card_type == CardType.CREATURE and u.card_def.cost == 9 for u in stack.under_cards)), 'turn': engine.state.global_turn}

def _get_lki(engine: 'BattleEngine', source_card: CardInstance | None) -> dict[str, Any]:
    if source_card is None:
        return {}
    return _lki_store(engine).get(source_card.uid, {})

def _was_evolution(engine: 'BattleEngine', source_stack: ElementStack | None, source_card: CardInstance | None) -> bool:
    if source_stack is not None:
        return source_stack.is_evolution
    return bool(_get_lki(engine, source_card).get('is_evolution', False))

def _targetable_opp_creatures(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', *, max_cost: int | None=None, max_power: int | None=None, less_than_power: int | None=None, blocker_only: bool=False, non_evo_only: bool=False) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if not _is_creature_stack(engine, opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if max_power is not None and engine._stack_effective_power(opp, s) > max_power:
            continue
        if less_than_power is not None and engine._stack_effective_power(opp, s) >= less_than_power:
            continue
        if blocker_only and (not engine._stack_has_blocker_for(opp, s)):
            continue
        if non_evo_only and s.is_evolution:
            continue
        out.append(s)
    return out

def _targetable_opp_elements(engine: 'BattleEngine', opp: 'PlayerZoneState', *, max_cost: int | None=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        out.append(s)
    return out

def _interactive(ctx: dict[str, Any] | None) -> bool:
    return bool((ctx or {}).get('allow_interactive', True))

def _is_evo_enter_or_became_base(source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return False
    trig = ctx.get('trigger')
    if trig == 'ON_EVOLVE' or 'evolved_stack_id' in ctx:
        ev_id = ctx.get('evolved_stack_id')
        if ev_id is not None and source_stack.instance_id != ev_id:
            return False
        if source_card is not None and source_stack.top_card.uid == source_card.uid:
            return False
        if source_card is not None and source_stack.under_cards:
            return source_stack.under_cards[0].uid == source_card.uid
        return True
    return source_stack.is_evolution

def _open_choice(engine: 'BattleEngine', decision_player_id: int, effect_id: str, choice_kind: str, source_card_name: str, prompt: str, *, candidates: list[CardInstance] | None=None, target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    c = ctx or {}
    ret_phase = c.get('return_phase') or (st.return_phase if st.phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.phase)
    ret_dp = c.get('return_decision_player')
    if ret_dp is None:
        ret_dp = st.decision_player
    cand_list = list(candidates or [])
    labels_list = list(candidate_labels or [])
    if not cand_list and labels_list:
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'mode_opt_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    engine._open_effect_choice(PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=list(candidate_labels or []), allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {})))
    return True

def _pc_ctx(pc: PendingChoice) -> dict[str, Any]:
    return {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'allow_interactive': True}

def _discard_card(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, *, by_opp_of: 'PlayerZoneState | None'=None) -> bool:
    if card not in player.hand:
        return False
    player.hand.remove(card)
    card.tapped = False
    player.graveyard.append(card)
    engine._on_cards_put_to_grave(player, [card])
    if by_opp_of is not None:
        engine._on_opp_cards_discarded(by_opp_of, player, [card])
    elif hasattr(engine, '_on_self_cards_discarded'):
        engine._on_self_cards_discarded(player, [card])
    return True

def _mill_cards(engine: 'BattleEngine', player: 'PlayerZoneState', count: int) -> list[CardInstance]:
    milled: list[CardInstance] = []
    for _ in range(max(0, count)):
        if not player.deck:
            break
        c = player.deck.pop(0)
        c.tapped = False
        player.graveyard.append(c)
        milled.append(c)
    if milled:
        engine._on_cards_put_to_grave(player, milled)
    return milled

def _add_shield_from_deck(engine: 'BattleEngine', player: 'PlayerZoneState', count: int=1, *, face_up: bool=False) -> list[CardInstance]:
    added: list[CardInstance] = []
    for _ in range(max(0, count)):
        if not player.deck:
            break
        c = player.deck.pop(0)
        c.tapped = False
        player.shields.append(c)
        if face_up:
            player.face_up_shield_uids.add(c.uid)
        added.append(c)
    return added

def _shieldize_hand_card(player: 'PlayerZoneState', card: CardInstance, *, face_up: bool=False) -> bool:
    if card not in player.hand:
        return False
    player.hand.remove(card)
    card.tapped = False
    player.shields.append(card)
    if face_up:
        player.face_up_shield_uids.add(card.uid)
    return True

def _notify_all_under_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, moved: list[CardInstance], *, dest: str='GRAVE') -> None:
    if not moved:
        return
    payload = {'moved_uids': [c.uid for c in moved], 'dest': dest, 'source_stack_id': stack.instance_id}
    for ally in list(owner.battle_zone):
        if ally.is_sealed:
            continue
        if engine._stack_has_dsl_trigger(owner, ally, 'ON_UNDER_LEAVE'):
            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=ally.top_card, source_stack_id=ally.instance_id, payload=payload)

def _put_stack_to_deck_top(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, reason: str, *, is_targeted: bool=True) -> None:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> 離れない耐性: {target.top_card.name}（{reason}無効）')
        return
    if target.top_card.card_id == 'dm25rp4_or1' and len(target_owner.deck) >= 5:
        if _abyss_love_repl_destroy(engine, target_owner, target, target):
            return
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in reversed(moved):
            c.tapped = False
            target_owner.deck.insert(0, c)
        engine.state.event_log.append(f'  -> G-NEO耐性: {target.top_card.name} は場にとどまり下のカード{len(moved)}枚が山札の上へ（{reason}）')
        _notify_all_under_leave(engine, target_owner, target, moved, dest='DECK_TOP')
        return
    t_spec = get_compiled_spec(target.top_card.card_def)
    if t_spec.star_evolution and (not t_spec.s_max_evolution) and target.under_cards:
        top = target.top_card
        new_top = target.under_cards.pop(0)
        target.top_card = new_top
        top.tapped = False
        target_owner.deck.insert(0, top)
        engine.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ山札の上へ（{reason}）')
        return
    if target in target_owner.battle_zone:
        has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE')
        _record_lki(engine, target)
        target_owner.battle_zone.remove(target)
        target_owner.cannot_leave_until.pop(target.instance_id, None)
        for c in reversed(target.all_cards()):
            c.tapped = False
            target_owner.deck.insert(0, c)
        engine.state.event_log.append(f'  -> 山札の上へ: 《{target.top_card.name}》（{reason}）')
        if has_on_leave:
            engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)

def _meteorburn_pay(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack | None, count: int=1, *, chosen_uids: list[int] | None=None) -> list[CardInstance]:
    if stack is None or len(stack.under_cards) < count:
        return []
    moved: list[CardInstance] = []
    if chosen_uids:
        for uid in chosen_uids[:count]:
            c = next((u for u in stack.under_cards if u.uid == uid), None)
            if c is not None:
                stack.under_cards.remove(c)
                c.tapped = False
                owner.graveyard.append(c)
                moved.append(c)
    while len(moved) < count and stack.under_cards:
        c = stack.under_cards.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        moved.append(c)
    if moved:
        engine._on_cards_put_to_grave(owner, moved)
        _notify_all_under_leave(engine, owner, stack, moved, dest='GRAVE')
    return moved

def _sba_zero_power(engine: 'BattleEngine', target_owner: 'PlayerZoneState') -> None:
    for s in list(target_owner.battle_zone):
        if not _is_creature_stack(engine, target_owner, s):
            continue
        if engine._stack_effective_power(target_owner, s) <= 0:
            if not engine._has_conditional_zero_power_immunity(target_owner, s):
                engine._destroy_stack(target_owner, s, ignore_opp_leave_immunity=True)

def _skip_rest_of_turn(engine: 'BattleEngine') -> None:
    st = engine.state
    st.pending_triggers.clear()
    st.pending_attacker_id = None
    st.pending_attack_target_id = None
    st.post_triggers_continuation = None
    st.event_log.append('  -> ターンの残りをとばす！')
    engine._finalize_end_turn()

def _resolve_opp_entered_stack(engine: 'BattleEngine', opp: 'PlayerZoneState', ctx: dict[str, Any] | None=None) -> ElementStack | None:
    pid = (ctx or {}).get('played_stack_id')
    if pid is not None:
        found = opp.find_stack(pid)
        if found is not None and _is_creature_stack(engine, opp, found):
            return found
    return _newest_opp_creature(engine, opp)

def _newest_opp_creature(engine: 'BattleEngine', opp: 'PlayerZoneState') -> ElementStack | None:
    cands = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn]
    if cands:
        return cands[-1]
    all_c = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
    return all_c[-1] if all_c else None

def _can_deploy_card(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance) -> bool:
    cd = card.card_def
    if cd.card_type == CardType.CREATURE:
        if not engine._can_player_play_creature(owner):
            return False
        if cd.is_pure_evolution():
            return any((not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(owner, s)) for s in owner.battle_zone))
    return True

def _card_exists_in_player_zones(owner: 'PlayerZoneState', uid: int) -> bool:
    for zone in (owner.deck, owner.hand, owner.mana_zone, owner.graveyard, owner.shields, owner.abyss_zone, getattr(owner, 'resolving_zone', ())):
        if any((c.uid == uid for c in zone)):
            return True
    for s in owner.battle_zone:
        if s.top_card.uid == uid or any((u.uid == uid for u in s.under_cards)):
            return True
    for under_list in owner.shield_under_cards.values():
        if any((u.uid == uid for u in under_list)):
            return True
    return False

def _deploy_from_zone(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str='HAND', tapped: bool=False, allow_neo_choice: bool=True, enqueue_on_play: bool=True, ctx: dict[str, Any] | None=None) -> ElementStack | None:
    cd = card.card_def
    if cd.card_type == CardType.CREATURE:
        if not engine._can_player_play_creature(owner):
            return None
        if cd.is_pure_evolution():
            evo_targets = [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(owner, s))]
            if not evo_targets:
                return None
            stack = engine._enter_battle_zone(owner, card, evo_target=evo_targets[0], tapped=tapped, from_zone=from_zone, paid_mana=False)
            if stack is not None:
                engine._finalize_deployed_creature(owner, card, stack, enqueue_on_play=enqueue_on_play)
            return stack
        if cd.is_neo_creature() and allow_neo_choice and _interactive(ctx):
            c = ctx or {}
            stack, _opened = engine._deploy_creature_with_neo_choice(owner, card, from_zone=from_zone, tapped=tapped, enqueue_on_play=enqueue_on_play, paid_mana=False, return_phase=c.get('return_phase'), return_decision_player=c.get('return_decision_player'))
            return stack
    stack = engine._enter_battle_zone(owner, card, tapped=tapped, from_zone=from_zone, paid_mana=False)
    if stack is not None:
        engine._finalize_deployed_creature(owner, card, stack, enqueue_on_play=enqueue_on_play)
    return stack
_W05_CONT_REGISTRY: dict[str, Any] = {}

def _register_w05_cont(key: str, fn: Any) -> None:
    _W05_CONT_REGISTRY[key] = fn

def _run_w05_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, extra: dict[str, Any] | None=None) -> bool:
    cont_key = pc.meta.get('cont')
    if cont_key and cont_key in _W05_CONT_REGISTRY:
        merged_meta = dict(pc.meta)
        if extra:
            merged_meta.update(extra)
        opened = bool(_W05_CONT_REGISTRY[cont_key](engine, me, opp, _pc_ctx(pc), merged_meta))
        if opened or engine.state.pending_choice is not None:
            return True
    engine._finish_effect_choice(pc)
    return True

def _w05_yes_no_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    accepted = act.get('kind') != 'PASS' and int(act.get('index', 0)) == 0
    if accepted:
        return _run_w05_cont(engine, me, opp, pc, {'accepted': True})
    on_no = pc.meta.get('cont_no')
    if on_no and on_no in _W05_CONT_REGISTRY:
        no_meta = dict(pc.meta)
        no_meta['accepted'] = False
        no_meta['do_mill'] = False
        opened = bool(_W05_CONT_REGISTRY[on_no](engine, me, opp, _pc_ctx(pc), no_meta))
        if opened or engine.state.pending_choice is not None:
            return True
    engine._finish_effect_choice(pc)
    return True

def _apply_opp_stack_op(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, op: str, reason: str, *, meta: dict[str, Any] | None=None, is_targeted: bool=True) -> None:
    m = meta or {}
    if target not in target_owner.battle_zone:
        return
    if op == 'destroy':
        if is_targeted and actor.player_id != target_owner.player_id:
            engine._notify_creature_targeted_by_opp(target_owner, target)
        engine._destroy_stack(target_owner, target)
    elif op == 'bounce':
        engine._remove_specific_opp_element(actor, target_owner, target, 'hand', reason, is_targeted=is_targeted)
    elif op == 'mana':
        engine._remove_specific_opp_element(actor, target_owner, target, 'mana', reason, is_targeted=is_targeted)
    elif op == 'deck_bottom':
        engine._remove_specific_opp_element(actor, target_owner, target, 'deck_bottom', reason, is_targeted=is_targeted)
    elif op == 'deck_top':
        _put_stack_to_deck_top(engine, actor, target_owner, target, reason, is_targeted=is_targeted)
    elif op == 'tap':
        if is_targeted and actor.player_id != target_owner.player_id:
            engine._notify_creature_targeted_by_opp(target_owner, target)
        engine._set_stack_tapped(target_owner, target, True)
        if m.get('freeze'):
            target.skip_next_untap_step = True
    elif op == 'power_mod':
        if is_targeted and actor.player_id != target_owner.player_id:
            engine._notify_creature_targeted_by_opp(target_owner, target)
        target.power_mod_turn += int(m.get('power_delta', -3000))
        _sba_zero_power(engine, target_owner)
    elif op == 'abyss_send':
        if is_targeted and actor.player_id != target_owner.player_id:
            engine._notify_creature_targeted_by_opp(target_owner, target)
        if target in target_owner.battle_zone:
            has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE')
            _record_lki(engine, target)
            target_owner.battle_zone.remove(target)
            target_owner.cannot_leave_until.pop(target.instance_id, None)
            for c in target.all_cards():
                c.tapped = False
                target_owner.abyss_zone.append(c)
            engine.state.event_log.append(f'  -> 深淵送り: 《{target.top_card.name}》を深淵ゾーンへ')
            if has_on_leave:
                engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)
    elif op == 'battle':
        if is_targeted and actor.player_id != target_owner.player_id:
            engine._notify_creature_targeted_by_opp(target_owner, target)
        own_iid = m.get('own_stack_id')
        own_stack = actor.find_stack(own_iid) if own_iid is not None else None
        if own_stack is not None and own_stack in actor.battle_zone and (target in target_owner.battle_zone):
            in_battle_flag = bool(m.get('mark_in_battle', False))
            if in_battle_flag:
                setattr(engine.state, '_w05_in_battle_ids', {own_stack.instance_id, target.instance_id})
            try:
                engine._resolve_creature_battle(actor, own_stack, target_owner, target)
            finally:
                if in_battle_flag:
                    setattr(engine.state, '_w05_in_battle_ids', set())

def _w05_pick_opp_stack_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    actor = engine.state.players[meta.get('actor_id', me.player_id)]
    target_owner = engine.state.players[meta.get('target_owner_id', opp.player_id)]
    op = str(meta.get('op', 'destroy'))
    is_targeted = bool(meta.get('is_targeted', True))
    simultaneous = bool(meta.get('simultaneous', False))
    selected_ids: list[int] = list(meta.get('selected_ids') or [])
    remaining = int(meta.get('remaining', 1))
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            iid = pc.target_instance_ids[idx]
            if iid is not None:
                if simultaneous:
                    selected_ids.append(iid)
                    remaining -= 1
                    if remaining > 0:
                        rem_targets = [s for s in target_owner.battle_zone if s.instance_id in pc.target_instance_ids and s.instance_id not in selected_ids]
                        if rem_targets:
                            meta['selected_ids'] = selected_ids
                            meta['remaining'] = remaining
                            return _open_choice(engine, pc.owner_id, 'W05_PICK_OPP_STACK', 'STACK', pc.source_card_name, f'{pc.prompt}（残り{remaining}体）', candidates=[s.top_card for s in rem_targets], target_instance_ids=[s.instance_id for s in rem_targets], allow_pass=pc.allow_pass, pass_label=pc.pass_label, ctx=_pc_ctx(pc), meta=meta)
                else:
                    target = target_owner.find_stack(iid)
                    if target is not None:
                        _apply_opp_stack_op(engine, actor, target_owner, target, op, pc.source_card_name, meta=meta, is_targeted=is_targeted)
                    remaining -= 1
                    if remaining > 0:
                        rem_targets = [s for s in target_owner.battle_zone if s.instance_id in pc.target_instance_ids and s.instance_id != iid]
                        if rem_targets:
                            meta['remaining'] = remaining
                            return _open_choice(engine, pc.owner_id, 'W05_PICK_OPP_STACK', 'STACK', pc.source_card_name, f'{pc.prompt}（残り{remaining}体）', candidates=[s.top_card for s in rem_targets], target_instance_ids=[s.instance_id for s in rem_targets], allow_pass=pc.allow_pass, pass_label=pc.pass_label, ctx=_pc_ctx(pc), meta=meta)
    if simultaneous and selected_ids:
        targets_to_hit = [target_owner.find_stack(iid) for iid in selected_ids]
        for target in targets_to_hit:
            if target is not None and target in target_owner.battle_zone:
                _apply_opp_stack_op(engine, actor, target_owner, target, op, pc.source_card_name, meta=meta, is_targeted=is_targeted)
    return _run_w05_cont(engine, actor, target_owner, pc, {'selected_ids': selected_ids})

def _w05_pick_hand_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    hand_owner = engine.state.players[meta.get('hand_owner_id', me.player_id)]
    op = str(meta.get('op', 'discard'))
    remaining = int(meta.get('remaining', 1))
    picked_uids: list[int] = list(meta.get('picked_uids') or [])
    by_opp_id = meta.get('by_opp_of_id')
    by_opp = engine.state.players[by_opp_id] if by_opp_id is not None else None
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            card = pc.candidates[idx]
            if card in hand_owner.hand:
                picked_uids.append(card.uid)
                if op == 'discard':
                    _discard_card(engine, hand_owner, card, by_opp_of=by_opp)
                elif op == 'shield_down':
                    _shieldize_hand_card(hand_owner, card, face_up=False)
                elif op == 'shield_up':
                    _shieldize_hand_card(hand_owner, card, face_up=True)
                elif op == 'deploy':
                    hand_owner.hand.remove(card)
                    _deploy_from_zone(engine, hand_owner, card, from_zone='HAND_FREE', ctx=_pc_ctx(pc))
                elif op == 'free_execute':
                    hand_owner.hand.remove(card)
                    use_sp = bool((meta.get('use_spell_map') or {}).get(str(card.uid), False))
                    _execute_free_card(engine, hand_owner, card, from_zone='HAND_FREE', cast_spell_side=use_sp)
                elif op == 'under_stack':
                    stk = hand_owner.find_stack(meta.get('stack_id'))
                    if stk is not None:
                        hand_owner.hand.remove(card)
                        card.tapped = False
                        stk.under_cards.append(card)
                remaining -= 1
                if engine.state.pending_choice is not None:
                    return True
                if remaining > 0:
                    next_cands = [c for c in pc.candidates if c in hand_owner.hand and c.uid != card.uid]
                    if next_cands:
                        if not pc.allow_pass and len(next_cands) <= remaining and (op == 'discard'):
                            for rc in list(next_cands):
                                picked_uids.append(rc.uid)
                                _discard_card(engine, hand_owner, rc, by_opp_of=by_opp)
                        else:
                            meta['remaining'] = remaining
                            meta['picked_uids'] = picked_uids
                            return _open_choice(engine, pc.owner_id, 'W05_PICK_HAND', 'CARD', pc.source_card_name, f'{pc.prompt}（残り{remaining}枚）', candidates=next_cands, allow_pass=pc.allow_pass, pass_label=pc.pass_label, ctx=_pc_ctx(pc), meta=meta)
    actor = engine.state.players[meta.get('actor_id', me.player_id)]
    other = engine.state.players[1 - actor.player_id]
    return _run_w05_cont(engine, actor, other, pc, {'picked_uids': picked_uids})

def _w05_pick_grave_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    op = str(meta.get('op', 'to_hand'))
    picked_card: CardInstance | None = None
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            card = pc.candidates[idx]
            if card in me.graveyard:
                picked_card = card
                me.graveyard.remove(card)
                card.tapped = False
                engine._on_cards_left_grave(me, [card])
                if op == 'to_hand':
                    me.hand.append(card)
                elif op == 'to_mana':
                    engine._put_to_mana(me, card, force_tapped=bool(meta.get('tapped', False)))
                elif op == 'under_stack':
                    stk = me.find_stack(meta.get('stack_id'))
                    if stk is not None:
                        stk.under_cards.append(card)
                    else:
                        me.graveyard.append(card)
                elif op == 'deploy':
                    res = _deploy_from_zone(engine, me, card, from_zone='GRAVE', ctx=_pc_ctx(pc))
                    if engine.state.pending_choice is not None:
                        return True
                    if res is None and (not _card_exists_in_player_zones(me, card.uid)):
                        me.graveyard.append(card)
    return _run_w05_cont(engine, me, opp, pc, {'picked_card': picked_card})

def _w05_pick_mana_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    op = str(meta.get('op', 'deploy'))
    picked_card: CardInstance | None = None
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            card = pc.candidates[idx]
            if card in me.mana_zone:
                picked_card = card
                me.mana_zone.remove(card)
                me.face_down_mana_uids.discard(card.uid)
                card.tapped = False
                if op == 'deploy':
                    res = _deploy_from_zone(engine, me, card, from_zone='MANA', ctx=_pc_ctx(pc))
                    if engine.state.pending_choice is not None:
                        return True
                    if res is None and (not _card_exists_in_player_zones(me, card.uid)):
                        me.mana_zone.append(card)
                elif op == 'to_hand':
                    me.hand.append(card)
                elif op == 'under_stack':
                    stk = me.find_stack(meta.get('stack_id'))
                    if stk is not None:
                        stk.under_cards.append(card)
                    else:
                        me.mana_zone.append(card)
                elif op == 'free_execute':
                    use_sp = bool((meta.get('use_spell_map') or {}).get(str(card.uid), False))
                    _execute_free_card(engine, me, card, from_zone='MANA', cast_spell_side=use_sp)
                    if engine.state.pending_choice is not None:
                        return True
    return _run_w05_cont(engine, me, opp, pc, {'picked_card': picked_card})

def _w05_pick_under_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    stk = me.find_stack(meta.get('stack_id'))
    remaining = int(meta.get('remaining', 1))
    chosen_uids: list[int] = list(meta.get('chosen_uids') or [])
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen_uids.append(pc.candidates[idx].uid)
        remaining -= 1
        if remaining > 0 and stk is not None:
            rem_under = [u for u in stk.under_cards if u.uid not in chosen_uids]
            if rem_under:
                meta['chosen_uids'] = chosen_uids
                meta['remaining'] = remaining
                return _open_choice(engine, me.player_id, 'W05_PICK_UNDER', 'CARD', pc.source_card_name, f'{pc.prompt}（残り{remaining}枚）', candidates=rem_under, allow_pass=False, ctx=_pc_ctx(pc), meta=meta)
    if stk is not None and len(chosen_uids) >= int(meta.get('required_count', 1)):
        moved = _meteorburn_pay(engine, me, stk, count=len(chosen_uids), chosen_uids=chosen_uids)
        if len(moved) >= int(meta.get('required_count', 1)):
            return _run_w05_cont(engine, me, opp, pc, {'moved_under': moved})
    engine._finish_effect_choice(pc)
    return True

def _w05_pick_shield_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    op = str(meta.get('op', 'to_hand'))
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(me.shields):
            if op == 'to_hand':
                engine._pop_shield_card(me, idx, to_hand=True, allow_st=False)
            elif op == 'self_break':
                opened = engine._execute_break_shields_by_uids(me, me, [me.shields[idx].uid], reason=pc.source_card_name or 'セルフブレイク')
                if opened and engine.state.pending_choice is not pc:
                    return True
    return _run_w05_cont(engine, me, opp, pc, {})

def _w05_pick_own_stack_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    own_iid = pc.target_instance_ids[idx] if 0 <= idx < len(pc.target_instance_ids) else None
    if own_iid is None:
        engine._finish_effect_choice(pc)
        return True
    return _run_w05_cont(engine, me, opp, pc, {'own_stack_id': own_iid})

def _w05_pick_pool_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = dict(pc.meta)
    pool = list(pc.pool)
    op = str(meta.get('op', 'to_hand'))
    rest_dest = str(meta.get('rest_dest', 'deck_bottom'))
    picked: CardInstance | None = None
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            picked = pc.candidates[idx]
            if picked in pool:
                pool.remove(picked)
            picked.tapped = False
            if op == 'to_hand':
                me.hand.append(picked)
            elif op == 'deploy':
                res = _deploy_from_zone(engine, me, picked, from_zone='DECK', ctx=_pc_ctx(pc))
                if res is None and engine.state.pending_choice is None and (not _card_exists_in_player_zones(me, picked.uid)):
                    pool.append(picked)
            elif op == 'to_mana':
                engine._put_to_mana(me, picked)
            elif op == 'to_shield':
                me.shields.append(picked)
    if rest_dest == 'deck_bottom_shuffle':
        _det_rng(engine).shuffle(pool)
        for c in pool:
            c.tapped = False
            me.deck.append(c)
    elif rest_dest == 'deck_bottom':
        for c in pool:
            c.tapped = False
            me.deck.append(c)
    elif rest_dest == 'grave':
        if pool:
            for c in pool:
                c.tapped = False
                me.graveyard.append(c)
            engine._on_cards_put_to_grave(me, pool)
    if engine.state.pending_choice is not None:
        return True
    return _run_w05_cont(engine, me, opp, pc, {'picked_card': picked, 'remaining_pool': pool})
register_choice_handler('W05_YES_NO', _w05_yes_no_handler)
register_choice_handler('W05_PICK_OPP_STACK', _w05_pick_opp_stack_handler)
register_choice_handler('W05_PICK_HAND', _w05_pick_hand_handler)
register_choice_handler('W05_PICK_GRAVE', _w05_pick_grave_handler)
register_choice_handler('W05_PICK_MANA', _w05_pick_mana_handler)
register_choice_handler('W05_PICK_UNDER', _w05_pick_under_handler)
register_choice_handler('W05_PICK_SHIELD', _w05_pick_shield_handler)
register_choice_handler('W05_PICK_OWN_STACK', _w05_pick_own_stack_handler)
register_choice_handler('W05_PICK_POOL', _w05_pick_pool_handler)
register_spec_override('dm26rp3_s001', lambda cd, sp: patch_spec(sp, star_evolution=False, s_max_evolution=True, lose_replacement=True, world_breaker=True, breakers=5, actions=()), workstream=WS)

def _s001_on_lose(engine: 'BattleEngine', loser: 'PlayerZoneState', h_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    has_bz = h_stack is not None and h_stack in loser.battle_zone
    same_in_hand = [c for c in loser.hand if c.card_def.card_id == 'dm26rp3_s001' or c.name == 'SUPREME-GUN・ザ・ジョニー']
    if has_bz and same_in_hand and (engine.state.phase not in ('INIT', 'GAME_OVER')) and (engine.state.pending_choice is None):
        return _open_choice(engine, loser.player_id, 'W05_S001_LOSE_REPL', 'MODE', 'SUPREME-GUN・ザ・ジョニー', 'S-MAX進化（敗北置換）：敗北するかわりにどちらを行いますか？', candidate_labels=[f'バトルゾーンの《{h_stack.top_card.name}》を破壊する', '手札から《SUPREME-GUN・ザ・ジョニー》を1枚捨てる'], allow_pass=False, meta={'loser_id': loser.player_id, 'stack_id': h_stack.instance_id})
    if has_bz:
        engine._destroy_stack(loser, h_stack, by_replacement=True)
        engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 《{h_stack.top_card.name}》を破壊して敗北を回避')
        return True
    if same_in_hand:
        _discard_card(engine, loser, same_in_hand[0])
        engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 手札から《{same_in_hand[0].name}》を捨てて敗北を回避')
        return True
    return False

def _s001_lose_repl_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    loser = engine.state.players[int(pc.meta.get('loser_id', me.player_id))]
    idx = int(act.get('index', 0))
    if idx == 0:
        stk = loser.find_stack(pc.meta.get('stack_id'))
        if stk is not None and stk in loser.battle_zone:
            engine._destroy_stack(loser, stk, by_replacement=True)
            engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 《{stk.top_card.name}》を破壊して敗北を回避')
    else:
        same_in_hand = [c for c in loser.hand if c.card_def.card_id == 'dm26rp3_s001' or c.name == 'SUPREME-GUN・ザ・ジョニー']
        if same_in_hand:
            _discard_card(engine, loser, same_in_hand[0])
            engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 手札から《{same_in_hand[0].name}》を捨てて敗北を回避')
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True

def _s001_opt_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('s001_opt_draw', _s001_opt_draw_cont)

def _s001_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_S001_BOTTOM', 'STACK', 'SUPREME-GUN・ザ・ジョニー', '山札の下に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
        engine._remove_specific_opp_element(owner, opp, targets[0], 'deck_bottom', 'SUPREME-GUN・ザ・ジョニー')
    if owner.deck:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'SUPREME-GUN・ザ・ジョニー', 'カードを1枚引きますか？（任意）', candidate_labels=['1枚引く', '引かない'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'cont': 's001_opt_draw'})
        engine._draw(owner, 1)
    return True

def _s001_bottom_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(iid) if iid is not None else None
        if target is not None:
            engine._remove_specific_opp_element(me, opp, target, 'deck_bottom', pc.source_card_name)
    if me.deck:
        return _open_choice(engine, me.player_id, 'W05_YES_NO', 'MODE', pc.source_card_name, 'カードを1枚引きますか？（任意）', candidate_labels=['1枚引く', '引かない'], allow_pass=True, pass_label='引かない', ctx=_pc_ctx(pc), meta={'cont': 's001_opt_draw'})
    engine._finish_effect_choice(pc)
    return True

def _s001_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.entered_global_turn != engine.state.global_turn:
        return True
    if engine.state.pending_attacker_id not in (None, source_stack.instance_id):
        return True
    opp = _opp(engine, owner)
    break_count = max(1, int(ctx.get('break_count', 1)))
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx) and (len(targets) > 1 or break_count > 1):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'SUPREME-GUN・ザ・ジョニー', 'ブレイク前に破壊する相手のクリーチャーを選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'destroy', 'remaining': break_count})
    for _ in range(break_count):
        cur = _targetable_opp_creatures(engine, owner, opp)
        if not cur:
            break
        engine._notify_creature_targeted_by_opp(opp, cur[0])
        engine._destroy_stack(opp, cur[0])
    return True

def _s001_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.shields:
        engine._break_shields(owner, owner, len(owner.shields), 'マスター・G・ブレイカー（自分のシールド全ブレイク）', attacker=source_stack, allow_choose=False)
    return True
register_replacement_hook('dm26rp3_s001', 'ON_LOSE', _s001_on_lose, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_PLAY', _s001_on_play, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_BEFORE_BREAK', _s001_on_break, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_ATTACK_END', _s001_on_attack_end, workstream=WS)
register_choice_handler('W05_S001_BOTTOM', _s001_bottom_choice)
register_choice_handler('W05_S001_LOSE_REPL', _s001_lose_repl_choice)
register_spec_override('dm26rp3_s002', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, breakers=2, j_big=1, mode_count=0, modes=(), actions=()), workstream=WS)

def _s002_jbig1_candidates(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None) -> list[ElementStack]:
    return [s for s in owner.battle_zone if s is not source_stack and (not s.is_sealed) and _is_jokers(s.top_card.card_def) and (s.top_card.card_id != 'dm26rp3_s002') and engine._stack_has_dsl_trigger(owner, s, 'ON_PLAY')]

def _s002_exec_jbig1(engine: 'BattleEngine', owner: 'PlayerZoneState', chosen: ElementStack, *, allow_interactive: bool=True, ctx: dict[str, Any] | None=None) -> bool:
    execute_triggered_effects(engine, owner.player_id, chosen.top_card.card_def, 'ON_PLAY', source_stack=chosen, source_card=chosen.top_card, allow_interactive=allow_interactive)
    if engine.state.pending_choice is not None and ctx:
        if engine.state.pending_choice.return_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            engine.state.pending_choice.return_phase = ctx.get('return_phase', 'MAIN')
        engine.state.pending_choice.return_decision_player = ctx.get('return_decision_player', owner.player_id)
    return engine.state.pending_choice is not None

def _s002_jbig1_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    chosen = me.find_stack(meta.get('own_stack_id'))
    if chosen is not None and chosen in me.battle_zone and (not chosen.is_sealed):
        return _s002_exec_jbig1(engine, me, chosen, allow_interactive=True, ctx=ctx)
    return False
_register_w05_cont('s002_jbig1', _s002_jbig1_cont)

def _s002_j_big_1(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None) -> bool:
    others = _s002_jbig1_candidates(engine, owner, source_stack)
    if not others:
        return False
    _s002_exec_jbig1(engine, owner, others[0], allow_interactive=False)
    return True

def _s002_trigger(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    hand_jokers = [c for c in owner.hand if _is_jokers(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 5)]
    jbig_cands = [s for s in owner.battle_zone if s is not source_stack and (not s.is_sealed) and _is_jokers(s.top_card.card_def) and (s.top_card.card_id != 'dm26rp3_s002') and engine._stack_has_dsl_trigger(owner, s, 'ON_PLAY')]
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_S002_MODE', 'MODE', 'ジョット・首魁・ジョラゴン', 'モードを1つ選ぶ', candidate_labels=['コスト5以下のジョーカーズを手札から1つ出す', 'Jビッグ1（他のジョーカーズの出た時能力を1つ使う）'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
    if hand_jokers:
        pick = max(hand_jokers, key=lambda c: c.card_def.cost)
        owner.hand.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='HAND_FREE')
    elif jbig_cands:
        _s002_j_big_1(engine, owner, source_stack)
    return True

def _s002_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    sid = pc.meta.get('source_stack_id')
    src = me.find_stack(sid) if sid is not None else None
    pctx = _pc_ctx(pc)
    if idx == 0:
        hand_jokers = [c for c in me.hand if _is_jokers(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 5) and _can_deploy_card(engine, me, c)]
        if len(hand_jokers) > 1:
            return _open_choice(engine, me.player_id, 'W05_PICK_HAND', 'CARD', pc.source_card_name, '手札から出すコスト5以下のジョーカーズを1つ選ぶ', candidates=hand_jokers, allow_pass=False, ctx=pctx, meta={'hand_owner_id': me.player_id, 'actor_id': me.player_id, 'op': 'deploy'})
        if len(hand_jokers) == 1:
            pick = hand_jokers[0]
            me.hand.remove(pick)
            _deploy_from_zone(engine, me, pick, from_zone='HAND_FREE', ctx=pctx)
            if engine.state.pending_choice is not None and engine.state.pending_choice is not pc:
                return True
    else:
        others = _s002_jbig1_candidates(engine, me, src)
        if len(others) > 1:
            return _open_choice(engine, me.player_id, 'W05_PICK_OWN_STACK', 'STACK', pc.source_card_name, 'Jビッグ1：出た時能力を使う他のジョーカーズを1体選ぶ', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], allow_pass=False, ctx=pctx, meta={'cont': 's002_jbig1'})
        if len(others) == 1:
            if _s002_exec_jbig1(engine, me, others[0], allow_interactive=True, ctx=pctx):
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s002', 'ON_PLAY', _s002_trigger, workstream=WS)
register_trigger_handler('dm26rp3_s002', 'ON_ATTACK', _s002_trigger, workstream=WS)
register_choice_handler('W05_S002_MODE', _s002_mode_choice)
register_spec_override('dm26rp2_s004', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _s004_mill_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        _mill_cards(engine, me, 2)
    return False
_register_w05_cont('s004_mill', _s004_mill_cont)

def _s004_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '魔V王 デスシラズ', '山札の上から2枚を墓地に置きますか？', candidate_labels=['2枚墓地に置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 's004_mill'})
        if len(owner.deck) > 2:
            _mill_cards(engine, owner, 2)
    return True

def _s004_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if len(owner.graveyard) >= 13:
        opp = _opp(engine, owner)
        for s in list(opp.battle_zone):
            if _is_creature_stack(engine, opp, s):
                engine._destroy_stack(opp, s)
    return True
register_trigger_handler('dm26rp2_s004', 'ON_TURN_START', _s004_turn_start, workstream=WS)
register_trigger_handler('dm26rp2_s004', 'ON_LEAVE', _s004_on_leave, workstream=WS)

def _rev0_exec_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    civ = Civ(int(meta['civ_int']))
    src_uid = meta['source_uid']
    source_card = next((c for c in me.hand if c.uid == src_uid), None)
    if me.shields or not me.deck or source_card is None:
        return False
    top = me.deck[0]
    cd = top.card_def
    if cd.card_type == CardType.CREATURE and bool(cd.civs & civ) and (not cd.is_pure_evolution()):
        me.deck.pop(0)
        base_stack = engine._enter_battle_zone(me, top, from_zone='DECK', paid_mana=False)
        if base_stack is not None and base_stack in me.battle_zone and (source_card in me.hand):
            me.hand.remove(source_card)
            evo_stack = engine._enter_battle_zone(me, source_card, evo_target=base_stack, from_zone='HAND_FREE', paid_mana=False)
            if evo_stack is not None:
                engine._finalize_deployed_creature(me, source_card, evo_stack, enqueue_on_play=True)
    return False
_register_w05_cont('rev0_exec', _rev0_exec_cont)

def _make_rev0_handler(civ: Civ):

    def _rev0(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if owner.shields or not owner.deck or source_card is None or (source_card not in owner.hand):
            return True
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', source_card.name, f'革命0トリガー: 《{source_card.name}》を使いますか？', candidate_labels=['革命0トリガーを使う', '使わない'], allow_pass=True, pass_label='使わない', ctx=ctx, meta={'cont': 'rev0_exec', 'civ_int': int(civ), 'source_uid': source_card.uid})
        _rev0_exec_cont(engine, owner, _opp(engine, owner), ctx, {'civ_int': int(civ), 'source_uid': source_card.uid})
        return True
    return _rev0
register_spec_override('dm26rp2_s006', lambda cd, sp: patch_spec(sp, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_s006_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '永遠の絆', 'マナゾーンに置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'mana'})
    engine._remove_specific_opp_element(owner, opp, targets[0], 'mana', '永遠の絆')
    return True
register_trigger_handler('dm26rp2_s006', 'ON_PLAY', _dm26rp2_s006_trig, workstream=WS)
register_trigger_handler('dm26rp2_s006', 'ON_ATTACK', _dm26rp2_s006_trig, workstream=WS)
register_trigger_handler('dm26rp2_s006', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.NATURE), workstream=WS)
register_spec_override('dm26rp2_001', lambda cd, sp: patch_spec(sp, guard_strike=True, blocker=True, breakers=3, soul_shift=True, actions=()), workstream=WS)

def _q9_soul_shift_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_id == 'dm26rp2_001' and (evo_target is not None):
        return max(1, cost - evo_target.top_card.card_def.cost)
    return cost

def _q9_lki_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack:
        _record_lki(engine, target)
    return False

def _q9_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is not None and (ctx.get('reason') == 'DESTROY' or ctx.get('trigger') == 'ON_DESTROY'):
        fired = getattr(engine.state, '_w05_q9_destroy_dedup', None)
        if fired is None:
            fired = set()
            setattr(engine.state, '_w05_q9_destroy_dedup', fired)
        key = (source_card.uid, engine.state.global_turn)
        if key in fired:
            fired.discard(key)
            return True
        fired.add(key)
    if source_stack is not None:
        had_c9 = any((u.card_def.card_type == CardType.CREATURE and u.card_def.cost == 9 for u in source_stack.under_cards))
    else:
        had_c9 = bool(_get_lki(engine, source_card).get('had_cost9_creature_under', False))
    if not had_c9 or not owner.deck:
        return True
    looked = [owner.deck.pop(0) for _ in range(min(9, len(owner.deck)))]
    cands = [c for c in looked if c.card_def.card_type == CardType.CREATURE and c.card_def.cost == 9 and bool(c.card_def.civs & Civ.LIGHT) and _can_deploy_card(engine, owner, c)]
    if cands:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_POOL', 'CARD', '極まる九極 Q.9', '山札の上から9枚の中から出す光のコスト9クリーチャーを選ぶ', candidates=cands, pool=looked, allow_pass=True, pass_label='出さない', ctx=ctx, meta={'op': 'deploy', 'rest_dest': 'deck_bottom_shuffle'})
        pick = cands[0]
        looked.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='DECK', ctx=ctx)
    _det_rng(engine).shuffle(looked)
    owner.deck.extend(looked)
    return True
register_static_hook('dm26rp2_001', 'COST_MOD', _q9_soul_shift_cost, workstream=WS)
register_replacement_hook('dm26rp2_001', 'ON_DESTROY', _q9_lki_destroy, workstream=WS)
register_trigger_handler('dm26rp2_001', 'ON_LEAVE', _q9_on_leave, workstream=WS)
register_trigger_handler('dm26rp2_001', 'ON_DESTROY', _q9_on_leave, workstream=WS)
register_spec_override('dm26rp2_002', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_002_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm26rp2_002', 'ON_PLAY', _dm26rp2_002_trig, workstream=WS)
register_trigger_handler('dm26rp2_002', 'ON_ATTACK', _dm26rp2_002_trig, workstream=WS)
register_trigger_handler('dm26rp2_002', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.LIGHT), workstream=WS)
register_spec_override('dm26rp2_003', lambda cd, sp: patch_spec(sp, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_003_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_003_TARGET', 'STACK', '叛逆の絆', '山札の上か下に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    engine._remove_specific_opp_element(owner, opp, targets[0], 'deck_bottom', '叛逆の絆')
    return True

def _dm26rp2_003_target_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(iid) if iid is not None else None
        if target is not None:
            _open_choice(engine, opp.player_id, 'W05_003_TOP_OR_BOT', 'MODE', pc.source_card_name, f'《{target.top_card.name}》を山札の上か下のどちらに置きますか？', candidate_labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'actor_id': me.player_id, 'target_iid': target.instance_id})
            return True
    engine._finish_effect_choice(pc)
    return True

def _dm26rp2_003_top_or_bot(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta['actor_id']]
    target = me.find_stack(pc.meta['target_iid'])
    if target is not None:
        if int(act.get('index', 0)) == 0:
            _put_stack_to_deck_top(engine, actor, me, target, pc.source_card_name)
        else:
            engine._remove_specific_opp_element(actor, me, target, 'deck_bottom', pc.source_card_name)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_003', 'ON_PLAY', _dm26rp2_003_trig, workstream=WS)
register_trigger_handler('dm26rp2_003', 'ON_ATTACK', _dm26rp2_003_trig, workstream=WS)
register_trigger_handler('dm26rp2_003', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.WATER), workstream=WS)
register_choice_handler('W05_003_TARGET', _dm26rp2_003_target_choice)
register_choice_handler('W05_003_TOP_OR_BOT', _dm26rp2_003_top_or_bot)
register_spec_override('dm26rp2_005', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_005_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s):
            s.power_mod_turn -= 4000
    _sba_zero_power(engine, opp)
    return True
register_trigger_handler('dm26rp2_005', 'ON_PLAY', _dm26rp2_005_on_play, workstream=WS)
register_trigger_handler('dm26rp2_005', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.DARKNESS), workstream=WS)
register_spec_override('dm26rp2_007', lambda cd, sp: patch_spec(sp, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_007_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_elements(engine, opp, max_cost=6)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '勇愛の絆', '破壊する相手のコスト6以下のエレメントを1つ選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'destroy'})
    engine._notify_creature_targeted_by_opp(opp, targets[0])
    engine._destroy_stack(opp, targets[0])
    return True
register_trigger_handler('dm26rp2_007', 'ON_PLAY', _dm26rp2_007_trig, workstream=WS)
register_trigger_handler('dm26rp2_007', 'ON_ATTACK', _dm26rp2_007_trig, workstream=WS)
register_trigger_handler('dm26rp2_007', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.FIRE), workstream=WS)
register_spec_override('dm26rp1_s003', lambda cd, sp: patch_spec(sp, breakers=3, actions=()), workstream=WS)

def _kiriko_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 3)
    hand_limit = len(owner.hand)
    cands = [c for c in owner.hand if _is_element_card(c.card_def) and c.card_def.cost <= hand_limit and _can_deploy_card(engine, owner, c)]
    if cands:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '偉形のX エクストリーム・キリコ', f'手札からコスト{hand_limit}以下のエレメントを1つ出してもよい', candidates=cands, allow_pass=True, pass_label='出さない', ctx=ctx, meta={'hand_owner_id': owner.player_id, 'actor_id': owner.player_id, 'op': 'deploy'})
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.hand.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='HAND_FREE', ctx=ctx)
    return True
register_trigger_handler('dm26rp1_s003', 'ON_PLAY', _kiriko_on_play, workstream=WS)
register_spec_override('dm26rp1_048', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _starman_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if owner.hand:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_STARMAN_SHIELD', 'CARD', '英王のM スターマン', '表向きまたは裏向きでシールド化する手札を1枚選んでもよい', candidates=list(owner.hand), allow_pass=True, ctx=ctx)
        _shieldize_hand_card(owner, owner.hand[-1], face_up=False)
    return True

def _starman_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            card = pc.candidates[idx]
            return _open_choice(engine, me.player_id, 'W05_STARMAN_FACE', 'MODE', pc.source_card_name, f'《{card.name}》を表向き・裏向きのどちらでシールド化しますか？', candidate_labels=['裏向きでシールド化', '表向きでシールド化'], allow_pass=False, ctx=_pc_ctx(pc), meta={'card_uid': card.uid})
    engine._finish_effect_choice(pc)
    return True

def _starman_face_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card = next((c for c in me.hand if c.uid == pc.meta.get('card_uid')), None)
    if card is not None:
        face_up = int(act.get('index', 0)) == 1
        _shieldize_hand_card(me, card, face_up=face_up)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_048', 'ON_ATTACK', _starman_trig, workstream=WS)
register_trigger_handler('dm26rp1_048', 'ON_LEAVE', _starman_trig, workstream=WS)
register_choice_handler('W05_STARMAN_SHIELD', _starman_choice)
register_choice_handler('W05_STARMAN_FACE', _starman_face_choice)
register_spec_override('dm26rp1_049', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _pegasus_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    top = owner.deck.pop(0)
    if top.card_def.card_type == CardType.CREATURE and top.card_def.cost <= 3 and _can_deploy_card(engine, owner, top):
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PEGASUS_OPT_DEPLOY', 'MODE', '獣王のB ペガサス', f'表向きにした《{top.name}》（コスト{top.card_def.cost}）を出しますか？（出さなければ山札の下へ）', candidates=[top], candidate_labels=[f'《{top.name}》を出す', '出さない（山札の下へ）'], allow_pass=True, pass_label='出さない（山札の下へ）', pool=[top], ctx=ctx)
        res = _deploy_from_zone(engine, owner, top, from_zone='DECK', ctx=ctx)
        if res is None and engine.state.pending_choice is None and (not any((s.top_card.uid == top.uid for s in owner.battle_zone))):
            top.tapped = False
            owner.deck.append(top)
    else:
        top.tapped = False
        owner.deck.append(top)
    return True

def _pegasus_opt_deploy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    top = pc.pool[0] if pc.pool else pc.candidates[0] if pc.candidates else None
    if top is not None:
        accepted = act.get('kind') != 'PASS' and int(act.get('index', 0)) == 0
        if accepted:
            res = _deploy_from_zone(engine, me, top, from_zone='DECK', ctx=_pc_ctx(pc))
            if engine.state.pending_choice is not None:
                return True
            if res is None and (not any((s.top_card.uid == top.uid for s in me.battle_zone))):
                top.tapped = False
                me.deck.append(top)
        else:
            top.tapped = False
            me.deck.append(top)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_049', 'ON_ATTACK', _pegasus_trig, workstream=WS)
register_trigger_handler('dm26rp1_049', 'ON_LEAVE', _pegasus_trig, workstream=WS)
register_choice_handler('W05_PEGASUS_OPT_DEPLOY', _pegasus_opt_deploy_choice)
register_spec_override('dm26rp1_050', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _naga_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_NAGA_TARGET', 'STACK', '蛇王のL ナーガ', '相手のクリーチャーを1体選ぶ（相手は破壊か山札の上を選ぶ）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    _put_stack_to_deck_top(engine, owner, opp, targets[0], '蛇王のL ナーガ')
    return True

def _naga_target_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(iid) if iid is not None else None
        if target is not None:
            _open_choice(engine, opp.player_id, 'W05_NAGA_DEST', 'MODE', pc.source_card_name, f'《{target.top_card.name}》を破壊するか山札の上に置きますか？', candidate_labels=['破壊する', '山札の上に置く'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'actor_id': me.player_id, 'target_iid': target.instance_id})
            return True
    engine._finish_effect_choice(pc)
    return True

def _naga_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta['actor_id']]
    target = me.find_stack(pc.meta['target_iid'])
    if target is not None:
        if int(act.get('index', 0)) == 0:
            engine._notify_creature_targeted_by_opp(me, target)
            engine._destroy_stack(me, target)
        else:
            _put_stack_to_deck_top(engine, actor, me, target, pc.source_card_name)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_050', 'ON_ATTACK', _naga_trig, workstream=WS)
register_trigger_handler('dm26rp1_050', 'ON_LEAVE', _naga_trig, workstream=WS)
register_choice_handler('W05_NAGA_TARGET', _naga_target_choice)
register_choice_handler('W05_NAGA_DEST', _naga_dest_choice)
register_spec_override('dm26rp1_051', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _death_phoenix_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('death_phoenix_draw', _death_phoenix_draw_cont)

def _death_phoenix_opp_discard_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if not opp.hand:
        if me.deck:
            engine._draw(me, 1)
        return False
    if len(opp.hand) == 1:
        _discard_card(engine, opp, opp.hand[0], by_opp_of=me)
        if me.deck:
            engine._draw(me, 1)
        return False
    return _open_choice(engine, opp.player_id, 'W05_PICK_HAND', 'CARD', '死王のK デス・フェニックス', '捨てる自分の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'hand_owner_id': opp.player_id, 'actor_id': me.player_id, 'by_opp_of_id': me.player_id, 'op': 'discard', 'cont': 'death_phoenix_draw'})
_register_w05_cont('death_phoenix_opp', _death_phoenix_opp_discard_cont)

def _death_phoenix_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if _interactive(ctx):
        if len(owner.hand) > 1:
            return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '死王のK デス・フェニックス', '捨てる自分の手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'hand_owner_id': owner.player_id, 'actor_id': owner.player_id, 'op': 'discard', 'cont': 'death_phoenix_opp'})
        if len(owner.hand) == 1:
            _discard_card(engine, owner, owner.hand[0])
        if len(opp.hand) > 1:
            return _death_phoenix_opp_discard_cont(engine, owner, opp, ctx, {})
        if len(opp.hand) == 1:
            _discard_card(engine, opp, opp.hand[0], by_opp_of=owner)
        if owner.deck:
            engine._draw(owner, 1)
        return True
    if owner.hand:
        _discard_card(engine, owner, owner.hand[-1])
    if opp.hand:
        _discard_card(engine, opp, opp.hand[-1], by_opp_of=owner)
    if owner.deck:
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm26rp1_051', 'ON_ATTACK', _death_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_051', 'ON_LEAVE', _death_phoenix_trig, workstream=WS)
register_spec_override('dm26rp1_052', lambda cd, sp: patch_spec(sp, breakers=3, actions=()), workstream=WS)

def _soul_phoenix_opp_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    own_iid = meta.get('own_stack_id')
    own_stack = me.find_stack(own_iid) if own_iid is not None else None
    opp_c = _targetable_opp_creatures(engine, me, opp)
    if own_stack is None or not opp_c:
        return False
    if len(opp_c) == 1:
        _apply_opp_stack_op(engine, me, opp, opp_c[0], 'battle', '魂王のE ソウル・フェニックス', meta={'own_stack_id': own_iid})
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_OPP_STACK', 'STACK', '魂王のE ソウル・フェニックス', 'バトルさせる相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in opp_c], target_instance_ids=[s.instance_id for s in opp_c], allow_pass=False, ctx=ctx, meta={'actor_id': me.player_id, 'target_owner_id': opp.player_id, 'op': 'battle', 'own_stack_id': own_iid})
_register_w05_cont('soul_phoenix_opp', _soul_phoenix_opp_cont)

def _soul_phoenix_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_c = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    opp_c = _targetable_opp_creatures(engine, owner, opp)
    if not my_c or not opp_c:
        return True
    if _interactive(ctx) and (len(my_c) > 1 or len(opp_c) > 1):
        if len(my_c) > 1:
            return _open_choice(engine, owner.player_id, 'W05_PICK_OWN_STACK', 'STACK', '魂王のE ソウル・フェニックス', 'バトルさせる自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in my_c], target_instance_ids=[s.instance_id for s in my_c], allow_pass=False, ctx=ctx, meta={'cont': 'soul_phoenix_opp'})
        return _soul_phoenix_opp_cont(engine, owner, opp, ctx, {'own_stack_id': my_c[0].instance_id})
    best_my = max(my_c, key=lambda s: engine._stack_effective_power(owner, s))
    weak_opp = min(opp_c, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, weak_opp)
    engine._resolve_creature_battle(owner, best_my, opp, weak_opp)
    return True
register_trigger_handler('dm26rp1_052', 'ON_ATTACK', _soul_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_052', 'ON_LEAVE', _soul_phoenix_trig, workstream=WS)
register_spec_override('dm25rp4_or1', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _abyss_love_s_neo_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.is_evolution:
        return True
    grave_abyss = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and _is_abyss(c.card_def)]
    if not grave_abyss:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', 'アビスラブ=ジャシン帝', 'S-NEO進化(墓地): 墓地のアビス・クリーチャー1体を下に重ねてもよい', candidates=grave_abyss, allow_pass=True, pass_label='墓地から進化元を置かない', ctx=ctx, meta={'op': 'under_stack', 'stack_id': source_stack.instance_id})
    pick = grave_abyss[-1]
    owner.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(owner, [pick])
    source_stack.under_cards.append(pick)
    return True

def _abyss_love_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'アビスラブ=ジャシン帝', '深淵送りにする相手のクリーチャーを1体まで選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, pass_label='選ばない', ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'abyss_send'})
    t = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
    _apply_opp_stack_op(engine, owner, opp, t, 'abyss_send', 'アビスラブ=ジャシン帝')
    return True

def _abyss_love_repl_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack and len(owner.deck) > 5:
        _mill_cards(engine, owner, 5)
        engine.state.event_log.append('  -> アビスラブ=ジャシン帝置換: 山札上5枚を墓地に置き場にとどまる')
        return True
    return False
register_trigger_handler('dm25rp4_or1', 'ON_PLAY', _abyss_love_s_neo_play, workstream=WS)
register_trigger_handler('dm25rp4_or1', 'ON_ATTACK', _abyss_love_attack, workstream=WS)
register_replacement_hook('dm25rp4_or1', 'ON_DESTROY', _abyss_love_repl_destroy, workstream=WS)
register_replacement_hook('dm25rp4_or1', 'ON_LEAVE', _abyss_love_repl_destroy, workstream=WS)
register_spec_override('dm25rp4_s02', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, breakers=3, unblockable=True, actions=()), workstream=WS)

def _daigagan_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    st = engine.state
    total_left = st.players[0].shields_broken_this_turn + st.players[1].shields_broken_this_turn
    shield_left_this_turn = st.shield_left_global_turn == st.global_turn or total_left >= 1
    if not shield_left_this_turn:
        return True
    engine._draw(owner, 1)
    if total_left >= 3:
        cands: list[CardInstance] = []
        use_spell_map: dict[str, bool] = {}
        for c in owner.hand:
            cd = c.card_def
            if cd.cost <= 6:
                cands.append(c)
                use_spell_map[str(c.uid)] = False
            elif cd.spell_side_text and cd.spell_side_cost is not None and (cd.spell_side_cost <= 6):
                cands.append(c)
                use_spell_map[str(c.uid)] = True
        if cands:
            if _interactive(ctx):
                return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '～大邪眼は称えすぎる～', 'コスト6以下のカードを3枚までタダで実行してもよい', candidates=cands, allow_pass=True, pass_label='これ以上実行しない', ctx=ctx, meta={'hand_owner_id': owner.player_id, 'actor_id': owner.player_id, 'op': 'free_execute', 'remaining': 3, 'use_spell_map': use_spell_map})
            for _ in range(3):
                rem = [c for c in cands if c in owner.hand]
                if not rem:
                    break
                pick = max(rem, key=lambda c: c.card_def.cost)
                owner.hand.remove(pick)
                _execute_free_card(engine, owner, pick, from_zone='HAND_FREE', cast_spell_side=use_spell_map.get(str(pick.uid), False))
    return True
register_trigger_handler('dm25rp4_s02', 'ON_TURN_END', _daigagan_eot, workstream=WS)
register_trigger_handler('dm25rp4_s02', 'ON_OPP_TURN_END', _daigagan_eot, workstream=WS)
register_spec_override('dm25rp4_s06', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, grant_shield_st=True, actions=()), workstream=WS)

def _kakusei_is_grant_st(cd: CardDef) -> tuple[bool, bool, bool]:
    sp = get_compiled_spec(cd)
    native = bool(sp.shield_trigger)
    can_main = native or (cd.card_type == CardType.SPELL and cd.cost <= 9) or (_is_knight(cd) and cd.cost <= 9)
    can_spell = bool(cd.card_type != CardType.SPELL and cd.spell_side_text and (cd.spell_side_cost is not None) and (cd.spell_side_cost <= 9))
    return (can_main, can_spell, native)

def _kakusei_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    if not owner.shields:
        return True
    if _interactive(ctx):
        labels = [f"シールド#{i + 1}（{('表' if sh.uid in owner.face_up_shield_uids else '裏')}）をブレイク" for i, sh in enumerate(owner.shields)]
        return _open_choice(engine, owner.player_id, 'W05_KAKUSEI_SELF_BREAK', 'CARD', '～そして覚醒へ…～', '自分のシールドを1つブレイクしてもよい', candidates=list(owner.shields), candidate_labels=labels, allow_pass=True, pass_label='ブレイクしない', ctx=ctx)
    sh = owner.shields[-1]
    engine._execute_break_shields_by_uids(owner, owner, [sh.uid], reason='～そして覚醒へ…～')
    if sh in owner.hand and engine.state.pending_choice is None:
        can_main, can_spell, native = _kakusei_is_grant_st(sh.card_def)
        if (can_main or can_spell) and (not native):
            owner.hand.remove(sh)
            use_spell = not can_main and can_spell
            _execute_free_card(engine, owner, sh, from_zone='SHIELD', cast_spell_side=use_spell)
    return True

def _kakusei_self_break_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(me.shields):
        sh = me.shields[idx]
        engine._execute_break_shields_by_uids(me, me, [sh.uid], reason='～そして覚醒へ…～')
        if engine.state.pending_choice is not None and engine.state.pending_choice is not pc:
            return True
        if sh in me.hand:
            can_main, can_spell, native = _kakusei_is_grant_st(sh.card_def)
            if (can_main or can_spell) and (not native):
                labels: list[str] = []
                modes: list[str] = []
                if can_main:
                    labels.append(f'[S・トリガー] 《{sh.name}》を使う')
                    modes.append('main')
                if can_spell:
                    sp_name = sh.card_def.spell_side_name or sh.name
                    labels.append(f'[S・トリガー] 呪文側《{sp_name}》を唱える')
                    modes.append('spell')
                return _open_choice(engine, me.player_id, 'W05_KAKUSEI_USE_ST', 'MODE', pc.source_card_name, f'ブレイクした《{sh.name}》のS・トリガーを使いますか？', candidate_labels=labels, allow_pass=True, pass_label='使わず手札に加える', ctx=_pc_ctx(pc), meta={'card_uid': sh.uid, 'modes': modes})
    engine._finish_effect_choice(pc)
    return True

def _kakusei_use_st_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        modes = list(pc.meta.get('modes') or [])
        card = next((c for c in me.hand if c.uid == pc.meta.get('card_uid')), None)
        if card is not None and 0 <= idx < len(modes):
            me.hand.remove(card)
            _execute_free_card(engine, me, card, from_zone='SHIELD', cast_spell_side=modes[idx] == 'spell')
            if engine.state.pending_choice is not None:
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_s06', 'ON_PLAY', _kakusei_trig, workstream=WS)
register_trigger_handler('dm25rp4_s06', 'ON_ATTACK', _kakusei_trig, workstream=WS)
register_choice_handler('W05_KAKUSEI_SELF_BREAK', _kakusei_self_break_choice)
register_choice_handler('W05_KAKUSEI_USE_ST', _kakusei_use_st_choice)
register_spec_override('dm25rp4_s10', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, powered_breaker=True, power_bonus_per_under_card=2000, actions=()), workstream=WS)

def _elvlid_eligible(engine: 'BattleEngine', owner: 'PlayerZoneState', pool: list[CardInstance], tried_uids: set[int]) -> list[CardInstance]:
    return [c for c in pool if c.uid not in tried_uids and _is_demon_command(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 8) and _can_deploy_card(engine, owner, c)]

def _elvlid_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = len(source_stack.under_cards) if source_stack is not None else 0
    if n <= 0 or not owner.deck:
        return True
    revealed = [owner.deck.pop(0) for _ in range(min(n, len(owner.deck)))]
    if _interactive(ctx):
        eligible = _elvlid_eligible(engine, owner, revealed, set())
        if eligible:
            return _open_choice(engine, owner.player_id, 'W05_ELVLID_DEPLOY', 'CARD', '喜蛇の虚 エルヴリド', '表向きにしたカードから出すコスト8以下のデーモン・コマンドを選ぶ（好きな数）', candidates=eligible, allow_pass=True, pass_label='これ以上出さない（残りを墓地へ）', pool=revealed, ctx=ctx, meta={'tried_uids': []})
    to_grave: list[CardInstance] = []
    for c in revealed:
        if _is_demon_command(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 8) and _can_deploy_card(engine, owner, c):
            res = _deploy_from_zone(engine, owner, c, from_zone='DECK', allow_neo_choice=False, ctx=ctx)
            if res is None and (not any((s.top_card.uid == c.uid for s in owner.battle_zone))):
                c.tapped = False
                owner.graveyard.append(c)
                to_grave.append(c)
        else:
            c.tapped = False
            owner.graveyard.append(c)
            to_grave.append(c)
    if to_grave:
        engine._on_cards_put_to_grave(owner, to_grave)
    return True

def _elvlid_deploy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    tried_uids = set(pc.meta.get('tried_uids', []))
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            picked = pc.candidates[idx]
            tried_uids.add(picked.uid)
            pool = [c for c in pool if c.uid != picked.uid]
            res = _deploy_from_zone(engine, me, picked, from_zone='DECK', allow_neo_choice=False, ctx=_pc_ctx(pc))
            if res is None and (not any((s.top_card.uid == picked.uid for s in me.battle_zone))):
                pool.append(picked)
        next_cands = _elvlid_eligible(engine, me, pool, tried_uids)
        if next_cands:
            return _open_choice(engine, me.player_id, 'W05_ELVLID_DEPLOY', 'CARD', pc.source_card_name, '表向きにしたカードからさらに出すコスト8以下のデーモン・コマンドを選ぶ（好きな数）', candidates=next_cands, allow_pass=True, pass_label='これ以上出さない（残りを墓地へ）', pool=pool, ctx=_pc_ctx(pc), meta={'tried_uids': list(tried_uids)})
    if pool:
        for c in pool:
            c.tapped = False
            me.graveyard.append(c)
        engine._on_cards_put_to_grave(me, pool)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_s10', 'ON_ATTACK', _elvlid_attack, workstream=WS)
register_choice_handler('W05_ELVLID_DEPLOY', _elvlid_deploy_choice)
register_spec_override('dm25rp4_017', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _dokuras_mill_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        _mill_cards(engine, me, 3)
    return False
_register_w05_cont('dokuras_mill', _dokuras_mill_cont)

def _dokuras_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'ドクラス＝ドウダクラス', '山札の上から3枚を墓地に置きますか？', candidate_labels=['3枚墓地に置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 'dokuras_mill'})
        if len(owner.deck) > 3:
            _mill_cards(engine, owner, 3)
    return True

def _dokuras_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    cands = [c for c in owner.graveyard if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
    if cands:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', 'ドクラス＝ドウダクラス', '墓地からこのクリーチャーの下に置くクリーチャーまたはタマシードを1枚選んでもよい', candidates=cands, allow_pass=True, pass_label='置かない', ctx=ctx, meta={'op': 'under_stack', 'stack_id': source_stack.instance_id})
        pick = cands[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        engine._on_cards_left_grave(owner, [pick])
        source_stack.under_cards.append(pick)
    return True
register_trigger_handler('dm25rp4_017', 'ON_PLAY', _dokuras_play, workstream=WS)
register_trigger_handler('dm25rp4_017', 'ON_ATTACK', _dokuras_attack, workstream=WS)
register_spec_override('dm25rp4_022', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, power_mod_dynamic='', actions=()), workstream=WS)

def _zinrai_battle_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is not h_stack:
        return 0
    st = engine.state
    in_battle = st.pending_attacker_id == h_stack.instance_id and st.pending_attack_target_id is not None or st.pending_attack_target_id == h_stack.instance_id or h_stack.instance_id in getattr(st, '_w05_in_battle_ids', set())
    return 2000 * h_stack.total_cards if in_battle else 0

def _zinrai_evo_battle(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'ZINRAI-灰俺守810', 'バトルさせる相手のクリーチャーを1体選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, pass_label='バトルしない', ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'battle', 'own_stack_id': source_stack.instance_id, 'mark_in_battle': True})
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        _apply_opp_stack_op(engine, owner, opp, victim, 'battle', 'ZINRAI-灰俺守810', meta={'own_stack_id': source_stack.instance_id, 'mark_in_battle': True})
    return True
register_static_hook('dm25rp4_022', 'POWER_MOD', _zinrai_battle_power, workstream=WS)
register_trigger_handler('dm25rp4_022', 'ON_PLAY', _zinrai_evo_battle, workstream=WS)
register_trigger_handler('dm25rp4_022', 'ON_EVOLVE', _zinrai_evo_battle, workstream=WS)
register_spec_override('dm25rp4_029', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, g_zero_cond='NON_CREATURE_2'), workstream=WS)

def _nibo_gzero_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if h_stack is None and card.card_id == 'dm25rp4_029':
        non_creatures = player.spells_cast_this_turn + int(getattr(player, 'non_creatures_played_this_turn', 0))
        if non_creatures >= 2:
            return (0, Civ.NONE)
    return cost
register_static_hook('dm25rp4_029', 'COST_MOD', _nibo_gzero_cost, workstream=WS)
register_spec_override('dm25rp4_033', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, actions=()), workstream=WS)

def _aqua_knight_recover_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    moved_uids = meta.get('moved_uids') or []
    recovered: list[CardInstance] = []
    if moved_uids:
        for uid in moved_uids:
            found = next((c for c in me.graveyard if c.uid == uid), None)
            if found is not None:
                me.graveyard.remove(found)
                found.tapped = False
                me.hand.append(found)
                recovered.append(found)
    elif me.graveyard:
        c = me.graveyard.pop()
        c.tapped = False
        me.hand.append(c)
        recovered.append(c)
    if recovered:
        engine._on_cards_left_grave(me, recovered)
    return False
_register_w05_cont('aqua_knight_recover', _aqua_knight_recover_cont)

def _aqua_knight_under_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('dest', 'GRAVE') != 'GRAVE':
        return True
    moved_uids = list(ctx.get('moved_uids') or [])
    if moved_uids and (not any((c.uid in moved_uids for c in owner.graveyard))):
        return True
    if not owner.graveyard:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '～アクア・ナイトの不死身な根性～', 'クリーチャーの下から墓地に置かれたカードを手札に戻しますか？', candidate_labels=['手札に戻す', '戻さない'], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'cont': 'aqua_knight_recover', 'moved_uids': moved_uids})
    _aqua_knight_recover_cont(engine, owner, _opp(engine, owner), ctx, {'moved_uids': moved_uids})
    return True
register_trigger_handler('dm25rp4_033', 'ON_UNDER_LEAVE', _aqua_knight_under_leave, workstream=WS)
register_spec_override('dm25rp4_034', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _madan_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = source_stack.total_cards if source_stack is not None else 1
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '～魔弾の発射、準備よし～', f'手札に戻す相手のクリーチャーを選ぶ（{min(n, len(targets))}体）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'bounce', 'remaining': min(n, len(targets)), 'simultaneous': True})
    chosen = targets[:n]
    for t in chosen:
        if t in opp.battle_zone:
            engine._remove_specific_opp_element(owner, opp, t, 'hand', '～魔弾の発射、準備よし～')
    return True
register_trigger_handler('dm25rp4_034', 'ON_PLAY', _madan_on_play, workstream=WS)
register_spec_override('dm25rp4_037', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _shinbary_evo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    opp_creatures = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
    if not opp_creatures:
        return True
    if _interactive(ctx) and len(opp_creatures) > 1:
        return _open_choice(engine, opp.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'シンバリー＝パーニー', '破壊する自身のクリーチャーを1体選ぶ', candidates=[s.top_card for s in opp_creatures], target_instance_ids=[s.instance_id for s in opp_creatures], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'destroy', 'is_targeted': False})
    victim = min(opp_creatures, key=lambda s: engine._stack_effective_power(opp, s))
    engine._destroy_stack(opp, victim)
    return True
register_trigger_handler('dm25rp4_037', 'ON_PLAY', _shinbary_evo_trig, workstream=WS)
register_trigger_handler('dm25rp4_037', 'ON_EVOLVE', _shinbary_evo_trig, workstream=WS)
register_spec_override('dm25rp4_038', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _zojosso_untap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.is_evolution:
        return True
    if not owner.hand:
        return True
    if _interactive(ctx) and len(owner.hand) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', 'ゾー＝ジョッソ', '捨てる手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'hand_owner_id': owner.player_id, 'actor_id': owner.player_id, 'op': 'discard'})
    _discard_card(engine, owner, owner.hand[-1])
    return True
register_trigger_handler('dm25rp4_038', 'ON_UNTAP', _zojosso_untap, workstream=WS)
register_spec_override('dm25rp4_041', lambda cd, sp: patch_spec(sp, neo_evolution=True, speed_attacker=True, actions=()), workstream=WS)

def _dimensionake_exec_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    cards = list(me.hand)
    discarded = 0
    for c in cards:
        if _discard_card(engine, me, c):
            discarded += 1
    if discarded > 0:
        engine._draw(me, discarded + 1)
    return False
_register_w05_cont('dimensionake_exec', _dimensionake_exec_cont)

def _dimensionake_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '魔誕邪脚ディメンジョネーク', f'手札{len(owner.hand)}枚をすべて捨てて{len(owner.hand) + 1}枚引きますか？', candidate_labels=[f'すべて捨てて{len(owner.hand) + 1}枚引く', '捨てない'], allow_pass=True, pass_label='捨てない', ctx=ctx, meta={'cont': 'dimensionake_exec'})
    _dimensionake_exec_cont(engine, owner, _opp(engine, owner), ctx, {})
    return True
register_trigger_handler('dm25rp4_041', 'ON_PLAY', _dimensionake_on_play, workstream=WS)
register_spec_override('dm25rp4_045', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, evolve_any_civ=True), workstream=WS)
register_card_meta('dm25rp4_045', WS, 'G-NEO進化 + 自軍クリーチャー全文明進化元化')
register_spec_override('dm25rp4_049', lambda cd, sp: patch_spec(sp, neo_evolution=True, alt_summon_cost=2, actions=()), workstream=WS)

def _make_alt_cost_2_hook(card_id: str, required_civs: Civ):

    def _hook(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
        if h_stack is None and card.card_id == card_id and (player.mana_civs() & required_civs == required_civs):
            opp = engine.state.players[1 - player.player_id]
            opp_tax = sum((int(get_compiled_spec(os.top_card.card_def).opp_cost_tax or 0) for os in opp.battle_zone if not os.is_sealed))
            return (min(cost, 2 + opp_tax), Civ.NONE)
        return cost
    return _hook

def _hakai_rensa_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_static_hook('dm25rp4_049', 'COST_MOD', _make_alt_cost_2_hook('dm25rp4_049', Civ.LIGHT | Civ.WATER | Civ.DARKNESS), workstream=WS)
register_trigger_handler('dm25rp4_049', 'ON_PLAY', _hakai_rensa_play, workstream=WS)
register_spec_override('dm25rp4_052', lambda cd, sp: patch_spec(sp, neo_evolution=True, alt_summon_cost=2, actions=()), workstream=WS)

def _tracey_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 1)
    cands = [c for c in owner.graveyard if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
    if cands:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', 'トレース＝トレーシー', '墓地から手札に戻すクリーチャーまたはタマシードを1枚選んでもよい', candidates=cands, allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'op': 'to_hand'})
        pick = cands[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        engine._on_cards_left_grave(owner, [pick])
        owner.hand.append(pick)
    return True
register_static_hook('dm25rp4_052', 'COST_MOD', _make_alt_cost_2_hook('dm25rp4_052', Civ.WATER | Civ.DARKNESS | Civ.FIRE), workstream=WS)
register_trigger_handler('dm25rp4_052', 'ON_PLAY', _tracey_play, workstream=WS)
register_spec_override('dm25rp4_053', lambda cd, sp: patch_spec(sp, neo_evolution=True, alt_summon_cost=2, actions=()), workstream=WS)

def _shinrotti_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    revealed = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    creatures = [c for c in revealed if c.card_def.card_type == CardType.CREATURE]
    if creatures:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_POOL', 'CARD', '哀蛇の虚 シンロッチ', '表向きにしたカードから手札に加えるクリーチャーを1体選んでもよい（残りは墓地へ）', candidates=creatures, pool=revealed, allow_pass=True, pass_label='加えずすべて墓地へ', ctx=ctx, meta={'op': 'to_hand', 'rest_dest': 'grave'})
        pick = max(creatures, key=lambda c: c.card_def.cost)
        revealed.remove(pick)
        pick.tapped = False
        owner.hand.append(pick)
    if revealed:
        for c in revealed:
            c.tapped = False
            owner.graveyard.append(c)
        engine._on_cards_put_to_grave(owner, revealed)
    return True
register_static_hook('dm25rp4_053', 'COST_MOD', _make_alt_cost_2_hook('dm25rp4_053', Civ.DARKNESS | Civ.FIRE | Civ.NATURE), workstream=WS)
register_trigger_handler('dm25rp4_053', 'ON_ATTACK', _shinrotti_attack, workstream=WS)
register_spec_override('dm25rp4_064', lambda cd, sp: patch_spec(sp, neo_evolution=True, slayer=True, actions=()), workstream=WS)

def _gallop_lki_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack:
        _record_lki(engine, target)
    return False

def _gallop_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _was_evolution(engine, source_stack, source_card):
        return True
    if source_card is not None and source_card in owner.graveyard:
        owner.graveyard.remove(source_card)
        engine._on_cards_left_grave(owner, [source_card])
        res = _deploy_from_zone(engine, owner, source_card, from_zone='GRAVE', tapped=False, ctx=ctx)
        if res is None and engine.state.pending_choice is None and (not any((s.top_card.uid == source_card.uid for s in owner.battle_zone))):
            owner.graveyard.append(source_card)
    return True
register_replacement_hook('dm25rp4_064', 'ON_DESTROY', _gallop_lki_destroy, workstream=WS)
register_trigger_handler('dm25rp4_064', 'ON_DESTROY', _gallop_on_destroy, workstream=WS)
register_spec_override('dm25rp4_074', lambda cd, sp: patch_spec(sp, neo_evolution=True, mach_fighter=True, breakers=1, actions=()), workstream=WS)

def _kirin28_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    return 4000 if target is h_stack and h_stack.is_evolution else 0

def _kirin28_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack:
        eff_base = max(1, base)
        if h_stack.is_evolution:
            eff_pw = engine._stack_effective_power(owner, target)
            return max(eff_base, 1 + max(0, eff_pw) // 6000)
        return eff_base
    return base
register_static_hook('dm25rp4_074', 'POWER_MOD', _kirin28_power, workstream=WS)
register_static_hook('dm25rp4_074', 'BREAKERS_MOD', _kirin28_breakers, workstream=WS)
register_spec_override('dm25rp3_or1', lambda cd, sp: patch_spec(sp, neo_evolution=True, world_breaker=False, breakers=1, actions=()), workstream=WS)

def _arc_leave_immune(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    return target is h_stack and len(h_stack.under_cards) <= 6

def _arc_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack:
        eff_base = max(1, base)
        if h_stack.extra_breakers_until_turn == engine.state.global_turn:
            return max(eff_base, h_stack.extra_breakers_value)
        return eff_base
    return base

def _arc_tuck_top_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    sid = meta.get('stack_id')
    stk = me.find_stack(sid) if sid is not None else None
    if stk is not None and me.deck:
        c = me.deck.pop(0)
        c.tapped = False
        stk.under_cards.append(c)
    return False

def _arc_return_under_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    sid = meta.get('stack_id')
    stk = me.find_stack(sid) if sid is not None else None
    if stk is None or len(stk.under_cards) < 7:
        return False
    returned = list(stk.under_cards)
    stk.under_cards.clear()
    for c in returned:
        c.tapped = False
        me.hand.append(c)
    stk.extra_breakers_until_turn = engine.state.global_turn
    stk.extra_breakers_value = 99
    cands = [c for c in me.hand if c.card_def.cost <= 9 or (c.card_def.spell_side_cost is not None and c.card_def.spell_side_cost <= 9)]
    if cands:
        return _open_choice(engine, me.player_id, 'W05_PICK_HAND', 'CARD', 'ARC REALITY COMPLEX', '手札からコスト9以下のカードを1枚タダで実行してもよい', candidates=cands, allow_pass=True, pass_label='実行しない', ctx=ctx, meta={'hand_owner_id': me.player_id, 'actor_id': me.player_id, 'op': 'free_execute'})
    return False
_register_w05_cont('arc_tuck_top', _arc_tuck_top_cont)
_register_w05_cont('arc_return_under', _arc_return_under_cont)

def _arc_tuck_top(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and owner.deck:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'ARC REALITY COMPLEX', '自分の山札の上から1枚をこのクリーチャーの下に置きますか？（任意）', candidate_labels=['下に置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 'arc_tuck_top', 'stack_id': source_stack.instance_id})
        c = owner.deck.pop(0)
        c.tapped = False
        source_stack.under_cards.append(c)
    return True

def _arc_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or len(source_stack.under_cards) < 7:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'ARC REALITY COMPLEX', '下にあるカードをすべて手札に戻し、ワールド・ブレイカーを得ますか？（任意）', candidate_labels=['すべて手札に戻す', '戻さない'], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'cont': 'arc_return_under', 'stack_id': source_stack.instance_id})
    returned = list(source_stack.under_cards)
    source_stack.under_cards.clear()
    for c in returned:
        c.tapped = False
        owner.hand.append(c)
    source_stack.extra_breakers_until_turn = engine.state.global_turn
    source_stack.extra_breakers_value = 99
    cands = [c for c in owner.hand if c.card_def.cost <= 9]
    if cands:
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.hand.remove(pick)
        _execute_free_card(engine, owner, pick, from_zone='HAND_FREE')
    return True
register_static_hook('dm25rp3_or1', 'LEAVE_IMMUNE', _arc_leave_immune, workstream=WS)
register_static_hook('dm25rp3_or1', 'ZERO_POWER_IMMUNE', _arc_leave_immune, workstream=WS)

def _arc_can_battle(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool | None:
    if target is holder_stack and len(holder_stack.under_cards) <= 6:
        return False
    return None
register_static_hook('dm25rp3_or1', 'BREAKERS_MOD', _arc_breakers, workstream=WS)
register_static_hook('dm25rp3_or1', 'CAN_BATTLE', _arc_can_battle, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_TURN_START', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_SELF_DISCARD', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_OPP_DISCARD', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_ATTACK', _arc_attack, workstream=WS)
register_spec_override('dm25rp3_s07', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, powered_breaker=True, unblockable=False, actions=()), workstream=WS)

def _drache_bande_buff(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack | None) -> None:
    if stack is not None:
        stack.power_mod_turn += 3000
        stack.granted_unblockable_until_turn = engine.state.global_turn

def _drache_bande_unblockable(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if engine.state.turn_player == h_owner.player_id and owner.player_id != h_owner.player_id and (engine.state.pending_attacker_id == h_stack.instance_id) and (getattr(h_stack, 'granted_unblockable_until_turn', -1) >= engine.state.global_turn):
        return False
    return None

def _drache_bande_attack_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        entries = list(pc.meta.get('entries') or [])
        if 0 <= idx < len(entries):
            zone, uid, use_sp = entries[idx]
            src_list = me.hand if zone == 'HAND' else me.mana_zone
            pick = next((c for c in src_list if c.uid == uid), None)
            if pick is not None:
                src_list.remove(pick)
                if zone == 'MANA':
                    me.face_down_mana_uids.discard(pick.uid)
                _execute_free_card(engine, me, pick, from_zone=zone, cast_spell_side=bool(use_sp))
                stk = me.find_stack(pc.meta.get('stack_id'))
                if bool(use_sp) or pick.card_def.card_type == CardType.SPELL:
                    _drache_bande_buff(engine, me, stk)
                if engine.state.pending_choice is not None:
                    return True
    engine._finish_effect_choice(pc)
    return True

def _drache_bande_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    pool: list[tuple[str, CardInstance, bool]] = []
    for c in owner.hand:
        ok, use_sp = _is_non_creature_playable(c.card_def, max_cost=4)
        if ok:
            pool.append(('HAND', c, use_sp))
    for c in owner.mana_zone:
        ok, use_sp = _is_non_creature_playable(c.card_def, max_cost=4)
        if ok:
            pool.append(('MANA', c, use_sp))
    if pool:
        if _interactive(ctx):
            labels = [f"[{('手札' if z == 'HAND' else 'マナ')}] {(c.card_def.spell_side_name if sp else c.name)}" for z, c, sp in pool]
            return _open_choice(engine, owner.player_id, 'W05_DRACHE_BANDE_PLAY', 'CARD', '俳句爵 Drache der’Bande', '手札またはマナゾーンからコスト4以下のクリーチャー以外のカードを1枚実行してもよい', candidates=[c for _, c, _ in pool], candidate_labels=labels, allow_pass=True, pass_label='実行しない', ctx=ctx, meta={'entries': [(z, c.uid, sp) for z, c, sp in pool], 'stack_id': source_stack.instance_id if source_stack is not None else None})
        zone, pick, use_sp = max(pool, key=lambda t: (t[1].card_def.spell_side_cost if t[2] else t[1].card_def.cost) or 0)
        if zone == 'HAND' and pick in owner.hand:
            owner.hand.remove(pick)
        elif zone == 'MANA' and pick in owner.mana_zone:
            owner.mana_zone.remove(pick)
            owner.face_down_mana_uids.discard(pick.uid)
        _execute_free_card(engine, owner, pick, from_zone=zone, cast_spell_side=use_sp)
        if bool(use_sp) or pick.card_def.card_type == CardType.SPELL:
            _drache_bande_buff(engine, owner, source_stack)
    return True

def _drache_bande_on_non_creature(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('played_stack_id') is not None:
        ps = owner.find_stack(ctx['played_stack_id'])
        if ps is not None and ps.top_card.card_def.card_type == CardType.CREATURE:
            return True
    _drache_bande_buff(engine, owner, source_stack)
    return True
register_static_hook('dm25rp3_s07', 'CAN_BLOCK', _drache_bande_unblockable, workstream=WS)
register_trigger_handler('dm25rp3_s07', 'ON_ATTACK', _drache_bande_attack, workstream=WS)
register_trigger_handler('dm25rp3_s07', 'ON_CAST_SPELL', _drache_bande_on_non_creature, workstream=WS)
register_trigger_handler('dm25rp3_s07', 'ON_ALLY_PLAY', _drache_bande_on_non_creature, workstream=WS)
register_choice_handler('W05_DRACHE_BANDE_PLAY', _drache_bande_attack_choice)
register_spec_override('dm25rp3_004', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, draw_replacement='', actions=()), workstream=WS)

def _jazzy_geist_on_grave_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('grave_owner_id', engine.state.turn_player) == engine.state.turn_player:
        setattr(engine.state, '_w05_grave_put_turn', engine.state.global_turn)
    return True

def _jazzy_geist_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('jazzy_geist_draw', _jazzy_geist_draw_cont)

def _jazzy_geist_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    active = engine.state.players[engine.state.turn_player]
    grave_put_this_turn = getattr(engine.state, '_w05_grave_put_turn', -1) == engine.state.global_turn or engine.state.elements_destroyed_this_turn > 0 or bool(ctx.get('grave_put_this_turn'))
    if grave_put_this_turn:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '邪幽 ジャジーガイスト', 'カードを1枚引きますか？（任意）', candidate_labels=['1枚引く', '引かない'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'cont': 'jazzy_geist_draw'})
        engine._draw(owner, 1)
    return True

def _jazzy_geist_draw_repl_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if meta.get('picked_card') is None and me.deck:
        c = me.deck.pop(0)
        c.tapped = False
        me.hand.append(c)
        engine.state.event_log.append(f'  -> 邪幽 ジャジーガイスト置換せず: 山札から《{c.name}》を1枚引いた')
    return False
_register_w05_cont('jazzy_geist_draw_repl', _jazzy_geist_draw_repl_cont)

def _jazzy_geist_draw_repl(engine: 'BattleEngine', player: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    if len(player.deck) <= 3 and player.graveyard:
        if engine.state.phase not in ('INIT', 'GAME_OVER') and engine.state.pending_choice is None:
            return _open_choice(engine, player.player_id, 'W05_PICK_GRAVE', 'CARD', '邪幽 ジャジーガイスト', 'ドローのかわりに墓地から手札に戻すカードを1枚選んでもよい', candidates=list(player.graveyard), allow_pass=True, pass_label='墓地から戻さない（1枚引く）', meta={'op': 'to_hand', 'cont': 'jazzy_geist_draw_repl'})
        pick = player.graveyard.pop()
        pick.tapped = False
        engine._on_cards_left_grave(player, [pick])
        player.hand.append(pick)
        engine.state.event_log.append(f'  -> 邪幽 ジャジーガイスト置換: ドローのかわりに墓地から《{pick.name}》を手札へ')
        return True
    return False
register_trigger_handler('dm25rp3_004', 'ON_GRAVE_PUT', _jazzy_geist_on_grave_put, workstream=WS)
register_trigger_handler('dm25rp3_004', 'ON_TURN_END', _jazzy_geist_eot, workstream=WS)
register_trigger_handler('dm25rp3_004', 'ON_OPP_TURN_END', _jazzy_geist_eot, workstream=WS)
register_replacement_hook('dm25rp3_004', 'ON_DRAW', _jazzy_geist_draw_repl, workstream=WS)
register_spec_override('dm25rp3_009', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _xenarch_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    if owner.graveyard:
        if _interactive(ctx) and len(owner.graveyard) > 1:
            return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', '凶怖覇王 ブラックXENARCH', '墓地から手札に戻すカードを1枚選ぶ', candidates=list(owner.graveyard), allow_pass=False, ctx=ctx, meta={'op': 'to_hand'})
        pick = owner.graveyard.pop()
        pick.tapped = False
        engine._on_cards_left_grave(owner, [pick])
        owner.hand.append(pick)
    return True

def _xenarch_after_destroy_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    before = int(meta.get('bz_before', 0))
    if len(opp.battle_zone) >= before and opp.shields:
        return bool(engine._break_shields(me, opp, 1, reason='凶怖覇王 ブラックXENARCH', allow_choose=False))
    return False
_register_w05_cont('xenarch_after_destroy', _xenarch_after_destroy_cont)

def _xenarch_grave_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'xenarch_grave_leave'):
        return True
    opp = _opp(engine, owner)
    opp_elements = [s for s in opp.battle_zone if not s.is_sealed]
    if opp_elements:
        if _interactive(ctx) and len(opp_elements) > 1:
            return _open_choice(engine, opp.player_id, 'W05_PICK_OPP_STACK', 'STACK', '凶怖覇王 ブラックXENARCH', '破壊する自身のエレメントを1つ選ぶ', candidates=[s.top_card for s in opp_elements], target_instance_ids=[s.instance_id for s in opp_elements], allow_pass=False, ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'destroy', 'is_targeted': False, 'bz_before': len(opp.battle_zone), 'cont': 'xenarch_after_destroy'})
        before = len(opp.battle_zone)
        engine._destroy_stack(opp, opp_elements[0])
        if len(opp.battle_zone) < before:
            return True
    if opp.shields:
        engine._break_shields(owner, opp, 1, reason='凶怖覇王 ブラックXENARCH', allow_choose=False)
    return True
register_trigger_handler('dm25rp3_009', 'ON_PLAY', _xenarch_play, workstream=WS)
register_trigger_handler('dm25rp3_009', 'ON_GRAVE_LEAVE', _xenarch_grave_leave, workstream=WS)
register_spec_override('dm25rp3_022', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _jigoku_after_discard_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, me, 1, face_up=False)
    return False

def _jigoku_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    before = len(me.hand)
    engine._draw(me, 3)
    if len(me.hand) <= before:
        return False
    if len(me.hand) <= 2:
        for c in list(me.hand):
            _discard_card(engine, me, c)
        _add_shield_from_deck(engine, me, 1, face_up=False)
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_HAND', 'CARD', '～地獄帰りの騎士～', '捨てる手札を2枚選ぶ', candidates=list(me.hand), allow_pass=False, ctx=ctx, meta={'hand_owner_id': me.player_id, 'actor_id': me.player_id, 'op': 'discard', 'remaining': 2, 'cont': 'jigoku_after_discard'})
_register_w05_cont('jigoku_after_discard', _jigoku_after_discard_cont)
_register_w05_cont('jigoku_draw', _jigoku_draw_cont)

def _jigoku_knight_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '～地獄帰りの騎士～', 'カードを3枚引き、手札を2枚捨てて1枚シールド化しますか？', candidate_labels=['3枚引く', '引かない'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'cont': 'jigoku_draw'})
    before = len(owner.hand)
    engine._draw(owner, 3)
    if len(owner.hand) > before:
        for _ in range(min(2, len(owner.hand))):
            _discard_card(engine, owner, owner.hand[-1])
        _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp3_022', 'ON_PLAY', _jigoku_knight_play, workstream=WS)
register_spec_override('dm25rp2_s05', lambda cd, sp: patch_spec(sp, neo_evolution=True, mach_fighter=True, breakers=3, leave_replacement_dest='', actions=()), workstream=WS)

def _ryoma_reveal_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if not me.deck:
        return False
    revealed = [me.deck.pop(0) for _ in range(min(2, len(me.deck)))]
    creatures = [c for c in revealed if c.card_def.card_type == CardType.CREATURE]
    if creatures:
        return _open_choice(engine, me.player_id, 'W05_RYOMA_HAND_PICK', 'CARD', 'RYOMA-死合乱闘103', '手札に加えるクリーチャーを選ぶ（好きな数・残りはマナゾーンへ）', candidates=creatures, allow_pass=True, pass_label='残りをマナゾーンに置く', pool=revealed, ctx=ctx)
    for c in revealed:
        engine._put_to_mana(me, c)
    return False

def _ryoma_hand_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            picked = pc.candidates[idx]
            pool = [c for c in pool if c.uid != picked.uid]
            picked.tapped = False
            me.hand.append(picked)
        next_creatures = [c for c in pool if c.card_def.card_type == CardType.CREATURE]
        if next_creatures:
            return _open_choice(engine, me.player_id, 'W05_RYOMA_HAND_PICK', 'CARD', pc.source_card_name, 'さらに手札に加えるクリーチャーを選ぶ（好きな数・残りはマナゾーンへ）', candidates=next_creatures, allow_pass=True, pass_label='残りをマナゾーンに置く', pool=pool, ctx=_pc_ctx(pc))
    for c in pool:
        engine._put_to_mana(me, c)
    engine._finish_effect_choice(pc)
    return True
_register_w05_cont('ryoma_reveal', _ryoma_reveal_cont)
register_choice_handler('W05_RYOMA_HAND_PICK', _ryoma_hand_pick_choice)

def _ryoma_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'RYOMA-死合乱闘103', '自分の山札の上から2枚を表向きにしますか？（任意）', candidate_labels=['表向きにする', 'しない'], allow_pass=True, pass_label='しない', ctx=ctx, meta={'cont': 'ryoma_reveal'})
    revealed = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    for c in revealed:
        c.tapped = False
        if c.card_def.card_type == CardType.CREATURE:
            owner.hand.append(c)
        else:
            engine._put_to_mana(owner, c)
    return True

def _ryoma_repl_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack and target in owner.battle_zone:
        if getattr(target, '_skip_ryoma_destroy_repl', False):
            return False
        if engine.state.phase not in ('INIT', 'GAME_OVER') and engine.state.pending_choice is None:
            return _open_choice(engine, owner.player_id, 'W05_RYOMA_DESTROY_REPL', 'MODE', 'RYOMA-死合乱闘103', '破壊される時、墓地のかわりにマナゾーンに置きますか？（任意）', candidate_labels=['墓地のかわりにマナゾーンに置く', 'そのまま破壊する（墓地へ）'], allow_pass=True, pass_label='墓地に置く（置換しない）', meta={'owner_id': owner.player_id, 'stack_id': target.instance_id})
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        for c in target.all_cards():
            engine._put_to_mana(owner, c)
        engine.state.event_log.append('  -> RYOMA-死合乱闘103置換: 墓地のかわりにマナゾーンへ')
        return True
    return False

def _ryoma_destroy_repl_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    stk = owner.find_stack(pc.meta.get('stack_id'))
    if stk is not None and stk in owner.battle_zone:
        if act.get('kind') != 'PASS' and int(act.get('index', 0)) == 0:
            owner.battle_zone.remove(stk)
            owner.cannot_leave_until.pop(stk.instance_id, None)
            for c in stk.all_cards():
                engine._put_to_mana(owner, c)
            engine.state.event_log.append('  -> RYOMA-死合乱闘103置換: 墓地のかわりにマナゾーンへ')
        else:
            setattr(stk, '_skip_ryoma_destroy_repl', True)
            try:
                engine._destroy_stack(owner, stk)
            finally:
                if hasattr(stk, '_skip_ryoma_destroy_repl'):
                    delattr(stk, '_skip_ryoma_destroy_repl')
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True

def _ryoma_mana_deploy_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    card = next((c for c in me.mana_zone if c.uid == meta.get('card_uid')), None)
    if card is not None:
        me.mana_zone.remove(card)
        me.face_down_mana_uids.discard(card.uid)
        _deploy_from_zone(engine, me, card, from_zone='MANA', ctx=ctx)
    return engine.state.pending_choice is not None
_register_w05_cont('ryoma_mana_deploy', _ryoma_mana_deploy_cont)

def _ryoma_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if len(owner.mana_zone) >= 8 and source_card is not None and (source_card in owner.mana_zone):
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'RYOMA-死合乱闘103', 'マナゾーンから《RYOMA-死合乱闘103》を出しますか？', candidate_labels=['マナから出す', '出さない'], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'cont': 'ryoma_mana_deploy', 'card_uid': source_card.uid})
        owner.mana_zone.remove(source_card)
        owner.face_down_mana_uids.discard(source_card.uid)
        _deploy_from_zone(engine, owner, source_card, from_zone='MANA', ctx=ctx)
    return True
register_trigger_handler('dm25rp2_s05', 'ON_PLAY', _ryoma_play, workstream=WS)
register_replacement_hook('dm25rp2_s05', 'ON_DESTROY', _ryoma_repl_destroy, workstream=WS)
register_choice_handler('W05_RYOMA_DESTROY_REPL', _ryoma_destroy_repl_choice)
register_trigger_handler('dm25rp2_s05', 'ON_TURN_START', _ryoma_turn_start, workstream=WS)
register_spec_override('dm25rp2_s08', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, mach_fighter=True, breakers=2, actions=()), workstream=WS)

def _perfe910_leave_immune(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    if owner.player_id != h_owner.player_id:
        return False
    if not (target.is_evolution and target.top_card.card_def.is_neo_creature()):
        return False
    if target.total_cards < 3:
        return False
    return engine._stack_effective_power(owner, target) > 0

def _perfe910_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card = next((c for c in me.mana_zone if c.uid == pc.meta.get('card_uid')), None)
    if card is not None:
        me.mana_zone.remove(card)
        me.face_down_mana_uids.discard(card.uid)
        card.tapped = False
        stk = me.find_stack(pc.meta.get('attacker_id'))
        if int(act.get('index', 0)) == 0 and stk is not None:
            stk.under_cards.append(card)
        else:
            me.hand.append(card)
    engine._finish_effect_choice(pc)
    return True

def _perfe910_mana_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        card = pc.candidates[idx]
        return _open_choice(engine, me.player_id, 'W05_PERFE910_DEST', 'MODE', pc.source_card_name, f'マナから選んだ《{card.name}》をどこに置きますか？', candidate_labels=['攻撃クリーチャーの下に置く', '手札に加える'], allow_pass=False, ctx=_pc_ctx(pc), meta={'card_uid': card.uid, 'attacker_id': pc.meta.get('attacker_id')})
    engine._finish_effect_choice(pc)
    return True

def _perfe910_mana_then_pick_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if not me.deck:
        return False
    c = me.deck.pop(0)
    engine._put_to_mana(me, c)
    atk_id = meta.get('attacker_id')
    attacker = me.find_stack(atk_id) if atk_id is not None else None
    mana_creatures = [m for m in me.mana_zone if m.card_def.card_type == CardType.CREATURE]
    if not mana_creatures:
        return False
    if len(mana_creatures) > 1:
        return _open_choice(engine, me.player_id, 'W05_PERFE910_MANA', 'CARD', 'PERFE910-御代紅海', 'マナゾーンから下に置くか手札に加えるクリーチャーを1体選ぶ', candidates=mana_creatures, allow_pass=False, ctx=ctx, meta={'attacker_id': atk_id})
    only = mana_creatures[0]
    return _open_choice(engine, me.player_id, 'W05_PERFE910_DEST', 'MODE', 'PERFE910-御代紅海', f'マナから選んだ《{only.name}》をどこに置きますか？', candidate_labels=['攻撃クリーチャーの下に置く', '手札に加える'], allow_pass=False, ctx=ctx, meta={'card_uid': only.uid, 'attacker_id': atk_id})
_register_w05_cont('perfe910_mana_then_pick', _perfe910_mana_then_pick_cont)

def _perfe910_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    atk_id = ctx.get('attacker_id')
    attacker = owner.find_stack(atk_id) if atk_id is not None else source_stack
    if attacker is None or not attacker.top_card.card_def.is_neo_creature():
        return True
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'PERFE910-御代紅海', '自分の山札の上から1枚をマナゾーンに置きますか？（任意）', candidate_labels=['マナゾーンに置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 'perfe910_mana_then_pick', 'attacker_id': attacker.instance_id})
    c = owner.deck.pop(0)
    engine._put_to_mana(owner, c)
    mana_creatures = [m for m in owner.mana_zone if m.card_def.card_type == CardType.CREATURE]
    if mana_creatures:
        pick = mana_creatures[-1]
        owner.mana_zone.remove(pick)
        owner.face_down_mana_uids.discard(pick.uid)
        pick.tapped = False
        if attacker.total_cards < 3:
            attacker.under_cards.append(pick)
        else:
            owner.hand.append(pick)
    return True
register_static_hook('dm25rp2_s08', 'LEAVE_IMMUNE', _perfe910_leave_immune, workstream=WS)
register_trigger_handler('dm25rp2_s08', 'ON_ATTACK', _perfe910_attack, workstream=WS)
register_trigger_handler('dm25rp2_s08', 'ON_ALLY_ATTACK', _perfe910_attack, workstream=WS)
register_choice_handler('W05_PERFE910_MANA', _perfe910_mana_pick)
register_choice_handler('W05_PERFE910_DEST', _perfe910_dest_choice)
register_spec_override('dm25rp2_s09', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, slayer=True, actions=()), workstream=WS)

def _katayoku_tuck_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if meta.get('do_mill') and me.deck:
        _mill_cards(engine, me, 2)
    stk = me.find_stack(meta.get('target_stack_id'))
    if stk is None:
        return False
    grave_creatures = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not grave_creatures:
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_GRAVE', 'CARD', '片翼の魂 アビスベル', '墓地からそのクリーチャーの下に置くクリーチャーを1体選んでもよい', candidates=grave_creatures, allow_pass=True, pass_label='置かない', ctx=ctx, meta={'op': 'under_stack', 'stack_id': stk.instance_id})
_register_w05_cont('katayoku_tuck', _katayoku_tuck_cont)

def _katayoku_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    ev_id = ctx.get('evolved_stack_id') or ctx.get('played_stack_id')
    if ev_id is not None:
        target_stack = owner.find_stack(ev_id)
        if target_stack is None or target_stack is source_stack:
            return True
        if not (target_stack.is_evolution or target_stack.top_card.card_def.is_neo_creature()):
            return True
    else:
        target_stack = source_stack
    if target_stack is None:
        return True
    if _interactive(ctx):
        if owner.deck:
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '片翼の魂 アビスベル', '山札の上から2枚を墓地に置きますか？', candidate_labels=['2枚墓地に置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 'katayoku_tuck', 'cont_no': 'katayoku_tuck', 'do_mill': True, 'target_stack_id': target_stack.instance_id})
        return _katayoku_tuck_cont(engine, owner, _opp(engine, owner), ctx, {'do_mill': False, 'target_stack_id': target_stack.instance_id})
    if owner.deck:
        _mill_cards(engine, owner, 2)
    grave_creatures = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if grave_creatures:
        pick = grave_creatures[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        engine._on_cards_left_grave(owner, [pick])
        target_stack.under_cards.append(pick)
    return True
register_trigger_handler('dm25rp2_s09', 'ON_PLAY', _katayoku_play, workstream=WS)
register_trigger_handler('dm25rp2_s09', 'ON_ALLY_PLAY', _katayoku_play, workstream=WS)
register_spec_override('dm25rp2_s11', lambda cd, sp: patch_spec(sp, guard_strike=True, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _lucifer_grave_tuck_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    stk = me.find_stack(meta.get('stack_id'))
    if stk is None or not me.graveyard:
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_GRAVE', 'CARD', '魔誕導師ブラックルシファー', '墓地から下に置くカードを1枚選んでもよい', candidates=list(me.graveyard), allow_pass=True, pass_label='置かない', ctx=ctx, meta={'op': 'under_stack', 'stack_id': stk.instance_id})

def _lucifer_mb3_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    setattr(me, '_w05_lucifer_destroy_until_turn', me.turn_count + 1)
    return False
_register_w05_cont('lucifer_grave_tuck', _lucifer_grave_tuck_cont)
_register_w05_cont('lucifer_mb3', _lucifer_mb3_cont)

def _lucifer_tuck(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    if _interactive(ctx):
        if owner.mana_zone:
            return _open_choice(engine, owner.player_id, 'W05_PICK_MANA', 'CARD', '魔誕導師ブラックルシファー', 'マナゾーンから下に置くカードを1枚選んでもよい', candidates=list(owner.mana_zone), allow_pass=True, pass_label='置かない', ctx=ctx, meta={'op': 'under_stack', 'stack_id': source_stack.instance_id, 'cont': 'lucifer_grave_tuck'})
        if owner.graveyard:
            return _lucifer_grave_tuck_cont(engine, owner, _opp(engine, owner), ctx, {'stack_id': source_stack.instance_id})
        return True
    if owner.mana_zone:
        mc = owner.mana_zone.pop()
        owner.face_down_mana_uids.discard(mc.uid)
        mc.tapped = False
        source_stack.under_cards.append(mc)
    if owner.graveyard:
        gc = owner.graveyard.pop()
        gc.tapped = False
        engine._on_cards_left_grave(owner, [gc])
        source_stack.under_cards.append(gc)
    return True

def _lucifer_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or len(source_stack.under_cards) < 3:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_UNDER', 'CARD', '魔誕導師ブラックルシファー', 'メガメテオバーン3: 墓地に置く下のカードを3枚選んでもよい', candidates=list(source_stack.under_cards), allow_pass=True, pass_label='メテオバーンしない', ctx=ctx, meta={'stack_id': source_stack.instance_id, 'remaining': 3, 'required_count': 3, 'cont': 'lucifer_mb3'})
    moved = _meteorburn_pay(engine, owner, source_stack, count=3)
    if len(moved) == 3:
        setattr(owner, '_w05_lucifer_destroy_until_turn', owner.turn_count + 1)
    return True

def _lucifer_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    until = int(getattr(owner, '_w05_lucifer_destroy_until_turn', -1))
    if owner.turn_count < until:
        opp = _opp(engine, owner)
        newest = _resolve_opp_entered_stack(engine, opp, ctx)
        if newest is not None:
            engine._destroy_stack(opp, newest)
    return True
register_trigger_handler('dm25rp2_s11', 'ON_PLAY', _lucifer_tuck, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_TURN_START', _lucifer_tuck, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_ATTACK', _lucifer_attack, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_OPP_PLAY', _lucifer_opp_play, workstream=WS)
register_spec_override('dm25rp2_001', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, breakers=3, escape=True, actions=()), workstream=WS)

def _celeb_shield_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, me, 1, face_up=False)
    return False
_register_w05_cont('celeb_shield', _celeb_shield_cont)

def _celeb_tap_opp(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    if ctx.get('tapped_stack_id') is not None and source_stack is not None and (ctx['tapped_stack_id'] != source_stack.instance_id):
        return True
    opp = _opp(engine, owner)
    untapped = [s for s in _targetable_opp_creatures(engine, owner, opp) if not s.tapped]
    if untapped:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'Celeb k’Reine', 'タップする相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in untapped], target_instance_ids=[s.instance_id for s in untapped], allow_pass=True, pass_label='タップしない', ctx=ctx, meta={'actor_id': owner.player_id, 'target_owner_id': opp.player_id, 'op': 'tap'})
        engine._notify_creature_targeted_by_opp(opp, untapped[0])
        engine._set_stack_tapped(opp, untapped[0], True)
    return True

def _celeb_opp_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if mark_once_per_turn(engine, source_stack, owner.player_id, 'celeb_opp_tap'):
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'Celeb k’Reine', '山札の上から1枚をシールド化しますか？', candidate_labels=['シールド化する', 'しない'], allow_pass=True, pass_label='しない', ctx=ctx, meta={'cont': 'celeb_shield'})
        _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp2_001', 'ON_PLAY', _celeb_tap_opp, workstream=WS)
register_trigger_handler('dm25rp2_001', 'ON_TAP', _celeb_tap_opp, workstream=WS)
register_trigger_handler('dm25rp2_001', 'ON_OPP_TAP', _celeb_opp_tap, workstream=WS)
register_spec_override('dm25rp2_002', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, actions=()), workstream=WS)

def _frozen_skip_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    _skip_rest_of_turn(engine)
    return False
_register_w05_cont('frozen_skip', _frozen_skip_cont)

def _frozen_time_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '～凍てついた時間～', 'このターンの残りをとばしますか？', candidate_labels=['ターンの残りをとばす', 'とばさない'], allow_pass=True, pass_label='とばさない', ctx=ctx, meta={'cont': 'frozen_skip'})
    if engine.state.turn_player != owner.player_id:
        _skip_rest_of_turn(engine)
    return True
register_trigger_handler('dm25rp2_002', 'ON_OPP_NON_SUMMON_PLAY', _frozen_time_non_summon, workstream=WS)
register_spec_override('dm25rp2_015', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _konpeki_pick_shield_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if not me.shields:
        return False
    if _interactive(ctx) and len(me.shields) > 1:
        return _open_choice(engine, me.player_id, 'W05_PICK_SHIELD', 'CARD', '～紺碧の奇術師～', '手札に加える自分のシールドを1つ選ぶ', candidates=list(me.shields), allow_pass=False, ctx=ctx, meta={'op': 'to_hand'})
    engine._pop_shield_card(me, 0, to_hand=True, allow_st=False)
    return False
_register_w05_cont('konpeki_pick_shield', _konpeki_pick_shield_cont)

def _konpeki_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if _was_evolution(engine, source_stack, source_card):
        engine._draw(owner, 1)
        if owner.hand:
            if _interactive(ctx) and len(owner.hand) > 1:
                return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '～紺碧の奇術師～', '裏向きでシールド化する手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'op': 'shield_down', 'cont': 'konpeki_pick_shield'})
            _shieldize_hand_card(owner, owner.hand[-1], face_up=False)
        if owner.shields:
            if _interactive(ctx) and len(owner.shields) > 1:
                return _open_choice(engine, owner.player_id, 'W05_PICK_SHIELD', 'CARD', '～紺碧の奇術師～', '手札に加える自分のシールドを1つ選ぶ', candidates=list(owner.shields), allow_pass=False, ctx=ctx, meta={'op': 'to_hand'})
            engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
    return True
register_trigger_handler('dm25rp2_015', 'ON_PLAY', _konpeki_play, workstream=WS)
register_spec_override('dm25rp2_016', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _teresia_mb_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    for c in list(opp.hand):
        _discard_card(engine, opp, c, by_opp_of=me)
    return False

def _teresia_revive_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    src_uid = meta.get('source_uid')
    card = next((c for c in me.graveyard if c.uid == src_uid), None)
    if card is not None:
        me.graveyard.remove(card)
        card.tapped = False
        engine._on_cards_left_grave(me, [card])
        _deploy_from_zone(engine, me, card, from_zone='GRAVE', tapped=False, ctx=ctx)
    return engine.state.pending_choice is not None
_register_w05_cont('teresia_mb', _teresia_mb_cont)
_register_w05_cont('teresia_revive', _teresia_revive_cont)

def _teresia_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if source_stack is None or not source_stack.under_cards:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_UNDER', 'CARD', 'テレス＝テレジア', 'メテオバーン：墓地に置く下のカードを1枚選んでもよい', candidates=list(source_stack.under_cards), allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id, 'required_count': 1, 'remaining': 1, 'cont': 'teresia_mb'})
    if not opp.hand:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        for c in list(opp.hand):
            _discard_card(engine, opp, c, by_opp_of=owner)
    return True

def _teresia_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if len(opp.hand) == 0 and source_card is not None and (source_card in owner.graveyard):
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'テレス＝テレジア', '墓地から《テレス＝テレジア》を出しますか？', candidate_labels=['墓地から出す', '出さない'], allow_pass=False, ctx=ctx, meta={'cont': 'teresia_revive', 'source_uid': source_card.uid})
        owner.graveyard.remove(source_card)
        source_card.tapped = False
        engine._on_cards_left_grave(owner, [source_card])
        _deploy_from_zone(engine, owner, source_card, from_zone='GRAVE', tapped=False, ctx=ctx)
    return True
register_trigger_handler('dm25rp2_016', 'ON_ATTACK', _teresia_attack, workstream=WS)
register_trigger_handler('dm25rp2_016', 'ON_DESTROY', _teresia_destroy, workstream=WS)
register_spec_override('dm25rp2_017', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, slayer=True, opp_cost_tax=0), workstream=WS)

def _elizabeth_tax(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id != h_owner.player_id and (card.card_def.card_type != CardType.CREATURE):
        return cost + 1
    return cost
register_static_hook('dm25rp2_017', 'COST_MOD', _elizabeth_tax, workstream=WS)
register_spec_override('dm25rp2_018', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _byaha_self_destruct_check(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None) -> None:
    if source_stack is not None and engine.state.turn_player != owner.player_id and (not source_stack.is_evolution) and (source_stack in owner.battle_zone):
        engine._destroy_stack(owner, source_stack)

def _byaha_after_battle_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    stk = me.find_stack(meta.get('own_stack_id'))
    _byaha_self_destruct_check(engine, me, stk)
    return False
_register_w05_cont('byaha_after_battle', _byaha_after_battle_cont)

def _byaha_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets and source_stack in owner.battle_zone:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '魔誕の魔龍虫ビャハ', 'バトルさせる相手のクリーチャーを1体選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'op': 'battle', 'own_stack_id': source_stack.instance_id, 'cont': 'byaha_after_battle'})
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, source_stack, opp, victim)
    _byaha_self_destruct_check(engine, owner, source_stack)
    return True
register_trigger_handler('dm25rp2_018', 'ON_PLAY', _byaha_play, workstream=WS)
register_spec_override('dm25rp2_019', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _tokutsu_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_id == 'dm25rp2_019':
        other_hand = sum((1 for c in player.hand if c.uid != card.uid))
        return cost + other_hand
    return cost

def _tokutsu_prompt_next(engine: 'BattleEngine', me: 'PlayerZoneState', ctx: dict[str, Any], remaining_breaks: int) -> bool:
    if remaining_breaks <= 0 or not me.deck:
        return False
    return _open_choice(engine, me.player_id, 'W05_YES_NO', 'MODE', '魔誕盗掘男', f'ブレイク前（残り{remaining_breaks}ブレイク）：カードを1枚引きますか？（任意）', candidate_labels=['1枚引く', '引かない'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'cont': 'tokutsu_draw', 'cont_no': 'tokutsu_next', 'remaining_breaks': remaining_breaks})

def _tokutsu_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    rem = int(meta.get('remaining_breaks', 1)) - 1
    return _tokutsu_prompt_next(engine, me, ctx, rem)

def _tokutsu_next_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    rem = int(meta.get('remaining_breaks', 1)) - 1
    return _tokutsu_prompt_next(engine, me, ctx, rem)
_register_w05_cont('tokutsu_draw', _tokutsu_draw_cont)
_register_w05_cont('tokutsu_next', _tokutsu_next_cont)

def _tokutsu_before_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cnt = max(1, int(ctx.get('break_count', 1)))
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _tokutsu_prompt_next(engine, owner, ctx, cnt)
    engine._draw(owner, cnt)
    return True
register_static_hook('dm25rp2_019', 'COST_MOD', _tokutsu_cost, workstream=WS)
register_trigger_handler('dm25rp2_019', 'ON_BEFORE_BREAK', _tokutsu_before_break, workstream=WS)
register_spec_override('dm25rp2_021', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _baruga_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(2):
        if not owner.deck:
            break
        engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=True)
    return True

def _baruga_mb_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    mana_count = len(me.mana_zone)
    cands = [c for c in me.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < mana_count and _can_deploy_card(engine, me, c)]
    if not cands:
        return False
    if _interactive(ctx):
        return _open_choice(engine, me.player_id, 'W05_PICK_MANA', 'CARD', 'BARUGA-雷座87', 'マナゾーンから出すクリーチャーを1体選ぶ', candidates=cands, allow_pass=False, ctx=ctx, meta={'op': 'deploy'})
    pick = max(cands, key=lambda c: c.card_def.cost)
    me.mana_zone.remove(pick)
    me.face_down_mana_uids.discard(pick.uid)
    _deploy_from_zone(engine, me, pick, from_zone='MANA', ctx=ctx)
    return engine.state.pending_choice is not None
_register_w05_cont('baruga_mb', _baruga_mb_cont)

def _baruga_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not source_stack.under_cards:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_UNDER', 'CARD', 'BARUGA-雷座87', 'メテオバーン：墓地に置く下のカードを1枚選んでもよい', candidates=list(source_stack.under_cards), allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id, 'required_count': 1, 'remaining': 1, 'cont': 'baruga_mb'})
    mana_count = len(owner.mana_zone)
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < mana_count and _can_deploy_card(engine, owner, c)]
    if not cands:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.mana_zone.remove(pick)
        owner.face_down_mana_uids.discard(pick.uid)
        _deploy_from_zone(engine, owner, pick, from_zone='MANA', ctx=ctx)
    return True
register_trigger_handler('dm25rp2_021', 'ON_PLAY', _baruga_play, workstream=WS)
register_trigger_handler('dm25rp2_021', 'ON_ATTACK', _baruga_attack, workstream=WS)
register_spec_override('dm25rp2_023', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _mujun_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _resolve_opp_entered_stack(engine, opp, ctx)
    if newest is not None:
        newest.cannot_attack_until_global_turn = max(newest.cannot_attack_until_global_turn, engine.state.global_turn)
    return True

def _mujun_targeted(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '～驚異的な矛盾～', 'パワーを-3000する相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'power_mod', 'power_delta': -3000})
    t = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, t)
    t.power_mod_turn -= 3000
    _sba_zero_power(engine, opp)
    return True
register_trigger_handler('dm25rp2_023', 'ON_OPP_PLAY', _mujun_opp_play, workstream=WS)
register_trigger_handler('dm25rp2_023', 'ON_TARGETED', _mujun_targeted, workstream=WS)
register_spec_override('dm25rp2_025', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _benk1000_step3_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    rem: list[CardInstance] = list(meta.get('remaining_pool') or [])
    stk = me.find_stack(meta.get('stack_id'))
    for c in rem:
        c.tapped = False
        if stk is not None and stk in me.battle_zone:
            stk.under_cards.append(c)
        else:
            me.deck.append(c)
    return False

def _benk1000_step2_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    rem: list[CardInstance] = list(meta.get('remaining_pool') or [])
    if not rem:
        return False
    if len(rem) == 1:
        engine._put_to_mana(me, rem[0])
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_POOL', 'CARD', '無頼BEN-K1000', 'マナゾーンに置くカードを1枚選ぶ（残りは下へ）', candidates=rem, allow_pass=False, ctx=ctx, pool=rem, meta={'op': 'to_mana', 'rest_dest': 'keep', 'cont': 'benk1000_step3', 'stack_id': meta.get('stack_id')})
_register_w05_cont('benk1000_step2', _benk1000_step2_cont)
_register_w05_cont('benk1000_step3', _benk1000_step3_cont)

def _benk1000_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    looked = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    if not looked:
        return True
    if _interactive(ctx) and len(looked) >= 2:
        return _open_choice(engine, owner.player_id, 'W05_PICK_POOL', 'CARD', '無頼BEN-K1000', 'シールドゾーンに置くカードを1枚選ぶ', candidates=list(looked), allow_pass=False, ctx=ctx, pool=list(looked), meta={'op': 'to_shield', 'rest_dest': 'keep', 'cont': 'benk1000_step2', 'stack_id': source_stack.instance_id if source_stack is not None else None})
    if len(looked) >= 1:
        c0 = looked[0]
        c0.tapped = False
        owner.shields.append(c0)
    if len(looked) >= 2:
        engine._put_to_mana(owner, looked[1])
    if len(looked) >= 3:
        c2 = looked[2]
        c2.tapped = False
        if source_stack is not None and source_stack in owner.battle_zone:
            source_stack.under_cards.append(c2)
        else:
            owner.deck.append(c2)
    return True
register_trigger_handler('dm25rp2_025', 'ON_PLAY', _benk1000_play, workstream=WS)
register_spec_override('dm25rp2_026', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, mode_count=0, modes=(), actions=()), workstream=WS)

def _danma_run_mode2(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return False
    minus = 1000 * len(owner.graveyard)
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'ダンマ＝ダンマダン', f'パワーを-{minus}する相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'power_mod', 'power_delta': -minus})
    t = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, t)
    t.power_mod_turn -= minus
    _sba_zero_power(engine, opp)
    return False

def _danma_after_mode1_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if meta.get('also_mode2'):
        return _danma_run_mode2(engine, me, ctx)
    return False
_register_w05_cont('danma_after_mode1', _danma_after_mode1_cont)

def _danma_run_mode1(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any], also_mode2: bool=False) -> bool:
    engine._draw(owner, 3)
    if _interactive(ctx) and len(owner.hand) > 2:
        return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', 'ダンマ＝ダンマダン', '捨てる手札を2枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'op': 'discard', 'remaining': 2, 'cont': 'danma_after_mode1', 'also_mode2': also_mode2})
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])
    if also_mode2:
        return _danma_run_mode2(engine, owner, ctx)
    return False

def _danma_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    is_evo = _was_evolution(engine, source_stack, source_card)
    if _interactive(ctx):
        labels = ['3枚引き、手札を2枚捨てる', '相手1体のパワーを自分の墓地1枚につき-1000']
        if is_evo:
            labels.append('両方選ぶ（3引き2捨て → 墓地枚数×-1000）')
        return _open_choice(engine, owner.player_id, 'W05_DANMA_MODE', 'MODE', 'ダンマ＝ダンマダン', 'モードを選ぶ', candidate_labels=labels, allow_pass=False, ctx=ctx)
    if is_evo:
        _danma_run_mode1(engine, owner, ctx, also_mode2=True)
    else:
        opp = _opp(engine, owner)
        if _targetable_opp_creatures(engine, owner, opp) and owner.graveyard:
            _danma_run_mode2(engine, owner, ctx)
        else:
            _danma_run_mode1(engine, owner, ctx, also_mode2=False)
    return True

def _danma_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    ctx = _pc_ctx(pc)
    ctx['allow_interactive'] = True
    opened = False
    if idx == 0:
        opened = _danma_run_mode1(engine, me, ctx, also_mode2=False)
    elif idx == 1:
        opened = _danma_run_mode2(engine, me, ctx)
    else:
        opened = _danma_run_mode1(engine, me, ctx, also_mode2=True)
    if not opened and engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_026', 'ON_PLAY', _danma_play, workstream=WS)
register_choice_handler('W05_DANMA_MODE', _danma_mode_choice)
register_spec_override('dm25rp2_027', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _beruheru_under_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    stk = me.find_stack(meta.get('stack_id'))
    card = next((c for c in me.graveyard if c.uid == meta.get('card_uid')), None)
    if stk is not None and stk in me.battle_zone and (card is not None):
        me.graveyard.remove(card)
        card.tapped = False
        engine._on_cards_left_grave(me, [card])
        stk.under_cards.append(card)
    return False
_register_w05_cont('beruheru_under', _beruheru_under_cont)

def _beruheru_baran_ally_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if ctx.get('trigger') == 'ON_OTHER_LEAVE' and ctx.get('reason') != 'DESTROY':
        return True
    left_uid = ctx.get('left_card_uid')
    if left_uid is not None:
        cands = [c for c in owner.graveyard if c.uid == left_uid and c.card_def.card_type == CardType.CREATURE]
    else:
        cands = [c for c in owner.graveyard[-1:] if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        return True
    target_card = cands[0]
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '魔誕の戦鬼ベル・ヘル・デ・バラン', f'破壊された《{target_card.name}》をこのクリーチャーの下に置きますか？（任意）', candidate_labels=[f'《{target_card.name}》を下に置く', '置かない'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'cont': 'beruheru_under', 'stack_id': source_stack.instance_id, 'card_uid': target_card.uid})
    owner.graveyard.remove(target_card)
    target_card.tapped = False
    engine._on_cards_left_grave(owner, [target_card])
    source_stack.under_cards.append(target_card)
    return True

def _beruheru_baran_mb_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    stk = me.find_stack(meta.get('stack_id'))
    if stk is None or stk not in me.battle_zone:
        return False
    targets = _targetable_opp_creatures(engine, me, opp)
    if not targets:
        return False
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, me.player_id, 'W05_PICK_OPP_STACK', 'STACK', '魔誕の戦鬼ベル・ヘル・デ・バラン', 'バトルさせる相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'battle', 'own_stack_id': stk.instance_id})
    victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._resolve_creature_battle(me, stk, opp, victim)
    return False
_register_w05_cont('beruheru_baran_mb', _beruheru_baran_mb_cont)

def _beruheru_baran_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if source_stack is None or not source_stack.under_cards:
        return True
    targets = _targetable_opp_creatures(engine, owner, opp)
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_UNDER', 'CARD', '魔誕の戦鬼ベル・ヘル・デ・バラン', 'メテオバーン：墓地に置く下のカードを1枚選んでもよい', candidates=list(source_stack.under_cards), allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id, 'required_count': 1, 'remaining': 1, 'cont': 'beruheru_baran_mb'})
    if not targets:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, source_stack, opp, victim)
    return True
register_trigger_handler('dm25rp2_027', 'ON_OTHER_LEAVE', _beruheru_baran_ally_destroy, workstream=WS)
register_trigger_handler('dm25rp2_027', 'ON_ATTACK', _beruheru_baran_attack, workstream=WS)
register_spec_override('dm25rp2_034', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, cant_attack=True, cant_attack_players=True, power_mod_dynamic=''), workstream=WS)

def _fusa_block_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack and h_stack.is_evolution:
        st = engine.state
        if st.pending_attacker_id is not None and (st.pending_attack_target_id == h_stack.instance_id or getattr(st, '_w05_blocking_id', None) == h_stack.instance_id):
            return 10000
    return 0

def _fusa_on_block(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.is_evolution:
        setattr(engine.state, '_w05_blocking_id', source_stack.instance_id)
    return True

def _fusa_clear_block(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w05_blocking_id', None) is not None:
        setattr(engine.state, '_w05_blocking_id', None)
    return True
register_static_hook('dm25rp2_034', 'POWER_MOD', _fusa_block_power, workstream=WS)
register_trigger_handler('dm25rp2_034', 'ON_BLOCK', _fusa_on_block, workstream=WS)
register_trigger_handler('dm25rp2_034', 'ON_ATTACK_END', _fusa_clear_block, workstream=WS)
register_trigger_handler('dm25rp2_034', 'ON_TURN_END', _fusa_clear_block, workstream=WS)
register_trigger_handler('dm25rp2_034', 'ON_OPP_TURN_END', _fusa_clear_block, workstream=WS)
register_spec_override('dm25rp2_037', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _wish_recover_mandatory(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        return True
    if _interactive(ctx) and len(cands) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', 'ウィッシュ＝ウィーシャ', '手札に戻す墓地のクリーチャーを1体選ぶ', candidates=cands, allow_pass=False, ctx=ctx, meta={'op': 'to_hand'})
    pick = cands[-1]
    owner.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(owner, [pick])
    owner.hand.append(pick)
    return True
register_trigger_handler('dm25rp2_037', 'ON_ATTACK', _wish_recover_mandatory, workstream=WS)
register_trigger_handler('dm25rp2_037', 'ON_BLOCK', _wish_recover_mandatory, workstream=WS)
register_spec_override('dm25rp2_038', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _uppus_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    return True

def _uppus_recover_optional(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', 'ンプス＝ウップス', '手札に戻す墓地のクリーチャーを1体選んでもよい', candidates=cands, allow_pass=True, ctx=ctx, meta={'op': 'to_hand'})
    pick = cands[-1]
    owner.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(owner, [pick])
    owner.hand.append(pick)
    return True
register_trigger_handler('dm25rp2_038', 'ON_PLAY', _uppus_play, workstream=WS)
register_trigger_handler('dm25rp2_038', 'ON_ATTACK', _uppus_recover_optional, workstream=WS)
register_spec_override('dm25rp2_040', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _deathlios_after_discard_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if meta.get('picked_uids'):
        engine._draw(me, 2)
    return False
_register_w05_cont('deathlios_after_discard', _deathlios_after_discard_cont)

def _deathlios_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    trig = ctx.get('trigger', 'ON_ATTACK')
    if trig == 'ON_ALLY_ATTACK':
        atk_id = ctx.get('attacker_id')
        attacker = owner.find_stack(atk_id) if atk_id is not None else None
        if attacker is None or not (attacker.is_evolution or attacker.top_card.card_def.is_neo_creature()):
            return True
    if not owner.hand:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '魔誕の邪剣デスライオス', '手札を1枚捨てて2枚引きますか？', candidates=list(owner.hand), allow_pass=True, ctx=ctx, meta={'op': 'discard', 'remaining': 1, 'cont': 'deathlios_after_discard'})
    if _discard_card(engine, owner, owner.hand[-1]):
        engine._draw(owner, 2)
    return True
register_trigger_handler('dm25rp2_040', 'ON_ATTACK', _deathlios_attack, workstream=WS)
register_trigger_handler('dm25rp2_040', 'ON_ALLY_ATTACK', _deathlios_attack, workstream=WS)
register_spec_override('dm25rp2_041', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _jackson_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_id == 'dm25rp2_041':
        opp = engine.state.players[1 - player.player_id]
        opp_cnt = sum((1 for s in opp.battle_zone if _is_creature_stack(engine, opp, s)))
        return max(1, cost - opp_cnt)
    return cost

def _jackson_mb_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s) and engine._stack_effective_power(opp, s) <= 5000:
            engine._destroy_stack(opp, s)
    return False
_register_w05_cont('jackson_mb', _jackson_mb_cont)

def _jackson_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not source_stack.under_cards:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_UNDER', 'CARD', '魔誕の凶獣ベル・ヘル・デ・ジャクソン', 'メテオバーン：墓地に置く下のカードを1枚選んでもよい', candidates=list(source_stack.under_cards), allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id, 'required_count': 1, 'remaining': 1, 'cont': 'jackson_mb'})
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        opp = _opp(engine, owner)
        for s in list(opp.battle_zone):
            if _is_creature_stack(engine, opp, s) and engine._stack_effective_power(opp, s) <= 5000:
                engine._destroy_stack(opp, s)
    return True
register_static_hook('dm25rp2_041', 'COST_MOD', _jackson_cost, workstream=WS)
register_trigger_handler('dm25rp2_041', 'ON_ATTACK', _jackson_attack, workstream=WS)
register_spec_override('dm25rp2_044', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, breakers=1, may_enter_tapped=True, opp_must_attack=True, power_mod_dynamic='', actions=()), workstream=WS)

def _bucket_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    return 10000 if target is h_stack and h_stack.total_cards >= 3 else 0

def _bucket_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack:
        return max(base, 3) if h_stack.total_cards >= 3 else max(1, base)
    return base

def _bucket_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and (not source_stack.tapped):
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_BUCKET_TAP', 'MODE', 'BUCKET-化決闘372', 'タップして出しますか？', candidate_labels=['タップして出す', 'アンタップのまま出す'], allow_pass=False, ctx=ctx, meta={'stack_id': source_stack.instance_id})
        if engine.state.turn_player != owner.player_id:
            source_stack.tapped = True
    return True

def _bucket_tap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    stk = me.find_stack(pc.meta['stack_id'])
    if stk is not None and int(act.get('index', 1)) == 0:
        stk.tapped = True
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp2_044', 'POWER_MOD', _bucket_power, workstream=WS)
register_static_hook('dm25rp2_044', 'BREAKERS_MOD', _bucket_breakers, workstream=WS)
register_trigger_handler('dm25rp2_044', 'ON_PLAY', _bucket_play, workstream=WS)
register_choice_handler('W05_BUCKET_TAP', _bucket_tap_choice)
register_spec_override('dm25rp2_049', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _tateroll_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_TATEROLL_TARGET', 'STACK', '選舞音愛 タテロール', '除去する相手のクリーチャーを1体選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx)
    engine._remove_specific_opp_element(owner, opp, targets[0], 'hand', '選舞音愛 タテロール')
    return True

def _tateroll_target_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(iid) if iid is not None else None
        if target is not None:
            _open_choice(engine, me.player_id, 'W05_TATEROLL_DEST', 'MODE', pc.source_card_name, f'《{target.top_card.name}》の移動先を選ぶ', candidate_labels=['手札に戻す', 'マナゾーンに置く', 'シールド化する'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'target_iid': target.instance_id})
            return True
    engine._finish_effect_choice(pc)
    return True

def _tateroll_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    dest_map = {0: 'hand', 1: 'mana', 2: 'shield'}
    dest = dest_map.get(int(act.get('index', 0)), 'hand')
    target = opp.find_stack(pc.meta['target_iid'])
    if target is not None:
        engine._remove_specific_opp_element(me, opp, target, dest, pc.source_card_name)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_049', 'ON_PLAY', _tateroll_trig, workstream=WS)
register_trigger_handler('dm25rp2_049', 'ON_EVOLVE', _tateroll_trig, workstream=WS)
register_choice_handler('W05_TATEROLL_TARGET', _tateroll_target_choice)
register_choice_handler('W05_TATEROLL_DEST', _tateroll_dest_choice)
register_spec_override('dm25rp2_051', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _geruere_mill_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    _mill_cards(engine, me, 2)
    return False
_register_w05_cont('geruere_mill', _geruere_mill_cont)

def _geruere_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    if _interactive(ctx) and len(owner.hand) > 2:
        return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', 'ゲルエール＝ゲール', '捨てる手札を2枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'op': 'discard', 'remaining': 2, 'cont': 'geruere_mill'})
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])
    _mill_cards(engine, owner, 2)
    return True
register_trigger_handler('dm25rp2_051', 'ON_PLAY', _geruere_play, workstream=WS)
register_spec_override('dm25rp2_052', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _bone_amigo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.graveyard:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', '魔誕亡者ボーン・アミーゴ', 'マナゾーンにタップして置く墓地のカードを1枚選んでもよい', candidates=list(owner.graveyard), allow_pass=True, ctx=ctx, meta={'op': 'to_mana', 'tapped': True})
    pick = owner.graveyard.pop()
    engine._on_cards_left_grave(owner, [pick])
    engine._put_to_mana(owner, pick, force_tapped=True)
    return True
register_trigger_handler('dm25rp2_052', 'ON_PLAY', _bone_amigo_trig, workstream=WS)
register_trigger_handler('dm25rp2_052', 'ON_ALLY_DESTROY', _bone_amigo_trig, workstream=WS)
register_trigger_handler('dm25rp2_052', 'ON_DESTROY', _bone_amigo_trig, workstream=WS)
register_spec_override('dm25rp2_053', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _rakuenju_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '楽園樹', 'タップしてフリーズさせる相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'tap', 'freeze': True})
    t = targets[0]
    engine._notify_creature_targeted_by_opp(opp, t)
    engine._set_stack_tapped(opp, t, True)
    t.skip_next_untap_step = True
    return True
register_trigger_handler('dm25rp2_053', 'ON_PLAY', _rakuenju_trig, workstream=WS)
register_trigger_handler('dm25rp2_053', 'ON_EVOLVE', _rakuenju_trig, workstream=WS)
register_spec_override('dm25rp2_054', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _highcrid_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    top = owner.deck.pop(0)
    if top.card_def.is_neo_creature():
        top.tapped = False
        owner.hand.append(top)
    else:
        if _interactive(ctx):
            return _open_choice(engine, owner.player_id, 'W05_HIGHCRID_MISS', 'MODE', 'ハイクリッド-A4', f'《{top.name}》を山札の下に置きますか？', candidate_labels=['山札の下に置く', '山札の上に戻す'], allow_pass=False, ctx=ctx, pool=[top])
        top.tapped = False
        owner.deck.append(top)
    return True

def _highcrid_miss_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if pc.pool:
        card = pc.pool[0]
        card.tapped = False
        if int(act.get('index', 0)) == 0:
            me.deck.append(card)
        else:
            me.deck.insert(0, card)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_054', 'ON_PLAY', _highcrid_play, workstream=WS)
register_choice_handler('W05_HIGHCRID_MISS', _highcrid_miss_choice)
register_spec_override('dm25rp2_058', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _awaki_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('awaki_draw', _awaki_draw_cont)

def _awaki_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '～淡き舵取りの唄～', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx, meta={'cont': 'awaki_draw'})
    engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp2_058', 'ON_PLAY', _awaki_trig, workstream=WS)
register_trigger_handler('dm25rp2_058', 'ON_EVOLVE', _awaki_trig, workstream=WS)
register_spec_override('dm25rp2_063', lambda cd, sp: patch_spec(sp, neo_evolution=True, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)

def _euroseek_mill_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        _mill_cards(engine, me, 2)
    return False
_register_w05_cont('euroseek_mill', _euroseek_mill_cont)

def _euroseek_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', 'シーク＝ユーロシーク', '山札の上から2枚を墓地に置きますか？', candidate_labels=['2枚墓地に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'cont': 'euroseek_mill'})
    _mill_cards(engine, owner, 2)
    return True
register_trigger_handler('dm25rp2_063', 'ON_PLAY', _euroseek_trig, workstream=WS)
register_trigger_handler('dm25rp2_063', 'ON_EVOLVE', _euroseek_trig, workstream=WS)
register_spec_override('dm25rp2_068', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_zero_cond='FIRE_CREATURES_2'), workstream=WS)

def _yaminostrike_gzero(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if h_stack is None and card.card_id == 'dm25rp2_068':
        fire_cnt = sum((1 for s in player.battle_zone if _is_creature_stack(engine, player, s) and bool(s.top_card.card_def.civs & Civ.FIRE)))
        if fire_cnt >= 2:
            return (0, Civ.NONE)
    return cost
register_static_hook('dm25rp2_068', 'COST_MOD', _yaminostrike_gzero, workstream=WS)
register_spec_override('dm25rp2_069', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _deathproof_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    blockers = _targetable_opp_creatures(engine, owner, opp, blocker_only=True)
    if not blockers:
        return True
    if _interactive(ctx) and len(blockers) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '魔誕の影デスプルーフ', '破壊する相手のブロッカーを1体選ぶ', candidates=[b.top_card for b in blockers], target_instance_ids=[b.instance_id for b in blockers], allow_pass=False, ctx=ctx, meta={'op': 'destroy'})
    engine._notify_creature_targeted_by_opp(opp, blockers[0])
    engine._destroy_stack(opp, blockers[0])
    return True
register_trigger_handler('dm25rp2_069', 'ON_PLAY', _deathproof_trig, workstream=WS)
register_trigger_handler('dm25rp2_069', 'ON_EVOLVE', _deathproof_trig, workstream=WS)
register_spec_override('dm25rp2_073', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, can_attack_untapped=False, actions=()), workstream=WS)

def _bazaga42_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if source_stack is not None:
        setattr(source_stack, 'can_attack_untapped_until_global_turn', engine.state.global_turn)
    return True
register_trigger_handler('dm25rp2_073', 'ON_PLAY', _bazaga42_trig, workstream=WS)
register_trigger_handler('dm25rp2_073', 'ON_EVOLVE', _bazaga42_trig, workstream=WS)
register_spec_override('dm25rp2_074', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=3, summon_restriction=''), workstream=WS)

def _gun33_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if target is h_stack and h_stack.total_cards < 3:
        return False
    return None
register_static_hook('dm25rp2_074', 'CAN_ATTACK', _gun33_can_attack, workstream=WS)
register_spec_override('dm25rp1_or1', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _shiko_jashin_revive_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    cands = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE and _is_abyss(c.card_def) and (c.card_def.cost <= 4) and _can_deploy_card(engine, me, c)]
    if not cands:
        return False
    if _interactive(ctx):
        return _open_choice(engine, me.player_id, 'W05_PICK_GRAVE', 'CARD', '至高の魂 アビスベル＝ジャシン帝', '墓地から出すコスト4以下のアビス・クリーチャーを1体選んでもよい', candidates=cands, allow_pass=True, ctx=ctx, meta={'op': 'deploy'})
    pick = max(cands, key=lambda c: c.card_def.cost)
    me.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(me, [pick])
    _deploy_from_zone(engine, me, pick, from_zone='GRAVE', ctx=ctx)
    return engine.state.pending_choice is not None
_register_w05_cont('shiko_jashin_revive', _shiko_jashin_revive_cont)

def _shiko_jashin_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    if _interactive(ctx) and len(owner.hand) > 2:
        return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '至高の魂 アビスベル＝ジャシン帝', '捨てる手札を2枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'op': 'discard', 'remaining': 2, 'cont': 'shiko_jashin_revive'})
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])
    _shiko_jashin_revive_cont(engine, owner, _opp(engine, owner), ctx, {})
    return True

def _shiko_jashin_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if not ctx.get('is_first_abyss_or_evo_tap', False):
        return True
    tapped_id = ctx.get('tapped_stack_id')
    tapped_stack = owner.find_stack(tapped_id) if tapped_id is not None else source_stack
    if tapped_stack is None or tapped_stack not in owner.battle_zone or (not tapped_stack.tapped):
        return True
    if not (tapped_stack.is_evolution or _is_abyss(tapped_stack.top_card.card_def)):
        return True
    if mark_once_per_turn(engine, source_stack, owner.player_id, 'shiko_jashin_untap'):
        engine._set_stack_tapped(owner, tapped_stack, False)
    return True
register_trigger_handler('dm25rp1_or1', 'ON_PLAY', _shiko_jashin_play, workstream=WS)
register_trigger_handler('dm25rp1_or1', 'ON_TAP', _shiko_jashin_tap, workstream=WS)
register_spec_override('dm25rp1_s03', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _mardan_do_bottom(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState') -> None:
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s) and (not s.is_evolution):
            engine._remove_specific_opp_element(owner, opp, s, 'deck_bottom', '大崩壊炉 マーダン=ダイロウ', is_targeted=False)

def _mardan_do_destroy(engine: 'BattleEngine', opp: 'PlayerZoneState') -> None:
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s) and (not s.is_evolution):
            engine._destroy_stack(opp, s)

def _mardan_dairou_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    is_evo = _was_evolution(engine, source_stack, source_card)
    has_non_evo = any((_is_creature_stack(engine, opp, s) and (not s.is_evolution) for s in opp.battle_zone))
    if is_evo and has_non_evo and _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_MARDAN_ORDER', 'MODE', '大崩壊炉 マーダン=ダイロウ', '誘発効果の解決順を選ぶ（CR 603）', candidate_labels=['山札の下送り → 破壊', '破壊 → 山札の下送り'], allow_pass=False, ctx=ctx)
    if is_evo:
        _mardan_do_bottom(engine, owner, opp)
    _mardan_do_destroy(engine, opp)
    return True

def _mardan_order_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        _mardan_do_bottom(engine, me, opp)
        _mardan_do_destroy(engine, opp)
    else:
        _mardan_do_destroy(engine, opp)
        _mardan_do_bottom(engine, me, opp)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_s03', 'ON_PLAY', _mardan_dairou_play, workstream=WS)
register_choice_handler('W05_MARDAN_ORDER', _mardan_order_choice)
register_spec_override('dm25rp1_s10', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, unblockable=False, actions=()), workstream=WS)

def _jazzy_blood_destroy_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    picked: CardInstance | None = meta.get('picked_card')
    if picked is None:
        return False
    targets = _targetable_opp_creatures(engine, me, opp, max_cost=picked.card_def.cost)
    if not targets:
        return False
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, me.player_id, 'W05_PICK_OPP_STACK', 'STACK', '邪龍 ジャジーブラッド', f'破壊するコスト{picked.card_def.cost}以下の相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'destroy'})
    victim = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._destroy_stack(opp, victim)
    return False

def _jazzy_blood_recover_step(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    grave_creatures = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not grave_creatures:
        return False
    if _interactive(ctx) and len(grave_creatures) > 1:
        return _open_choice(engine, me.player_id, 'W05_PICK_GRAVE', 'CARD', '邪龍 ジャジーブラッド', '手札に戻す墓地のクリーチャーを1体選ぶ', candidates=grave_creatures, allow_pass=False, ctx=ctx, meta={'op': 'to_hand', 'cont': 'jazzy_blood_destroy'})
    pick = max(grave_creatures, key=lambda c: c.card_def.cost)
    me.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(me, [pick])
    me.hand.append(pick)
    return _jazzy_blood_destroy_cont(engine, me, opp, ctx, {'picked_card': pick})

def _jazzy_blood_mill_yes_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        _mill_cards(engine, me, 3)
    return _jazzy_blood_recover_step(engine, me, opp, ctx)

def _jazzy_blood_mill_no_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    return _jazzy_blood_recover_step(engine, me, opp, ctx)
_register_w05_cont('jazzy_blood_destroy', _jazzy_blood_destroy_cont)
_register_w05_cont('jazzy_blood_mill_yes', _jazzy_blood_mill_yes_cont)
_register_w05_cont('jazzy_blood_mill_no', _jazzy_blood_mill_no_cont)

def _jazzy_blood_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if _interactive(ctx) and owner.deck:
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '邪龍 ジャジーブラッド', '山札の上から3枚を墓地に置きますか？', candidate_labels=['3枚墓地に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'cont': 'jazzy_blood_mill_yes', 'cont_no': 'jazzy_blood_mill_no'})
    if owner.deck:
        _mill_cards(engine, owner, 3)
    _jazzy_blood_recover_step(engine, owner, opp, ctx)
    return True

def _jazzy_blood_grant_sa(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if h_stack.is_evolution and player.player_id == h_owner.player_id and target.is_creature:
        return True
    return None

def _jazzy_blood_unblockable(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if h_stack.is_evolution and engine.state.turn_player == h_owner.player_id and (owner.player_id != h_owner.player_id):
        return False
    return None
register_trigger_handler('dm25rp1_s10', 'ON_PLAY', _jazzy_blood_play, workstream=WS)
register_static_hook('dm25rp1_s10', 'CAN_ATTACK', _jazzy_blood_grant_sa, workstream=WS)
register_static_hook('dm25rp1_s10', 'CAN_BLOCK', _jazzy_blood_unblockable, workstream=WS)
register_spec_override('dm25rp1_005', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=3, breakers=2, actions=()), workstream=WS)

def _fountain_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    milled = _mill_cards(engine, owner, 2)
    abyss_cnt = sum((1 for c in milled if _is_abyss(c.card_def)))
    opp = _opp(engine, owner)
    if abyss_cnt <= 0 or not opp.hand:
        return True
    if _interactive(ctx) and len(opp.hand) > abyss_cnt:
        return _open_choice(engine, opp.player_id, 'W05_PICK_HAND', 'CARD', '深淵の怒貫 ファウン＝テイン', f'捨てる手札を{abyss_cnt}枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'op': 'discard', 'remaining': abyss_cnt, 'hand_owner_id': opp.player_id, 'by_opp_of_id': owner.player_id, 'actor_id': owner.player_id})
    for _ in range(min(abyss_cnt, len(opp.hand))):
        _discard_card(engine, opp, opp.hand[-1], by_opp_of=owner)
    return True

def _fountain_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5 and _can_deploy_card(engine, owner, c)]
    if not cands:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_GRAVE', 'CARD', '深淵の怒貫 ファウン＝テイン', '墓地から出すコスト5以下のクリーチャーを1体選ぶ', candidates=cands, allow_pass=False, ctx=ctx, meta={'op': 'deploy'})
    pick = max(cands, key=lambda c: c.card_def.cost)
    owner.graveyard.remove(pick)
    pick.tapped = False
    engine._on_cards_left_grave(owner, [pick])
    _deploy_from_zone(engine, owner, pick, from_zone='GRAVE', ctx=ctx)
    return True
register_trigger_handler('dm25rp1_005', 'ON_ATTACK', _fountain_attack, workstream=WS)
register_trigger_handler('dm25rp1_005', 'ON_DESTROY', _fountain_destroy, workstream=WS)
register_spec_override('dm25rp1_007', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, breakers=2, actions=()), workstream=WS)

def _flarespawn_reveal_step(engine: 'BattleEngine', owner: 'PlayerZoneState', discarded_cost: int | None, ctx: dict[str, Any]) -> bool:
    revealed = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    if not revealed:
        return False
    all_creatures = all((c.card_def.card_type == CardType.CREATURE for c in revealed))
    total_cost = sum((c.card_def.cost for c in revealed))
    if discarded_cost is not None and all_creatures and (total_cost <= discarded_cost):
        for c in revealed:
            if _can_deploy_card(engine, owner, c):
                _deploy_from_zone(engine, owner, c, from_zone='DECK', ctx=ctx)
            else:
                c.tapped = False
                owner.hand.append(c)
    else:
        for c in revealed:
            c.tapped = False
            owner.hand.append(c)
    return engine.state.pending_choice is not None

def _flarespawn_after_discard_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    picked_uids = meta.get('picked_uids') or []
    discarded_cost: int | None = None
    if picked_uids:
        uid = picked_uids[0]
        c = next((x for x in me.graveyard if x.uid == uid), None)
        if c is not None:
            discarded_cost = c.card_def.cost
    return _flarespawn_reveal_step(engine, me, discarded_cost, ctx)
_register_w05_cont('flarespawn_after_discard', _flarespawn_after_discard_cont)

def _flarespawn_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.hand:
        if _interactive(ctx) and len(owner.hand) > 1:
            return _open_choice(engine, owner.player_id, 'W05_PICK_HAND', 'CARD', '悪魔神フレアスポーン', '捨てる手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'op': 'discard', 'remaining': 1, 'cont': 'flarespawn_after_discard'})
        pick = max(owner.hand, key=lambda c: c.card_def.cost)
        discarded_cost = pick.card_def.cost
        _discard_card(engine, owner, pick)
        _flarespawn_reveal_step(engine, owner, discarded_cost, ctx)
    else:
        _flarespawn_reveal_step(engine, owner, None, ctx)
    return True
register_trigger_handler('dm25rp1_007', 'ON_PLAY', _flarespawn_play, workstream=WS)
register_spec_override('dm25rp1_009', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, mach_fighter=True, breakers=2, battle_redirect_self=True), workstream=WS)

def _kenji_battle_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', ally_stack: ElementStack, opp_player: 'PlayerZoneState', opp_stack: ElementStack, h_stack: ElementStack, *, is_attacker: bool=True, defer_drain: bool=False) -> bool:
    if h_stack is None or h_stack not in owner.battle_zone or h_stack.is_sealed or (not h_stack.is_creature):
        return False
    if ally_stack is h_stack:
        return False
    if engine.state.phase in ('INIT', 'GAME_OVER') or engine.state.pending_choice is not None:
        return False
    return _open_choice(engine, owner.player_id, 'W05_KENJI_BATTLE_REPLACE', 'MODE', 'KENJI-番練羅999', f'《{ally_stack.top_card.name}》のバトルのかわりに《{h_stack.top_card.name}》にバトルさせますか？（任意）', candidate_labels=[f'《{h_stack.top_card.name}》にバトルさせる', 'そのままバトルする'], allow_pass=True, pass_label='そのままバトルする', meta={'owner_id': owner.player_id, 'kenji_id': h_stack.instance_id, 'ally_id': ally_stack.instance_id, 'opp_id': opp_player.player_id, 'opp_stack_id': opp_stack.instance_id, 'is_attacker': is_attacker, 'defer_drain': defer_drain})

def _kenji_battle_replace_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    opp_p = engine.state.players[int(pc.meta.get('opp_id', opp.player_id))]
    kenji = owner.find_stack(pc.meta.get('kenji_id'))
    ally = owner.find_stack(pc.meta.get('ally_id'))
    opp_stk = opp_p.find_stack(pc.meta.get('opp_stack_id'))
    is_attacker = bool(pc.meta.get('is_attacker', True))
    defer_drain = bool(pc.meta.get('defer_drain', False))
    chosen = kenji if act.get('kind') != 'PASS' and int(act.get('index', 0)) == 0 and (kenji is not None) else ally
    if chosen is not None and opp_stk is not None:
        if is_attacker:
            paused = engine._resolve_creature_battle(owner, chosen, opp_p, opp_stk, defer_drain=defer_drain, skip_battle_replace=True)
        else:
            paused = engine._resolve_creature_battle(opp_p, opp_stk, owner, chosen, defer_drain=defer_drain, skip_battle_replace=True)
        if paused:
            return True
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp1_009', 'ON_BATTLE_REPLACE', _kenji_battle_replace, workstream=WS)
register_choice_handler('W05_KENJI_BATTLE_REPLACE', _kenji_battle_replace_choice)
register_spec_override('dm25rp1_012', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _doran_jr_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s) and s.is_evolution and s.tapped:
            engine._set_stack_tapped(owner, s, False)
    return True

def _doran_jr_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _resolve_opp_entered_stack(engine, opp, ctx)
    if newest is not None:
        engine._remove_specific_opp_element(owner, opp, newest, 'deck_bottom', 'ドラン・ゴルギーニ Jr.', is_targeted=False)
    return True
register_trigger_handler('dm25rp1_012', 'ON_TURN_END', _doran_jr_eot, workstream=WS)
register_trigger_handler('dm25rp1_012', 'ON_OPP_TURN_END', _doran_jr_eot, workstream=WS)
register_trigger_handler('dm25rp1_012', 'ON_OPP_NON_SUMMON_PLAY', _doran_jr_non_summon, workstream=WS)
register_spec_override('dm25rp1_014', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _jodohodai_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '～蒸動砲台～', '手札に戻す相手のクリーチャーを2体まで選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'op': 'bounce', 'remaining': 2, 'simultaneous': True})
    chosen = targets[:2]
    for t in chosen:
        if t in opp.battle_zone:
            engine._remove_specific_opp_element(owner, opp, t, 'hand', '～蒸動砲台～')
    return True

def _jodohodai_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('jodohodai_draw', _jodohodai_draw_cont)

def _jodohodai_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '～蒸動砲台～', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx, meta={'cont': 'jodohodai_draw'})
    engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp1_014', 'ON_PLAY', _jodohodai_play, workstream=WS)
register_trigger_handler('dm25rp1_014', 'ON_OPP_PLAY', _jodohodai_opp_play, workstream=WS)
register_spec_override('dm25rp1_016', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, opp_enters_tapped=False, opp_smaller_creature_enters_tapped=True, actions=()), workstream=WS)

def _totlot_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_pw = engine._stack_effective_power(owner, source_stack) if source_stack is not None else source_card.card_def.power if source_card else 7000
    targets = _targetable_opp_creatures(engine, owner, opp, less_than_power=my_pw)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'トートロット＝シャルロット', f'破壊するパワー{my_pw}未満の相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'destroy'})
    victim = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._destroy_stack(opp, victim)
    return True
register_trigger_handler('dm25rp1_016', 'ON_PLAY', _totlot_play, workstream=WS)
register_spec_override('dm25rp1_019', lambda cd, sp: patch_spec(sp, guard_strike=True, neo_evolution=True, g_neo=True, actions=()), workstream=WS)

def _skultet_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _resolve_opp_entered_stack(engine, opp, ctx)
    if newest is not None:
        engine._destroy_stack(opp, newest)
    return True
register_trigger_handler('dm25rp1_019', 'ON_OPP_NON_SUMMON_PLAY', _skultet_non_summon, workstream=WS)
register_spec_override('dm25rp1_021', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, must_be_attacked=True, actions=()), workstream=WS)

def _harusa_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    opp_cands = _targetable_opp_creatures(engine, owner, opp)
    own_cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    all_cands: list[tuple[int, ElementStack]] = [(opp.player_id, s) for s in opp_cands] + [(owner.player_id, s) for s in own_cands]
    if not all_cands:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_HARUSA_MANA', 'STACK', '死罪非HARUSA-863', 'マナゾーンに置くクリーチャー（自分または相手）を1体選んでもよい', candidates=[s.top_card for _, s in all_cands], target_instance_ids=[s.instance_id for _, s in all_cands], allow_pass=True, ctx=ctx, meta={'owners': [pid for pid, _ in all_cands]})
    if opp_cands:
        engine._remove_specific_opp_element(owner, opp, opp_cands[0], 'mana', '死罪非HARUSA-863')
    return True

def _harusa_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        owners = pc.meta.get('owners', [])
        if 0 <= idx < len(pc.target_instance_ids) and idx < len(owners):
            t_owner = engine.state.players[owners[idx]]
            iid = pc.target_instance_ids[idx]
            target = t_owner.find_stack(iid) if iid is not None else None
            if target is not None:
                engine._remove_specific_opp_element(me, t_owner, target, 'mana', pc.source_card_name)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_021', 'ON_PLAY', _harusa_play, workstream=WS)
register_choice_handler('W05_HARUSA_MANA', _harusa_mana_choice)
register_spec_override('dm25rp1_024', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _meihaiku_step3_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    for c in list(meta.get('remaining_pool') or []):
        c.tapped = False
        me.shields.append(c)
    return False

def _meihaiku_step2_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    rem: list[CardInstance] = list(meta.get('remaining_pool') or [])
    if not rem:
        return False
    if len(rem) == 1:
        rem[0].tapped = False
        me.hand.append(rem[0])
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_POOL', 'CARD', '名俳句楽 Drache der’Zen', '手札に加えるカードを1枚選ぶ（残りはシールド化）', candidates=rem, allow_pass=False, ctx=ctx, pool=rem, meta={'op': 'to_hand', 'rest_dest': 'keep', 'cont': 'meihaiku_step3'})

def _meihaiku_yes_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    looked = [me.deck.pop(0) for _ in range(min(3, len(me.deck)))]
    if not looked:
        return False
    if len(looked) == 1:
        engine._put_to_mana(me, looked[0])
        return False
    return _open_choice(engine, me.player_id, 'W05_PICK_POOL', 'CARD', '名俳句楽 Drache der’Zen', 'マナゾーンに置くカードを1枚選ぶ', candidates=list(looked), allow_pass=False, ctx=ctx, pool=list(looked), meta={'op': 'to_mana', 'rest_dest': 'keep', 'cont': 'meihaiku_step2'})
_register_w05_cont('meihaiku_yes', _meihaiku_yes_cont)
_register_w05_cont('meihaiku_step2', _meihaiku_step2_cont)
_register_w05_cont('meihaiku_step3', _meihaiku_step3_cont)

def _meihaiku_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '名俳句楽 Drache der’Zen', '山札の上から3枚を見ますか？', candidate_labels=['3枚見る（マナ・手札・シールド）', '見ない'], allow_pass=False, ctx=ctx, meta={'cont': 'meihaiku_yes'})
    looked = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    if len(looked) >= 1:
        engine._put_to_mana(owner, looked[0])
    if len(looked) >= 2:
        c1 = looked[1]
        c1.tapped = False
        owner.hand.append(c1)
    if len(looked) >= 3:
        c2 = looked[2]
        c2.tapped = False
        owner.shields.append(c2)
    return True
register_trigger_handler('dm25rp1_024', 'ON_ATTACK', _meihaiku_attack, workstream=WS)
register_spec_override('dm25rp1_029', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _shoei_shield_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, me, 1, face_up=False)
    return False
_register_w05_cont('shoei_shield', _shoei_shield_cont)

def _shoei_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '笑栄の妖精', '山札の上から1枚目をシールド化しますか？', candidate_labels=['シールド化する', 'しない'], allow_pass=False, ctx=ctx, meta={'cont': 'shoei_shield'})
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp1_029', 'ON_PLAY', _shoei_trig, workstream=WS)
register_trigger_handler('dm25rp1_029', 'ON_EVOLVE', _shoei_trig, workstream=WS)
register_spec_override('dm25rp1_032', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _fumaninpo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '～封魔忍法伝～', '手札に戻す相手のクリーチャーを1体選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'op': 'bounce'})
    engine._remove_specific_opp_element(owner, opp, targets[0], 'hand', '～封魔忍法伝～')
    return True
register_trigger_handler('dm25rp1_032', 'ON_PLAY', _fumaninpo_trig, workstream=WS)
register_trigger_handler('dm25rp1_032', 'ON_EVOLVE', _fumaninpo_trig, workstream=WS)
register_spec_override('dm25rp1_036', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _richiemore_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    if opp.hand:
        pick = _det_rng(engine).choice(opp.hand)
        _discard_card(engine, opp, pick, by_opp_of=owner)
    return True
register_trigger_handler('dm25rp1_036', 'ON_PLAY', _richiemore_trig, workstream=WS)
register_trigger_handler('dm25rp1_036', 'ON_EVOLVE', _richiemore_trig, workstream=WS)
register_spec_override('dm25rp1_040', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _jumazole_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    blockers = _targetable_opp_creatures(engine, owner, opp, blocker_only=True)
    if not blockers:
        return True
    if _interactive(ctx) and len(blockers) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '魔誕の戦慄ジュマゾール', '破壊する相手のブロッカーを1体選ぶ', candidates=[b.top_card for b in blockers], target_instance_ids=[b.instance_id for b in blockers], allow_pass=False, ctx=ctx, meta={'op': 'destroy'})
    engine._notify_creature_targeted_by_opp(opp, blockers[0])
    engine._destroy_stack(opp, blockers[0])
    return True
register_trigger_handler('dm25rp1_040', 'ON_PLAY', _jumazole_play, workstream=WS)
register_spec_override('dm25rp1_043', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _battan_mana_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._put_to_mana(me, me.deck.pop(0))
    return False
_register_w05_cont('battan_mana', _battan_mana_cont)

def _battan_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    if not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '一跳二跳BATTAN-123', '山札の上から1枚目をマナゾーンに置きますか？', candidate_labels=['マナゾーンに置く', '置かない'], allow_pass=False, ctx=ctx, meta={'cont': 'battan_mana'})
    engine._put_to_mana(owner, owner.deck.pop(0))
    return True
register_trigger_handler('dm25rp1_043', 'ON_PLAY', _battan_trig, workstream=WS)
register_trigger_handler('dm25rp1_043', 'ON_EVOLVE', _battan_trig, workstream=WS)
register_spec_override('dm25rp1_068', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _kokko_sou_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_evo_enter_or_became_base(source_card, source_stack, ctx):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_elements(engine, opp, max_cost=3)
    if not targets:
        return True
    if _interactive(ctx) and len(targets) > 1:
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'コッコ・装・ルピア', '破壊するコスト3以下の相手のエレメントを1つ選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'op': 'destroy'})
    engine._notify_creature_targeted_by_opp(opp, targets[0])
    engine._destroy_stack(opp, targets[0])
    return True
register_trigger_handler('dm25rp1_068', 'ON_PLAY', _kokko_sou_trig, workstream=WS)
register_trigger_handler('dm25rp1_068', 'ON_EVOLVE', _kokko_sou_trig, workstream=WS)
register_spec_override('dm25rp1_069', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _doublesword_pick_opp_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    own_iid = meta.get('own_stack_id')
    fighter = me.find_stack(own_iid) if own_iid is not None else None
    if fighter is None or fighter not in me.battle_zone:
        return False
    opp_cands = _targetable_opp_creatures(engine, me, opp)
    if not opp_cands:
        return False
    if _interactive(ctx) and len(opp_cands) > 1:
        return _open_choice(engine, me.player_id, 'W05_PICK_OPP_STACK', 'STACK', 'ダブルソード・王闘・ドラゴン', 'バトルさせる相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in opp_cands], target_instance_ids=[t.instance_id for t in opp_cands], allow_pass=False, ctx=ctx, meta={'op': 'battle', 'own_stack_id': fighter.instance_id})
    victim = min(opp_cands, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._resolve_creature_battle(me, fighter, opp, victim)
    return False
_register_w05_cont('doublesword_pick_opp', _doublesword_pick_opp_cont)

def _doublesword_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    dragons = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and _is_dragon(s.top_card.card_def)]
    opp_cands = _targetable_opp_creatures(engine, owner, opp)
    if not dragons or not opp_cands:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OWN_STACK', 'STACK', 'ダブルソード・王闘・ドラゴン', 'バトルさせる自分のドラゴンを1体選んでもよい', candidates=[d.top_card for d in dragons], target_instance_ids=[d.instance_id for d in dragons], allow_pass=True, ctx=ctx, meta={'cont': 'doublesword_pick_opp'})
    fighter = max(dragons, key=lambda s: engine._stack_effective_power(owner, s))
    victim = min(opp_cands, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._resolve_creature_battle(owner, fighter, opp, victim)
    return True
register_trigger_handler('dm25rp1_069', 'ON_PLAY', _doublesword_play, workstream=WS)
register_spec_override('dm25rp1_074', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _sandar33_draw_cont(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', ctx: dict[str, Any], meta: dict[str, Any]) -> bool:
    if me.deck:
        engine._draw(me, 1)
    return False
_register_w05_cont('sandar33_draw', _sandar33_draw_cont)

def _sandar33_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    trig = ctx.get('trigger', 'ON_ATTACK')
    if trig == 'ON_ALLY_ATTACK':
        atk_id = ctx.get('attacker_id')
        attacker = owner.find_stack(atk_id) if atk_id is not None else None
        target_id = ctx.get('target_id')
    else:
        attacker = source_stack
        target_id = engine.state.pending_attack_target_id
    if attacker is None or target_id is not None:
        return True
    if engine._stack_effective_power(owner, attacker) < 6000 or not owner.deck:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_YES_NO', 'MODE', '錬粋SANDAR-33', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx, meta={'cont': 'sandar33_draw'})
    engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp1_074', 'ON_ATTACK', _sandar33_attack, workstream=WS)
register_trigger_handler('dm25rp1_074', 'ON_ALLY_ATTACK', _sandar33_attack, workstream=WS)
register_spec_override('dm25rp1_dm1', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, powered_breaker=True, power_mod_dynamic='', actions=()), workstream=WS)

def _bolshack_dm1_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is not h_stack:
        return 0
    fire_grave = sum((1 for c in h_owner.graveyard if bool(c.card_def.civs & Civ.FIRE)))
    return 3000 * fire_grave

def _bolshack_dm1_battle(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_OPP_STACK', 'STACK', '王闘竜皇 ボルシャック・ドラゴン', 'バトルさせる相手のクリーチャーを1体選んでもよい', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'op': 'battle', 'own_stack_id': source_stack.instance_id})
    victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
    engine._notify_creature_targeted_by_opp(opp, victim)
    engine._resolve_creature_battle(owner, source_stack, opp, victim)
    return True

def _bolshack_dm1_battle_win(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    my_pw = engine._stack_effective_power(owner, source_stack) if source_stack is not None else 6000
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and bool(c.card_def.civs & Civ.FIRE) and (c.card_def.power <= my_pw) and _can_deploy_card(engine, owner, c)]
    if not cands:
        return True
    if _interactive(ctx):
        return _open_choice(engine, owner.player_id, 'W05_PICK_MANA', 'CARD', '王闘竜皇 ボルシャック・ドラゴン', 'マナゾーンから出す火のクリーチャーを1体選んでもよい', candidates=cands, allow_pass=True, ctx=ctx, meta={'op': 'deploy'})
    pick = max(cands, key=lambda c: c.card_def.power)
    owner.mana_zone.remove(pick)
    owner.face_down_mana_uids.discard(pick.uid)
    _deploy_from_zone(engine, owner, pick, from_zone='MANA', ctx=ctx)
    return True
register_static_hook('dm25rp1_dm1', 'POWER_MOD', _bolshack_dm1_power, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_PLAY', _bolshack_dm1_battle, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_ATTACK', _bolshack_dm1_battle, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_BATTLE_WIN', _bolshack_dm1_battle_win, workstream=WS)
register_spec_override('promoy24_001', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, mode_count=0, modes=(), actions=()), workstream=WS)

def _great_jashin_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if _interactive(ctx):
        labels = ['カードを2枚引く', '相手のシールドを1つブレイクする', '自分のシールドを1つブレイクする']
        return _open_choice(engine, owner.player_id, 'W05_GREAT_JASHIN_MODE', 'MODE', '淵魂 グレート＝ジャシン帝', 'モードを1つ選ぶ', candidate_labels=labels, allow_pass=False, ctx=ctx)
    if opp.shields:
        engine._break_shields(owner, opp, 1, reason='淵魂 グレート＝ジャシン帝', allow_choose=False)
    else:
        engine._draw(owner, 2)
    return True

def _great_jashin_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        engine._draw(me, 2)
    elif idx == 1:
        if opp.shields:
            engine._break_shields(me, opp, 1, reason='淵魂 グレート＝ジャシン帝')
    elif me.shields:
        engine._break_shields(me, me, 1, reason='淵魂 グレート＝ジャシン帝')
    if engine.state.pending_choice is pc:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_001', 'ON_PLAY', _great_jashin_play, workstream=WS)
register_choice_handler('W05_GREAT_JASHIN_MODE', _great_jashin_mode_choice)
