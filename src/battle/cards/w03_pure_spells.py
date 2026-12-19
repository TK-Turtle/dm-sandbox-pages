from __future__ import annotations
import random
from typing import TYPE_CHECKING, Any, Callable
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import patch_spec, register_choice_handler, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WORKSTREAM = 'W03_pure_spells'
MAX_BZ_SLOTS = 12
_STEP_HANDLERS: dict[str, Callable[..., bool]] = {}

def _step_fn(key: str) -> Callable[[Callable[..., bool]], Callable[..., bool]]:

    def _dec(fn: Callable[..., bool]) -> Callable[..., bool]:
        _STEP_HANDLERS[key] = fn
        return fn
    return _dec

def _until_my_next_turn(engine: BattleEngine, me: PlayerZoneState) -> int:
    st = engine.state
    return st.global_turn + 1 if me.player_id == st.turn_player else st.global_turn

def _resolving_uids(engine: BattleEngine, source_card: CardInstance | None=None) -> set[int]:
    uids = {c.uid for c in engine.state.resolving_zone}
    if source_card is not None:
        uids.add(source_card.uid)
    return uids

def _fix_recycle_dest(engine: BattleEngine, source_card: CardInstance | None, ctx: dict[str, Any]) -> None:
    if source_card is None:
        return
    meta = engine.state.resolving_spell_meta.get(source_card.uid)
    if meta is None:
        return
    from_recycle = bool(ctx.get('from_recycle') or ctx.get('cast_from_zone') == 'GRAVE')
    if not from_recycle:
        log = engine.state.event_log
        if log and any(('リサイクル' in entry and source_card.name in entry for entry in log[-3:])):
            from_recycle = True
    if from_recycle:
        meta['dest'] = 'DECK_BOTTOM'
    elif meta.get('dest') == 'DECK_BOTTOM':
        meta['dest'] = 'GRAVE'

def _is_cast_from_st(engine: BattleEngine, source_card: CardInstance | None, ctx: dict[str, Any] | None=None) -> bool:
    if ctx and (ctx.get('from_st') or ctx.get('is_sst_active') or ctx.get('is_st_plus')):
        return True
    if source_card is None:
        return False
    st = engine.state
    for frame in st.shield_break_stack:
        if frame.get('resolving_spell_card') is source_card:
            return True
    meta = st.resolving_spell_meta.get(source_card.uid)
    if meta and meta.get('in_shield_frame'):
        return True
    log = st.event_log
    if not log:
        return False
    return any(('S・トリガー発動' in entry and f'《{source_card.name}》' in entry for entry in log[-5:]))

def _is_sst_active(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, ctx: dict[str, Any] | None=None) -> bool:
    if ctx and ctx.get('is_sst_active'):
        return True
    return len(me.shields) == 0 and _is_cast_from_st(engine, source_card, ctx)

def _is_stp_active(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, ctx: dict[str, Any] | None=None) -> bool:
    st = engine.state
    if ctx and ctx.get('is_st_plus'):
        active = True
    else:
        active = st.turn_player != me.player_id and (me.shields_broken_this_turn >= 2 or st.current_break_count >= 2) and _is_cast_from_st(engine, source_card, ctx)
    if active and source_card is not None:
        st.event_log.append(f'  -> S・トリガー・プラス発動: 《{source_card.name}》')
    return active

def _creature_attacked_this_turn(engine: BattleEngine, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_ddd_only'):
        return True
    st = engine.state
    if getattr(st, 'creature_attacked_this_turn', False):
        return True
    if st.pending_attacker_id is not None:
        return True
    for pl in st.players:
        for s in pl.battle_zone:
            if s.first_attack_done_turn == st.global_turn:
                return True
    return False

def _targetable_stacks(engine: BattleEngine, owner: PlayerZoneState, *, creature_only: bool=True, tapped_only: bool=False, untapped_only: bool=False, max_power: int | None=None, max_cost: int | None=None, min_cost: int | None=None, by_opp: bool=True) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in owner.battle_zone:
        if s.is_sealed:
            continue
        if creature_only and (not engine._is_stack_creature(owner, s)):
            continue
        if by_opp and engine._is_untargetable(owner, s):
            continue
        if tapped_only and (not s.tapped):
            continue
        if untapped_only and s.tapped:
            continue
        if max_power is not None and engine._stack_effective_power(owner, s) > max_power:
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if min_cost is not None and s.top_card.card_def.cost < min_cost:
            continue
        out.append(s)
    return out

def _all_stacks(engine: BattleEngine, owner: PlayerZoneState, *, creature_only: bool=True) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in list(owner.battle_zone):
        if s.is_sealed:
            continue
        if creature_only and (not engine._is_stack_creature(owner, s)):
            continue
        out.append(s)
    return out

def _move_stack_to_hand(engine: BattleEngine, owner: PlayerZoneState, stack: ElementStack, reason: str) -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    for c in stack.all_cards():
        c.tapped = False
        owner.hand.append(c)
    for sc in list(stack.seals):
        sc.tapped = False
        owner.graveyard.append(sc)
    stack.seals.clear()
    engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》を手札へ戻した')
    return True

def _move_stack_to_mana(engine: BattleEngine, owner: PlayerZoneState, stack: ElementStack, reason: str) -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    for c in stack.all_cards():
        engine._put_to_mana(owner, c)
    for sc in list(stack.seals):
        sc.tapped = False
        owner.graveyard.append(sc)
    stack.seals.clear()
    engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》をマナゾーンへ置いた')
    return True

def _move_stack_to_shield(engine: BattleEngine, owner: PlayerZoneState, stack: ElementStack, reason: str, *, face_up: bool=False) -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    for c in stack.all_cards():
        c.tapped = False
        owner.shields.append(c)
        if face_up:
            owner.face_up_shield_uids.add(c.uid)
    for sc in list(stack.seals):
        sc.tapped = False
        owner.graveyard.append(sc)
    stack.seals.clear()
    engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》をシールド化')
    return True

def _move_stack_to_deck(engine: BattleEngine, owner: PlayerZoneState, stack: ElementStack, *, top: bool=False, reason: str='') -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    cards = stack.all_cards()
    for c in cards:
        c.tapped = False
    if top:
        for c in reversed(cards):
            owner.deck.insert(0, c)
    else:
        owner.deck.extend(cards)
    for sc in list(stack.seals):
        sc.tapped = False
        owner.graveyard.append(sc)
    stack.seals.clear()
    pos = '山札の上' if top else '山札の下'
    engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》を{pos}へ置いた')
    return True

def _mill(engine: BattleEngine, owner: PlayerZoneState, count: int) -> list[CardInstance]:
    milled: list[CardInstance] = []
    for _ in range(min(count, len(owner.deck))):
        c = owner.deck.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        milled.append(c)
        engine._on_card_milled(owner, c)
    if milled:
        engine._on_cards_put_to_grave(owner, milled)
    return milled

def _mana_boost(engine: BattleEngine, owner: PlayerZoneState, count: int, *, tapped: bool=False) -> list[CardInstance]:
    added: list[CardInstance] = []
    for _ in range(min(count, len(owner.deck))):
        c = owner.deck.pop(0)
        engine._put_to_mana(owner, c, force_tapped=tapped)
        added.append(c)
    return added

def _shieldize_top(engine: BattleEngine, owner: PlayerZoneState, count: int, *, face_up: bool=False) -> list[CardInstance]:
    added: list[CardInstance] = []
    for _ in range(min(count, len(owner.deck))):
        c = owner.deck.pop(0)
        c.tapped = False
        owner.shields.append(c)
        if face_up:
            owner.face_up_shield_uids.add(c.uid)
        added.append(c)
    return added

def _discard_card(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance, *, by_actor: PlayerZoneState | None=None) -> bool:
    if card not in owner.hand:
        return False
    owner.hand.remove(card)
    card.tapped = False
    owner.graveyard.append(card)
    if by_actor is not None and by_actor.player_id != owner.player_id:
        engine._on_opp_cards_discarded(by_actor, owner, [card])
    engine._on_cards_put_to_grave(owner, [card])
    return True

def _discard_random_opp(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, count: int) -> list[CardInstance]:
    st = engine.state
    discarded: list[CardInstance] = []
    for _ in range(min(count, len(opp.hand))):
        rng = random.Random(st.seed + st.global_turn * 173 + len(opp.hand) * 19 + len(discarded))
        idx = rng.randrange(len(opp.hand))
        c = opp.hand[idx]
        if _discard_card(engine, opp, c, by_actor=me):
            discarded.append(c)
    return discarded

def _twinpact_spell_view(cd: CardDef) -> CardDef | None:
    if cd.spell_side_cost is None and (not cd.spell_side_text):
        return None
    return CardDef(card_id=cd.card_id, numeric_id=cd.numeric_id, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, civs=cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs, cost=cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost, text=cd.spell_side_text or cd.text)

def _twinpact_spell_has_st(cd: CardDef) -> bool:
    sv = _twinpact_spell_view(cd)
    if sv is None:
        return False
    sp = get_compiled_spec(sv)
    return bool(sp.shield_trigger or sp.super_shield_trigger or sp.shield_trigger_plus or ('S・トリガー' in (cd.spell_side_text or '')))

def _return_card_to_origin(engine: BattleEngine, me: PlayerZoneState, card: CardInstance, from_zone: str) -> None:
    opp = engine.state.players[1 - me.player_id]
    if from_zone == 'HAND':
        me.hand.append(card)
    elif from_zone == 'GRAVE':
        me.graveyard.append(card)
    elif from_zone == 'OPP_GRAVE':
        opp.graveyard.append(card)
    elif from_zone == 'MANA':
        engine._put_to_mana(me, card)
    elif from_zone == 'DECK':
        me.deck.append(card)
    else:
        me.hand.append(card)

def _apply_free_deploy_modifiers(engine: BattleEngine, me: PlayerZoneState, stack: ElementStack | None, *, grant_sa: bool=False, grant_blocker: bool=False, grant_blocker_mode: str='', eot_destroy: bool=False, eot_mana: bool=False) -> None:
    if stack is None:
        return
    st = engine.state
    if grant_sa:
        stack.temp_sa_turn = me.turn_count
    mode = grant_blocker_mode or ('UNTIL_NEXT_TURN' if grant_blocker else '')
    if mode == 'THIS_TURN':
        stack.granted_blocker_until_global_turn = max(stack.granted_blocker_until_global_turn, st.global_turn)
    elif mode == 'UNTIL_NEXT_TURN':
        stack.granted_blocker_until_global_turn = max(stack.granted_blocker_until_global_turn, _until_my_next_turn(engine, me))
    elif mode == 'UNTIL_NEXT_TURN_COMPAT':
        stack.granted_blocker_until_global_turn = max(stack.granted_blocker_until_global_turn, _until_my_next_turn(engine, me))
        stack.granted_blocker = True
    if eot_destroy:
        setattr(stack, 'w03_eot_destroy_turn', st.global_turn)
    if eot_mana:
        setattr(stack, 'w03_eot_mana_turn', st.global_turn)

def _play_free_card(engine: BattleEngine, me: PlayerZoneState, card: CardInstance, from_zone: str, *, spell_to_deck_bottom: bool=False, grant_sa: bool=False, grant_blocker: bool=False, grant_blocker_mode: str='', eot_destroy: bool=False, eot_mana: bool=False, as_spell_side: bool=False, evo_target: ElementStack | None=None) -> ElementStack | None:
    st = engine.state
    opp = st.players[1 - me.player_id]
    cd = card.card_def
    card_owner = opp if from_zone == 'OPP_GRAVE' else me
    if from_zone == 'HAND' and card in me.hand:
        me.hand.remove(card)
    elif from_zone == 'GRAVE' and card in me.graveyard:
        me.graveyard.remove(card)
    elif from_zone == 'OPP_GRAVE':
        if card in opp.graveyard:
            opp.graveyard.remove(card)
    elif from_zone == 'MANA' and card in me.mana_zone:
        me.mana_zone.remove(card)
        me.face_down_mana_uids.discard(card.uid)
    card.tapped = False
    if cd.card_type == CardType.SPELL or as_spell_side:
        sp_cd = _twinpact_spell_view(cd) if as_spell_side else cd
        eff_cost = sp_cd.cost if sp_cd is not None else cd.cost
        if not engine._can_player_cast_spell(me, spell_cost=eff_cost):
            _return_card_to_origin(engine, me, card, from_zone)
            st.event_log.append(f'  -> 呪文ロックにより《{card.name}》を唱えられない')
            return None
        me.spells_cast_this_turn += 1
        dest = 'DECK_BOTTOM' if spell_to_deck_bottom else 'GRAVE'
        engine._begin_resolving_spell(me, card, dest_owner_id=card_owner.player_id, dest=dest, spell_spec=get_compiled_spec(sp_cd) if sp_cd is not None else None)
        payload: dict[str, Any] = {'resolving_dest': dest}
        if as_spell_side:
            payload['as_spell_side'] = True
        engine._enqueue_trigger(owner_id=me.player_id, trigger_type='SPELL_RESOLVE', source_card=card, payload=payload)
        st.event_log.append(f'  -> コストを支払わず呪文《{(sp_cd.name if sp_cd else card.name)}》を詠唱')
        return None
    if cd.card_type == CardType.CASTLE:
        me.shields.append(card)
        me.face_up_shield_uids.add(card.uid)
        engine._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=card)
        st.event_log.append(f'  -> コストを支払わず城《{card.name}》を要塞化')
        return None
    if cd.card_type == CardType.CREATURE:
        if not engine._can_player_play_creature(me):
            _return_card_to_origin(engine, me, card, from_zone)
            st.event_log.append(f'  -> クリーチャー回数制限により《{card.name}》を出せない')
            return None
        if evo_target is None and len(me.battle_zone) >= MAX_BZ_SLOTS:
            _return_card_to_origin(engine, me, card, from_zone)
            return None
    if cd.is_pure_evolution() and evo_target is None:
        cands = [s for s in me.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(me, s))]
        if not cands:
            _return_card_to_origin(engine, me, card, from_zone)
            return None
        evo_target = cands[0]
    stack = engine._enter_battle_zone(me, card, evo_target, from_zone=from_zone if from_zone in ('HAND', 'GRAVE', 'MANA', 'DECK', 'SHIELD') else 'HAND', paid_mana=False)
    _apply_free_deploy_modifiers(engine, me, stack, grant_sa=grant_sa, grant_blocker=grant_blocker, grant_blocker_mode=grant_blocker_mode, eot_destroy=eot_destroy, eot_mana=eot_mana)
    return stack

def _is_dragon_creature(cd: CardDef) -> bool:
    return cd.card_type == CardType.CREATURE and any(('ドラゴン' in r for r in cd.races))

def _is_demon_command(cd: CardDef) -> bool:
    return cd.card_type in (CardType.CREATURE, CardType.TAMASEED) and any(('デーモン・コマンド' in r for r in cd.races))

def _is_abyss_creature(cd: CardDef) -> bool:
    return cd.card_type == CardType.CREATURE and any(('アビス' in r for r in cd.races))

def _is_non_evo_creature(cd: CardDef) -> bool:
    return cd.card_type == CardType.CREATURE and (not cd.is_pure_evolution())

def _run_queue(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, queue: list[tuple[str, dict[str, Any]]], ctx: dict[str, Any]) -> bool:
    while queue:
        if engine.state.phase == 'GAME_OVER':
            return False
        step_key, params = queue.pop(0)
        fn = _STEP_HANDLERS[step_key]
        opened = fn(engine, me, source_card, params, queue, ctx)
        if opened:
            return True
    engine._check_state_based_actions()
    return False

def _open_w03_choice(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, *, choice_kind: str, prompt: str, candidates: list[CardInstance], labels: list[str], target_ids: list[int | None] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', handler_key: str, handler_data: dict[str, Any], queue: list[tuple[str, dict[str, Any]]], ctx: dict[str, Any], owner_id: int | None=None) -> bool:
    ret_phase = ctx.get('return_phase') or engine.state.phase
    ret_dp = ctx.get('return_decision_player')
    if ret_dp is None:
        ret_dp = engine.state.decision_player
    engine._open_effect_choice(PendingChoice(effect_id='W03_CHOICE', choice_kind=choice_kind, source_card_name=source_card.name if source_card else '呪文', prompt=prompt, candidates=candidates, target_instance_ids=target_ids if target_ids is not None else [None] * len(candidates), candidate_labels=labels, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, owner_id=me.player_id if owner_id is None else owner_id, meta={'handler_key': handler_key, 'handler_data': handler_data, 'queue': list(queue), 'ctx': dict(ctx), 'source_card': source_card, 'caster_id': me.player_id}))
    return True

def _on_w03_choice(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    meta = pc.meta
    hkey = str(meta['handler_key'])
    hdata = dict(meta.get('handler_data') or {})
    queue = list(meta.get('queue') or [])
    ctx = dict(meta.get('ctx') or {})
    source_card: CardInstance | None = meta.get('source_card')
    caster = engine.state.players[int(meta.get('caster_id', me.player_id))]
    res_fn = _CHOICE_RESOLVERS[hkey]
    opened = res_fn(engine, caster, me, opp, source_card, pc, act, hdata, queue, ctx)
    if opened:
        return True
    if _run_queue(engine, caster, source_card, queue, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True
_CHOICE_RESOLVERS: dict[str, Callable[..., bool]] = {}

def _choice_resolver(key: str) -> Callable[[Callable[..., bool]], Callable[..., bool]]:

    def _dec(fn: Callable[..., bool]) -> Callable[..., bool]:
        _CHOICE_RESOLVERS[key] = fn
        return fn
    return _dec
register_choice_handler('W03_CHOICE', _on_w03_choice)

def _start_mode_spell(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, ctx: dict[str, Any], *, modes: list[tuple[str, list[tuple[str, dict[str, Any]]]]], pick_count: int, allow_repeat: bool=True, optional_after: int | None=None, pre_queue: list[tuple[str, dict[str, Any]]] | None=None, post_queue: list[tuple[str, dict[str, Any]]] | None=None) -> bool:
    queue: list[tuple[str, dict[str, Any]]] = list(pre_queue or [])
    queue.append(('MODE_SELECT_LOOP', {'modes': modes, 'remaining': pick_count, 'allow_repeat': allow_repeat, 'optional_after': optional_after, 'selected': []}))
    if post_queue:
        queue.extend(post_queue)
    return _run_queue(engine, me, source_card, queue, ctx)

@_step_fn('MODE_SELECT_LOOP')
def _step_mode_select_loop(engine: BattleEngine, me: PlayerZoneState, source_card: CardInstance | None, params: dict[str, Any], queue: list[tuple[str, dict[str, Any]]], ctx: dict[str, Any]) -> bool:
    modes = params['modes']
    remaining = int(params['remaining'])
    allow_repeat = bool(params['allow_repeat'])
    optional_after = params.get('optional_after')
    selected: list[int] = list(params['selected'])
    if remaining <= 0:
        ordered = sorted(selected)
        mode_steps: list[tuple[str, dict[str, Any]]] = []
        for idx in ordered:
            mode_steps.extend(modes[idx][1])
        queue[:0] = mode_steps
        return False
    avail = [i for i in range(len(modes)) if allow_repeat or i not in selected]
    if not avail:
        ordered = sorted(selected)
        mode_steps = []
        for idx in ordered:
            mode_steps.extend(modes[idx][1])
        queue[:0] = mode_steps
        return False
    if not ctx.get('allow_interactive', True) or source_card is None:
        while remaining > 0 and avail:
            chosen_idx = avail[0]
            selected.append(chosen_idx)
            remaining -= 1
            if not allow_repeat:
                avail = [i for i in avail if i != chosen_idx]
        ordered = sorted(selected)
        mode_steps = []
        for idx in ordered:
            mode_steps.extend(modes[idx][1])
        queue[:0] = mode_steps
        return False
    allow_pass = optional_after is not None and len(selected) >= int(optional_after)
    return _open_w03_choice(engine, me, source_card, choice_kind='MODE', prompt=f"{source_card.name}: モードを選択（残り{remaining}回{('・任意' if allow_pass else '')}）", candidates=[source_card for _ in avail], labels=[f'[モード{i + 1}] {modes[i][0]}' for i in avail], allow_pass=allow_pass, pass_label='追加モードを選ばない', handler_key='MODE_SELECT_PICK', handler_data={'modes': modes, 'avail': avail, 'remaining': remaining, 'allow_repeat': allow_repeat, 'optional_after': optional_after, 'selected': selected}, queue=queue, ctx=ctx)

@_choice_resolver('MODE_SELECT_PICK')
def _res_mode_select_pick(engine: BattleEngine, caster: PlayerZoneState, me: PlayerZoneState, opp: PlayerZoneState, source_card: CardInstance | None, pc: PendingChoice, act: dict[str, Any], hdata: dict[str, Any], queue: list[tuple[str, dict[str, Any]]], ctx: dict[str, Any]) -> bool:
    if act['kind'] == 'PASS':
        queue.insert(0, ('MODE_SELECT_LOOP', {'modes': hdata['modes'], 'remaining': 0, 'allow_repeat': bool(hdata['allow_repeat']), 'optional_after': hdata.get('optional_after'), 'selected': list(hdata['selected'])}))
        return False
    avail: list[int] = hdata['avail']
    chosen_idx = avail[int(act['index'])]
    selected = list(hdata['selected']) + [chosen_idx]
    queue.insert(0, ('MODE_SELECT_LOOP', {'modes': hdata['modes'], 'remaining': int(hdata['remaining']) - 1, 'allow_repeat': bool(hdata['allow_repeat']), 'optional_after': hdata.get('optional_after'), 'selected': selected}))
    return False

@_step_fn('DRAW')
def _step_draw(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = int(p.get('count', 1))
    if p.get('per_own_creature'):
        n = sum((1 for s in me.battle_zone if not s.is_sealed and engine._is_stack_creature(me, s)))
    elif p.get('per_own_evo'):
        n = sum((1 for s in me.battle_zone if not s.is_sealed and engine._is_stack_creature(me, s) and s.is_evolution))
    if n > 0:
        engine._draw(me, n)
    return False

@_step_fn('MILL')
def _step_mill(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = int(p.get('count', 1))
    if p.get('optional') and ctx.get('allow_interactive', True) and (sc is not None) and me.deck:
        return _open_w03_choice(engine, me, sc, choice_kind='MODE', prompt=f'{sc.name}: 山札の上から{n}枚を墓地に置きますか？', candidates=[sc], labels=[f'山札の上から{n}枚を墓地に置く'], allow_pass=True, pass_label='置かない', handler_key='CONFIRM_MILL', handler_data={'count': n}, queue=q, ctx=ctx)
    _mill(engine, me, n)
    return False

@_choice_resolver('CONFIRM_MILL')
def _res_confirm_mill(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] != 'PASS':
        _mill(engine, caster, int(hdata['count']))
    return False

@_step_fn('MANA_BOOST')
def _step_mana_boost(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    _mana_boost(engine, me, int(p.get('count', 1)), tapped=bool(p.get('tapped', False)))
    return False

@_step_fn('SHIELD_TOP')
def _step_shield_top(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = int(p.get('count', 1))
    face_up = bool(p.get('face_up', False))
    if p.get('optional') and ctx.get('allow_interactive', True) and (sc is not None) and me.deck:
        return _open_w03_choice(engine, me, sc, choice_kind='MODE', prompt=f'{sc.name}: 山札の上から{n}枚をシールド化しますか？', candidates=[sc], labels=[f'山札の上から{n}枚をシールド化'], allow_pass=True, pass_label='しない', handler_key='CONFIRM_SHIELD_TOP', handler_data={'count': n, 'face_up': face_up}, queue=q, ctx=ctx)
    added = _shieldize_top(engine, me, n, face_up=face_up)
    if added and p.get('store_last_key'):
        ctx[str(p['store_last_key'])] = added[-1]
    return False

@_choice_resolver('CONFIRM_SHIELD_TOP')
def _res_confirm_shield_top(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] != 'PASS':
        _shieldize_top(engine, caster, int(hdata['count']), face_up=bool(hdata.get('face_up', False)))
    return False

@_step_fn('UNTAP_MANA')
def _step_untap_mana(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = int(p.get('count', 1))
    tapped = [c for c in me.mana_zone if c.tapped]
    if not tapped or n <= 0:
        return False
    if len(tapped) <= n or not ctx.get('allow_interactive', True):
        for c in tapped[:n]:
            c.tapped = False
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: アンタップするマナを選んでください（残り{n}枚）", candidates=tapped, labels=[f'[アンタップ] {c.name}' for c in tapped], allow_pass=False, handler_key='UNTAP_MANA_PICK', handler_data={'remaining': n}, queue=q, ctx=ctx)

@_choice_resolver('UNTAP_MANA_PICK')
def _res_untap_mana_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    c = pc.candidates[int(act['index'])]
    c.tapped = False
    rem = int(hdata.get('remaining', 1)) - 1
    if rem > 0:
        q.insert(0, ('UNTAP_MANA', {'count': rem}))
    return False

@_step_fn('DISCARD_RANDOM_OPP')
def _step_discard_random_opp(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    _discard_random_opp(engine, me, opp, int(p.get('count', 1)))
    return False

@_step_fn('DISCARD_ALL_DRAW_PLUS_1')
def _step_discard_all_draw_plus_1(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = len(me.hand)
    for c in list(me.hand):
        _discard_card(engine, me, c)
    engine._draw(me, n + 1)
    return False

@_step_fn('DISCARD_SELF')
def _step_discard_self(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    if not me.hand:
        if p.get('store_cost_key'):
            ctx[str(p['store_cost_key'])] = None
        if p.get('store_card_key'):
            ctx[str(p['store_card_key'])] = None
        return False
    if p.get('only_if_no_evo'):
        has_evo = any((not s.is_sealed and engine._is_stack_creature(me, s) and s.is_evolution for s in me.battle_zone))
        if has_evo:
            return False
    if not ctx.get('allow_interactive', True) or len(me.hand) == 1:
        c = me.hand[0]
        _discard_card(engine, me, c)
        if p.get('store_cost_key'):
            ctx[str(p['store_cost_key'])] = c.card_def.cost
        if p.get('store_card_key'):
            ctx[str(p['store_card_key'])] = c
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 捨てる手札を1枚選んでください", candidates=list(me.hand), labels=[f'[捨てる] {c.name}（コスト{c.card_def.cost}）' for c in me.hand], allow_pass=False, handler_key='DISCARD_SELF_PICK', handler_data=dict(p), queue=q, ctx=ctx)

@_choice_resolver('DISCARD_SELF_PICK')
def _res_discard_self_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    c = pc.candidates[int(act['index'])]
    _discard_card(engine, caster, c)
    if hdata.get('store_cost_key'):
        ctx[str(hdata['store_cost_key'])] = c.card_def.cost
    if hdata.get('store_card_key'):
        ctx[str(hdata['store_card_key'])] = c
    return False

@_step_fn('HAND_TO_SHIELD')
def _step_hand_to_shield(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    if not me.hand:
        return False
    if not ctx.get('allow_interactive', True) or len(me.hand) == 1:
        c = me.hand.pop(0)
        c.tapped = False
        me.shields.append(c)
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: シールド化する手札を1枚選んでください", candidates=list(me.hand), labels=[f'[シールド化] {c.name}' for c in me.hand], allow_pass=False, handler_key='HAND_TO_SHIELD_PICK', handler_data={}, queue=q, ctx=ctx)

@_choice_resolver('HAND_TO_SHIELD_PICK')
def _res_hand_to_shield_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    c = pc.candidates[int(act['index'])]
    if c in caster.hand:
        caster.hand.remove(c)
        c.tapped = False
        caster.shields.append(c)
    return False

@_step_fn('HAND_TO_DECK')
def _step_hand_to_deck(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    count = int(p.get('count', 1))
    pos = str(p.get('pos', 'TOP'))
    if not me.hand or count <= 0:
        return False
    if not ctx.get('allow_interactive', True):
        for _ in range(min(count, len(me.hand))):
            c = me.hand.pop()
            c.tapped = False
            if pos == 'BOTTOM':
                me.deck.append(c)
            else:
                me.deck.insert(0, c)
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 山札に置く手札を1枚選んでください（残り{count}枚）", candidates=list(me.hand), labels=[f'[山札へ] {c.name}' for c in me.hand], allow_pass=False, handler_key='HAND_TO_DECK_PICK', handler_data={'remaining': count, 'pos': pos}, queue=q, ctx=ctx)

@_choice_resolver('HAND_TO_DECK_PICK')
def _res_hand_to_deck_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    c = pc.candidates[int(act['index'])]
    pos = str(hdata.get('pos', 'TOP'))
    rem = int(hdata.get('remaining', 1)) - 1
    if c in caster.hand:
        caster.hand.remove(c)
        c.tapped = False
        if pos == 'TOP_OR_BOTTOM' and ctx.get('allow_interactive', True):
            return _open_w03_choice(engine, caster, sc, choice_kind='MODE', prompt=f'《{c.name}》を山札の上と下のどちらに置きますか？', candidates=[c, c], labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, handler_key='HAND_TO_DECK_POS', handler_data={'card': c, 'remaining': rem, 'pos': pos}, queue=q, ctx=ctx)
        if pos == 'BOTTOM':
            caster.deck.append(c)
        else:
            caster.deck.insert(0, c)
    if rem > 0 and caster.hand:
        q.insert(0, ('HAND_TO_DECK', {'count': rem, 'pos': pos}))
    return False

@_choice_resolver('HAND_TO_DECK_POS')
def _res_hand_to_deck_pos(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    c: CardInstance = hdata['card']
    if int(act['index']) == 0:
        caster.deck.insert(0, c)
    else:
        caster.deck.append(c)
    rem = int(hdata.get('remaining', 0))
    if rem > 0 and caster.hand:
        q.insert(0, ('HAND_TO_DECK', {'count': rem, 'pos': hdata['pos']}))
    return False

@_step_fn('TAP_ALL_OPP')
def _step_tap_all_opp(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    for s in _all_stacks(engine, opp, creature_only=True):
        engine._set_stack_tapped(opp, s, True)
    return False

@_step_fn('BOUNCE_ALL_OPP')
def _step_bounce_all_opp(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    creature_only = bool(p.get('creature_only', False))
    for s in _all_stacks(engine, opp, creature_only=creature_only):
        _move_stack_to_hand(engine, opp, s, sc.name if sc else '呪文')
    return False

@_step_fn('POWER_ALL_OPP')
def _step_power_all_opp(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    delta = int(p.get('delta', 0))
    if p.get('per_my_grave'):
        res_uids = _resolving_uids(engine, sc)
        grave_cnt = sum((1 for c in me.graveyard if c.uid not in res_uids))
        delta = -1000 * grave_cnt
    for s in _all_stacks(engine, opp, creature_only=True):
        s.power_mod_turn += delta
    engine._check_state_based_actions()
    return False

@_step_fn('LOCK_OPP_SPELL')
def _step_lock_opp_spell(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    until_t = _until_my_next_turn(engine, me) + 1
    opp.spell_locked_until_global_turn = max(opp.spell_locked_until_global_turn, until_t)
    engine.state.event_log.append(f"  -> {(sc.name if sc else '呪文')}: 次の自分ターン開始まで相手は呪文を唱えられない")
    return False

@_step_fn('TARGET_STACK')
def _step_target_stack(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    st = engine.state
    opp = st.players[1 - me.player_id]
    scope = str(p.get('scope', 'OPP'))
    creature_only = bool(p.get('creature_only', True))
    max_power = p.get('max_power')
    max_cost = p.get('max_cost')
    if p.get('max_cost_from_ctx'):
        max_cost = ctx.get(str(p['max_cost_from_ctx']))
        if max_cost is None:
            return False
    tapped_only = bool(p.get('tapped_only', False))
    untapped_only = bool(p.get('untapped_only', False))
    count = int(p.get('count', 1))
    if p.get('count_per_hand'):
        count = len(me.hand)
    elif p.get('count_per_own_creature'):
        count = sum((1 for s in me.battle_zone if not s.is_sealed and engine._is_stack_creature(me, s)))
    if count <= 0:
        return False
    exclude_ids = set(p.get('exclude_ids') or ())
    cands: list[tuple[PlayerZoneState, ElementStack]] = []
    if scope in ('OPP', 'ANY'):
        for s in _targetable_stacks(engine, opp, creature_only=creature_only, tapped_only=tapped_only, untapped_only=untapped_only, max_power=max_power, max_cost=max_cost, by_opp=not bool(p.get('opp_chooses', False))):
            if s.instance_id not in exclude_ids:
                cands.append((opp, s))
    if scope in ('SELF', 'ANY'):
        for s in _targetable_stacks(engine, me, creature_only=creature_only, tapped_only=tapped_only, untapped_only=untapped_only, max_power=max_power, max_cost=max_cost, by_opp=False):
            if s.instance_id not in exclude_ids:
                cands.append((me, s))
    if not cands:
        return False
    allow_pass = bool(p.get('optional', False) or p.get('up_to', False))
    chooser_id = opp.player_id if p.get('opp_chooses') else me.player_id
    if not ctx.get('allow_interactive', True):
        for target_owner, target_stack in cands[:count]:
            _apply_stack_action(engine, me, opp, sc, target_owner, target_stack, p, ctx)
        engine._check_state_based_actions()
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=str(p.get('prompt') or f"{(sc.name if sc else '呪文')}: 対象を選んでください（残り{count}）"), candidates=[s.top_card for _, s in cands], labels=[f"{('相手' if ow.player_id != me.player_id else '自分')}: {s.top_card.name} (P{engine._stack_effective_power(ow, s)}/C{s.top_card.card_def.cost})" for ow, s in cands], target_ids=[s.instance_id for _, s in cands], allow_pass=allow_pass, handler_key='TARGET_STACK_PICK', handler_data={'params': dict(p), 'remaining': count, 'owners': [ow.player_id for ow, _ in cands]}, queue=q, ctx=ctx, owner_id=chooser_id)

def _apply_stack_action(engine: BattleEngine, caster: PlayerZoneState, opp: PlayerZoneState, sc: CardInstance | None, target_owner: PlayerZoneState, stack: ElementStack, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    st = engine.state
    op = str(p['op'])
    reason = sc.name if sc else '呪文'
    if p.get('store_cost_key'):
        ctx[str(p['store_cost_key'])] = stack.top_card.card_def.cost
    if p.get('store_stack_key'):
        ctx[str(p['store_stack_key'])] = (target_owner.player_id, stack.instance_id)
    if op == 'DESTROY':
        engine._destroy_stack(target_owner, stack)
    elif op == 'BOUNCE':
        _move_stack_to_hand(engine, target_owner, stack, reason)
    elif op == 'MANA':
        _move_stack_to_mana(engine, target_owner, stack, reason)
    elif op == 'SHIELD':
        _move_stack_to_shield(engine, target_owner, stack, reason)
    elif op == 'TAP':
        engine._set_stack_tapped(target_owner, stack, True)
        if p.get('cannot_untap'):
            until_t = _until_my_next_turn(engine, caster)
            stack.cannot_untap_until_global_turn = max(stack.cannot_untap_until_global_turn, until_t)
    elif op == 'UNTAP_BUFF_BLOCKER':
        engine._set_stack_tapped(target_owner, stack, False)
        if p.get('power_plus'):
            delta = int(p['power_plus'])
            stack.power_mod_turn += delta
            if p.get('until_next_own_turn'):
                until_t = _until_my_next_turn(engine, caster)
                buffs = getattr(stack, 'w03_power_buffs_until_global_turn', None)
                if buffs is None:
                    buffs = []
                    setattr(stack, 'w03_power_buffs_until_global_turn', buffs)
                buffs.append((until_t, delta))
                if hasattr(stack, 'power_mod_until_global_turn'):
                    stack.power_mod_until_global_turn = max(getattr(stack, 'power_mod_until_global_turn', -1), until_t)
        if p.get('blocker'):
            until_t = _until_my_next_turn(engine, caster)
            stack.granted_blocker_until_global_turn = max(stack.granted_blocker_until_global_turn, until_t)
        if p.get('cant_leave'):
            target_owner.cannot_leave_until[stack.instance_id] = target_owner.turn_count + 1
    elif op == 'FREEZE':
        until_t = _until_my_next_turn(engine, caster)
        stack.freeze_until_global_turn = max(stack.freeze_until_global_turn, until_t)
        stack.cannot_attack_until_global_turn = max(stack.cannot_attack_until_global_turn, until_t)
    elif op == 'POWER_MOD':
        delta = int(p.get('delta', 0))
        if p.get('per_my_grave'):
            res_uids = _resolving_uids(engine, sc)
            grave_cnt = sum((1 for c in caster.graveyard if c.uid not in res_uids))
            delta = -1000 * grave_cnt
        elif p.get('double_power'):
            delta = engine._stack_effective_power(target_owner, stack)
        stack.power_mod_turn += delta
        if p.get('until_next_own_turn') and delta:
            until_t = _until_my_next_turn(engine, caster)
            buffs = getattr(stack, 'w03_power_buffs_until_global_turn', None)
            if buffs is None:
                buffs = []
                setattr(stack, 'w03_power_buffs_until_global_turn', buffs)
            buffs.append((until_t, delta))
            if hasattr(stack, 'power_mod_until_global_turn'):
                stack.power_mod_until_global_turn = max(getattr(stack, 'power_mod_until_global_turn', -1), until_t)
        if p.get('powered_breaker'):
            stack.powered_breaker_until_turn = max(stack.powered_breaker_until_turn, st.global_turn)
        if p.get('extra_breakers'):
            stack.extra_breakers_until_global_turn = max(stack.extra_breakers_until_global_turn, st.global_turn)
            stack.extra_breakers_value += int(p['extra_breakers'])
        if p.get('grant_sa'):
            stack.temp_sa_turn = target_owner.turn_count
        if p.get('tap_first'):
            engine._set_stack_tapped(target_owner, stack, True)
        if p.get('cant_attack_players'):
            setattr(stack, 'w03_cant_attack_players_turn', st.global_turn)
        if p.get('taunt'):
            setattr(stack, 'w03_taunt_until_global_turn', _until_my_next_turn(engine, caster))
        if p.get('on_break_shieldize'):
            setattr(stack, 'w03_on_break_shieldize_turn', st.global_turn)
        engine._check_state_based_actions()
    elif op in ('DECK_TOP_OR_BOTTOM', 'DECK_TOP_OR_BOTTOM_OPP_CHOOSE'):
        _move_stack_to_deck(engine, target_owner, stack, top=bool(p.get('top', False)), reason=reason)

@_step_fn('DODONGA_SST_SHIELD_BURN')
def _step_dodonga_sst_shield_burn(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    cands: list[tuple[PlayerZoneState, CardInstance]] = []
    for sh in opp.shields:
        cands.append((opp, sh))
    for sh in me.shields:
        cands.append((me, sh))
    if not cands:
        return False
    if not ctx.get('allow_interactive', True):
        ow, sh = cands[0]
        ow.shields.remove(sh)
        ow.face_up_shield_uids.discard(sh.uid)
        sh.tapped = False
        ow.graveyard.append(sh)
        engine._on_cards_put_to_grave(ow, [sh])
        engine.state.event_log.append(f'  -> ドドンガ轟キャイエス({{xB}}): {ow.name}のシールド《{sh.name}》を墓地へ')
        return False
    labels = [f"[{('相手' if ow.player_id != me.player_id else '自分')}盾] {sh.name}（表向き）" if sh.uid in ow.face_up_shield_uids else f"[{('相手' if ow.player_id != me.player_id else '自分')}盾] シールド{idx + 1}（裏向き）" for idx, (ow, sh) in enumerate(cands)]
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else 'ドドンガ轟キャイエス')}({{xB}}): 墓地に置くシールドを選んでください（任意）", candidates=[sh for _, sh in cands], labels=labels, allow_pass=True, pass_label='置かない', handler_key='DODONGA_SST_SHIELD_PICK', handler_data={'owners': [ow.player_id for ow, _ in cands]}, queue=q, ctx=ctx)

@_choice_resolver('DODONGA_SST_SHIELD_PICK')
def _res_dodonga_sst_shield_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    idx = int(act['index'])
    sh = pc.candidates[idx]
    ow = engine.state.players[int(hdata['owners'][idx])]
    if sh in ow.shields:
        ow.shields.remove(sh)
        ow.face_up_shield_uids.discard(sh.uid)
        sh.tapped = False
        ow.graveyard.append(sh)
        engine._on_cards_put_to_grave(ow, [sh])
        engine.state.event_log.append(f'  -> ドドンガ轟キャイエス({{xB}}): {ow.name}のシールド《{sh.name}》を墓地へ')
    return False

@_choice_resolver('TARGET_STACK_PICK')
def _res_target_stack_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    idx = int(act['index'])
    tid = pc.target_instance_ids[idx]
    owner_id = int(hdata['owners'][idx])
    target_owner = engine.state.players[owner_id]
    stack = target_owner.find_stack(int(tid)) if tid is not None else None
    p = dict(hdata['params'])
    if stack is not None:
        if p.get('op') == 'DECK_TOP_OR_BOTTOM_OPP_CHOOSE' and ctx.get('allow_interactive', True):
            return _open_w03_choice(engine, caster, sc, choice_kind='MODE', prompt=f'《{stack.top_card.name}》を山札の上と下のどちらに置きますか？', candidates=[stack.top_card, stack.top_card], labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, handler_key='STACK_DECK_POS', handler_data={'owner_id': owner_id, 'instance_id': stack.instance_id}, queue=q, ctx=ctx, owner_id=target_owner.player_id)
        _apply_stack_action(engine, caster, engine.state.players[1 - caster.player_id], sc, target_owner, stack, p, ctx)
    rem = int(hdata['remaining']) - 1
    if rem > 0:
        p2 = dict(p)
        p2['count'] = rem
        p2.pop('count_per_hand', None)
        p2.pop('count_per_own_creature', None)
        if tid is not None:
            ex = list(p2.get('exclude_ids') or [])
            ex.append(int(tid))
            p2['exclude_ids'] = ex
        q.insert(0, ('TARGET_STACK', p2))
    if ctx.pop('_dodonga_pending_burn', 0) > 0:
        q.insert(0, ('DODONGA_SST_SHIELD_BURN', {}))
    return False

@_choice_resolver('STACK_DECK_POS')
def _res_stack_deck_pos(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    ow = engine.state.players[int(hdata['owner_id'])]
    s = ow.find_stack(int(hdata['instance_id']))
    if s is not None:
        _move_stack_to_deck(engine, ow, s, top=int(act['index']) == 0, reason=sc.name if sc else '呪文')
    return False

@_step_fn('BATTLE_PAIR')
def _step_battle_pair(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    own_cands = _targetable_stacks(engine, me, creature_only=True, by_opp=False)
    opp_cands = _targetable_stacks(engine, opp, creature_only=True, by_opp=True)
    if p.get('any_two'):
        all_cands: list[tuple[PlayerZoneState, ElementStack]] = [(me, s) for s in own_cands] + [(opp, s) for s in opp_cands]
        if len(all_cands) < 2:
            return False
        if not ctx.get('allow_interactive', True):
            (o1, s1), (o2, s2) = (all_cands[0], all_cands[1])
            engine._resolve_creature_battle(o1, s1, o2, s2)
            return False
        return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: バトルさせる1体目のクリーチャーを選んでください", candidates=[s.top_card for _, s in all_cands], labels=[f"{('相手' if ow.player_id != me.player_id else '自分')}: {s.top_card.name} (P{engine._stack_effective_power(ow, s)})" for ow, s in all_cands], target_ids=[s.instance_id for _, s in all_cands], allow_pass=bool(p.get('optional', False)), handler_key='BATTLE_ANY_FIRST', handler_data={'owners': [ow.player_id for ow, _ in all_cands]}, queue=q, ctx=ctx)
    if p.get('use_stored_own'):
        stored = ctx.get(str(p['use_stored_own']))
        if not stored:
            return False
        s_own = me.find_stack(int(stored[1]))
        if s_own is None or not opp_cands:
            return False
        if not ctx.get('allow_interactive', True):
            engine._resolve_creature_battle(me, s_own, opp, opp_cands[0])
            return False
        return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: バトルさせる相手クリーチャーを選んでください", candidates=[s.top_card for s in opp_cands], labels=[f'相手: {s.top_card.name} (P{engine._stack_effective_power(opp, s)})' for s in opp_cands], target_ids=[s.instance_id for s in opp_cands], allow_pass=bool(p.get('optional', False)), handler_key='BATTLE_PAIR_OPP', handler_data={'own_id': s_own.instance_id}, queue=q, ctx=ctx)
    if not own_cands or not opp_cands:
        return False
    if not ctx.get('allow_interactive', True):
        engine._resolve_creature_battle(me, own_cands[0], opp, opp_cands[0])
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: バトルさせる自分のクリーチャーを選んでください", candidates=[s.top_card for s in own_cands], labels=[f'自分: {s.top_card.name} (P{engine._stack_effective_power(me, s)})' for s in own_cands], target_ids=[s.instance_id for s in own_cands], allow_pass=bool(p.get('optional', False)), handler_key='BATTLE_PAIR_OWN', handler_data={'optional': bool(p.get('optional', False))}, queue=q, ctx=ctx)

@_choice_resolver('BATTLE_PAIR_OWN')
def _res_battle_pair_own(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    own_id = pc.target_instance_ids[int(act['index'])]
    opp_p = engine.state.players[1 - caster.player_id]
    opp_cands = _targetable_stacks(engine, opp_p, creature_only=True, by_opp=True)
    if not opp_cands or own_id is None:
        return False
    return _open_w03_choice(engine, caster, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: バトルさせる相手のクリーチャーを選んでください", candidates=[s.top_card for s in opp_cands], labels=[f'相手: {s.top_card.name} (P{engine._stack_effective_power(opp_p, s)})' for s in opp_cands], target_ids=[s.instance_id for s in opp_cands], allow_pass=False, handler_key='BATTLE_PAIR_OPP', handler_data={'own_id': int(own_id)}, queue=q, ctx=ctx)

@_choice_resolver('BATTLE_PAIR_OPP')
def _res_battle_pair_opp(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    own_s = caster.find_stack(int(hdata['own_id']))
    opp_p = engine.state.players[1 - caster.player_id]
    opp_id = pc.target_instance_ids[int(act['index'])]
    opp_s = opp_p.find_stack(int(opp_id)) if opp_id is not None else None
    if own_s is not None and opp_s is not None:
        engine._resolve_creature_battle(caster, own_s, opp_p, opp_s)
    return False

@_choice_resolver('BATTLE_ANY_FIRST')
def _res_battle_any_first(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    idx = int(act['index'])
    first_owner_id = int(hdata['owners'][idx])
    first_id = pc.target_instance_ids[idx]
    if first_id is None:
        return False
    opp_p = engine.state.players[1 - caster.player_id]
    rem_cands: list[tuple[PlayerZoneState, ElementStack]] = []
    for ow, by_opp in ((caster, False), (opp_p, True)):
        for s in _targetable_stacks(engine, ow, creature_only=True, by_opp=by_opp):
            if ow.player_id == first_owner_id and s.instance_id == int(first_id):
                continue
            rem_cands.append((ow, s))
    if not rem_cands:
        return False
    return _open_w03_choice(engine, caster, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: バトルさせる2体目のクリーチャーを選んでください", candidates=[s.top_card for _, s in rem_cands], labels=[f"{('相手' if ow.player_id != caster.player_id else '自分')}: {s.top_card.name} (P{engine._stack_effective_power(ow, s)})" for ow, s in rem_cands], target_ids=[s.instance_id for _, s in rem_cands], allow_pass=False, handler_key='BATTLE_ANY_SECOND', handler_data={'first_owner_id': first_owner_id, 'first_id': int(first_id), 'owners': [ow.player_id for ow, _ in rem_cands]}, queue=q, ctx=ctx)

@_choice_resolver('BATTLE_ANY_SECOND')
def _res_battle_any_second(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    idx = int(act['index'])
    ow1 = engine.state.players[int(hdata['first_owner_id'])]
    s1 = ow1.find_stack(int(hdata['first_id']))
    ow2 = engine.state.players[int(hdata['owners'][idx])]
    tid2 = pc.target_instance_ids[idx]
    s2 = ow2.find_stack(int(tid2)) if tid2 is not None else None
    if s1 is not None and s2 is not None:
        engine._resolve_creature_battle(ow1, s1, ow2, s2)
    return False

@_step_fn('RECOVER_ZONE')
def _step_recover_zone(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    zone_name = str(p.get('zone', 'GRAVE'))
    src_list = me.graveyard if zone_name == 'GRAVE' else me.mana_zone
    creature_only = bool(p.get('creature_only', False))
    cands = [c for c in src_list if not creature_only or c.card_def.card_type == CardType.CREATURE]
    if not cands:
        if p.get('store_card_key'):
            ctx[str(p['store_card_key'])] = None
        return False
    if not ctx.get('allow_interactive', True):
        c = cands[-1]
        src_list.remove(c)
        if zone_name == 'MANA':
            me.face_down_mana_uids.discard(c.uid)
        c.tapped = False
        me.hand.append(c)
        if p.get('store_card_key'):
            ctx[str(p['store_card_key'])] = c
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: {('墓地' if zone_name == 'GRAVE' else 'マナゾーン')}から手札に戻すカードを選んでください", candidates=cands, labels=[f'[回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=bool(p.get('optional', False)), handler_key='RECOVER_ZONE_PICK', handler_data={'zone': zone_name, 'store_card_key': p.get('store_card_key')}, queue=q, ctx=ctx)

@_choice_resolver('RECOVER_ZONE_PICK')
def _res_recover_zone_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        if hdata.get('store_card_key'):
            ctx[str(hdata['store_card_key'])] = None
        return False
    c = pc.candidates[int(act['index'])]
    zone_name = str(hdata['zone'])
    src_list = caster.graveyard if zone_name == 'GRAVE' else caster.mana_zone
    if c in src_list:
        src_list.remove(c)
        if zone_name == 'MANA':
            caster.face_down_mana_uids.discard(c.uid)
        c.tapped = False
        caster.hand.append(c)
    if hdata.get('store_card_key'):
        ctx[str(hdata['store_card_key'])] = c
    return False

@_step_fn('PLAY_FREE')
def _step_play_free(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    zones: list[str] = list(p.get('zones', ['HAND']))
    max_cost = p.get('max_cost')
    if p.get('max_cost_eq_mana'):
        max_cost = len(me.mana_zone)
    elif p.get('max_cost_lt_mana'):
        max_cost = len(me.mana_zone) - 1
    budget = p.get('total_cost_budget')
    max_picks = int(p.get('max_picks', 1))
    if max_picks <= 0 or (budget is not None and int(budget) < 0):
        return False
    kind = str(p.get('kind', 'CREATURE'))
    civ_filter: Civ = p.get('civ_filter', Civ.NONE)

    def _can_pure_evo(cd: CardDef) -> bool:
        if not cd.is_pure_evolution():
            return True
        return any((not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(me, s)) for s in me.battle_zone))

    def _match_mode(cd: CardDef) -> tuple[bool, bool]:
        sv = _twinpact_spell_view(cd)
        if kind == 'NON_CREATURE':
            if cd.card_type != CardType.CREATURE:
                ok_c = (max_cost is None or cd.cost <= int(max_cost)) and (budget is None or cd.cost <= int(budget))
                ok_civ = civ_filter == Civ.NONE or bool(cd.civs & civ_filter)
                return (ok_c and ok_civ, False)
            if sv is not None:
                ok_c = (max_cost is None or sv.cost <= int(max_cost)) and (budget is None or sv.cost <= int(budget))
                ok_civ = civ_filter == Civ.NONE or bool(sv.civs & civ_filter)
                return (ok_c and ok_civ, True)
            return (False, False)
        if kind == 'ST_CARD':
            sp = get_compiled_spec(cd)
            spell_st = _twinpact_spell_has_st(cd)
            if sv is not None:
                top_st = 'S・トリガー' in (cd.text or '')
            else:
                top_st = sp.shield_trigger or sp.super_shield_trigger or sp.shield_trigger_plus
            if top_st:
                ok_c = (max_cost is None or cd.cost <= int(max_cost)) and (budget is None or cd.cost <= int(budget))
                ok_civ = civ_filter == Civ.NONE or bool(cd.civs & civ_filter)
                if ok_c and ok_civ and _can_pure_evo(cd):
                    return (True, False)
            if spell_st and sv is not None:
                ok_c = (max_cost is None or sv.cost <= int(max_cost)) and (budget is None or sv.cost <= int(budget))
                ok_civ = civ_filter == Civ.NONE or bool(sv.civs & civ_filter)
                if ok_c and ok_civ:
                    return (True, True)
            return (False, False)
        if kind == 'SPELL':
            if cd.card_type == CardType.SPELL:
                if max_cost is not None and cd.cost > int(max_cost):
                    return (False, False)
                if budget is not None and cd.cost > int(budget):
                    return (False, False)
                if civ_filter != Civ.NONE and (not bool(cd.civs & civ_filter)):
                    return (False, False)
                return (True, False)
            if sv is not None:
                if max_cost is not None and sv.cost > int(max_cost):
                    return (False, False)
                if budget is not None and sv.cost > int(budget):
                    return (False, False)
                if civ_filter != Civ.NONE and (not bool(sv.civs & civ_filter)):
                    return (False, False)
                return (True, True)
            return (False, False)
        if max_cost is not None and cd.cost > int(max_cost):
            return (False, False)
        if budget is not None and cd.cost > int(budget):
            return (False, False)
        if civ_filter != Civ.NONE and (not bool(cd.civs & civ_filter)):
            return (False, False)
        if kind == 'CREATURE':
            return (cd.card_type == CardType.CREATURE and _can_pure_evo(cd), False)
        if kind == 'NON_EVO_CREATURE':
            return (_is_non_evo_creature(cd), False)
        if kind == 'CREATURE_OR_TAMASEED':
            return (cd.card_type in (CardType.CREATURE, CardType.TAMASEED) and _can_pure_evo(cd), False)
        if kind == 'DEMON_COMMAND':
            return (_is_demon_command(cd) and _can_pure_evo(cd), False)
        if kind == 'ABYSS_CREATURE':
            return (_is_abyss_creature(cd) and _can_pure_evo(cd), False)
        if kind == 'LIGHT_NON_EVO_DRAGON':
            return (_is_non_evo_creature(cd) and _is_dragon_creature(cd) and bool(cd.civs & Civ.LIGHT), False)
        return (_can_pure_evo(cd), False)
    res_uids = _resolving_uids(engine, sc)
    cands: list[tuple[str, CardInstance, bool]] = []
    for z in zones:
        src = me.hand if z == 'HAND' else me.graveyard if z == 'GRAVE' else me.mana_zone if z == 'MANA' else opp.graveyard
        for c in src:
            if z in ('GRAVE', 'OPP_GRAVE') and c.uid in res_uids:
                continue
            matched, as_sp = _match_mode(c.card_def)
            if matched:
                cands.append((z, c, as_sp))
    if not cands:
        return False
    allow_pass = bool(p.get('optional', False) or p.get('up_to', False) or budget is not None)
    if not ctx.get('allow_interactive', True):
        z, c, as_sp = cands[0]
        st_el = _play_free_card(engine, me, c, z, spell_to_deck_bottom=bool(p.get('spell_to_deck_bottom', False)), grant_sa=bool(p.get('grant_sa', False)), grant_blocker=bool(p.get('grant_blocker', False)), grant_blocker_mode=str(p.get('grant_blocker_mode', '')), eot_destroy=bool(p.get('eot_destroy', False)), eot_mana=bool(p.get('eot_mana', False)), as_spell_side=as_sp)
        if st_el is not None and p.get('store_stack_key'):
            ctx[str(p['store_stack_key'])] = (me.player_id, st_el.instance_id)
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: コストを支払わずに実行するカードを選んでください", candidates=[c for _, c, _ in cands], labels=[f"[{z}] {((c.card_def.spell_side_name or c.name) + '(呪文側)' if as_sp else c.name)}（コスト{(c.card_def.spell_side_cost if as_sp and c.card_def.spell_side_cost is not None else c.card_def.cost)}）" for z, c, as_sp in cands], allow_pass=allow_pass, handler_key='PLAY_FREE_PICK', handler_data={'params': dict(p), 'cand_zones': [z for z, _, _ in cands], 'cand_as_sp': [as_sp for _, _, as_sp in cands]}, queue=q, ctx=ctx)

def _maybe_open_neo_evo_choice(engine: BattleEngine, caster: PlayerZoneState, sc: CardInstance | None, card: CardInstance, from_zone: str, deploy_opts: dict[str, Any], q: list, ctx: dict) -> bool:
    cd = card.card_def
    is_neo = cd.is_neo_creature()
    is_pure = cd.is_pure_evolution()
    if not is_neo and (not is_pure) or not ctx.get('allow_interactive', True):
        return False
    bases = [s for s in caster.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(caster, s))]
    if not bases:
        return False
    if is_pure and len(bases) == 1:
        return False
    return _open_w03_choice(engine, caster, sc, choice_kind='TARGET_CREATURE', prompt=f'《{card.name}》: NEO進化元にするクリーチャーを選んでください（スキップで非進化）' if is_neo else f'《{card.name}》: 進化元にするクリーチャーを選んでください', candidates=[s.top_card for s in bases], labels=[f"[{('NEO進化' if is_neo else '進化')}] {s.top_card.name}の上 (P{engine._stack_effective_power(caster, s)})" for s in bases], target_ids=[s.instance_id for s in bases], allow_pass=bool(is_neo), pass_label='進化せずに出す', handler_key='NEO_EVO_PICK', handler_data={'card': card, 'from_zone': from_zone, 'deploy_opts': deploy_opts}, queue=q, ctx=ctx)

@_choice_resolver('NEO_EVO_PICK')
def _res_neo_evo_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    card: CardInstance = hdata['card']
    from_zone = str(hdata['from_zone'])
    opts = dict(hdata['deploy_opts'])
    evo_target: ElementStack | None = None
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        evo_target = caster.find_stack(int(tid)) if tid is not None else None
    st_el = _play_free_card(engine, caster, card, from_zone, spell_to_deck_bottom=bool(opts.get('spell_to_deck_bottom', False)), grant_sa=bool(opts.get('grant_sa', False)), grant_blocker=bool(opts.get('grant_blocker', False)), grant_blocker_mode=str(opts.get('grant_blocker_mode', '')), eot_destroy=bool(opts.get('eot_destroy', False)), eot_mana=bool(opts.get('eot_mana', False)), evo_target=evo_target)
    if st_el is not None and opts.get('store_stack_key'):
        ctx[str(opts['store_stack_key'])] = (caster.player_id, st_el.instance_id)
    return False

@_choice_resolver('PLAY_FREE_PICK')
def _res_play_free_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    idx = int(act['index'])
    c = pc.candidates[idx]
    z = str(hdata['cand_zones'][idx])
    as_sp = bool((hdata.get('cand_as_sp') or [False] * len(pc.candidates))[idx])
    p = dict(hdata['params'])
    rem_picks = int(p.get('max_picks', 1)) - 1
    budget = p.get('total_cost_budget')
    eff_cost = c.card_def.spell_side_cost if as_sp and c.card_def.spell_side_cost is not None else c.card_def.cost
    if rem_picks > 0:
        p2 = dict(p)
        p2['max_picks'] = rem_picks
        p2['up_to'] = True
        if budget is not None:
            p2['total_cost_budget'] = int(budget) - eff_cost
        q.insert(0, ('PLAY_FREE', p2))
    non_evo_only = p.get('kind') in ('NON_EVO_CREATURE', 'LIGHT_NON_EVO_DRAGON')
    if not as_sp and (not non_evo_only) and (c.card_def.card_type == CardType.CREATURE) and _maybe_open_neo_evo_choice(engine, caster, sc, c, z, p, q, ctx):
        return True
    st_el = _play_free_card(engine, caster, c, z, spell_to_deck_bottom=bool(p.get('spell_to_deck_bottom', False)), grant_sa=bool(p.get('grant_sa', False)), grant_blocker=bool(p.get('grant_blocker', False)), grant_blocker_mode=str(p.get('grant_blocker_mode', '')), eot_destroy=bool(p.get('eot_destroy', False)), eot_mana=bool(p.get('eot_mana', False)), as_spell_side=as_sp)
    if st_el is not None and p.get('store_stack_key'):
        ctx[str(p['store_stack_key'])] = (caster.player_id, st_el.instance_id)
    return False

@_step_fn('LOOK_TOP')
def _step_look_top(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    n = int(p.get('look_n', 3))
    if p.get('shuffle_first'):
        rng = random.Random(engine.state.seed + engine.state.global_turn * 97 + len(me.deck))
        rng.shuffle(me.deck)
    rev = [me.deck.pop(0) for _ in range(min(n, len(me.deck)))]
    if not rev:
        return False
    mode = str(p['mode'])
    if mode == 'CREATURES_TO_HAND_REST_BOTTOM':
        cands = [c for c in rev if c.card_def.card_type == CardType.CREATURE]
        if not cands:
            if len(rev) >= 2 and ctx.get('allow_interactive', True):
                return _open_bottom_order_choice(engine, me, sc, rev, q, ctx)
            _dispose_cards(engine, me, rev, 'BOTTOM')
            return False
        if not ctx.get('allow_interactive', True):
            for c in rev:
                if c.card_def.card_type == CardType.CREATURE:
                    me.hand.append(c)
                else:
                    me.deck.append(c)
            return False
        return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 手札に加えるクリーチャーを選んでください（好きな数・スキップで終了）", candidates=cands, labels=[f'[手札へ] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='残りを山札の下へ', handler_key='LOOK_TOP_PICK', handler_data={'pool': rev, 'picked': [], 'remaining': len(cands), 'mode': mode, 'params': {**dict(p), 'optional': True, 'filter_kind': 'CREATURE'}}, queue=q, ctx=ctx)
    if mode == 'CREATURE_OR_TAMASEED_TO_HAND_REST_MANA_TAPPED':
        cands = [c for c in rev if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
        if not cands:
            _dispose_cards(engine, me, rev, 'MANA_TAPPED')
            return False
        if not ctx.get('allow_interactive', True):
            for c in rev:
                if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED):
                    me.hand.append(c)
                else:
                    engine._put_to_mana(me, c, force_tapped=True)
            return False
        return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 手札に加えるクリーチャー/タマシードを選んでください（好きな数・スキップで残りをマナへ）", candidates=cands, labels=[f'[手札へ] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='残りをタップしてマナへ', handler_key='LOOK_TOP_PICK', handler_data={'pool': rev, 'picked': [], 'remaining': len(cands), 'mode': mode, 'params': {**dict(p), 'optional': True, 'filter_kind': 'CREATURE_OR_TAMASEED'}}, queue=q, ctx=ctx)
    if mode == 'PICK1_CREATURE_HAND_REST_BOTTOM':
        cands = [c for c in rev if c.card_def.card_type == CardType.CREATURE]
    elif mode == 'PICK1_DRAGON_OR_NEO_BZ_REST_BOTTOM':
        cands = [c for c in rev if _is_dragon_creature(c.card_def) or c.card_def.is_neo_creature()]
    else:
        cands = list(rev)
    if not cands:
        rest_dest = str(p.get('rest_dest', 'BOTTOM'))
        if rest_dest == 'BOTTOM' and len(rev) >= 2 and ctx.get('allow_interactive', True):
            return _open_bottom_order_choice(engine, me, sc, rev, q, ctx)
        _dispose_cards(engine, me, rev, rest_dest)
        return False
    pick_count = int(p.get('pick_count', 1))
    allow_pass = bool(p.get('optional', False))
    if not ctx.get('allow_interactive', True):
        picked = cands[:pick_count]
        rest = [c for c in rev if c not in picked]
        _apply_look_top_picks(engine, me, picked, rest, mode, p, ctx)
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 山札の上から見たカードを選んでください（残り{pick_count}枚）", candidates=cands, labels=[f'[選択] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=allow_pass, handler_key='LOOK_TOP_PICK', handler_data={'pool': rev, 'picked': [], 'remaining': pick_count, 'mode': mode, 'params': dict(p)}, queue=q, ctx=ctx)

def _dispose_cards(engine: BattleEngine, me: PlayerZoneState, cards: list[CardInstance], dest: str) -> None:
    milled: list[CardInstance] = []
    for c in cards:
        c.tapped = False
        if dest == 'MANA_TAPPED':
            engine._put_to_mana(me, c, force_tapped=True)
        elif dest == 'MANA':
            engine._put_to_mana(me, c)
        elif dest == 'GRAVE':
            me.graveyard.append(c)
            milled.append(c)
        else:
            me.deck.append(c)
    if milled:
        engine._on_cards_put_to_grave(me, milled)

def _apply_look_top_picks(engine: BattleEngine, me: PlayerZoneState, picked: list[CardInstance], rest: list[CardInstance], mode: str, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    if picked and p.get('store_picked_key'):
        ctx[str(p['store_picked_key'])] = picked[0]
    if mode == 'PICK1_HAND_REST_MANA_TAPPED' or mode == 'CREATURE_OR_TAMASEED_TO_HAND_REST_MANA_TAPPED':
        for c in picked:
            me.hand.append(c)
        _dispose_cards(engine, me, rest, 'MANA_TAPPED')
    elif mode in ('PICK1_HAND_REST_BOTTOM', 'PICK1_CREATURE_HAND_REST_BOTTOM', 'CREATURES_TO_HAND_REST_BOTTOM'):
        for c in picked:
            me.hand.append(c)
        _dispose_cards(engine, me, rest, 'BOTTOM')
    elif mode == 'PICK_MANA_REST_GRAVE':
        for c in picked:
            engine._put_to_mana(me, c)
        _dispose_cards(engine, me, rest, 'GRAVE')
    elif mode == 'PICK1_DRAGON_OR_NEO_BZ_REST_BOTTOM':
        for c in picked:
            _play_free_card(engine, me, c, 'DECK', grant_blocker_mode='THIS_TURN', grant_sa=True, eot_mana=True)
        _dispose_cards(engine, me, rest, 'BOTTOM')

@_choice_resolver('LOOK_TOP_PICK')
def _res_look_top_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    pool: list[CardInstance] = list(hdata['pool'])
    picked: list[CardInstance] = list(hdata['picked'])
    rem = int(hdata['remaining'])
    mode = str(hdata['mode'])
    p = dict(hdata['params'])
    if act['kind'] != 'PASS':
        c = pc.candidates[int(act['index'])]
        picked.append(c)
        if c in pool:
            pool.remove(c)
        rem -= 1
    else:
        rem = 0
    if rem > 0 and pool:
        fk = p.get('filter_kind')
        if fk == 'CREATURE':
            next_cands = [c for c in pool if c.card_def.card_type == CardType.CREATURE]
        elif fk == 'CREATURE_OR_TAMASEED':
            next_cands = [c for c in pool if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
        else:
            next_cands = list(pool)
        if next_cands:
            return _open_w03_choice(engine, caster, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 続けてカードを選んでください（残り{rem}枚）", candidates=next_cands, labels=[f'[選択] {c.name}（コスト{c.card_def.cost}）' for c in next_cands], allow_pass=bool(p.get('optional', False)), handler_key='LOOK_TOP_PICK', handler_data={'pool': pool, 'picked': picked, 'remaining': rem, 'mode': mode, 'params': p}, queue=q, ctx=ctx)
    if mode == 'PICK1_DRAGON_OR_NEO_BZ_REST_BOTTOM' and picked:
        chosen = picked[0]
        opts = {'grant_blocker_mode': 'THIS_TURN', 'grant_sa': True, 'eot_mana': True}
        return _open_bottom_order_choice(engine, caster, sc, pool, q, ctx, after_deploy={'card': chosen, 'opts': opts})
    if mode in ('PICK1_HAND_REST_BOTTOM', 'PICK1_CREATURE_HAND_REST_BOTTOM', 'CREATURES_TO_HAND_REST_BOTTOM') and len(pool) >= 2 and ctx.get('allow_interactive', True):
        if picked and p.get('store_picked_key'):
            ctx[str(p['store_picked_key'])] = picked[0]
        for c in picked:
            caster.hand.append(c)
        return _open_bottom_order_choice(engine, caster, sc, pool, q, ctx)
    _apply_look_top_picks(engine, caster, picked, pool, mode, p, ctx)
    return False

@_step_fn('BOTTOM_ORDER')
def _step_bottom_order(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    return _open_bottom_order_choice(engine, me, sc, list(p.get('pool') or []), q, ctx)

def _open_bottom_order_choice(engine: BattleEngine, caster: PlayerZoneState, sc: CardInstance | None, cards: list[CardInstance], q: list, ctx: dict, *, after_deploy: dict[str, Any] | None=None) -> bool:
    rem = list(cards)
    if len(rem) <= 1 or not ctx.get('allow_interactive', True):
        _dispose_cards(engine, caster, rem, 'BOTTOM')
        if after_deploy is not None:
            chosen = after_deploy['card']
            opts = dict(after_deploy['opts'])
            if _maybe_open_neo_evo_choice(engine, caster, sc, chosen, 'DECK', opts, q, ctx):
                return True
            _play_free_card(engine, caster, chosen, 'DECK', grant_blocker_mode=str(opts.get('grant_blocker_mode', '')), grant_sa=bool(opts.get('grant_sa', False)), eot_mana=bool(opts.get('eot_mana', False)))
        return False
    return _open_w03_choice(engine, caster, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: 山札の下に置く順番を選んでください（選んだ順に下へ・残り{len(rem)}枚）", candidates=rem, labels=[f'[山札下へ] {c.name}（コスト{c.card_def.cost}）' for c in rem], allow_pass=False, handler_key='BOTTOM_ORDER_PICK', handler_data={'pool': rem, 'after_deploy': after_deploy}, queue=q, ctx=ctx)

@_choice_resolver('BOTTOM_ORDER_PICK')
def _res_bottom_order_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    pool: list[CardInstance] = list(hdata['pool'])
    after_deploy = hdata.get('after_deploy')
    idx = int(act['index'])
    if 0 <= idx < len(pool):
        c = pool.pop(idx)
        c.tapped = False
        caster.deck.append(c)
    if len(pool) >= 2:
        return _open_bottom_order_choice(engine, caster, sc, pool, q, ctx, after_deploy=after_deploy)
    if pool:
        last_c = pool.pop(0)
        last_c.tapped = False
        caster.deck.append(last_c)
    if after_deploy is not None:
        chosen = after_deploy['card']
        opts = dict(after_deploy['opts'])
        if _maybe_open_neo_evo_choice(engine, caster, sc, chosen, 'DECK', opts, q, ctx):
            return True
        _play_free_card(engine, caster, chosen, 'DECK', grant_blocker_mode=str(opts.get('grant_blocker_mode', '')), grant_sa=bool(opts.get('grant_sa', False)), eot_mana=bool(opts.get('eot_mana', False)))
    return False

@_step_fn('DESTROY_BUDGET')
def _step_destroy_budget(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    by_power = bool(p.get('by_power', False))
    creature_only = bool(p.get('creature_only', True))
    max_picks = int(p.get('max_picks', 99))
    budget = p.get('budget')
    if p.get('budget_from_ctx'):
        budget = ctx.get(str(p['budget_from_ctx']))
        if budget is None:
            return False
    budget_int = int(budget)
    if budget_int < 0 or max_picks <= 0:
        return False
    cands = [s for s in _targetable_stacks(engine, opp, creature_only=creature_only, by_opp=True) if (engine._stack_effective_power(opp, s) if by_power else s.top_card.card_def.cost) <= budget_int]
    if not cands:
        return False
    if not ctx.get('allow_interactive', True):
        rem_b = budget_int
        picks = 0
        for s in cands:
            val = engine._stack_effective_power(opp, s) if by_power else s.top_card.card_def.cost
            if val <= rem_b and picks < max_picks:
                _apply_stack_action(engine, me, opp, sc, opp, s, {'op': 'DESTROY'}, ctx)
                rem_b -= val
                picks += 1
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '呪文')}: 破壊する相手{('クリーチャー' if creature_only else 'エレメント')}を選んでください（残り合計{('パワー' if by_power else 'コスト')}{budget_int}）", candidates=[s.top_card for s in cands], labels=[f'相手: {s.top_card.name} (P{engine._stack_effective_power(opp, s)}/C{s.top_card.card_def.cost})' for s in cands], target_ids=[s.instance_id for s in cands], allow_pass=True, pass_label='破壊を終了する', handler_key='DESTROY_BUDGET_PICK', handler_data={'by_power': by_power, 'creature_only': creature_only, 'budget': budget_int, 'max_picks': max_picks}, queue=q, ctx=ctx)

@_choice_resolver('DESTROY_BUDGET_PICK')
def _res_destroy_budget_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    opp_p = engine.state.players[1 - caster.player_id]
    tid = pc.target_instance_ids[int(act['index'])]
    s = opp_p.find_stack(int(tid)) if tid is not None else None
    if s is None:
        return False
    by_power = bool(hdata['by_power'])
    val = engine._stack_effective_power(opp_p, s) if by_power else s.top_card.card_def.cost
    _apply_stack_action(engine, caster, opp_p, sc, opp_p, s, {'op': 'DESTROY'}, ctx)
    rem_b = int(hdata['budget']) - val
    rem_p = int(hdata['max_picks']) - 1
    if rem_b >= 0 and rem_p > 0:
        q.insert(0, ('DESTROY_BUDGET', {'by_power': by_power, 'creature_only': bool(hdata['creature_only']), 'budget': rem_b, 'max_picks': rem_p}))
    if ctx.pop('_dodonga_pending_burn', 0) > 0:
        q.insert(0, ('DODONGA_SST_SHIELD_BURN', {}))
    return False

@_step_fn('BREAK_OPP_SHIELD')
def _step_break_opp_shield(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    if not opp.shields:
        return False
    cnt = min(int(p.get('count', 1)), len(opp.shields))
    opp_chooses = bool(p.get('opp_chooses', False))
    if (opp_chooses or q) and cnt == 1 and (len(opp.shields) > 1) and ctx.get('allow_interactive', True):
        chooser_id = opp.player_id if opp_chooses else me.player_id
        cands = list(opp.shields)
        labels = [f'[ブレイク] シールド{idx + 1}（表向き: 《{sh.name}》）' if sh.uid in opp.face_up_shield_uids else f'[ブレイク] シールド{idx + 1}（裏向き）' for idx, sh in enumerate(cands)]
        return _open_w03_choice(engine, me, sc, choice_kind='CARD', prompt=f"{(sc.name if sc else '呪文')}: ブレイクする{opp.name}のシールドを1つ選んでください", candidates=cands, labels=labels, allow_pass=False, handler_key='BREAK_SHIELD_PICK', handler_data={'defender_id': opp.player_id}, queue=q, ctx=ctx, owner_id=chooser_id)
    if cnt == 1 and (not ctx.get('allow_interactive', True)):
        engine._execute_break_shields_by_uids(me, opp, [opp.shields[0].uid], reason=sc.name if sc else '呪文')
    else:
        engine._break_shields(me, opp, cnt, sc.name if sc else '呪文', allow_choose=ctx.get('allow_interactive', True))
    return engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None

@_choice_resolver('BREAK_SHIELD_PICK')
def _res_break_shield_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    sh = pc.candidates[int(act['index'])]
    defender = engine.state.players[int(hdata['defender_id'])]
    if sh in defender.shields:
        opened = engine._execute_break_shields_by_uids(caster, defender, [sh.uid], reason=sc.name if sc else '呪文')
        if opened:
            return True
    return False

@_step_fn('SHUFFLE_GRAVE_TO_BOTTOM')
def _step_shuffle_grave_to_bottom(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    if not ctx.get('allow_interactive', True) or sc is None:
        target = opp if opp.graveyard else me
        _do_shuffle_grave_bottom(engine, target, sc)
        return False
    return _open_w03_choice(engine, me, sc, choice_kind='MODE', prompt=f'{sc.name}: 墓地を山札の下に戻すプレイヤーを選んでください（任意）', candidates=[sc, sc], labels=[f'自分（墓地{len(me.graveyard)}枚）', f'相手（墓地{len(opp.graveyard)}枚）'], allow_pass=True, pass_label='選ばない', handler_key='SHUFFLE_GRAVE_PICK', handler_data={}, queue=q, ctx=ctx)

def _do_shuffle_grave_bottom(engine: BattleEngine, target: PlayerZoneState, source_card: CardInstance | None=None) -> None:
    res_uids = _resolving_uids(engine, source_card)
    cards = [c for c in target.graveyard if c.uid not in res_uids]
    if not cards:
        return
    target.graveyard[:] = [c for c in target.graveyard if c.uid in res_uids]
    rng = random.Random(engine.state.seed + engine.state.global_turn * 61 + len(cards))
    rng.shuffle(cards)
    for c in cards:
        c.tapped = False
        target.deck.append(c)
    engine.state.event_log.append(f'  -> {target.name}の墓地{len(cards)}枚をシャッフルして山札の下へ')

@_choice_resolver('SHUFFLE_GRAVE_PICK')
def _res_shuffle_grave_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    if act['kind'] == 'PASS':
        return False
    target = caster if int(act['index']) == 0 else engine.state.players[1 - caster.player_id]
    _do_shuffle_grave_bottom(engine, target, sc)
    return False

@_step_fn('CHOOSE_LOCK_SPELL_NUMBER')
def _step_choose_lock_spell_number(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    until_t = _until_my_next_turn(engine, me)
    if not ctx.get('allow_interactive', True) or sc is None:
        locked = getattr(opp, 'w03_locked_spell_costs', {})
        locked[3] = max(locked.get(3, -1), until_t)
        setattr(opp, 'w03_locked_spell_costs', locked)
        engine.state.event_log.append(f"  -> {(sc.name if sc else '呪文')}: コスト3の相手呪文を詠唱禁止")
        return False
    nums = list(range(1, 16))
    return _open_w03_choice(engine, me, sc, choice_kind='MODE', prompt=f'{sc.name}: 相手の呪文を封じるコストを選んでください', candidates=[sc for _ in nums], labels=[f'コスト {n}' for n in nums], allow_pass=False, handler_key='LOCK_SPELL_NUMBER_PICK', handler_data={'nums': nums, 'until_t': until_t}, queue=q, ctx=ctx)

@_choice_resolver('LOCK_SPELL_NUMBER_PICK')
def _res_lock_spell_number_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    opp_p = engine.state.players[1 - caster.player_id]
    num = int(hdata['nums'][int(act['index'])])
    until_t = int(hdata['until_t'])
    locked = getattr(opp_p, 'w03_locked_spell_costs', {})
    locked[num] = max(locked.get(num, -1), until_t)
    setattr(opp_p, 'w03_locked_spell_costs', locked)
    engine.state.event_log.append(f"  -> {(sc.name if sc else '呪文')}: コスト{num}の相手呪文を次の自分ターン開始まで禁止")
    return False

@_step_fn('MILL_BY_CTX_COST')
def _step_mill_by_ctx_cost(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    cost = ctx.get(str(p['key']))
    if cost is not None and int(cost) > 0:
        _mill(engine, me, int(cost))
    return False

@_step_fn('IF_CTX_CREATURE_GE6000')
def _step_if_ctx_creature_ge6000(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    card: CardInstance | None = ctx.get(str(p['key']))
    if card is not None and card.card_def.card_type == CardType.CREATURE and (card.card_def.power >= 6000):
        q[:0] = list(p['then_steps'])
    return False

def _override(card_id: str, **kwargs: Any) -> None:
    register_spec_override(card_id, lambda cd, sp, kw=kwargs: patch_spec(sp, **kw), workstream=WORKSTREAM)

def _h_dm26rp3_011(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, st_el, ctx: dict[str, Any]) -> bool:
    modes = [('山札上3枚→1枚手札・残りタップマナ', [('LOOK_TOP', {'look_n': 3, 'mode': 'PICK1_HAND_REST_MANA_TAPPED'})]), ('手札からコスト9以下非進化クリーチャー1体出す（EOT破壊）', [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'NON_EVO_CREATURE', 'max_cost': 9, 'eot_destroy': True})]), ('エレメントを2つまで選び破壊', [('TARGET_STACK', {'scope': 'ANY', 'creature_only': False, 'op': 'DESTROY', 'count': 2, 'up_to': True})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm26rp3_011', 'SPELL_RESOLVE', _h_dm26rp3_011, workstream=WORKSTREAM)
_override('dm26rp3_014', shield_trigger=True, super_shield_trigger=True, st_plus_actions=())

def _h_dm26rp3_014(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('DRAW', {'count': 1}), ('PLAY_FREE', {'zones': ['HAND'], 'kind': 'CREATURE', 'total_cost_budget': 4, 'max_picks': 12, 'up_to': True})]
    if _is_sst_active(engine, me, sc, ctx):
        q.append(('SHIELD_TOP', {'count': 2, 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_014', 'SPELL_RESOLVE', _h_dm26rp3_014, workstream=WORKSTREAM)
_override('dm26rp3_015', shield_trigger=True, super_shield_trigger=True, st_plus_actions=())

def _h_dm26rp3_015(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('DRAW', {'count': 3}), ('DISCARD_SELF', {})]
    if _is_sst_active(engine, me, sc, ctx):
        q.append(('PLAY_FREE', {'zones': ['GRAVE', 'OPP_GRAVE'], 'kind': 'SPELL', 'max_cost': 9, 'spell_to_deck_bottom': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_015', 'SPELL_RESOLVE', _h_dm26rp3_015, workstream=WORKSTREAM)
_override('dm26rp3_017', shield_trigger=True, super_shield_trigger=True, st_plus_actions=())

def _h_dm26rp3_017(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('MILL', {'count': 3}), ('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'POWER_MOD', 'per_my_grave': True})]
    if _is_sst_active(engine, me, sc, ctx):
        q.append(('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE', 'total_cost_budget': 8, 'max_picks': 12, 'up_to': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_017', 'SPELL_RESOLVE', _h_dm26rp3_017, workstream=WORKSTREAM)
_override('dm26rp3_019', shield_trigger=True, super_shield_trigger=True, st_plus_actions=())

def _h_dm26rp3_019(engine, me, sc, st_el, ctx) -> bool:
    if _is_sst_active(engine, me, sc, ctx):
        ctx['sst_dodonga_active'] = True
        dod_map = dict(getattr(engine.state, 'w03_dodonga_sst_turn_by_player', None) or {})
        dod_map[me.player_id] = engine.state.global_turn
        setattr(engine.state, 'w03_dodonga_sst_turn_by_player', dod_map)
    q: list[tuple[str, dict[str, Any]]] = [('DISCARD_SELF', {'store_cost_key': 'disc_cost'}), ('DESTROY_BUDGET', {'by_power': False, 'creature_only': True, 'budget_from_ctx': 'disc_cost', 'max_picks': 2}), ('DRAW', {'count': 2})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_019', 'SPELL_RESOLVE', _h_dm26rp3_019, workstream=WORKSTREAM)
_override('dm26rp3_021', shield_trigger=True, super_shield_trigger=True, st_plus_actions=())

def _h_dm26rp3_021(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('MANA_BOOST', {'count': 1}), ('SHUFFLE_GRAVE_TO_BOTTOM', {})]
    if _is_sst_active(engine, me, sc, ctx):
        q.append(('PLAY_FREE', {'zones': ['MANA'], 'kind': 'CREATURE', 'max_cost_eq_mana': True, 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_021', 'SPELL_RESOLVE', _h_dm26rp3_021, workstream=WORKSTREAM)
_override('dm26rp3_076', shield_trigger=True)

def _h_dm26rp3_076(engine, me, sc, st_el, ctx) -> bool:
    q = [('TARGET_STACK', {'scope': 'ANY', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 2000}), ('BATTLE_PAIR', {'optional': False})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp3_076', 'SPELL_RESOLVE', _h_dm26rp3_076, workstream=WORKSTREAM)

def _h_dm26rp2_011(engine, me, sc, st_el, ctx) -> bool:
    modes = [('数字を1つ選び相手はそのコストの呪文詠唱不可', [('CHOOSE_LOCK_SPELL_NUMBER', {})]), ('相手のパワー8000以下のクリーチャーを1体破壊', [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_power': 8000, 'op': 'DESTROY'})]), ('自分のクリーチャー1体のパワーを2倍＆パワード・ブレイカー', [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'double_power': True, 'powered_breaker': True})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm26rp2_011', 'SPELL_RESOLVE', _h_dm26rp2_011, workstream=WORKSTREAM)
_override('dm26rp2_013', shield_trigger=True)

def _h_dm26rp2_013(engine, me, sc, st_el, ctx) -> bool:
    q = [('SHIELD_TOP', {'count': 1, 'face_up': True, 'store_last_key': 'rev_card'}), ('IF_CTX_CREATURE_GE6000', {'key': 'rev_card', 'then_steps': [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'SHIELD', 'optional': True})]})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp2_013', 'SPELL_RESOLVE', _h_dm26rp2_013, workstream=WORKSTREAM)
_override('dm26rp2_014', shield_trigger=True)

def _h_dm26rp2_014(engine, me, sc, st_el, ctx) -> bool:
    q = [('LOOK_TOP', {'look_n': 4, 'mode': 'PICK1_HAND_REST_BOTTOM', 'store_picked_key': 'rev_card'}), ('IF_CTX_CREATURE_GE6000', {'key': 'rev_card', 'then_steps': [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'BOUNCE', 'optional': True})]})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp2_014', 'SPELL_RESOLVE', _h_dm26rp2_014, workstream=WORKSTREAM)
_override('dm26rp2_017', shield_trigger=True)

def _h_dm26rp2_017(engine, me, sc, st_el, ctx) -> bool:
    q = [('MILL', {'count': 3}), ('RECOVER_ZONE', {'zone': 'GRAVE', 'creature_only': True, 'optional': False, 'store_card_key': 'rev_card'}), ('IF_CTX_CREATURE_GE6000', {'key': 'rev_card', 'then_steps': [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'DESTROY', 'optional': False})]})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp2_017', 'SPELL_RESOLVE', _h_dm26rp2_017, workstream=WORKSTREAM)
_override('dm26rp2_019', shield_trigger=True)

def _h_dm26rp2_019(engine, me, sc, st_el, ctx) -> bool:
    q = [('DISCARD_SELF', {'store_card_key': 'disc_card'}), ('DRAW', {'count': 2}), ('IF_CTX_CREATURE_GE6000', {'key': 'disc_card', 'then_steps': [('DESTROY_BUDGET', {'by_power': False, 'creature_only': False, 'budget': 6, 'max_picks': 12})]})]
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp2_019', 'SPELL_RESOLVE', _h_dm26rp2_019, workstream=WORKSTREAM)
_override('dm26rp2_031', recycle=True, attack_chance_cond='光のパワー4000以上のクリーチャー')
register_trigger_handler('dm26rp2_031', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_fix_recycle_dest(e, sc, ctx), _run_queue(e, me, sc, [('SHIELD_TOP', {'count': 1})], ctx), True)[2], workstream=WORKSTREAM)
_override('dm26rp2_035', recycle=True, attack_chance_cond='水のパワー4000以上のクリーチャー')
register_trigger_handler('dm26rp2_035', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_fix_recycle_dest(e, sc, ctx), _run_queue(e, me, sc, [('DRAW', {'count': 3}), ('HAND_TO_DECK', {'count': 2, 'pos': 'TOP'})], ctx), True)[2], workstream=WORKSTREAM)
_override('dm26rp2_039', recycle=True, attack_chance_cond='闇のパワー4000以上のクリーチャー')
register_trigger_handler('dm26rp2_039', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_fix_recycle_dest(e, sc, ctx), _run_queue(e, me, sc, [('DISCARD_RANDOM_OPP', {'count': 1})], ctx), True)[2], workstream=WORKSTREAM)
_override('dm26rp2_043', recycle=True, attack_chance_cond='火のパワー4000以上のクリーチャー')
register_trigger_handler('dm26rp2_043', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_fix_recycle_dest(e, sc, ctx), _run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_power': 5000, 'op': 'DESTROY'})], ctx), True)[2], workstream=WORKSTREAM)
_override('dm26rp2_047', recycle=True, attack_chance_cond='自然のパワー4000以上のクリーチャー')
register_trigger_handler('dm26rp2_047', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_fix_recycle_dest(e, sc, ctx), _run_queue(e, me, sc, [('MANA_BOOST', {'count': 1}), ('RECOVER_ZONE', {'zone': 'MANA', 'optional': True})], ctx), True)[2], workstream=WORKSTREAM)
for _rec_cid, _rec_civ in (('dm26rp2_031', Civ.LIGHT), ('dm26rp2_035', Civ.WATER), ('dm26rp2_039', Civ.DARKNESS), ('dm26rp2_043', Civ.FIRE), ('dm26rp2_047', Civ.NATURE)):
    register_static_hook(_rec_cid, 'RECYCLE_COST', lambda e, player, card, holder_owner, holder_stack, _civ=_rec_civ: (4, _civ), workstream=WORKSTREAM)
    register_spec_override(_rec_cid, lambda cd, sp, _civ=_rec_civ: patch_spec(sp, recycle_cost=4, recycle_civs=_civ) if hasattr(sp, 'recycle_cost') and hasattr(sp, 'recycle_civs') else patch_spec(sp, recycle_cost=4) if hasattr(sp, 'recycle_cost') else sp, workstream=WORKSTREAM)
_override('dm26rp2_057', shield_trigger=True)
register_trigger_handler('dm26rp2_057', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'UNTAP_BUFF_BLOCKER', 'power_plus': 4000, 'blocker': True, 'until_next_own_turn': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp2_062', shield_trigger=True)
register_trigger_handler('dm26rp2_062', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'FREEZE'}), ('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 4000})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp2_067', shield_trigger=True)
register_trigger_handler('dm26rp2_067', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'POWER_MOD', 'delta': -4000}), ('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 4000})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp2_072', shield_trigger=True)
register_trigger_handler('dm26rp2_072', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 4000, 'store_stack_key': 'buffed_own'}), ('BATTLE_PAIR', {'use_stored_own': 'buffed_own', 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp2_077', shield_trigger=True)
register_trigger_handler('dm26rp2_077', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'untapped_only': True, 'op': 'POWER_MOD', 'delta': 4000, 'tap_first': True, 'taunt': True, 'optional': True, 'until_next_own_turn': True})], ctx), True)[1], workstream=WORKSTREAM)

def _h_dm26rp1_011(engine, me, sc, st_el, ctx) -> bool:
    modes = [('コスト3以下クリーチャーを手札・墓地から1体出す', [('PLAY_FREE', {'zones': ['HAND', 'GRAVE'], 'kind': 'CREATURE', 'max_cost': 3})]), ('クリーチャー2体を選びバトルさせる', [('BATTLE_PAIR', {'optional': False, 'any_two': True})]), ('相手のシールドを1つブレイク', [('BREAK_OPP_SHIELD', {'count': 1})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm26rp1_011', 'SPELL_RESOLVE', _h_dm26rp1_011, workstream=WORKSTREAM)

def _cond_st_dm26rp1_011(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance, holder_owner: PlayerZoneState, holder_stack: ElementStack | None) -> bool:
    return any((not s.is_sealed and engine._is_stack_creature(owner, s) and (engine._stack_effective_power(owner, s) >= 5000) for s in owner.battle_zone))
register_static_hook('dm26rp1_011', 'CONDITIONAL_SHIELD_TRIGGER', _cond_st_dm26rp1_011, workstream=WORKSTREAM)
_override('dm26rp1_046', shield_trigger=True)
register_trigger_handler('dm26rp1_046', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'ANY', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 6000, 'cant_attack_players': True}), ('MANA_BOOST', {'count': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp1_055', shield_trigger=True)
register_trigger_handler('dm26rp1_055', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TAP_ALL_OPP', {}), ('DRAW', {'count': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp1_056', charger=True)
register_trigger_handler('dm26rp1_056', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'NON_CREATURE', 'max_cost': 3, 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)

def _h_dm26rp1_059(engine, me, sc, st_el, ctx) -> bool:
    until_t = _until_my_next_turn(engine, me)
    for s in _all_stacks(engine, me, creature_only=True):
        s.granted_unblockable_until_turn = max(s.granted_unblockable_until_turn, until_t)
        setattr(s, 'w03_cant_be_attacked_until_global_turn', until_t)
    engine.state.event_log.append(f"  -> {(sc.name if sc else '漂流大陸の進撃')}: 自分のクリーチャーすべて攻撃もブロックもされない")
    return True
register_trigger_handler('dm26rp1_059', 'SPELL_RESOLVE', _h_dm26rp1_059, workstream=WORKSTREAM)

def _cost_dm26rp1_060(engine, player, card, evo, cost, civs, h_owner, h_stack):
    if h_stack is not None:
        return cost
    has_face_up = any((sh.uid in player.face_up_shield_uids for sh in player.shields))
    return max(1, cost - 3) if has_face_up else cost
register_static_hook('dm26rp1_060', 'COST_MOD', _cost_dm26rp1_060, workstream=WORKSTREAM)
register_trigger_handler('dm26rp1_060', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DRAW', {'count': 2})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp1_070', shield_trigger=True)
register_trigger_handler('dm26rp1_070', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DESTROY_BUDGET', {'by_power': True, 'creature_only': True, 'budget': 5000, 'max_picks': 12}), ('DRAW', {'count': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp1_071', guard_strike=True)
register_trigger_handler('dm26rp1_071', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('BREAK_OPP_SHIELD', {'count': 1, 'opp_chooses': True})], ctx), True)[1], workstream=WORKSTREAM)

def _cost_dm26rp1_075(engine, player, card, evo, cost, civs, h_owner, h_stack):
    if h_stack is not None:
        return cost
    cnt = sum((1 for s in player.battle_zone if not s.is_sealed and s.top_card.card_def.cost <= 3))
    return max(1, cost - 3 * cnt)
register_static_hook('dm26rp1_075', 'COST_MOD', _cost_dm26rp1_075, workstream=WORKSTREAM)

def _h_dm26rp1_075(engine, me, sc, st_el, ctx) -> bool:
    st = engine.state
    for s in _all_stacks(engine, me, creature_only=True):
        s.power_mod_turn += 9000
        cur_b = engine._stack_breakers_for(me, s)
        if cur_b < 3:
            if s.extra_breakers_until_global_turn >= st.global_turn:
                s.extra_breakers_value += 3 - cur_b
            else:
                s.extra_breakers_until_turn = max(s.extra_breakers_until_turn, st.global_turn)
                s.extra_breakers_value = max(s.extra_breakers_value, 3)
    engine.state.event_log.append(f"  -> {(sc.name if sc else 'インビンシブル・タワー')}: 自軍全体パワー+9000＆T・ブレイカー")
    return True
register_trigger_handler('dm26rp1_075', 'SPELL_RESOLVE', _h_dm26rp1_075, workstream=WORKSTREAM)

def _h_dm25rp4_s09(engine, me, sc, st_el, ctx) -> bool:
    modes = [('山札上2枚表向き→クリーチャー好きな数手札・残り山札下', [('LOOK_TOP', {'look_n': 2, 'mode': 'CREATURES_TO_HAND_REST_BOTTOM'})]), ('手札1枚捨て→捨てたコスト以下の相手クリーチャー1体破壊', [('DISCARD_SELF', {'store_cost_key': 'disc_cost'}), ('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_cost_from_ctx': 'disc_cost', 'op': 'DESTROY'})]), ('手札1枚をシールド化', [('HAND_TO_SHIELD', {})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm25rp4_s09', 'SPELL_RESOLVE', _h_dm25rp4_s09, workstream=WORKSTREAM)

def _cond_st_dm25rp4_s09(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance, holder_owner: PlayerZoneState, holder_stack: ElementStack | None) -> bool:
    bz_cnt = sum((1 for s in owner.battle_zone if not s.is_sealed and engine._is_stack_creature(owner, s)))
    mana_cnt = sum((1 for c in owner.mana_zone if not getattr(c, 'face_down', False) and c.card_def.card_type == CardType.CREATURE))
    return bz_cnt + mana_cnt >= 5
register_static_hook('dm25rp4_s09', 'CONDITIONAL_SHIELD_TRIGGER', _cond_st_dm25rp4_s09, workstream=WORKSTREAM)
_override('dm25rp4_s11', guard_strike=True)
register_trigger_handler('dm25rp4_s11', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['GRAVE', 'MANA'], 'kind': 'DEMON_COMMAND', 'max_cost': 4, 'optional': True}), ('PLAY_FREE', {'zones': ['GRAVE', 'MANA'], 'kind': 'DEMON_COMMAND', 'max_cost': 6, 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)

def _reset_player_to_deck(engine: BattleEngine, target: PlayerZoneState, source_card: CardInstance | None=None) -> None:
    res_uids = _resolving_uids(engine, source_card)
    cards: list[CardInstance] = []
    seals_to_grave: list[CardInstance] = []
    for s in list(target.battle_zone):
        if engine._has_leave_immunity(target, s):
            continue
        target.battle_zone.remove(s)
        target.cannot_leave_until.pop(s.instance_id, None)
        cards.extend(s.all_cards())
        for sc_seal in list(s.seals):
            sc_seal.tapped = False
            seals_to_grave.append(sc_seal)
        s.seals.clear()
    cards.extend(target.hand)
    target.hand.clear()
    kept_grave: list[CardInstance] = []
    for c in target.graveyard:
        if c.uid in res_uids:
            kept_grave.append(c)
        else:
            cards.append(c)
    target.graveyard[:] = kept_grave
    if seals_to_grave:
        target.graveyard.extend(seals_to_grave)
        engine._on_cards_put_to_grave(target, seals_to_grave)
    for c in cards:
        c.tapped = False
        target.deck.append(c)
    rng = random.Random(engine.state.seed + engine.state.global_turn * 103 + len(target.deck))
    rng.shuffle(target.deck)
    engine.state.event_log.append(f'  -> LOVE＆ABYSS: {target.name}の場・手札・墓地のカード{len(cards)}枚を山札にシャッフル')

@_choice_resolver('LOVE_ABYSS_PICK')
def _res_love_abyss_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    target = caster if int(act['index']) == 0 else engine.state.players[1 - caster.player_id]
    _reset_player_to_deck(engine, target, sc)
    return False

def _h_dm25rp4_004(engine, me, sc, st_el, ctx) -> bool:
    opp = engine.state.players[1 - me.player_id]
    if not ctx.get('allow_interactive', True) or sc is None:
        _reset_player_to_deck(engine, opp, sc)
        return True
    _open_w03_choice(engine, me, sc, choice_kind='MODE', prompt='LOVE＆ABYSS: 場・手札・墓地をすべて山札に戻すプレイヤーを選んでください', candidates=[sc, sc], labels=['自分', '相手'], allow_pass=False, handler_key='LOVE_ABYSS_PICK', handler_data={}, queue=[], ctx=ctx)
    return True
register_trigger_handler('dm25rp4_004', 'SPELL_RESOLVE', _h_dm25rp4_004, workstream=WORKSTREAM)
_override('dm25rp4_009', shield_trigger=True)

def _h_dm25rp4_009(engine, me, sc, st_el, ctx) -> bool:
    modes = [('1ドロー＆手札1枚につき相手クリーチャー1体タップ', [('DRAW', {'count': 1}), ('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'TAP', 'count_per_hand': True})]), ('自クリーチャー1体アンタップ＆ブロッカー＆場離れ耐性', [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'UNTAP_BUFF_BLOCKER', 'blocker': True, 'cant_leave': True})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=1, allow_repeat=False)
    return True
register_trigger_handler('dm25rp4_009', 'SPELL_RESOLVE', _h_dm25rp4_009, workstream=WORKSTREAM)
_override('dm25rp4_010', shield_trigger=True)

def _h_dm25rp4_010(engine, me, sc, st_el, ctx) -> bool:
    opp = engine.state.players[1 - me.player_id]
    for s in _all_stacks(engine, opp, creature_only=True):
        engine._set_stack_tapped(opp, s, True)
    engine._draw(me, 1)
    if me.shields and engine.state.phase != 'GAME_OVER':
        engine._break_shields(me, me, len(me.shields), 'ペテンズ・ゲート', allow_choose=False)
    return True
register_trigger_handler('dm25rp4_010', 'SPELL_RESOLVE', _h_dm25rp4_010, workstream=WORKSTREAM)
_override('dm25rp4_011', shield_trigger=True)

@_step_fn('SANSHU_MIN_MANA_MAX_DESTROY')
def _step_sanshu_mode0(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    cands = [s for s in opp.battle_zone if not s.is_sealed and engine._is_stack_creature(opp, s)]
    if cands:
        min_p = min((engine._stack_effective_power(opp, s) for s in cands))
        lows = [s for s in cands if engine._stack_effective_power(opp, s) == min_p]
        if len(lows) > 1 and ctx.get('allow_interactive', True):
            q.insert(0, ('SANSHU_MAX_DESTROY', {}))
            return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '三種の魔神器')}: マナゾーンに置く最小パワーのクリーチャーを選んでください", candidates=[s.top_card for s in lows], labels=[f'自分: {s.top_card.name} (P{min_p})' for s in lows], target_ids=[s.instance_id for s in lows], allow_pass=False, handler_key='SANSHU_MIN_PICK', handler_data={'opp_id': opp.player_id}, queue=q, ctx=ctx, owner_id=opp.player_id)
        _move_stack_to_mana(engine, opp, lows[0], '三種の魔神器')
    q.insert(0, ('SANSHU_MAX_DESTROY', {}))
    return False

@_choice_resolver('SANSHU_MIN_PICK')
def _res_sanshu_min_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    opp_p = engine.state.players[int(hdata['opp_id'])]
    tid = pc.target_instance_ids[int(act['index'])]
    s = opp_p.find_stack(int(tid)) if tid is not None else None
    if s is not None:
        _move_stack_to_mana(engine, opp_p, s, '三種の魔神器')
    return False

@_step_fn('SANSHU_MAX_DESTROY')
def _step_sanshu_max_destroy(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    opp = engine.state.players[1 - me.player_id]
    cands2 = [s for s in opp.battle_zone if not s.is_sealed and engine._is_stack_creature(opp, s)]
    if not cands2:
        return False
    max_p = max((engine._stack_effective_power(opp, s) for s in cands2))
    highs = [s for s in cands2 if engine._stack_effective_power(opp, s) == max_p]
    if len(highs) > 1 and ctx.get('allow_interactive', True):
        return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '三種の魔神器')}: 破壊する最大パワーのクリーチャーを選んでください", candidates=[s.top_card for s in highs], labels=[f'自分: {s.top_card.name} (P{max_p})' for s in highs], target_ids=[s.instance_id for s in highs], allow_pass=False, handler_key='SANSHU_MAX_PICK', handler_data={'opp_id': opp.player_id}, queue=q, ctx=ctx, owner_id=opp.player_id)
    engine._destroy_stack(opp, highs[0])
    return False

@_choice_resolver('SANSHU_MAX_PICK')
def _res_sanshu_max_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    opp_p = engine.state.players[int(hdata['opp_id'])]
    tid = pc.target_instance_ids[int(act['index'])]
    s = opp_p.find_stack(int(tid)) if tid is not None else None
    if s is not None:
        engine._destroy_stack(opp_p, s)
    return False

def _h_dm25rp4_011(engine, me, sc, st_el, ctx) -> bool:
    modes = [('相手最小パワーをマナへ、その後相手最大パワーを破壊', [('SANSHU_MIN_MANA_MAX_DESTROY', {})]), ('山札上4枚を見て2枚マナ、残り墓地', [('LOOK_TOP', {'look_n': 4, 'pick_count': 2, 'mode': 'PICK_MANA_REST_GRAVE'})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=1, allow_repeat=False)
    return True
register_trigger_handler('dm25rp4_011', 'SPELL_RESOLVE', _h_dm25rp4_011, workstream=WORKSTREAM)
_override('dm25rp4_023', ddd_cost=7, ddd_civs=Civ.NATURE)

def _h_dm25rp4_023(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('LOOK_TOP', {'look_n': 2, 'mode': 'CREATURE_OR_TAMASEED_TO_HAND_REST_MANA_TAPPED'})]
    if ctx.get('allow_ddd_only'):
        q.append(('PLAY_FREE', {'zones': ['MANA'], 'kind': 'CREATURE_OR_TAMASEED', 'max_cost_lt_mana': True, 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm25rp4_023', 'SPELL_RESOLVE', _h_dm25rp4_023, workstream=WORKSTREAM)
_override('dm25rp4_032', ddd_cost=3, ddd_civs=Civ.LIGHT)

def _h_dm25rp4_032(engine, me, sc, st_el, ctx) -> bool:
    _shieldize_top(engine, me, 1)
    if ctx.get('allow_ddd_only'):
        until_t = _until_my_next_turn(engine, me)
        setattr(me, 'w03_all_shields_st_until_global_turn', until_t)
        engine.state.event_log.append('  -> ♪離れても(D・D・D): 次の自分ターン開始まで自シールドすべてにS・トリガー付与')
    return True
register_trigger_handler('dm25rp4_032', 'SPELL_RESOLVE', _h_dm25rp4_032, workstream=WORKSTREAM)
register_trigger_handler('dm25rp4_040', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('MILL', {'count': 2}), ('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE_OR_TAMASEED', 'max_cost': 4, 'civ_filter': Civ.DARKNESS, 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp4_044', shield_trigger=True, ddd_cost=4, ddd_civs=Civ.FIRE)

def _h_dm25rp4_044(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 6000, 'extra_breakers': 1})]
    if _creature_attacked_this_turn(engine, ctx):
        q.append(('BATTLE_PAIR', {'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm25rp4_044', 'SPELL_RESOLVE', _h_dm25rp4_044, workstream=WORKSTREAM)
_override('dm25rp4_048', shield_trigger=True, ddd_cost=4, ddd_civs=Civ.NATURE)

def _h_dm25rp4_048(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('MANA_BOOST', {'count': 1})]
    if _creature_attacked_this_turn(engine, ctx):
        q.append(('TARGET_STACK', {'scope': 'OPP', 'creature_only': False, 'max_cost': 5, 'op': 'MANA', 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm25rp4_048', 'SPELL_RESOLVE', _h_dm25rp4_048, workstream=WORKSTREAM)
_override('dm25rp4_068', shield_trigger=True)
register_trigger_handler('dm25rp4_068', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'DESTROY', 'store_cost_key': 'dest_cost'}), ('MILL_BY_CTX_COST', {'key': 'dest_cost'})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_s08', ddd_cost=5, ddd_civs=Civ.LIGHT | Civ.WATER | Civ.NATURE, ddd_from_mana=True)

def _h_dm25rp3_s08(engine, me, sc, st_el, ctx) -> bool:
    modes = [('2ドロー＆手札1枚を山札の上か下に置く', [('DRAW', {'count': 2}), ('HAND_TO_DECK', {'count': 1, 'pos': 'TOP_OR_BOTTOM'})]), ('コスト3以下のカード1枚を手札から無料実行', [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'ANY', 'max_cost': 3})]), ('コスト6以下のエレメント1つを持ち主のマナへ', [('TARGET_STACK', {'scope': 'ANY', 'creature_only': False, 'max_cost': 6, 'op': 'MANA'})])]
    is_ddd = bool(ctx.get('allow_ddd_only'))
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=3 if is_ddd else 2, allow_repeat=True, optional_after=2 if is_ddd else None)
    return True
register_trigger_handler('dm25rp3_s08', 'SPELL_RESOLVE', _h_dm25rp3_s08, workstream=WORKSTREAM)
_override('dm25rp3_003', guard_strike=True, charger=True)
register_trigger_handler('dm25rp3_003', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('BOUNCE_ALL_OPP', {'creature_only': False}), ('LOCK_OPP_SPELL', {})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_010', shield_trigger=True)

@_step_fn('JAAKU_FREEZE_GE_COST')
def _step_jaaku_freeze(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    disc_cost = ctx.get('disc_cost')
    if disc_cost is None:
        return False
    opp = engine.state.players[1 - me.player_id]
    for s in _all_stacks(engine, opp, creature_only=True):
        if s.top_card.card_def.cost >= int(disc_cost):
            s.freeze_until_global_turn = max(s.freeze_until_global_turn, engine.state.global_turn)
            s.cannot_attack_until_global_turn = max(s.cannot_attack_until_global_turn, engine.state.global_turn)
    return False
register_trigger_handler('dm25rp3_010', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DRAW', {'count': 3}), ('DISCARD_SELF', {'store_cost_key': 'disc_cost'}), ('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_cost_from_ctx': 'disc_cost', 'op': 'DESTROY', 'optional': True}), ('JAAKU_FREEZE_GE_COST', {})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_031', shield_trigger=True, ddd_cost=2, ddd_civs=Civ.LIGHT)
register_trigger_handler('dm25rp3_031', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'TAP', 'cannot_untap': True, 'count': 2})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_032', guard_strike=True)
register_trigger_handler('dm25rp3_032', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 0, 'on_break_shieldize': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_036', shield_trigger=True, ddd_cost=3, ddd_civs=Civ.WATER)
register_trigger_handler('dm25rp3_036', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'ANY', 'creature_only': True, 'op': 'BOUNCE', 'count': 2, 'up_to': True}), ('DRAW', {'count': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_037', ddd_cost=2, ddd_civs=Civ.WATER)
register_trigger_handler('dm25rp3_037', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DRAW', {'count': 1}), ('PLAY_FREE', {'zones': ['HAND'], 'kind': 'NON_CREATURE', 'max_cost': 3, 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_047', shield_trigger=True, ddd_cost=1, ddd_civs=Civ.FIRE)
register_trigger_handler('dm25rp3_047', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_cost': 4, 'op': 'DESTROY'})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_052', shield_trigger=True, ddd_cost=2, ddd_civs=Civ.NATURE)
register_trigger_handler('dm25rp3_052', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 6000, 'powered_breaker': True, 'store_stack_key': 'buffed_own'}), ('BATTLE_PAIR', {'use_stored_own': 'buffed_own', 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_057', ddd_cost=1, ddd_civs=Civ.LIGHT)
register_trigger_handler('dm25rp3_057', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'CREATURE', 'max_cost': 3})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_067', ddd_cost=1, ddd_civs=Civ.DARKNESS)
register_trigger_handler('dm25rp3_067', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('MILL', {'count': 3}), ('RECOVER_ZONE', {'zone': 'GRAVE', 'creature_only': True, 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_072', ddd_cost=1, ddd_civs=Civ.FIRE)
register_trigger_handler('dm25rp3_072', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'SELF', 'creature_only': True, 'op': 'POWER_MOD', 'delta': 0, 'grant_sa': True, 'extra_breakers': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp3_077', ddd_cost=2, ddd_civs=Civ.NATURE)
register_trigger_handler('dm25rp3_077', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('UNTAP_MANA', {'count': 5})], ctx), True)[1], workstream=WORKSTREAM)

def _cost_dm25rp2_s10(engine, player, card, evo, cost, civs, h_owner, h_stack):
    if h_stack is not None:
        return cost
    return min(cost, 4) if len(player.graveyard) >= 6 else cost
register_static_hook('dm25rp2_s10', 'COST_MOD', _cost_dm25rp2_s10, workstream=WORKSTREAM)

def _h_dm25rp2_s10(engine, me, sc, st_el, ctx) -> bool:
    modes = [('手札をすべて捨て、その枚数+1枚ドロー', [('DISCARD_ALL_DRAW_PLUS_1', {})]), ('相手エレメント1つバウンス＆相手1ランダムハンデス', [('TARGET_STACK', {'scope': 'OPP', 'creature_only': False, 'op': 'BOUNCE'}), ('DISCARD_RANDOM_OPP', {'count': 1})]), ('墓地からコスト5以下クリーチャー1体出す（SA・EOT破壊）', [('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE', 'max_cost': 5, 'grant_sa': True, 'eot_destroy': True})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm25rp2_s10', 'SPELL_RESOLVE', _h_dm25rp2_s10, workstream=WORKSTREAM)
_override('dm25rp2_011', shield_trigger=True)
register_trigger_handler('dm25rp2_011', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('LOOK_TOP', {'look_n': 5, 'shuffle_first': True, 'mode': 'PICK1_DRAGON_OR_NEO_BZ_REST_BOTTOM'})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp2_057', shield_trigger=True)
register_trigger_handler('dm25rp2_057', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'TAP', 'count_per_own_creature': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp2_062', shield_trigger=True)
register_trigger_handler('dm25rp2_062', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'DECK_TOP_OR_BOTTOM_OPP_CHOOSE'})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp2_067', shield_trigger=True)

@_step_fn('ZENOMIC_NOW_APNAP')
def _step_zenomic_apnap(engine: BattleEngine, me: PlayerZoneState, sc: CardInstance | None, p: dict[str, Any], q: list, ctx: dict) -> bool:
    st = engine.state
    ap = st.players[st.turn_player]
    nap = st.players[1 - st.turn_player]
    ap_cands = _targetable_stacks(engine, ap, creature_only=True, by_opp=False)
    nap_cands = _targetable_stacks(engine, nap, creature_only=True, by_opp=False)
    if not ctx.get('allow_interactive', True):
        targets: list[tuple[PlayerZoneState, ElementStack]] = []
        if ap_cands:
            targets.append((ap, ap_cands[0]))
        if nap_cands:
            targets.append((nap, nap_cands[0]))
        for ow, s in targets:
            engine._destroy_stack(ow, s)
        return False
    if ap_cands:
        return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '死神ゼノミックナウ')}: 破壊する自分のクリーチャーを1体選んでください", candidates=[s.top_card for s in ap_cands], labels=[f'自分: {s.top_card.name} (P{engine._stack_effective_power(ap, s)})' for s in ap_cands], target_ids=[s.instance_id for s in ap_cands], allow_pass=False, handler_key='ZENOMIC_AP_PICK', handler_data={'ap_id': ap.player_id, 'nap_id': nap.player_id}, queue=q, ctx=ctx, owner_id=ap.player_id)
    if nap_cands:
        return _open_w03_choice(engine, me, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '死神ゼノミックナウ')}: 破壊する自分のクリーチャーを1体選んでください", candidates=[s.top_card for s in nap_cands], labels=[f'自分: {s.top_card.name} (P{engine._stack_effective_power(nap, s)})' for s in nap_cands], target_ids=[s.instance_id for s in nap_cands], allow_pass=False, handler_key='ZENOMIC_NAP_PICK', handler_data={'ap_id': ap.player_id, 'ap_tid': None, 'nap_id': nap.player_id}, queue=q, ctx=ctx, owner_id=nap.player_id)
    return False

@_choice_resolver('ZENOMIC_AP_PICK')
def _res_zenomic_ap_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    ap_id = int(hdata['ap_id'])
    nap_id = int(hdata['nap_id'])
    ap_tid = pc.target_instance_ids[int(act['index'])]
    nap = engine.state.players[nap_id]
    nap_cands = _targetable_stacks(engine, nap, creature_only=True, by_opp=False)
    if nap_cands:
        return _open_w03_choice(engine, caster, sc, choice_kind='TARGET_CREATURE', prompt=f"{(sc.name if sc else '死神ゼノミックナウ')}: 破壊する自分のクリーチャーを1体選んでください", candidates=[s.top_card for s in nap_cands], labels=[f'自分: {s.top_card.name} (P{engine._stack_effective_power(nap, s)})' for s in nap_cands], target_ids=[s.instance_id for s in nap_cands], allow_pass=False, handler_key='ZENOMIC_NAP_PICK', handler_data={'ap_id': ap_id, 'ap_tid': ap_tid, 'nap_id': nap_id}, queue=q, ctx=ctx, owner_id=nap.player_id)
    ap = engine.state.players[ap_id]
    s_ap = ap.find_stack(int(ap_tid)) if ap_tid is not None else None
    if s_ap is not None:
        engine._destroy_stack(ap, s_ap)
    return False

@_choice_resolver('ZENOMIC_NAP_PICK')
def _res_zenomic_nap_pick(engine, caster, me, opp, sc, pc, act, hdata, q, ctx) -> bool:
    ap = engine.state.players[int(hdata['ap_id'])]
    nap = engine.state.players[int(hdata['nap_id'])]
    ap_tid = hdata.get('ap_tid')
    nap_tid = pc.target_instance_ids[int(act['index'])]
    s_ap = ap.find_stack(int(ap_tid)) if ap_tid is not None else None
    s_nap = nap.find_stack(int(nap_tid)) if nap_tid is not None else None
    if s_ap is not None:
        engine._destroy_stack(ap, s_ap)
    if s_nap is not None:
        engine._destroy_stack(nap, s_nap)
    return False
register_trigger_handler('dm25rp2_067', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('ZENOMIC_NOW_APNAP', {})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp2_072', shield_trigger=True)

def _h_dm25rp2_072(engine, me, sc, st_el, ctx) -> bool:
    modes = [('カードを2枚引く', [('DRAW', {'count': 2})]), ('相手のパワー9000以下クリーチャーを1体破壊', [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_power': 9000, 'op': 'DESTROY'})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=1, allow_repeat=False, pre_queue=[('DISCARD_SELF', {})])
    return True
register_trigger_handler('dm25rp2_072', 'SPELL_RESOLVE', _h_dm25rp2_072, workstream=WORKSTREAM)
_override('dm25rp2_077', shield_trigger=True)
register_trigger_handler('dm25rp2_077', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('BATTLE_PAIR', {'optional': True}), ('MANA_BOOST', {'count': 1})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp1_s07', opp_turn_end_free_cast_min_creatures=3)

def _h_dm25rp1_s07(engine, me, sc, st_el, ctx) -> bool:
    modes = [('2ドロー＆1ディスカード', [('DRAW', {'count': 2}), ('DISCARD_SELF', {})]), ('墓地からS・トリガー1枚を無料実行（呪文は山札の下へ）', [('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'ST_CARD', 'spell_to_deck_bottom': True})]), ('クリーチャーを1体選びシールド化', [('TARGET_STACK', {'scope': 'ANY', 'creature_only': True, 'op': 'SHIELD'})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm25rp1_s07', 'SPELL_RESOLVE', _h_dm25rp1_s07, workstream=WORKSTREAM)
_override('dm25rp1_031', guard_strike=True)
register_trigger_handler('dm25rp1_031', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DRAW', {'per_own_evo': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp1_035', guard_strike=True)
register_trigger_handler('dm25rp1_035', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'BOUNCE', 'count': 2, 'up_to': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp1_039', guard_strike=True)
register_trigger_handler('dm25rp1_039', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE', 'total_cost_budget': 6, 'max_picks': 2, 'up_to': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm25rp1_042', guard_strike=True)
register_trigger_handler('dm25rp1_042', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('BATTLE_PAIR', {'optional': False})], ctx), True)[1], workstream=WORKSTREAM)
register_trigger_handler('dm25rp1_062', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('DRAW', {'count': 2}), ('DISCARD_SELF', {'only_if_no_evo': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('spdeck13_011', shield_trigger=True)

def _h_spdeck13_011(engine, me, sc, st_el, ctx) -> bool:
    modes = [('相手クリーチャー1体のパワーを-12000', [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'POWER_MOD', 'delta': -12000})]), ('相手クリーチャーすべてのパワーを-3000', [('POWER_ALL_OPP', {'delta': -3000})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=1, allow_repeat=False)
    return True
register_trigger_handler('spdeck13_011', 'SPELL_RESOLVE', _h_spdeck13_011, workstream=WORKSTREAM)
register_trigger_handler('promoy24_006', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'ABYSS_CREATURE', 'max_cost': 8, 'store_stack_key': 'revived_abyss'}), ('BATTLE_PAIR', {'use_stored_own': 'revived_abyss', 'optional': True})], ctx), True)[1], workstream=WORKSTREAM)
_override('promoy24_058', shield_trigger=True)
register_trigger_handler('promoy24_058', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'LIGHT_NON_EVO_DRAGON', 'max_cost': 7, 'grant_blocker': True})], ctx), True)[1], workstream=WORKSTREAM)

def _h_dm26rp4_s011(engine, me, sc, st_el, ctx) -> bool:
    modes = [('山札上4枚を見て1枚マナ、残り墓地', [('LOOK_TOP', {'look_n': 4, 'pick_count': 1, 'mode': 'PICK_MANA_REST_GRAVE'})]), ('相手クリーチャーすべてを自墓地1枚につき-1000', [('POWER_ALL_OPP', {'per_my_grave': True})]), ('自マナ枚数以下のコストのクリーチャーを墓地から1体出す', [('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE', 'max_cost_eq_mana': True})])]
    _start_mode_spell(engine, me, sc, ctx, modes=modes, pick_count=2, allow_repeat=True)
    return True
register_trigger_handler('dm26rp4_s011', 'SPELL_RESOLVE', _h_dm26rp4_s011, workstream=WORKSTREAM)
_override('dm26rp4_008', counterattack_cost=4, counterattack_civs=Civ.LIGHT | Civ.DARKNESS)
register_trigger_handler('dm26rp4_008', 'SPELL_RESOLVE', lambda e, me, sc, st_el, ctx: (_run_queue(e, me, sc, [('MILL', {'count': 4, 'optional': True}), ('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'CREATURE', 'max_cost': 3, 'max_picks': 2, 'up_to': True, 'grant_blocker_mode': 'UNTIL_NEXT_TURN_COMPAT'})], ctx), True)[1], workstream=WORKSTREAM)
_override('dm26rp4_030', shield_trigger=True, shield_trigger_plus=True, st_plus_actions=())

def _h_dm26rp4_030(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('PLAY_FREE', {'zones': ['HAND'], 'kind': 'CREATURE', 'max_cost': 3, 'optional': True, 'grant_blocker': True})]
    if _is_stp_active(engine, me, sc, ctx):
        q.append(('DRAW', {'per_own_creature': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp4_030', 'SPELL_RESOLVE', _h_dm26rp4_030, workstream=WORKSTREAM)
_override('dm26rp4_033', shield_trigger=True, shield_trigger_plus=True, st_plus_actions=())

def _h_dm26rp4_033(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('DRAW', {'count': 2}), ('DISCARD_SELF', {})]
    if _is_stp_active(engine, me, sc, ctx):
        q.append(('PLAY_FREE', {'zones': ['GRAVE'], 'kind': 'SPELL', 'max_cost': 4, 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp4_033', 'SPELL_RESOLVE', _h_dm26rp4_033, workstream=WORKSTREAM)
_override('dm26rp4_038', shield_trigger=True, shield_trigger_plus=True, st_plus_actions=())

def _h_dm26rp4_038(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('MILL', {'count': 3}), ('RECOVER_ZONE', {'zone': 'GRAVE', 'creature_only': True, 'optional': False})]
    if _is_stp_active(engine, me, sc, ctx):
        q.append(('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'untapped_only': True, 'op': 'DESTROY', 'count': 2, 'opp_chooses': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp4_038', 'SPELL_RESOLVE', _h_dm26rp4_038, workstream=WORKSTREAM)
_override('dm26rp4_041', shield_trigger=True, shield_trigger_plus=True, st_plus_actions=())

def _h_dm26rp4_041(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'max_power': 4000, 'op': 'DESTROY'})]
    if _is_stp_active(engine, me, sc, ctx):
        setattr(engine.state, 'w03_destroy_attacker_on_attack_end_turn', engine.state.global_turn)
        engine.state.event_log.append('  -> 竜炎の拳!(P-): このターン、攻撃したクリーチャーは攻撃の終わりに破壊される')
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp4_041', 'SPELL_RESOLVE', _h_dm26rp4_041, workstream=WORKSTREAM)
_override('dm26rp4_044', shield_trigger=True, shield_trigger_plus=True, st_plus_actions=())

def _h_dm26rp4_044(engine, me, sc, st_el, ctx) -> bool:
    q: list[tuple[str, dict[str, Any]]] = [('LOOK_TOP', {'look_n': 5, 'mode': 'PICK1_CREATURE_HAND_REST_BOTTOM', 'optional': True})]
    if _is_stp_active(engine, me, sc, ctx):
        q.append(('TARGET_STACK', {'scope': 'OPP', 'creature_only': True, 'op': 'MANA', 'optional': True}))
    _run_queue(engine, me, sc, q, ctx)
    return True
register_trigger_handler('dm26rp4_044', 'SPELL_RESOLVE', _h_dm26rp4_044, workstream=WORKSTREAM)
