from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W09_creatures_fire'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_jokers(cd: CardDef) -> bool:
    return _is_race(cd, 'ジョーカーズ')

def _is_dispector(cd: CardDef) -> bool:
    return _is_race(cd, 'ディスペクター')

def _is_hyper_creature(cd: CardDef) -> bool:
    return cd.card_type == CardType.CREATURE and (_is_race(cd, '超化獣') or bool(cd.hyper_text or cd.hyper_power is not None))

def _is_element_card(cd: CardDef) -> bool:
    return cd.card_type in _ELEMENT_TYPES

def _jokers_total_count(engine: 'BattleEngine', owner: 'PlayerZoneState') -> int:
    bz_cnt = sum((1 for s in owner.battle_zone if not s.is_sealed and _is_jokers(s.top_card.card_def)))
    mana_cnt = sum((1 for c in owner.mana_zone if not owner.is_mana_face_down(c) and _is_jokers(c.card_def)))
    return bz_cnt + mana_cnt

def _has_fire_mana_arms(owner: 'PlayerZoneState', threshold: int) -> bool:
    return sum((1 for c in owner.mana_zone if not owner.is_mana_face_down(c) and bool(c.card_def.civs & Civ.FIRE))) >= threshold

def _targetable_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', *, max_power: int | None=None, max_cost: int | None=None, blocker_or_max_power: int | None=None, exclude_ids: set[int] | None=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    ex = exclude_ids or set()
    for s in opp.battle_zone:
        if s.instance_id in ex:
            continue
        if not _is_creature_stack(engine, opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_power is not None and engine._stack_effective_power(opp, s) > max_power:
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if blocker_or_max_power is not None:
            is_blk = engine._stack_has_blocker_for(opp, s)
            pw_ok = engine._stack_effective_power(opp, s) <= blocker_or_max_power
            if not (is_blk or pw_ok):
                continue
        out.append(s)
    return out

def _targetable_opp_elements(engine: 'BattleEngine', opp: 'PlayerZoneState', *, max_cost: int | None=None, less_than_cost: int | None=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if engine._is_untargetable(opp, s):
            continue
        c_cost = s.top_card.card_def.cost
        if max_cost is not None and c_cost > max_cost:
            continue
        if less_than_cost is not None and c_cost >= less_than_cost:
            continue
        out.append(s)
    return out

def _open_choice(engine: 'BattleEngine', decision_player_id: int, effect_id: str, choice_kind: str, source_card_name: str, prompt: str, *, candidates: list[CardInstance] | None=None, target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    c = ctx or {}
    ret_phase = c.get('return_phase') or st.phase
    ret_dp = c.get('return_decision_player')
    if ret_dp is None:
        ret_dp = st.decision_player
    cand_list = list(candidates or [])
    labels_list = list(candidate_labels or [])
    if not cand_list and labels_list:
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'w09_mode_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    pc_meta = dict(meta or {})
    if c.get('resume_attack_ctx'):
        pc_meta.setdefault('resume_attack_ctx', c['resume_attack_ctx'])
    st.pending_choice = PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=labels_list, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, meta=pc_meta)
    st.phase = 'EFFECT_CHOICE'
    st.decision_player = decision_player_id
    return True

def _discard_hand_card(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance) -> bool:
    if card not in owner.hand:
        return False
    owner.hand.remove(card)
    card.tapped = False
    owner.graveyard.append(card)
    engine._on_cards_put_to_grave(owner, [card])
    if hasattr(engine, '_on_self_cards_discarded'):
        engine._on_self_cards_discarded(owner, [card])
    return True

def _grant_sa_turn(owner: 'PlayerZoneState', target: ElementStack) -> None:
    target.temp_sa_turn = owner.turn_count
    owner.sa_granted_ids.add(target.instance_id)

def _can_deploy_free_element(owner: 'PlayerZoneState', card: CardInstance) -> bool:
    cd = card.card_def
    if cd.is_pure_evolution():
        return any((not s.is_sealed and s.can_be_evolved_on(cd) for s in owner.battle_zone))
    return True

def _deploy_free_element(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str='DECK', evo_target: ElementStack | None=None) -> ElementStack | None:
    cd = card.card_def
    if cd.is_pure_evolution():
        if evo_target is None or evo_target not in owner.battle_zone or (not evo_target.can_be_evolved_on(cd)):
            bases = [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd)]
            if not bases:
                return None
            evo_target = bases[0]
    stack = engine._enter_battle_zone(owner, card, evo_target=evo_target, tapped=False, from_zone=from_zone, paid_mana=False)
    if stack.instance_id > 0:
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=card, source_stack_id=stack.instance_id)
        return stack
    return None

def _open_evo_base_choice_or_deploy(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, source_card_name: str, from_zone: str='DECK', ctx: dict[str, Any] | None=None, on_done: Any=None) -> tuple[bool, ElementStack | None]:
    cd = card.card_def
    if cd.is_pure_evolution():
        bases = [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd)]
        if not bases:
            return (False, None)
        if len(bases) >= 2:
            _open_choice(engine, owner.player_id, 'W09_EVO_BASE_CHOICE', 'TARGET_CREATURE', source_card_name, f'{source_card_name}: 《{card.name}》の進化元にするクリーチャーを選んでください', candidates=[s.top_card for s in bases], target_instance_ids=[s.instance_id for s in bases], candidate_labels=[f'[進化元] {s.top_card.name}' for s in bases], allow_pass=False, ctx=ctx, meta={'card': card, 'from_zone': from_zone, 'source_card_name': source_card_name, 'on_done': on_done, 'ctx': ctx or {}})
            return (True, None)
        st = _deploy_free_element(engine, owner, card, from_zone=from_zone, evo_target=bases[0])
        return (False, st)
    st = _deploy_free_element(engine, owner, card, from_zone=from_zone)
    return (False, st)

def _w09_evo_base_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card: CardInstance | None = pc.meta.get('card')
    from_zone = str(pc.meta.get('from_zone', 'DECK'))
    src_name = str(pc.meta.get('source_card_name', pc.source_card_name))
    on_done = pc.meta.get('on_done')
    idx = int(act.get('index', 0))
    evo_target: ElementStack | None = None
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        evo_target = me.find_stack(tid) if tid is not None else None
    deployed = None
    if card is not None:
        deployed = _deploy_free_element(engine, me, card, from_zone=from_zone, evo_target=evo_target)
        if deployed is not None:
            engine.state.event_log.append(f'  -> {src_name}: 《{card.name}》をバトルゾーンに出した')
    if callable(on_done):
        if on_done(engine, me, opp, deployed, pc):
            return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W09_EVO_BASE_CHOICE', _w09_evo_base_choice)

def _open_deck_order_choice(engine: 'BattleEngine', decision_player_id: int, deck_owner_id: int, cards: list[CardInstance], *, to_top: bool, source_card_name: str, ctx: dict[str, Any] | None=None, tentative_placed: bool=False, on_done: Any=None) -> bool:
    deck_owner = engine.state.players[deck_owner_id]
    if not cards:
        if callable(on_done):
            return bool(on_done(engine, deck_owner, []))
        return False
    if len(cards) == 1:
        if not tentative_placed:
            c = cards[0]
            c.tapped = False
            if to_top:
                deck_owner.deck.insert(0, c)
            else:
                deck_owner.deck.append(c)
        if callable(on_done):
            return bool(on_done(engine, deck_owner, list(cards)))
        return False
    pos_txt = '山札の上' if to_top else '山札の下'
    step_txt = '一番上に置くカード' if to_top else '先に山札の下へ置くカード'
    _open_choice(engine, decision_player_id, 'W09_DECK_ORDER', 'CARD', source_card_name, f'{source_card_name}: {pos_txt}に置く順序を選択（{step_txt}・残{len(cards)}枚）', candidates=list(cards), candidate_labels=[f'[{pos_txt}へ] {c.name}' for c in cards], allow_pass=False, ctx=ctx, meta={'deck_owner_id': deck_owner_id, 'remaining': list(cards), 'ordered': [], 'to_top': to_top, 'source_card_name': source_card_name, 'tentative_placed': tentative_placed, 'all_cards': list(cards), 'on_done': on_done, 'ctx': ctx or {}})
    return True

def _w09_deck_order_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    deck_owner_id = int(pc.meta.get('deck_owner_id', me.player_id))
    deck_owner = engine.state.players[deck_owner_id]
    remaining: list[CardInstance] = list(pc.meta.get('remaining') or [])
    ordered: list[CardInstance] = list(pc.meta.get('ordered') or [])
    to_top = bool(pc.meta.get('to_top', False))
    src_name = str(pc.meta.get('source_card_name', pc.source_card_name))
    tentative_placed = bool(pc.meta.get('tentative_placed', False))
    all_cards: list[CardInstance] = list(pc.meta.get('all_cards') or [])
    on_done = pc.meta.get('on_done')
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    idx = int(act.get('index', 0))
    if 0 <= idx < len(remaining):
        chosen = remaining.pop(idx)
        ordered.append(chosen)
    if len(remaining) == 1:
        ordered.append(remaining.pop(0))
    if remaining:
        pos_txt = '山札の上' if to_top else '山札の下'
        step_txt = '次に置くカード' if to_top else '次に山札の下へ置くカード'
        _open_choice(engine, pc.owner_id, 'W09_DECK_ORDER', 'CARD', src_name, f'{src_name}: {pos_txt}に置く順序を選択（{step_txt}・残{len(remaining)}枚）', candidates=list(remaining), candidate_labels=[f'[{pos_txt}へ] {c.name}' for c in remaining], allow_pass=False, ctx=ctx, meta={'deck_owner_id': deck_owner_id, 'remaining': remaining, 'ordered': ordered, 'to_top': to_top, 'source_card_name': src_name, 'tentative_placed': tentative_placed, 'all_cards': all_cards, 'on_done': on_done, 'ctx': ctx})
        return True
    if tentative_placed:
        placed_uids = {c.uid for c in all_cards}
        deck_owner.deck = [c for c in deck_owner.deck if c.uid not in placed_uids]
    for c in ordered:
        c.tapped = False
    if to_top:
        deck_owner.deck[0:0] = ordered
    else:
        deck_owner.deck.extend(ordered)
    pos_txt = '山札の上' if to_top else '山札の下'
    engine.state.event_log.append(f'  -> {src_name}: {len(ordered)}枚を希望の順序で{pos_txt}に置いた')
    if callable(on_done):
        if on_done(engine, deck_owner, ordered):
            return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W09_DECK_ORDER', _w09_deck_order_choice)

def _resolve_effect_battle(engine: 'BattleEngine', me: 'PlayerZoneState', my_stack: ElementStack, opp: 'PlayerZoneState', opp_stack: ElementStack) -> None:
    from src.battle.effect_executor import get_compiled_spec
    my_sp = get_compiled_spec(my_stack.top_card.card_def)
    opp_sp = get_compiled_spec(opp_stack.top_card.card_def)
    pa_offset = int(getattr(my_sp, 'power_attacker', 0) or 0)
    pb_offset = int(getattr(opp_sp, 'powered_blocker', 0) or 0)
    if pa_offset:
        my_stack.power_mod_turn -= pa_offset
    if pb_offset:
        opp_stack.power_mod_turn -= pb_offset
    try:
        engine._resolve_creature_battle(me, my_stack, opp, opp_stack)
    finally:
        if pa_offset:
            my_stack.power_mod_turn += pa_offset
        if pb_offset:
            opp_stack.power_mod_turn += pb_offset

def _destroy_targeted_opp_stack(engine: 'BattleEngine', opp: 'PlayerZoneState', target: ElementStack) -> None:
    engine._notify_creature_targeted_by_opp(opp, target)
    if target in opp.battle_zone:
        engine._destroy_stack(opp, target)

def _joe_eot_return_and_draw(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, source_card: CardInstance | None, card_label: str) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if not getattr(source_stack, '_w09_joe_used', False):
        return True
    if engine._has_leave_immunity(owner, source_stack):
        engine.state.event_log.append(f'  -> J・O・E終了時({card_label}): 場を離れないため不発')
        return True
    owner.battle_zone.remove(source_stack)
    owner.cannot_leave_until.pop(source_stack.instance_id, None)
    for c in source_stack.all_cards():
        c.tapped = False
        owner.deck.append(c)
    setattr(source_stack, '_w09_joe_used', False)
    engine.state.event_log.append(f'  -> J・O・E終了時({card_label}): 山札の下に置き、1枚ドロー')
    engine._draw(owner, 1)
    return True

def _joe_discount_map(engine: 'BattleEngine') -> dict[int, tuple[int, int, int]]:
    m = getattr(engine.state, '_w09_joe_discount_map', None)
    if m is None:
        m = {}
        setattr(engine.state, '_w09_joe_discount_map', m)
    return m

def _dramatic_joe_map(engine: 'BattleEngine') -> dict[int, tuple[int, int]]:
    m = getattr(engine.state, '_w09_dramatic_joe_map', None)
    if m is None:
        m = {}
        setattr(engine.state, '_w09_dramatic_joe_map', m)
    return m

def _make_joe_cost_mod(joe_val: int):

    def _hook(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
        if h_stack is None and player.player_id == h_owner.player_id:
            discounted = max(1, cost - joe_val)
            reduction = max(0, cost - discounted)
            if reduction > 0:
                _joe_discount_map(engine)[card.uid] = (engine.state.global_turn, reduction, joe_val)
            return discounted
        return cost
    return _hook

def _joe_maybe_open_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, source_card: CardInstance | None, *, joe_val: int, card_label: str, continue_fn: Any, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_card is not None and (not getattr(source_stack, '_w09_joe_resolved', False)):
        rec = _joe_discount_map(engine).pop(source_card.uid, None)
        if rec is not None and rec[0] == engine.state.global_turn and (rec[1] > 0):
            setattr(source_stack, '_w09_joe_resolved', True)
            _, reduction, jv = rec
            untapped_mana = [c for c in owner.mana_zone if not c.tapped]
            if len(untapped_mana) >= reduction:
                _open_choice(engine, owner.player_id, 'W09_JOE_CHOICE', 'MODE', card_label, f'{card_label}: J・O・E {jv} を使いますか？（使わない場合は追加マナ{reduction}をタップして通常召喚）', candidate_labels=[f'J・O・E {jv} を使う（ターン終了時に山札の下へ置き1枚ドロー）', f'通常召喚する（追加マナ{reduction}をタップして場に残す）'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'source_card': source_card, 'reduction': reduction, 'joe_val': jv, 'card_label': card_label, 'continue_fn': continue_fn, 'ctx': ctx})
                return True
            setattr(source_stack, '_w09_joe_used', True)
            engine.state.event_log.append(f'  -> J・O・E {jv}({card_label}): コスト-{reduction}で召喚（ターン終了時に山札の下へ）')
    return continue_fn(engine, owner, source_card, source_stack, ctx)

def _w09_joe_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    sid = pc.meta.get('source_stack_id')
    src_stack = me.find_stack(sid) if sid is not None else None
    src_card = pc.meta.get('source_card')
    reduction = int(pc.meta.get('reduction', 0))
    jv = int(pc.meta.get('joe_val', 0))
    card_label = str(pc.meta.get('card_label', pc.source_card_name))
    continue_fn = pc.meta.get('continue_fn')
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if idx == 0:
        if src_stack is not None:
            setattr(src_stack, '_w09_joe_used', True)
        engine.state.event_log.append(f'  -> J・O・E {jv}({card_label}): 使用を選択（ターン終了時に山札の下へ）')
    else:
        untapped = [c for c in me.mana_zone if not c.tapped]
        for c in untapped[:reduction]:
            c.tapped = True
        if src_stack is not None:
            setattr(src_stack, '_w09_joe_used', False)
        engine.state.event_log.append(f'  -> {card_label}: J・O・Eを使わず通常召喚（追加マナ{min(reduction, len(untapped))}タップ）')
    engine.state.pending_choice = None
    if callable(continue_fn):
        continue_fn(engine, me, src_card, src_stack, ctx)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_choice_handler('W09_JOE_CHOICE', _w09_joe_choice)

def _sync_w09_opt_discounts(engine: 'BattleEngine', owner: 'PlayerZoneState') -> None:
    pending: dict[tuple[int, int], tuple[int, int, str, int]] = getattr(engine.state, '_w09_pending_opt_discounts', None) or {}
    if not pending:
        return
    gturn = engine.state.global_turn
    hand_uids = {c.uid for c in owner.hand}
    mana_uids = {c.uid for c in owner.mana_zone}
    bz_this_turn_uids = {s.top_card.uid for s in owner.battle_zone if s.entered_global_turn == gturn}
    grave_uids = {c.uid for c in owner.graveyard}
    applied = getattr(engine.state, '_w09_opt_discount_applied', None)
    if applied is None:
        applied = {}
        setattr(engine.state, '_w09_opt_discount_applied', applied)
    to_del: list[tuple[int, int]] = []
    for k, rec in list(pending.items()):
        rec_turn, h_stack_id, opt_key = (rec[0], rec[1], rec[2])
        reduction = rec[3] if len(rec) > 3 else 0
        pid, cuid = k
        if rec_turn != gturn:
            to_del.append(k)
            continue
        if pid != owner.player_id:
            continue
        if cuid not in hand_uids and cuid not in mana_uids and (cuid in bz_this_turn_uids or cuid in grave_uids):
            hs = owner.find_stack(h_stack_id)
            if hs is not None:
                mark_once_per_turn(engine, hs, owner.player_id, opt_key)
                if reduction > 0 and cuid in bz_this_turn_uids:
                    applied[owner.player_id, cuid] = (gturn, h_stack_id, opt_key, reduction)
            to_del.append(k)
    for k in to_del:
        pending.pop(k, None)

def _record_w09_opt_discount(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, h_stack: ElementStack, opt_key: str, reduction: int=0) -> None:
    pending = getattr(engine.state, '_w09_pending_opt_discounts', None)
    if pending is None:
        pending = {}
        setattr(engine.state, '_w09_pending_opt_discounts', pending)
    pending[owner.player_id, card.uid] = (engine.state.global_turn, h_stack.instance_id, opt_key, reduction)

def _maybe_open_opt_discount_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, opt_key: str, card_label: str, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    _sync_w09_opt_discounts(engine, owner)
    eid = ctx.get('played_stack_id') or ctx.get('entered_stack_id')
    entered = owner.find_stack(int(eid)) if eid is not None else ctx.get('entered_stack')
    if entered is None or entered is source_stack:
        return True
    applied: dict[tuple[int, int], tuple[int, int, str, int]] = getattr(engine.state, '_w09_opt_discount_applied', None) or {}
    rec = applied.get((owner.player_id, entered.top_card.uid))
    if rec is None:
        return True
    gturn, h_stack_id, rec_key, reduction = rec
    if gturn != engine.state.global_turn or h_stack_id != source_stack.instance_id or rec_key != opt_key or (reduction <= 0):
        return True
    applied.pop((owner.player_id, entered.top_card.uid), None)
    untapped_mana = [c for c in owner.mana_zone if not c.tapped]
    if len(untapped_mana) < reduction:
        return True
    _open_choice(engine, owner.player_id, 'W09_OPT_DISCOUNT_CHOICE', 'MODE', card_label, f'{card_label}: コスト軽減(-{reduction})を使いますか？（使わない場合は追加マナ{reduction}をタップして温存）', candidate_labels=[f'{card_label}の軽減を使う（各ターン1度消費）', f'軽減を使わず温存する（追加マナ{reduction}をタップ）'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'opt_key': opt_key, 'reduction': reduction, 'card_label': card_label})
    return True

def _w09_opt_discount_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    src = me.find_stack(pc.meta.get('source_stack_id'))
    opt_key = str(pc.meta.get('opt_key', ''))
    reduction = int(pc.meta.get('reduction', 0))
    card_label = str(pc.meta.get('card_label', pc.source_card_name))
    if idx == 1:
        untapped = [c for c in me.mana_zone if not c.tapped]
        for c in untapped[:reduction]:
            c.tapped = True
        if src is not None:
            src.used_once_per_turn.pop(opt_key, None)
        engine.state.event_log.append(f'  -> {card_label}: 軽減を使わず温存（追加マナ{min(reduction, len(untapped))}タップ）')
    else:
        engine.state.event_log.append(f'  -> {card_label}: コスト軽減(-{reduction})を使用')
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W09_OPT_DISCOUNT_CHOICE', _w09_opt_discount_choice)

def _sync_w09_sasageru(engine: 'BattleEngine', owner: 'PlayerZoneState') -> None:
    pending: dict[tuple[int, int], tuple[int, int]] = getattr(engine.state, '_w09_pending_sasageru', None) or {}
    if not pending:
        return
    gturn = engine.state.global_turn
    hand_uids = {c.uid for c in owner.hand}
    mana_uids = {c.uid for c in owner.mana_zone}
    bz_this_turn_uids = {s.top_card.uid for s in owner.battle_zone if s.entered_global_turn == gturn}
    to_del: list[tuple[int, int]] = []
    for k, (rec_turn, h_stack_id) in list(pending.items()):
        pid, cuid = k
        if rec_turn != gturn:
            to_del.append(k)
            continue
        if pid != owner.player_id:
            continue
        if cuid not in hand_uids and cuid not in mana_uids and (cuid in bz_this_turn_uids):
            hs = owner.find_stack(h_stack_id)
            if hs is not None and hs in owner.battle_zone:
                engine.state.event_log.append(f'  -> ササゲール2({hs.top_card.name}): ディスペクター召喚のコスト軽減に伴い自壊')
                engine._destroy_stack(owner, hs)
            to_del.append(k)
    for k in to_del:
        pending.pop(k, None)

def _ukon_buffed_ids(engine: 'BattleEngine') -> set[int]:
    s = getattr(engine.state, '_w09_ukon_buffed_ids', None)
    if s is None:
        s = set()
        setattr(engine.state, '_w09_ukon_buffed_ids', s)
    return s

def _burn_rescue_lock_map(engine: 'BattleEngine') -> dict[int, int]:
    m = getattr(engine.state, '_w09_burn_rescue_lock', None)
    if m is None:
        m = {}
        setattr(engine.state, '_w09_burn_rescue_lock', m)
    return m
register_spec_override('dm26rp3_s005', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, other_creatures_power_plus=0, other_creatures_powered_breaker=False, joe_cost_minus=0, actions=()), workstream=WS)

def _upup_brand_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and owner.player_id == h_owner.player_id and (target is not h_stack) and _is_creature_stack(engine, owner, target) and (len(h_owner.hand) <= 1):
        return 4000
    return 0

def _upup_brand_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and owner.player_id == h_owner.player_id and (target is not h_stack) and _is_creature_stack(engine, owner, target) and (len(h_owner.hand) <= 1):
        eff_pw = engine._stack_effective_power(owner, target)
        pb = 1 + max(0, eff_pw // 6000)
        return max(base, pb)
    return base
register_static_hook('dm26rp3_s005', 'COST_MOD', _make_joe_cost_mod(4), workstream=WS)
register_static_hook('dm26rp3_s005', 'POWER_MOD', _upup_brand_power_mod, workstream=WS)
register_static_hook('dm26rp3_s005', 'BREAKERS_MOD', _upup_brand_breakers_mod, workstream=WS)

def _upup_brand_open_destroy_step(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining: int, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    while remaining > 0:
        cands = _targetable_opp_creatures(engine, opp, max_power=6000)
        if not cands:
            return False
        if len(cands) == 1:
            _destroy_targeted_opp_stack(engine, opp, cands[0])
            remaining -= 1
            continue
        return _open_choice(engine, owner.player_id, 'W09_UPUP_BRAND_DESTROY', 'TARGET_CREATURE', '“↑↑”ブランド', f'“↑↑”ブランド: 相手のパワー6000以下のクリーチャーを破壊（残り{remaining}体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=False, ctx=ctx, meta={'remaining': remaining, 'ctx': ctx})
    return False

def _upup_brand_on_play_body(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_UPUP_BRAND_DISCARD', 'CARD', '“↑↑”ブランド', '“↑↑”ブランド: 捨てる手札を選んでください（パスで破棄終了）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=True, pass_label='破棄を終了する', ctx=ctx, meta={'discarded_count': 0, 'ctx': ctx})
    return True

def _upup_brand_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _joe_maybe_open_choice(engine, owner, source_stack, source_card, joe_val=4, card_label='“↑↑”ブランド', continue_fn=_upup_brand_on_play_body, ctx=ctx)

def _upup_brand_discard_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    discarded = int(pc.meta.get('discarded_count', 0))
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if act.get('action') == 'PASS':
        if discarded > 0 and _upup_brand_open_destroy_step(engine, me, discarded, ctx):
            return True
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if _discard_hand_card(engine, me, chosen):
            discarded += 1
            engine.state.event_log.append(f'  -> “↑↑”ブランド: 手札から《{chosen.name}》を捨てた（計{discarded}枚）')
    if me.hand:
        _open_choice(engine, me.player_id, 'W09_UPUP_BRAND_DISCARD', 'CARD', '“↑↑”ブランド', f'“↑↑”ブランド: さらに捨てる手札を選んでください（現在{discarded}枚・パスで終了）', candidates=list(me.hand), candidate_labels=[f'[捨てる] {c.name}' for c in me.hand], allow_pass=True, pass_label='破棄を終了する', ctx=ctx, meta={'discarded_count': discarded, 'ctx': ctx})
        return True
    if discarded > 0 and _upup_brand_open_destroy_step(engine, me, discarded, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True

def _upup_brand_destroy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    remaining = int(pc.meta.get('remaining', 1))
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = opp.find_stack(tid) if tid is not None else None
        if tgt is not None:
            _destroy_targeted_opp_stack(engine, opp, tgt)
    remaining -= 1
    if remaining > 0 and _upup_brand_open_destroy_step(engine, me, remaining, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s005', 'ON_PLAY', _upup_brand_on_play, workstream=WS)
register_trigger_handler('dm26rp3_s005', 'ON_TURN_END', lambda e, o, sc, ss, ctx: _joe_eot_return_and_draw(e, o, ss, sc, '“↑↑”ブランド'), workstream=WS)
register_choice_handler('W09_UPUP_BRAND_DISCARD', _upup_brand_discard_choice)
register_choice_handler('W09_UPUP_BRAND_DESTROY', _upup_brand_destroy_choice)
register_spec_override('dm26rp3_003', lambda cd, sp: patch_spec(sp, joe_cost_minus=0, peek_top_deck=1, summon_from_deck_top=True), workstream=WS)

def _dramatic_musuko_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id and (card.card_def.card_type == CardType.CREATURE) and _is_jokers(card.card_def):
        in_hand = card in player.hand
        on_top = bool(player.deck) and player.deck[0] is card
        if in_hand or on_top:
            discounted = max(1, cost - 2)
            reduction = max(0, cost - discounted)
            if reduction > 0:
                _dramatic_joe_map(engine)[card.uid] = (engine.state.global_turn, reduction)
            return discounted
    return cost

def _dramatic_musuko_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool | None:
    if h_stack is not None and player.player_id == h_owner.player_id and _is_creature_stack(engine, player, target) and _is_jokers(target.top_card.card_def):
        return True
    return None

def _dramatic_maybe_open_joe_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', target_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if target_stack is None or target_stack not in owner.battle_zone:
        return False
    if getattr(target_stack, '_w09_dramatic_joe_resolved', False):
        return False
    dmap = _dramatic_joe_map(engine)
    rec = dmap.pop(target_stack.top_card.uid, None)
    if rec is None or rec[0] != engine.state.global_turn or rec[1] <= 0:
        return False
    setattr(target_stack, '_w09_dramatic_joe_resolved', True)
    reduction = rec[1]
    untapped_mana = [c for c in owner.mana_zone if not c.tapped]
    if len(untapped_mana) >= reduction:
        _open_choice(engine, owner.player_id, 'W09_DRAMATIC_JOE_CHOICE', 'MODE', 'ドラマチック息子', f'ドラマチック息子(J・O・E 2付与): 《{target_stack.top_card.name}》にJ・O・E 2を使いますか？（使わない場合は追加マナ{reduction}をタップして場に残す）', candidate_labels=['J・O・E 2 を使う（ターン終了時に山札の下へ置き1枚ドロー）', f'通常召喚する（追加マナ{reduction}をタップして場に残す）'], allow_pass=False, ctx=ctx, meta={'target_stack_id': target_stack.instance_id, 'reduction': reduction})
        return True
    setattr(target_stack, '_w09_dramatic_joe_used', True)
    engine.state.event_log.append(f'  -> ドラマチック息子(J・O・E 2): 《{target_stack.top_card.name}》をコスト-{reduction}で召喚（ターン終了時に山札の下へ）')
    return False

def _dramatic_joe_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    tgt = me.find_stack(pc.meta.get('target_stack_id'))
    reduction = int(pc.meta.get('reduction', 0))
    if idx == 0:
        if tgt is not None:
            setattr(tgt, '_w09_dramatic_joe_used', True)
            engine.state.event_log.append(f'  -> ドラマチック息子(J・O・E 2): 《{tgt.top_card.name}》はターン終了時に山札の下へ')
    else:
        untapped = [c for c in me.mana_zone if not c.tapped]
        for c in untapped[:reduction]:
            c.tapped = True
        if tgt is not None:
            setattr(tgt, '_w09_dramatic_joe_used', False)
            engine.state.event_log.append(f'  -> ドラマチック息子(J・O・E 2未使用): 追加マナ{min(reduction, len(untapped))}タップで《{tgt.top_card.name}》を場に残す')
    engine._finish_effect_choice(pc)
    return True

def _dramatic_musuko_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    eid = ctx.get('played_stack_id') or ctx.get('entered_stack_id')
    entered = owner.find_stack(int(eid)) if eid is not None else ctx.get('entered_stack')
    if entered is not None and entered is not source_stack:
        _dramatic_maybe_open_joe_choice(engine, owner, entered, ctx)
    return True

def _dramatic_musuko_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    dmap = _dramatic_joe_map(engine)
    gturn = engine.state.global_turn
    for s in list(owner.battle_zone):
        if s.entered_global_turn != gturn:
            continue
        used_dramatic_joe = getattr(s, '_w09_dramatic_joe_used', None)
        if used_dramatic_joe is False:
            dmap.pop(s.top_card.uid, None)
            continue
        if used_dramatic_joe is None:
            rec = dmap.get(s.top_card.uid)
            if rec is None or rec[0] != gturn:
                continue
        dmap.pop(s.top_card.uid, None)
        if getattr(s, '_w09_joe_used', False):
            continue
        setattr(s, '_w09_joe_used', True)
        _joe_eot_return_and_draw(engine, owner, s, s.top_card, f'ドラマチック息子付与J・O・E2:{s.top_card.name}')
    return True

def _dramatic_musuko_deck_top_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or engine.state.turn_player != owner.player_id or (not owner.deck):
        return True
    top = owner.deck[0]
    if top.card_def.card_type != CardType.CREATURE or not _is_jokers(top.card_def):
        return True
    if not _can_deploy_free_element(owner, top):
        return True
    cost, req_civs = engine._compute_cost(owner, top, None)
    if not engine._can_pay_mana(owner, cost, req_civs):
        return True
    owner.deck.pop(0)
    engine._pay_mana(owner, cost, req_civs)

    def _after_top_deploy(eng: 'BattleEngine', pl: 'PlayerZoneState', op: 'PlayerZoneState', deployed: ElementStack | None, evo_pc: PendingChoice) -> bool:
        if deployed is not None:
            eng.state.event_log.append(f'  -> ドラマチック息子: 山札の上からジョーカーズ《{top.name}》をコスト{cost}で召喚')
            return _dramatic_maybe_open_joe_choice(eng, pl, deployed, ctx)
        return False
    paused, deployed = _open_evo_base_choice_or_deploy(engine, owner, top, source_card_name='ドラマチック息子', from_zone='DECK_SUMMON', ctx=ctx, on_done=_after_top_deploy)
    if not paused and deployed is not None:
        engine.state.event_log.append(f'  -> ドラマチック息子: 山札の上からジョーカーズ《{top.name}》をコスト{cost}で召喚')
        _dramatic_maybe_open_joe_choice(engine, owner, deployed, ctx)
    return True
register_static_hook('dm26rp3_003', 'COST_MOD', _dramatic_musuko_cost_mod, workstream=WS)
register_static_hook('dm26rp3_003', 'CAN_ATTACK', _dramatic_musuko_can_attack, workstream=WS)
register_trigger_handler('dm26rp3_003', 'ON_ALLY_PLAY', _dramatic_musuko_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_003', 'ON_TURN_END', _dramatic_musuko_on_turn_end, workstream=WS)
register_trigger_handler('dm26rp3_003', 'ON_MAIN_DECK_TOP_SUMMON', _dramatic_musuko_deck_top_summon, workstream=WS)
register_choice_handler('W09_DRAMATIC_JOE_CHOICE', _dramatic_joe_choice)
register_spec_override('dm26rp3_018', lambda cd, sp: patch_spec(sp, guard_strike=True, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _king_the_best_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    if n <= 0:
        return True
    revealed: list[CardInstance] = [owner.deck.pop() for _ in range(n)]
    eligible = [c for c in revealed if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 8 and _is_jokers(c.card_def) and _can_deploy_free_element(owner, c)]
    if not eligible:
        owner.deck[0:0] = revealed
        engine.state.event_log.append(f'  -> キング・ザ・ベスト: 山札の下から{n}枚表向きにし該当なし、すべて山札の上に置いた')
        if len(revealed) >= 2:
            _open_deck_order_choice(engine, owner.player_id, owner.player_id, revealed, to_top=True, source_card_name='キング・ザ・ベスト', ctx=ctx, tentative_placed=True)
        return True
    _open_choice(engine, owner.player_id, 'W09_KING_THE_BEST_PLAY', 'CARD', 'キング・ザ・ベスト', 'キング・ザ・ベスト: コスト8以下のジョーカーズ・クリーチャーを1体出してもよい（残りは山札の上）', candidates=eligible, candidate_labels=[f'[出す] {c.name} (コスト{c.card_def.cost})' for c in eligible], allow_pass=True, pass_label='出さない（すべて山札の上へ）', ctx=ctx, meta={'revealed': revealed})
    return True

def _king_the_best_finish_rest(engine: 'BattleEngine', me: 'PlayerZoneState', rest: list[CardInstance], pc: PendingChoice) -> bool:
    if not rest:
        return False
    me.deck[0:0] = rest
    engine.state.event_log.append(f'  -> キング・ザ・ベスト: 残り{len(rest)}枚を山札の上に置いた')
    if len(rest) >= 2:
        ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
        return _open_deck_order_choice(engine, me.player_id, me.player_id, rest, to_top=True, source_card_name='キング・ザ・ベスト', ctx=ctx, tentative_placed=True)
    return False

def _king_the_best_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    revealed: list[CardInstance] = list(pc.meta.get('revealed') or [])
    ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    played: CardInstance | None = None
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            cand = pc.candidates[idx]

            def _after_evo(eng, pl, op, deployed, evo_pc):
                rest_after = [c for c in revealed if c is not (cand if deployed is not None else None)]
                return _king_the_best_finish_rest(eng, pl, rest_after, evo_pc)
            paused, deployed = _open_evo_base_choice_or_deploy(engine, me, cand, source_card_name='キング・ザ・ベスト', from_zone='DECK', ctx=ctx, on_done=_after_evo)
            if paused:
                return True
            if deployed is not None:
                played = cand
                engine.state.event_log.append(f'  -> キング・ザ・ベスト: 《{cand.name}》をバトルゾーンに出した')
    rest = [c for c in revealed if c is not played]
    if _king_the_best_finish_rest(engine, me, rest, pc):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_018', 'ON_ATTACK', _king_the_best_on_attack, workstream=WS)
register_choice_handler('W09_KING_THE_BEST_PLAY', _king_the_best_choice)
register_spec_override('dm26rp3_041', lambda cd, sp: patch_spec(sp, breakers=2, guardman=False, super_guardman=True, joe_cost_minus=0, actions=()), workstream=WS)
register_static_hook('dm26rp3_041', 'COST_MOD', _make_joe_cost_mod(2), workstream=WS)

def _ketsukacchin_on_play_body(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    has_opp = bool(opp.shields)
    has_self = bool(owner.shields)
    if not has_opp and (not has_self):
        return True
    if has_opp and has_self:
        _open_choice(engine, owner.player_id, 'W09_KETSUKACCHIN_SIDE', 'MODE', 'ケツカッちん', 'ケツカッちん: ブレイクするシールドの持ち主を選んでください', candidate_labels=[f'相手のシールドを1つブレイク（残{len(opp.shields)}）', f'自分のシールドを1つブレイク（残{len(owner.shields)}）'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
        return True
    defender = opp if has_opp else owner
    engine._break_shields(owner, defender, 1, reason='ケツカッちん', attacker=source_stack, allow_choose=True)
    return True

def _ketsukacchin_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _joe_maybe_open_choice(engine, owner, source_stack, source_card, joe_val=2, card_label='ケツカッちん', continue_fn=_ketsukacchin_on_play_body, ctx=ctx)

def _ketsukacchin_side_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    sid = pc.meta.get('source_stack_id')
    src = me.find_stack(sid) if sid is not None else None
    defender = opp if idx == 0 else me
    paused = engine._break_shields(me, defender, 1, reason='ケツカッちん', attacker=src, allow_choose=True)
    if not paused:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_041', 'ON_PLAY', _ketsukacchin_on_play, workstream=WS)
register_trigger_handler('dm26rp3_041', 'ON_TURN_END', lambda e, o, sc, ss, ctx: _joe_eot_return_and_draw(e, o, ss, sc, 'ケツカッちん'), workstream=WS)
register_choice_handler('W09_KETSUKACCHIN_SIDE', _ketsukacchin_side_choice)
register_spec_override('dm26rp3_043', lambda cd, sp: patch_spec(sp, sasageru=0, actions=()), workstream=WS)

def _sasageru2_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id and (h_stack in player.battle_zone) and (card.card_def.card_type == CardType.CREATURE) and _is_dispector(card.card_def):
        return max(1, cost - 2)
    return cost

def _sasageru2_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    eid = ctx.get('played_stack_id') or ctx.get('entered_stack_id')
    entered = owner.find_stack(int(eid)) if eid is not None else ctx.get('entered_stack')
    if entered is not None and entered is not source_stack and (not getattr(entered, '_skip_sasageru_destroy', False)) and _is_dispector(entered.top_card.card_def):
        engine.state.event_log.append(f'  -> ササゲール2({source_stack.top_card.name}): ディスペクター召喚のコスト軽減に伴い自壊')
        engine._destroy_stack(owner, source_stack)
    return True

def _rumble2_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        engine._draw(owner, 2)
        engine.state.event_log.append('  -> 爆衆 ランブル-2: 手札0枚のため捨てず、2枚ドロー')
        return True
    if len(owner.hand) == 1:
        dc = owner.hand[0]
        _discard_hand_card(engine, owner, dc)
        engine._draw(owner, 2)
        engine.state.event_log.append(f'  -> 爆衆 ランブル-2: 《{dc.name}》を捨てて2枚ドロー')
        return True
    _open_choice(engine, owner.player_id, 'W09_RUMBLE2_DISCARD', 'CARD', '爆衆 ランブル-2', '爆衆 ランブル-2: 捨てる手札を1枚選んでください（その後2枚引く）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=False, ctx=ctx)
    return True

def _rumble2_discard_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        dc = pc.candidates[idx]
        _discard_hand_card(engine, me, dc)
        engine.state.event_log.append(f'  -> 爆衆 ランブル-2: 《{dc.name}》を捨てて2枚ドロー')
    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True

def _rumble2_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    allies = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not allies:
        return True
    if len(allies) == 1:
        _grant_sa_turn(owner, allies[0])
        engine.state.event_log.append(f'  -> 爆衆 ランブル-2(離れた時): 《{allies[0].top_card.name}》にスピードアタッカー付与')
        return True
    _open_choice(engine, owner.player_id, 'W09_RUMBLE2_LEAVE_SA', 'TARGET_CREATURE', '爆衆 ランブル-2', '爆衆 ランブル-2: スピードアタッカーを与える自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in allies], target_instance_ids=[s.instance_id for s in allies], candidate_labels=[f'[SA付与] {s.top_card.name}' for s in allies], allow_pass=False, ctx=ctx)
    return True

def _rumble2_leave_sa_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = me.find_stack(tid) if tid is not None else None
        if tgt is not None:
            _grant_sa_turn(me, tgt)
            engine.state.event_log.append(f'  -> 爆衆 ランブル-2(離れた時): 《{tgt.top_card.name}》にスピードアタッカー付与')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp3_043', 'COST_MOD', _sasageru2_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_043', 'ON_ALLY_PLAY', _sasageru2_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_043', 'ON_PLAY', _rumble2_on_play, workstream=WS)
register_trigger_handler('dm26rp3_043', 'ON_LEAVE', _rumble2_on_leave, workstream=WS)
register_trigger_handler('dm26rp3_043', 'ON_DESTROY', _rumble2_on_leave, workstream=WS)
register_choice_handler('W09_RUMBLE2_DISCARD', _rumble2_discard_choice)
register_choice_handler('W09_RUMBLE2_LEAVE_SA', _rumble2_leave_sa_choice)
register_spec_override('dm26rp3_044', lambda cd, sp: patch_spec(sp, sasageru=0, actions=()), workstream=WS)

def _maxi2_on_opp_over_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    opp_mana_cnt = len(opp.mana_zone)
    entered = ctx.get('entered_stack')
    entered_id = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
    target: ElementStack | None = None
    if entered is not None:
        if entered in opp.battle_zone and entered.top_card.card_def.cost > opp_mana_cnt:
            target = entered
    elif entered_id is not None:
        cand = opp.find_stack(int(entered_id))
        if cand is not None and cand in opp.battle_zone and (cand.top_card.card_def.cost > opp_mana_cnt):
            target = cand
    else:
        over_mana = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.top_card.card_def.cost > opp_mana_cnt]
        if over_mana:
            this_turn = [s for s in over_mana if s.entered_global_turn == engine.state.global_turn]
            target = this_turn[-1] if this_turn else over_mana[-1]
    if target is not None:
        engine.state.event_log.append(f'  -> 爆衆 マキシ-2: マナ超過クリーチャー《{target.top_card.name}》を破壊（対象を取らない）')
        engine._destroy_stack(opp, target)
    return True
register_static_hook('dm26rp3_044', 'COST_MOD', _sasageru2_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_044', 'ON_ALLY_PLAY', _sasageru2_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_044', 'ON_OPP_OVER_MANA_PLAY', _maxi2_on_opp_over_mana, workstream=WS)
register_spec_override('dm26rp3_067', lambda cd, sp: patch_spec(sp, shield_trigger=True, speed_attacker=True, breakers=1, actions=()), workstream=WS)

def _smanager_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and target is h_stack and (_jokers_total_count(engine, h_owner) >= 8):
        return 5000
    return 0

def _smanager_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and target is h_stack:
        if _jokers_total_count(engine, h_owner) >= 8:
            return max(base, 2)
        return max(base, 1)
    return base

def _smanager_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    _open_choice(engine, owner.player_id, 'W09_SMANAGER_BATTLE', 'TARGET_CREATURE', 'SMANAGER', 'SMANAGER: バトルさせる相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[バトル] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=True, pass_label='バトルしない', ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    return True

def _smanager_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        sid = pc.meta.get('source_stack_id')
        src = me.find_stack(sid) if sid is not None else None
        if src is not None and 0 <= idx < len(pc.target_instance_ids):
            tid = pc.target_instance_ids[idx]
            tgt = opp.find_stack(tid) if tid is not None else None
            if tgt is not None:
                engine._notify_creature_targeted_by_opp(opp, tgt)
                _resolve_effect_battle(engine, me, src, opp, tgt)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp3_067', 'POWER_MOD', _smanager_power_mod, workstream=WS)
register_static_hook('dm26rp3_067', 'BREAKERS_MOD', _smanager_breakers_mod, workstream=WS)
register_trigger_handler('dm26rp3_067', 'ON_PLAY', _smanager_on_play, workstream=WS)
register_choice_handler('W09_SMANAGER_BATTLE', _smanager_battle_choice)
register_spec_override('dm26rp3_070', lambda cd, sp: patch_spec(sp, joe_cost_minus=0, actions=()), workstream=WS)
register_static_hook('dm26rp3_070', 'COST_MOD', _make_joe_cost_mod(1), workstream=WS)

def _doudai_on_play_body(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    others = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s)]
    if not others:
        return True
    if len(others) == 1:
        _grant_sa_turn(owner, others[0])
        engine.state.event_log.append(f'  -> どうだいジンセー: 《{others[0].top_card.name}》にスピードアタッカー付与')
        return True
    _open_choice(engine, owner.player_id, 'W09_DOUDAI_SA', 'TARGET_CREATURE', 'どうだいジンセー', 'どうだいジンセー: スピードアタッカーを与える他の自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], candidate_labels=[f'[SA付与] {s.top_card.name}' for s in others], allow_pass=False, ctx=ctx)
    return True

def _doudai_sa_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = me.find_stack(tid) if tid is not None else None
        if tgt is not None:
            _grant_sa_turn(me, tgt)
            engine.state.event_log.append(f'  -> どうだいジンセー: 《{tgt.top_card.name}》にスピードアタッカー付与')
    engine._finish_effect_choice(pc)
    return True

def _doudai_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _joe_maybe_open_choice(engine, owner, source_stack, source_card, joe_val=1, card_label='どうだいジンセー', continue_fn=_doudai_on_play_body, ctx=ctx)
register_trigger_handler('dm26rp3_070', 'ON_PLAY', _doudai_on_play, workstream=WS)
register_trigger_handler('dm26rp3_070', 'ON_TURN_END', lambda e, o, sc, ss, ctx: _joe_eot_return_and_draw(e, o, ss, sc, 'どうだいジンセー'), workstream=WS)
register_choice_handler('W09_DOUDAI_SA', _doudai_sa_choice)
register_spec_override('dm26rp2_s005', lambda cd, sp: patch_spec(sp, speed_attacker=True, power_attacker=4000, breakers=2, actions=()), workstream=WS)

def _gaiginga_on_play_or_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    _open_choice(engine, owner.player_id, 'W09_GAIGINGA_REVEAL', 'MODE', '熱血V龍 ガイギンガ', '熱血V龍 ガイギンガ: 山札の上から1枚を表向きにしますか？', candidate_labels=['山札の上から1枚を表向きにする'], allow_pass=True, pass_label='表向きにしない', ctx=ctx, meta={'ctx': ctx})
    return True

def _gaiginga_reveal_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') == 'PASS' or not me.deck:
        engine._finish_effect_choice(pc)
        return True
    top = me.deck.pop(0)
    cd = top.card_def
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if _is_element_card(cd) and cd.cost <= 4:
        _open_choice(engine, me.player_id, 'W09_GAIGINGA_PLAY', 'MODE', '熱血V龍 ガイギンガ', f'熱血V龍 ガイギンガ: 《{top.name}》(コスト{cd.cost})をバトルゾーンに出しますか？', candidate_labels=[f'《{top.name}》をバトルゾーンに出す', f'《{top.name}》を手札に加える'], allow_pass=False, ctx=ctx, meta={'card': top})
        return True
    top.tapped = False
    me.hand.append(top)
    engine.state.event_log.append(f'  -> 熱血V龍 ガイギンガ: 《{top.name}》を手札に加えた')
    engine._finish_effect_choice(pc)
    return True

def _gaiginga_play_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card: CardInstance | None = pc.meta.get('card')
    idx = int(act.get('index', 1))
    ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    if card is not None:
        if idx == 0 and _can_deploy_free_element(me, card):
            paused, deployed = _open_evo_base_choice_or_deploy(engine, me, card, source_card_name='熱血V龍 ガイギンガ', from_zone='DECK', ctx=ctx)
            if paused:
                return True
            if deployed is not None:
                engine.state.event_log.append(f'  -> 熱血V龍 ガイギンガ: 《{card.name}》をバトルゾーンに出した')
                engine._finish_effect_choice(pc)
                return True
        card.tapped = False
        me.hand.append(card)
        engine.state.event_log.append(f'  -> 熱血V龍 ガイギンガ: 《{card.name}》を手札に加えた')
    engine._finish_effect_choice(pc)
    return True

def _gaiginga_on_targeted(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    owner.extra_turns_queued = getattr(owner, 'extra_turns_queued', 0) + 1
    engine.state.extra_turns_queued = getattr(engine.state, 'extra_turns_queued', 0) + 1
    engine.state.event_log.append(f'  -> 熱血V龍 ガイギンガ(選ばれた時): {owner.name} はこのターンの後に追加ターンを得る')
    return True
register_trigger_handler('dm26rp2_s005', 'ON_PLAY', _gaiginga_on_play_or_attack, workstream=WS)
register_trigger_handler('dm26rp2_s005', 'ON_ATTACK', _gaiginga_on_play_or_attack, workstream=WS)
register_trigger_handler('dm26rp2_s005', 'ON_TARGETED', _gaiginga_on_targeted, workstream=WS)
register_choice_handler('W09_GAIGINGA_REVEAL', _gaiginga_reveal_choice)
register_choice_handler('W09_GAIGINGA_PLAY', _gaiginga_play_choice)
register_spec_override('dm26rp2_008', lambda cd, sp: patch_spec(sp, speed_attacker=True, grant_all_creatures_sa=False, actions=()), workstream=WS)

def _gachirobo2_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_def.card_id == 'dm26rp2_008':
        has_creature = any((_is_creature_stack(engine, player, s) for s in player.battle_zone))
        if not has_creature:
            return max(1, cost - 3)
    return cost

def _gachirobo2_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool | None:
    if h_stack is not None and player.player_id == h_owner.player_id and _is_creature_stack(engine, player, target) and (len(_opp(engine, h_owner).shields) <= 2):
        return True
    return None

def _gachirobo2_deploy_step(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining: list[CardInstance], played_names: list[str], matched_cost: int, ctx: dict[str, Any]) -> bool:
    while remaining:
        c = remaining.pop(0)

        def _after_evo(eng: 'BattleEngine', pl: 'PlayerZoneState', op: 'PlayerZoneState', deployed: ElementStack | None, evo_pc: PendingChoice, _card: CardInstance=c, _rest: list[CardInstance]=list(remaining), _names: list[str]=list(played_names)) -> bool:
            if deployed is not None:
                _names.append(_card.name)
            else:
                _card.tapped = False
                pl.deck.append(_card)
            next_ctx = {'return_phase': evo_pc.return_phase, 'return_decision_player': evo_pc.return_decision_player}
            return _gachirobo2_deploy_step(eng, pl, _rest, _names, matched_cost, next_ctx)
        paused, deployed = _open_evo_base_choice_or_deploy(engine, owner, c, source_card_name='ガチャンコ ガチロボ弐号機', from_zone='DECK', ctx=ctx, on_done=_after_evo)
        if paused:
            return True
        if deployed is not None:
            played_names.append(c.name)
        else:
            c.tapped = False
            owner.deck.append(c)
    engine.state.event_log.append(f'  -> ガチャンコ ガチロボ弐号機: コスト{matched_cost}一致！ {played_names} をバトルゾーンに出した')
    return False

def _gachirobo2_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    if n <= 0:
        return True
    revealed = [owner.deck.pop(0) for _ in range(n)]
    all_creatures = all((c.card_def.card_type == CardType.CREATURE for c in revealed))
    same_cost = len({c.card_def.cost for c in revealed}) == 1
    if all_creatures and same_cost:
        _gachirobo2_deploy_step(engine, owner, list(revealed), [], revealed[0].card_def.cost, ctx)
    else:
        for c in revealed:
            c.tapped = False
            owner.deck.append(c)
        engine.state.event_log.append(f'  -> ガチャンコ ガチロボ弐号機: 不一致のため{len(revealed)}枚を山札の下に置いた')
        if len(revealed) >= 2:
            _open_deck_order_choice(engine, owner.player_id, owner.player_id, revealed, to_top=False, source_card_name='ガチャンコ ガチロボ弐号機', ctx=ctx, tentative_placed=True)
    return True
register_static_hook('dm26rp2_008', 'COST_MOD', _gachirobo2_cost_mod, workstream=WS)
register_static_hook('dm26rp2_008', 'CAN_ATTACK', _gachirobo2_can_attack, workstream=WS)
register_trigger_handler('dm26rp2_008', 'ON_ATTACK', _gachirobo2_on_attack, workstream=WS)
register_spec_override('dm26rp2_018', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _ukon_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and owner.player_id == h_owner.player_id and (target.instance_id in _ukon_buffed_ids(engine)):
        first_ukon = next((s for s in h_owner.battle_zone if not s.is_sealed and s.top_card.card_def.card_id == 'dm26rp2_018'), None)
        if first_ukon is h_stack:
            return 4000
    return 0

def _ukon_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and owner.player_id == h_owner.player_id and (target.instance_id in _ukon_buffed_ids(engine)):
        eff_pw = engine._stack_effective_power(owner, target)
        return max(base, 1 + max(0, eff_pw // 6000))
    return base

def _ukon_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool | None:
    if h_stack is not None and player.player_id == h_owner.player_id and (target.instance_id in _ukon_buffed_ids(engine)):
        return True
    return None

def _ukon_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if source_stack.used_once_per_turn.get('ukon_sakon') == engine.state.global_turn:
        return True
    entered: ElementStack | None = ctx.get('entered_stack')
    if entered is None:
        eid = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
        if eid is not None:
            entered = owner.find_stack(int(eid))
    if entered is None or entered is source_stack or entered not in owner.battle_zone:
        others = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s) and (s.entered_global_turn == engine.state.global_turn)]
        entered = others[-1] if others else None
    if entered is None or entered is source_stack:
        return True
    _open_choice(engine, owner.player_id, 'W09_UKON_SAKON_BUFF', 'MODE', '流星の使者 ウコン＆サコン', f'ウコン＆サコン: 《{entered.top_card.name}》にパワー+4000・SA・パワード・ブレイカーを与えますか？（各ターン1度）', candidate_labels=[f'《{entered.top_card.name}》に付与する'], allow_pass=True, pass_label='付与しない（回数未消費）', ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'target_stack_id': entered.instance_id})
    return True

def _ukon_buff_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        src = me.find_stack(pc.meta.get('source_stack_id'))
        tgt = me.find_stack(pc.meta.get('target_stack_id'))
        if src is not None and tgt is not None:
            if mark_once_per_turn(engine, src, me.player_id, 'ukon_sakon'):
                _ukon_buffed_ids(engine).add(tgt.instance_id)
                tgt.temp_sa_turn = 999999
                tgt.powered_breaker_until_turn = 999999
                me.sa_granted_ids.add(tgt.instance_id)
                engine.state.event_log.append(f'  -> ウコン＆サコン: 《{tgt.top_card.name}》にパワー+4000・SA・パワード・ブレイカーを付与')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp2_018', 'POWER_MOD', _ukon_power_mod, workstream=WS)
register_static_hook('dm26rp2_018', 'BREAKERS_MOD', _ukon_breakers_mod, workstream=WS)
register_static_hook('dm26rp2_018', 'CAN_ATTACK', _ukon_can_attack, workstream=WS)
register_trigger_handler('dm26rp2_018', 'ON_ALLY_PLAY', _ukon_on_ally_play, workstream=WS)
register_choice_handler('W09_UKON_SAKON_BUFF', _ukon_buff_choice)
register_spec_override('dm26rp2_040', lambda cd, sp: patch_spec(sp, shield_trigger=True, breakers=1, mana_arms_threshold=0, mana_arms_civ=Civ.NONE, actions=()), workstream=WS)

def _gaigunshin_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and target is h_stack and _has_fire_mana_arms(h_owner, 3):
        return 4000
    return 0

def _gaigunshin_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and target is h_stack:
        if _has_fire_mana_arms(h_owner, 3):
            return max(base, 2)
        return max(base, 1)
    return base

def _open_total_power_destroy_step(engine: 'BattleEngine', owner: 'PlayerZoneState', effect_id: str, source_name: str, remaining_budget: int, chosen_ids: list[int], ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, max_power=remaining_budget, exclude_ids=set(chosen_ids))
    if not cands:
        if chosen_ids:
            targets = [opp.find_stack(tid) for tid in chosen_ids]
            for t in targets:
                if t is not None and t in opp.battle_zone:
                    engine._notify_creature_targeted_by_opp(opp, t)
            for t in targets:
                if t is not None and t in opp.battle_zone:
                    engine._destroy_stack(opp, t)
        return False
    _open_choice(engine, owner.player_id, effect_id, 'TARGET_CREATURE', source_name, f'{source_name}: パワー合計残り{remaining_budget}以下になるよう相手クリーチャーを選択（パスで確定・現在{len(chosen_ids)}体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊対象] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=True, pass_label='選択を確定して破壊する' if chosen_ids else '選ばない', ctx=ctx, meta={'remaining_budget': remaining_budget, 'chosen_ids': chosen_ids, 'ctx': ctx})
    return True

def _gaigunshin_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack in owner.battle_zone:
        budget = engine._stack_effective_power(owner, source_stack)
    else:
        base_pw = source_card.card_def.power if source_card else 4000
        budget = base_pw + (4000 if _has_fire_mana_arms(owner, 3) else 0)
    _open_total_power_destroy_step(engine, owner, 'W09_GAIGUNSHIN_DESTROY', '撃英雄 ガイグンシン', budget, [], ctx)
    return True

def _total_power_destroy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    budget = int(pc.meta.get('remaining_budget', 0))
    chosen_ids: list[int] = list(pc.meta.get('chosen_ids') or [])
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if act.get('action') == 'PASS':
        targets = [opp.find_stack(tid) for tid in chosen_ids]
        for t in targets:
            if t is not None and t in opp.battle_zone:
                engine._notify_creature_targeted_by_opp(opp, t)
        for t in targets:
            if t is not None and t in opp.battle_zone:
                engine._destroy_stack(opp, t)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = opp.find_stack(tid) if tid is not None else None
        if tgt is not None:
            pw = engine._stack_effective_power(opp, tgt)
            if pw <= budget:
                chosen_ids.append(tgt.instance_id)
                budget -= pw
    if _open_total_power_destroy_step(engine, me, pc.effect_id, pc.source_card_name, budget, chosen_ids, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp2_040', 'POWER_MOD', _gaigunshin_power_mod, workstream=WS)
register_static_hook('dm26rp2_040', 'BREAKERS_MOD', _gaigunshin_breakers_mod, workstream=WS)
register_trigger_handler('dm26rp2_040', 'ON_PLAY', _gaigunshin_on_play, workstream=WS)
register_choice_handler('W09_GAIGUNSHIN_DESTROY', _total_power_destroy_choice)
register_spec_override('dm26rp2_041', lambda cd, sp: patch_spec(sp, battle_power_bonus=3000, space_charge_civs=Civ.LIGHT, actions=()), workstream=WS)

def _paras_music_space_charge_light(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    _open_choice(engine, owner.player_id, 'W09_PARAS_MUSIC_FREEZE', 'TARGET_CREATURE', '鎧亜寄生パラス・ミュージック', 'スペース・チャージ光: タップして次の自分のターンのはじめまでアンタップ不可にする相手クリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[タップ＆フリーズ] {s.top_card.name}' for s in cands], allow_pass=True, pass_label='使わない', ctx=ctx)
    return True

def _paras_music_freeze_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            tid = pc.target_instance_ids[idx]
            tgt = opp.find_stack(tid) if tid is not None else None
            if tgt is not None:
                engine._notify_creature_targeted_by_opp(opp, tgt)
                tgt.tapped = True
                tgt.cannot_untap_until_global_turn = max(tgt.cannot_untap_until_global_turn, engine.state.global_turn + 2)
                engine.state.event_log.append(f'  -> スペース・チャージ光(パラス・ミュージック): 《{tgt.top_card.name}》をタップ＆次自ターン開始までアンタップ不可')
    engine._finish_effect_choice(pc)
    return True

def _paras_music_on_mana_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    mana_owner_id = ctx.get('mana_owner_id')
    if mana_owner_id is not None and int(mana_owner_id) != owner.player_id:
        return True
    civs_val = ctx.get('mana_card_civs')
    if civs_val is not None:
        if not Civ(int(civs_val)) & Civ.LIGHT:
            return True
    else:
        cuid = ctx.get('card_uid')
        if cuid is None:
            return True
        placed = next((c for c in owner.mana_zone if c.uid == int(cuid)), None)
        if placed is None or not placed.card_def.civs & Civ.LIGHT:
            return True
    return _paras_music_space_charge_light(engine, owner, source_card, source_stack, ctx)
register_trigger_handler('dm26rp2_041', 'ON_SPACE_CHARGE_LIGHT', _paras_music_space_charge_light, workstream=WS)
register_trigger_handler('dm26rp2_041', 'ON_MANA_PUT', _paras_music_on_mana_put, workstream=WS)
register_choice_handler('W09_PARAS_MUSIC_FREEZE', _paras_music_freeze_choice)
register_spec_override('dm26rp2_042', lambda cd, sp: patch_spec(sp, shield_go=False, actions=()), workstream=WS)

def _yukime_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_name, opp_name = ('(山札0)', '(山札0)')
    if owner.deck:
        my_c = owner.deck.pop(0)
        my_c.tapped = False
        owner.deck.append(my_c)
        my_name = my_c.name
        my_pw = my_c.card_def.power or 0 if my_c.card_def.card_type == CardType.CREATURE else 0
    else:
        my_pw = -1
    if opp.deck:
        opp_c = opp.deck.pop(0)
        opp_c.tapped = False
        opp.deck.append(opp_c)
        opp_name = opp_c.name
        opp_pw = opp_c.card_def.power or 0 if opp_c.card_def.card_type == CardType.CREATURE else 0
    else:
        opp_pw = -1
    won = my_pw >= 0 and my_pw >= opp_pw
    if won:
        engine.state.event_log.append(f'  -> 連射のラクシャ ユキメ(パワーGJ勝利): 自分《{my_name}》({my_pw}) >= 相手《{opp_name}》({opp_pw}) → 場に残る')
    else:
        engine.state.event_log.append(f'  -> 連射のラクシャ ユキメ(パワーGJ敗北): 自分《{my_name}》({my_pw}) < 相手《{opp_name}》({opp_pw}) → 自壊')
        if source_stack is not None and source_stack in owner.battle_zone:
            engine._destroy_stack(owner, source_stack)
    return True

def _yukime_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is not None and source_card in owner.graveyard:
        owner.graveyard.remove(source_card)
        source_card.tapped = False
        owner.shields.append(source_card)
        owner.face_up_shield_uids.add(source_card.uid)
        engine.state.event_log.append(f'  -> シールド・ゴー(CR 702.99): 《{source_card.name}》を墓地から表向きでシールド化')
    return True

def _yukime_shield_leave_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, h_stack: ElementStack | None=None) -> bool:
    if card.card_def.card_id == 'dm26rp2_042' and card.uid in owner.face_up_shield_uids:
        if card in owner.shields:
            owner.shields.remove(card)
        owner.face_up_shield_uids.discard(card.uid)
        card.tapped = False
        owner.graveyard.append(card)
        engine._on_cards_put_to_grave(owner, [card])
        engine.state.event_log.append(f'  -> シールド・ゴー置換(CR 702.99): 表向きシールド《{card.name}》はかわりに墓地へ')
        return True
    return False
register_trigger_handler('dm26rp2_042', 'ON_PLAY', _yukime_on_play, workstream=WS)
register_trigger_handler('dm26rp2_042', 'ON_DESTROY', _yukime_on_destroy, workstream=WS)
register_replacement_hook('dm26rp2_042', 'ON_SHIELD_LEAVE', _yukime_shield_leave_repl, workstream=WS)
register_spec_override('dm26rp2_068', lambda cd, sp: patch_spec(sp, speed_attacker=True, rev_change_civs=Civ.FIRE, actions=()), workstream=WS)

def _mach55_on_opp_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id:
        return True
    opp = _opp(engine, owner)
    entered = ctx.get('entered_stack')
    entered_id = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
    target: ElementStack | None = None
    if entered is not None:
        if entered in opp.battle_zone:
            target = entered
    elif entered_id is not None:
        cand = opp.find_stack(int(entered_id))
        if cand is not None and cand in opp.battle_zone:
            target = cand
    else:
        recent = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn]
        target = recent[-1] if recent else None
    if target is not None:
        engine.state.event_log.append(f'  -> 超革命 マッハ55: 自ターンに召喚以外で出た《{target.top_card.name}》を破壊')
        engine._destroy_stack(opp, target)
    return True
register_trigger_handler('dm26rp2_068', 'ON_OPP_NON_SUMMON_PLAY', _mach55_on_opp_non_summon, workstream=WS)
register_spec_override('dm26rp2_069', lambda cd, sp: patch_spec(sp, guardman=False, super_guardman=True, breakers=2, cant_attack=False, cant_attack_players=False, actions=()), workstream=WS)

def _has_other_creature_attacked_this_turn(engine: 'BattleEngine', h_stack: ElementStack) -> bool:
    st = engine.state
    if getattr(st, '_w09_other_attacked_turn', -1) == st.global_turn:
        return True
    atk_ids = getattr(st, 'attacked_stack_ids_this_turn', None)
    if atk_ids and any((iid != h_stack.instance_id for iid in atk_ids)):
        return True
    for pl in st.players:
        for s in pl.battle_zone:
            if s is not h_stack and s.first_attack_done_turn == st.global_turn:
                return True
    turn_entries: list[str] = []
    for line in reversed(st.event_log):
        if line.startswith('[Turn '):
            break
        turn_entries.append(line)
    for line in turn_entries:
        if 'プレイヤー攻撃:' in line or 'クリーチャー攻撃:' in line:
            if h_stack.first_attack_done_turn != st.global_turn or h_stack.top_card.name not in line:
                return True
    return False

def _marinyan_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool | None:
    if h_stack is not None and target is h_stack:
        if not _has_other_creature_attacked_this_turn(engine, h_stack):
            return False
    return None
register_static_hook('dm26rp2_069', 'CAN_ATTACK', _marinyan_can_attack, workstream=WS)
register_spec_override('dm26rp2_070', lambda cd, sp: patch_spec(sp, can_attack_untapped=True), workstream=WS)

def _victory_dash_can_attack_untapped(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool:
    return h_stack is not None and target is h_stack
register_static_hook('dm26rp2_070', 'CAN_ATTACK_UNTAPPED', _victory_dash_can_attack_untapped, workstream=WS)
register_spec_override('dm26rp1_004', lambda cd, sp: patch_spec(sp, guard_strike=True, peek_top_deck=1, summon_from_deck_top=True), workstream=WS)

def _jet_memotta_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if h_stack is not None and player.player_id == h_owner.player_id and (engine.state.turn_player == h_owner.player_id) and player.deck and (player.deck[0] is card) and (card.card_def.cost <= 6) and _is_hyper_creature(card.card_def) and (h_stack.used_once_per_turn.get('jet_memotta_free') != engine.state.global_turn):
        return (0, Civ.NONE)
    return cost

def _jet_memotta_deck_top_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or engine.state.turn_player != owner.player_id or (not owner.deck):
        return True
    top = owner.deck[0]
    if not (_is_hyper_creature(top.card_def) and top.card_def.cost <= 6):
        return True
    if not _can_deploy_free_element(owner, top):
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'jet_memotta_free'):
        return True
    owner.deck.pop(0)

    def _after_jet_evo(eng: 'BattleEngine', pl: 'PlayerZoneState', op: 'PlayerZoneState', deployed: ElementStack | None, evo_pc: PendingChoice) -> bool:
        if deployed is not None:
            eng.state.event_log.append(f'  -> 爆焔ジェット・メモッタ: 山札の上から超化獣《{top.name}》をコスト0で召喚')
        return False
    paused, deployed = _open_evo_base_choice_or_deploy(engine, owner, top, source_card_name='爆焔ジェット・メモッタ', from_zone='DECK_SUMMON', ctx=ctx, on_done=_after_jet_evo)
    if not paused and deployed is not None:
        engine.state.event_log.append(f'  -> 爆焔ジェット・メモッタ: 山札の上から超化獣《{top.name}》をコスト0で召喚')
    return True
register_static_hook('dm26rp1_004', 'COST_MOD', _jet_memotta_cost_mod, workstream=WS)
register_trigger_handler('dm26rp1_004', 'ON_MAIN_DECK_TOP_SUMMON', _jet_memotta_deck_top_summon, workstream=WS)
register_spec_override('dm26rp1_005', lambda cd, sp: patch_spec(sp, powered_breaker=True, may_enter_tapped=True, actions=()), workstream=WS)

def _shiden_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.tapped:
        return True
    _open_choice(engine, owner.player_id, 'W09_SHIDEN_ENTER_TAP', 'MODE', '二重のA ボルバルザーク・紫電', '二重のA ボルバルザーク・紫電: タップして出しますか？', candidate_labels=['タップして出す'], allow_pass=True, pass_label='アンタップして出す', ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    return True

def _shiden_enter_tap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        src = me.find_stack(pc.meta.get('source_stack_id'))
        if src is not None:
            src.tapped = True
            engine.state.event_log.append('  -> 二重のA ボルバルザーク・紫電: タップして場に出した')
    engine._finish_effect_choice(pc)
    return True

def _shiden_on_untap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    cur_pw = engine._stack_effective_power(owner, source_stack)
    source_stack.power_mod_turn += cur_pw
    engine.state.event_log.append(f'  -> 二重のA ボルバルザーク・紫電(アンタップ時): パワーを2倍（{cur_pw} → {cur_pw * 2}）')
    return True

def _shiden_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'shiden_first_atk_untap'):
        return True
    if source_stack.tapped:
        source_stack.tapped = False
        engine.state.event_log.append('  -> 二重のA ボルバルザーク・紫電(初回攻撃終了時): アンタップ')
        _shiden_on_untap(engine, owner, source_card, source_stack, ctx)
    return True

def _shiden_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_SHIDEN_LEAVE_WHEEL', 'MODE', '二重のA ボルバルザーク・紫電', '二重のA ボルバルザーク・紫電(離れた時): 自分の手札をすべて捨て、カードを3枚引きますか？', candidate_labels=[f'手札をすべて捨てて3枚引く（現在手札{len(owner.hand)}枚）'], allow_pass=True, pass_label='使わない', ctx=ctx)
    return True

def _shiden_leave_wheel_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS' and me.hand:
        discarded = list(me.hand)
        me.hand.clear()
        for c in discarded:
            c.tapped = False
            me.graveyard.append(c)
        engine._on_cards_put_to_grave(me, discarded)
        if hasattr(engine, '_on_self_cards_discarded'):
            engine._on_self_cards_discarded(me, discarded)
        engine._draw(me, 3)
        engine.state.event_log.append(f'  -> 二重のA ボルバルザーク・紫電(離れた時): 手札{len(discarded)}枚をすべて捨てて3枚ドロー')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_005', 'ON_PLAY', _shiden_on_play, workstream=WS)
register_trigger_handler('dm26rp1_005', 'ON_UNTAP', _shiden_on_untap, workstream=WS)
register_trigger_handler('dm26rp1_005', 'ON_ATTACK_END', _shiden_on_attack_end, workstream=WS)
register_trigger_handler('dm26rp1_005', 'ON_LEAVE', _shiden_on_leave, workstream=WS)
register_trigger_handler('dm26rp1_005', 'ON_DESTROY', _shiden_on_leave, workstream=WS)
register_choice_handler('W09_SHIDEN_ENTER_TAP', _shiden_enter_tap_choice)
register_choice_handler('W09_SHIDEN_LEAVE_WHEEL', _shiden_leave_wheel_choice)
register_spec_override('dm26rp1_018', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _metal_chaos_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_METAL_CHAOS_DISCARD', 'CARD', 'メタルカオスクラッパー・ドラゴン', 'メタルカオスクラッパー・ドラゴン: 捨てる手札を1枚選んでもよい（そのコスト未満の相手エレメントを破壊）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name} (コスト{max(c.card_def.cost, c.card_def.spell_side_cost or 0)})' for c in owner.hand], allow_pass=True, pass_label='捨てない', ctx=ctx, meta={'ctx': ctx})
    return True

def _metal_chaos_discard_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if not 0 <= idx < len(pc.candidates):
        engine._finish_effect_choice(pc)
        return True
    dc = pc.candidates[idx]
    if not _discard_hand_card(engine, me, dc):
        engine._finish_effect_choice(pc)
        return True
    max_dc_cost = max(dc.card_def.cost, dc.card_def.spell_side_cost or 0)
    cands = _targetable_opp_elements(engine, opp, less_than_cost=max_dc_cost)
    if not cands:
        engine.state.event_log.append(f'  -> メタルカオスクラッパー: 《{dc.name}》(コスト{max_dc_cost})を捨てたが対象エレメントなし')
        engine._finish_effect_choice(pc)
        return True
    if len(cands) == 1:
        _destroy_targeted_opp_stack(engine, opp, cands[0])
        engine._finish_effect_choice(pc)
        return True
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    _open_choice(engine, me.player_id, 'W09_METAL_CHAOS_ELEM_DESTROY', 'TARGET_CREATURE', 'メタルカオスクラッパー・ドラゴン', f'メタルカオスクラッパー: コスト{max_dc_cost}未満の相手エレメントを1つ選び破壊', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[エレメント破壊] {s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=False, ctx=ctx)
    return True

def _metal_chaos_elem_destroy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = opp.find_stack(tid) if tid is not None else None
        if tgt is not None:
            _destroy_targeted_opp_stack(engine, opp, tgt)
    engine._finish_effect_choice(pc)
    return True

def _metal_chaos_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _open_total_power_destroy_step(engine, owner, 'W09_METAL_CHAOS_ATK_DESTROY', 'メタルカオスクラッパー・ドラゴン', 5000, [], ctx)
    return True
register_trigger_handler('dm26rp1_018', 'ON_PLAY', _metal_chaos_on_play, workstream=WS)
register_trigger_handler('dm26rp1_018', 'ON_ATTACK', _metal_chaos_on_attack, workstream=WS)
register_choice_handler('W09_METAL_CHAOS_DISCARD', _metal_chaos_discard_choice)
register_choice_handler('W09_METAL_CHAOS_ELEM_DESTROY', _metal_chaos_elem_destroy_choice)
register_choice_handler('W09_METAL_CHAOS_ATK_DESTROY', _total_power_destroy_choice)
register_spec_override('dm26rp1_041', lambda cd, sp: patch_spec(sp, ninja_strike_mana=3, ninja_strike_civ=Civ.FIRE, actions=()), workstream=WS)

def _basil_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, blocker_or_max_power=2000)
    if not cands:
        return True
    if len(cands) == 1:
        _destroy_targeted_opp_stack(engine, opp, cands[0])
        return True
    _open_choice(engine, owner.player_id, 'W09_BASIL_DESTROY', 'TARGET_CREATURE', '破壊の神遁バジル', '破壊の神遁バジル: 相手の「ブロッカー」持ちまたはパワー2000以下のクリーチャーを1体選び破壊', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=False, ctx=ctx)
    return True

def _single_opp_destroy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            tid = pc.target_instance_ids[idx]
            tgt = opp.find_stack(tid) if tid is not None else None
            if tgt is not None:
                _destroy_targeted_opp_stack(engine, opp, tgt)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_041', 'ON_PLAY', _basil_on_play, workstream=WS)
register_choice_handler('W09_BASIL_DESTROY', _single_opp_destroy_choice)
register_spec_override('dm25rp4_020', lambda cd, sp: patch_spec(sp, shield_trigger=True, powered_breaker=True, power_mod_dynamic='SHIELD_MINUS_2000', actions=()), workstream=WS)

def _agenarga_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    opp_cands = _targetable_opp_creatures(engine, opp)
    if not my_cands or not opp_cands:
        return True
    _open_choice(engine, owner.player_id, 'W09_AGENARGA_SELF', 'TARGET_CREATURE', '怒蛇の虚 アゲナルガ', '怒蛇の虚 アゲナルガ: バトルさせる自分のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in my_cands], target_instance_ids=[s.instance_id for s in my_cands], candidate_labels=[f'[味方選択] {s.top_card.name} (P:{engine._stack_effective_power(owner, s)})' for s in my_cands], allow_pass=True, pass_label='バトルしない', ctx=ctx, meta={'ctx': ctx})
    return True

def _agenarga_self_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if not 0 <= idx < len(pc.target_instance_ids):
        engine._finish_effect_choice(pc)
        return True
    my_id = pc.target_instance_ids[idx]
    my_stack = me.find_stack(my_id) if my_id is not None else None
    opp_cands = _targetable_opp_creatures(engine, opp)
    if my_stack is None or not opp_cands:
        engine._finish_effect_choice(pc)
        return True
    if len(opp_cands) == 1:
        engine._notify_creature_targeted_by_opp(opp, opp_cands[0])
        _resolve_effect_battle(engine, me, my_stack, opp, opp_cands[0])
        engine._finish_effect_choice(pc)
        return True
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    _open_choice(engine, me.player_id, 'W09_AGENARGA_OPP', 'TARGET_CREATURE', '怒蛇の虚 アゲナルガ', f'怒蛇の虚 アゲナルガ: 《{my_stack.top_card.name}》とバトルさせる相手のクリーチャーを1体選択', candidates=[s.top_card for s in opp_cands], target_instance_ids=[s.instance_id for s in opp_cands], candidate_labels=[f'[相手選択] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in opp_cands], allow_pass=False, ctx=ctx, meta={'my_stack_id': my_stack.instance_id})
    return True

def _agenarga_opp_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    my_stack = me.find_stack(pc.meta.get('my_stack_id'))
    idx = int(act.get('index', 0))
    if my_stack is not None and 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        tgt = opp.find_stack(tid) if tid is not None else None
        if tgt is not None:
            engine._notify_creature_targeted_by_opp(opp, tgt)
            _resolve_effect_battle(engine, me, my_stack, opp, tgt)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_020', 'ON_PLAY', _agenarga_on_play, workstream=WS)
register_choice_handler('W09_AGENARGA_SELF', _agenarga_self_choice)
register_choice_handler('W09_AGENARGA_OPP', _agenarga_opp_choice)
register_spec_override('dm25rp4_071', lambda cd, sp: patch_spec(sp, saber_target='', actions=()), workstream=WS)

def _marsbujin_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id and bool(card.card_def.civs & (Civ.DARKNESS | Civ.NATURE)):
        return max(1, cost - 1)
    return cost

def _marsbujin_saber_multicolor(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack | None) -> bool:
    if h_stack is None or target is h_stack or h_stack not in owner.battle_zone or (not target.top_card.card_def.is_multicolor()):
        return False
    declined: set[int] = getattr(engine.state, '_w09_marsbujin_declined_ids', set())
    if target.instance_id in declined:
        return False
    if engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
        _open_choice(engine, owner.player_id, 'W09_MARSBUJIN_SABER', 'MODE', '看護妖精マルスブジン', f'セイバー：多色エレメント：《{target.top_card.name}》のかわりに《看護妖精マルスブジン》を破壊してもよい', candidate_labels=['かわりに破壊する（セイバー）', '破壊しない'], allow_pass=True, pass_label='破壊しない', meta={'owner_id': owner.player_id, 'target_id': target.instance_id, 'h_stack_id': h_stack.instance_id})
        return True
    engine._destroy_stack(owner, h_stack)
    if h_stack in owner.battle_zone:
        return False
    engine.state.event_log.append(f'  -> セイバー：多色エレメント(看護妖精マルスブジン): 身代わりに破壊され《{target.top_card.name}》は場にとどまる')
    return True

def _marsbujin_saber_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    target = owner.find_stack(pc.meta.get('target_id'))
    h_stack = owner.find_stack(pc.meta.get('h_stack_id'))
    engine._finish_effect_choice(pc)
    use_saber = (act.get('kind') != 'PASS' and act.get('action') != 'PASS') and int(act.get('index', 1)) == 0
    if use_saber and h_stack is not None and (h_stack in owner.battle_zone):
        engine._destroy_stack(owner, h_stack)
        if h_stack not in owner.battle_zone:
            engine.state.event_log.append(f"  -> セイバー：多色エレメント(看護妖精マルスブジン): 身代わりに破壊され《{(target.top_card.name if target else '')}》は場にとどまる")
            return True
    if target is not None and target in owner.battle_zone:
        declined = getattr(engine.state, '_w09_marsbujin_declined_ids', None)
        if declined is None:
            declined = set()
            setattr(engine.state, '_w09_marsbujin_declined_ids', declined)
        declined.add(target.instance_id)
        try:
            engine._destroy_stack(owner, target)
        finally:
            declined.discard(target.instance_id)
    return True
register_static_hook('dm25rp4_071', 'COST_MOD', _marsbujin_cost_mod, workstream=WS)
register_replacement_hook('dm25rp4_071', 'ON_DESTROY', _marsbujin_saber_multicolor, workstream=WS)
register_choice_handler('W09_MARSBUJIN_SABER', _marsbujin_saber_choice)
register_spec_override('dm25rp3_018', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _azafaust_open_destroy_step(engine: 'BattleEngine', owner: 'PlayerZoneState', max_cost: int, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, max_cost=max_cost)
    if not cands:
        return False
    _open_choice(engine, owner.player_id, 'W09_AZAFAUST_DESTROY', 'TARGET_CREATURE', '魔誕の覇王アザファウスト', f'魔誕の覇王アザファウスト: コスト{max_cost}以下の相手のクリーチャーを1体選び破壊してもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊] {s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=True, pass_label='破壊しない', ctx=ctx)
    return True

def _azafaust_finalize_picked_cards(engine: 'BattleEngine', controller: 'PlayerZoneState', grave_owner_id: int, picked_cards: list[CardInstance], ctx: dict[str, Any]) -> bool:
    g_owner = engine.state.players[grave_owner_id]
    picked_count = len(picked_cards)
    if picked_count == 0:
        return _azafaust_open_destroy_step(engine, controller, 0, ctx)
    if grave_owner_id == controller.player_id:
        if hasattr(engine, '_on_cards_left_grave'):
            engine._on_cards_left_grave(g_owner, picked_cards)
        return _azafaust_open_destroy_step(engine, controller, picked_count, ctx)

    def _after_owner_order(eng: 'BattleEngine', deck_owner: 'PlayerZoneState', ordered: list[CardInstance]) -> bool:
        if ordered and hasattr(eng, '_on_cards_left_grave'):
            eng._on_cards_left_grave(deck_owner, ordered)
        return _azafaust_open_destroy_step(eng, controller, len(ordered), ctx)
    if picked_count >= 2:
        return _open_deck_order_choice(engine, grave_owner_id, grave_owner_id, picked_cards, to_top=False, source_card_name='魔誕の覇王アザファウスト', ctx=ctx, tentative_placed=False, on_done=_after_owner_order)
    c = picked_cards[0]
    c.tapped = False
    g_owner.deck.append(c)
    if hasattr(engine, '_on_cards_left_grave'):
        engine._on_cards_left_grave(g_owner, [c])
    return _azafaust_open_destroy_step(engine, controller, 1, ctx)

def _azafaust_open_grave_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', grave_owner_id: int, picked_cards: list[CardInstance], ctx: dict[str, Any]) -> bool:
    g_owner = engine.state.players[grave_owner_id]
    if not g_owner.graveyard:
        return _azafaust_finalize_picked_cards(engine, owner, grave_owner_id, picked_cards, ctx)
    _open_choice(engine, owner.player_id, 'W09_AZAFAUST_CARDS', 'CARD', '魔誕の覇王アザファウスト', f'魔誕の覇王アザファウスト: 山札の下に置く墓地カードを選択（現在{len(picked_cards)}枚・パスで終了）', candidates=list(g_owner.graveyard), candidate_labels=[f'[山札下へ] {c.name}' for c in g_owner.graveyard], allow_pass=True, pass_label='選択を終了する', ctx=ctx, meta={'grave_owner_id': grave_owner_id, 'picked_cards': list(picked_cards), 'picked_count': len(picked_cards), 'ctx': ctx})
    return True

def _azafaust_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not owner.graveyard and (not opp.graveyard):
        _azafaust_open_destroy_step(engine, owner, 0, ctx)
        return True
    _open_choice(engine, owner.player_id, 'W09_AZAFAUST_PLAYER', 'MODE', '魔誕の覇王アザファウスト', '魔誕の覇王アザファウスト: 墓地を選ぶプレイヤーを1人選んでください', candidate_labels=[f'自分の墓地（{len(owner.graveyard)}枚）', f'相手の墓地（{len(opp.graveyard)}枚）'], allow_pass=False, ctx=ctx, meta={'ctx': ctx})
    return True

def _azafaust_player_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    g_owner_id = me.player_id if idx == 0 else opp.player_id
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if _azafaust_open_grave_pick(engine, me, g_owner_id, [], ctx):
        return True
    engine._finish_effect_choice(pc)
    return True

def _azafaust_cards_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    g_owner_id = int(pc.meta.get('grave_owner_id', me.player_id))
    g_owner = engine.state.players[g_owner_id]
    picked_cards: list[CardInstance] = list(pc.meta.get('picked_cards') or [])
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if act.get('action') == 'PASS':
        if _azafaust_finalize_picked_cards(engine, me, g_owner_id, picked_cards, ctx):
            return True
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in g_owner.graveyard:
            g_owner.graveyard.remove(chosen)
            chosen.tapped = False
            picked_cards.append(chosen)
            if g_owner_id == me.player_id:
                g_owner.deck.append(chosen)
            engine.state.event_log.append(f'  -> 魔誕の覇王アザファウスト: 墓地から《{chosen.name}》を選択（計{len(picked_cards)}枚）')
    if _azafaust_open_grave_pick(engine, me, g_owner_id, picked_cards, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_018', 'ON_PLAY', _azafaust_on_play, workstream=WS)
register_choice_handler('W09_AZAFAUST_PLAYER', _azafaust_player_choice)
register_choice_handler('W09_AZAFAUST_CARDS', _azafaust_cards_choice)
register_choice_handler('W09_AZAFAUST_DESTROY', _single_opp_destroy_choice)
register_spec_override('dm25rp3_068', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _kuzutrain_open_looting(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_KUZUTRAIN_DISCARD', 'CARD', '魔誕妖クズトレイン', '魔誕妖クズトレイン: 自分の手札を1枚捨ててもよい。そうしたら2枚引く', candidates=list(owner.hand), candidate_labels=[f'[捨てて2ドロー] {c.name}' for c in owner.hand], allow_pass=True, pass_label='捨てない', ctx=ctx)
    return True

def _kuzutrain_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _kuzutrain_open_looting(engine, owner, ctx)

def _kuzutrain_on_grave_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    grave_owner_id = ctx.get('grave_owner_id')
    if grave_owner_id is not None and int(grave_owner_id) != owner.player_id:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'kuzutrain_grave_leave'):
        return True
    return _kuzutrain_open_looting(engine, owner, ctx)

def _discard1_draw2_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            dc = pc.candidates[idx]
            if _discard_hand_card(engine, me, dc):
                engine._draw(me, 2)
                engine.state.event_log.append(f'  -> {pc.source_card_name}: 《{dc.name}》を捨てて2枚ドロー')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_068', 'ON_PLAY', _kuzutrain_on_play, workstream=WS)
register_trigger_handler('dm25rp3_068', 'ON_GRAVE_LEAVE', _kuzutrain_on_grave_leave, workstream=WS)
register_choice_handler('W09_KUZUTRAIN_DISCARD', _discard1_draw2_choice)
register_spec_override('dm25rp3_070', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _xenogear_on_creature_enter(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    target = ctx.get('entered_stack')
    if target is None:
        eid = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
        if eid is not None:
            target = owner.find_stack(int(eid))
    if target is None:
        target = source_stack
    if target is None or target not in owner.battle_zone or (not owner.graveyard):
        return True
    _open_choice(engine, owner.player_id, 'W09_XENOGEAR_GRAVE_BOT', 'CARD', 'XENOGEAR-速4号', f'XENOGEAR-速4号: 墓地から1枚山札の下に置いてもよい（そうしたら《{target.top_card.name}》にSA付与）', candidates=list(owner.graveyard), candidate_labels=[f'[山札下へ] {c.name}' for c in owner.graveyard], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'target_stack_id': target.instance_id})
    return True

def _xenogear_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
                chosen.tapped = False
                me.deck.append(chosen)
                if hasattr(engine, '_on_cards_left_grave'):
                    engine._on_cards_left_grave(me, [chosen])
                tgt = me.find_stack(pc.meta.get('target_stack_id'))
                if tgt is not None:
                    _grant_sa_turn(me, tgt)
                    engine.state.event_log.append(f'  -> XENOGEAR-速4号: 墓地《{chosen.name}》を山札下へ → 《{tgt.top_card.name}》にSA付与')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_070', 'ON_PLAY', _xenogear_on_creature_enter, workstream=WS)
register_trigger_handler('dm25rp3_070', 'ON_ALLY_PLAY', _xenogear_on_creature_enter, workstream=WS)
register_choice_handler('W09_XENOGEAR_GRAVE_BOT', _xenogear_choice)
register_spec_override('dm25rp2_071', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _raven_on_bz_to_grave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is not None:
        fired = getattr(engine.state, '_w09_raven_fired', None)
        if fired is None:
            fired = set()
            setattr(engine.state, '_w09_raven_fired', fired)
        key = (engine.state.global_turn, source_card.uid, len(owner.graveyard))
        if key in fired:
            return True
        fired.add(key)
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, max_power=4000)
    if not cands:
        return True
    if len(cands) == 1:
        _destroy_targeted_opp_stack(engine, opp, cands[0])
        return True
    _open_choice(engine, owner.player_id, 'W09_RAVEN_DESTROY', 'TARGET_CREATURE', '魔誕幻獣レイヴン', '魔誕幻獣レイヴン: 相手のパワー4000以下のクリーチャーを1体選び破壊', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=False, ctx=ctx)
    return True
register_trigger_handler('dm25rp2_071', 'ON_DESTROY', _raven_on_bz_to_grave, workstream=WS)
register_trigger_handler('dm25rp2_071', 'ON_SELF_BZ_TO_GRAVE', _raven_on_bz_to_grave, workstream=WS)
register_choice_handler('W09_RAVEN_DESTROY', _single_opp_destroy_choice)
register_spec_override('dm25rp1_008', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _kerora_on_play_or_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    disc_owner = ctx.get('discarded_owner_id')
    if disc_owner is not None and int(disc_owner) != owner.player_id:
        return True
    disc_uids = ctx.get('card_uids')
    if disc_uids is not None and source_card is not None and (source_card.uid not in disc_uids):
        return True
    if not _has_fire_mana_arms(owner, 1):
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, max_power=3000)
    if not cands:
        return True
    if len(cands) == 1:
        _destroy_targeted_opp_stack(engine, opp, cands[0])
        return True
    _open_choice(engine, owner.player_id, 'W09_KERORA_DESTROY', 'TARGET_CREATURE', '粋と雨衣 ケローラ', '粋と雨衣 ケローラ: 相手のパワー3000以下のクリーチャーを1体選び破壊', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[破壊] {s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=False, ctx=ctx)
    return True

def _kerora_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_KERORA_ATK_DISCARD', 'CARD', '粋と雨衣 ケローラ', '粋と雨衣 ケローラ(攻撃時): 自分の手札を1枚捨ててもよい。そうしたら2枚引く', candidates=list(owner.hand), candidate_labels=[f'[捨てて2ドロー] {c.name}' for c in owner.hand], allow_pass=True, pass_label='捨てない', ctx=ctx)
    return True
register_trigger_handler('dm25rp1_008', 'ON_PLAY', _kerora_on_play_or_discard, workstream=WS)
register_trigger_handler('dm25rp1_008', 'ON_SELF_DISCARD', _kerora_on_play_or_discard, workstream=WS)
register_trigger_handler('dm25rp1_008', 'ON_ATTACK', _kerora_on_attack, workstream=WS)
register_choice_handler('W09_KERORA_DESTROY', _single_opp_destroy_choice)
register_choice_handler('W09_KERORA_ATK_DISCARD', _discard1_draw2_choice)
register_spec_override('dm25rp1_070', lambda cd, sp: patch_spec(sp, speed_attacker=True, actions=()), workstream=WS)

def _excite_worm_resolve_after_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', discarded: CardInstance | None) -> None:
    engine._draw(owner, 1)
    if discarded is not None and bool(discarded.card_def.civs & (Civ.DARKNESS | Civ.NATURE)):
        engine._draw(owner, 1)
        engine.state.event_log.append(f'  -> 魔誕妖蟲エキサイト・ワーム: 闇/自然《{discarded.name}》を捨てたため追加で1枚ドロー（計2枚）')

def _excite_worm_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        _excite_worm_resolve_after_discard(engine, owner, None)
        return True
    if len(owner.hand) == 1:
        dc = owner.hand[0]
        _discard_hand_card(engine, owner, dc)
        _excite_worm_resolve_after_discard(engine, owner, dc)
        return True
    _open_choice(engine, owner.player_id, 'W09_EXCITE_WORM_DISCARD', 'CARD', '魔誕妖蟲エキサイト・ワーム', '魔誕妖蟲エキサイト・ワーム: 捨てる手札を1枚選択（闇/自然なら計2枚ドロー、それ以外は1枚）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=False, ctx=ctx)
    return True

def _excite_worm_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    dc: CardInstance | None = None
    if 0 <= idx < len(pc.candidates):
        cand = pc.candidates[idx]
        if _discard_hand_card(engine, me, cand):
            dc = cand
    _excite_worm_resolve_after_discard(engine, me, dc)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_070', 'ON_PLAY', _excite_worm_on_play, workstream=WS)
register_choice_handler('W09_EXCITE_WORM_DISCARD', _excite_worm_choice)
register_spec_override('dm25rp1_071', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _mars_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id:
        _sync_w09_opt_discounts(engine, player)
        if card.card_def.card_type == CardType.CREATURE and bool(card.card_def.civs & (Civ.DARKNESS | Civ.FIRE | Civ.NATURE)) and (h_stack.used_once_per_turn.get('mars_discount') != engine.state.global_turn):
            discounted = max(1, cost - 1)
            reduction = max(0, cost - discounted)
            _record_w09_opt_discount(engine, player, card, h_stack, 'mars_discount', reduction=reduction)
            return discounted
    return cost

def _mars_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _maybe_open_opt_discount_choice(engine, owner, source_stack, 'mars_discount', '奇跡妖精マルス', ctx)
register_static_hook('dm25rp1_071', 'COST_MOD', _mars_cost_mod, workstream=WS)
register_trigger_handler('dm25rp1_071', 'ON_ALLY_PLAY', _mars_on_ally_play, workstream=WS)
register_spec_override('spdeck13_007', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _shouma_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_elements(engine, opp, max_cost=3)
    if not cands:
        return True
    if len(cands) == 1:
        _destroy_targeted_opp_stack(engine, opp, cands[0])
        return True
    _open_choice(engine, owner.player_id, 'W09_SHOUMA_DESTROY', 'TARGET_CREATURE', '迫撃兵ショウマ', '迫撃兵ショウマ: 相手のコスト3以下のエレメントを1つ選び破壊', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[エレメント破壊] {s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=False, ctx=ctx)
    return True
register_trigger_handler('spdeck13_007', 'ON_PLAY', _shouma_on_play, workstream=WS)
register_choice_handler('W09_SHOUMA_DESTROY', _single_opp_destroy_choice)
register_spec_override('spdeck13_009', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _kodamanma_maybe_open_gs(engine: 'BattleEngine', owner: 'PlayerZoneState', popped: CardInstance | None, ctx: dict[str, Any]) -> bool:
    if popped is None:
        return False
    from src.battle.effect_executor import get_compiled_spec
    sp = get_compiled_spec(popped.card_def)
    if not (sp.guard_strike or 'G・ストライク' in (popped.card_def.text or '')):
        return False
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return False
    _open_choice(engine, owner.player_id, 'W09_KODAMANMA_GS', 'TARGET_CREATURE', popped.name, f'G・ストライク({popped.name}): このターン攻撃できなくする相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[G・ストライク] {s.top_card.name}' for s in cands], allow_pass=True, pass_label='使わない', ctx=ctx)
    return True

def _kodamanma_gs_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            tid = pc.target_instance_ids[idx]
            tgt = opp.find_stack(tid) if tid is not None else None
            if tgt is not None:
                engine._notify_creature_targeted_by_opp(opp, tgt)
                tgt.cannot_attack_until_global_turn = max(tgt.cannot_attack_until_global_turn, engine.state.global_turn)
                engine.state.event_log.append(f'  -> G・ストライク({pc.source_card_name}): 《{tgt.top_card.name}》はこのターン攻撃できない')
    engine._finish_effect_choice(pc)
    return True

def _kodamanma_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if len(owner.shields) == 1:
        sh_card = owner.shields[0]
        engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
        _kodamanma_maybe_open_gs(engine, owner, sh_card, ctx)
        return True
    labels = [f"[シールド回収] {(c.name if c.uid in owner.face_up_shield_uids else f'シールド#{i + 1}')}" for i, c in enumerate(owner.shields)]
    _open_choice(engine, owner.player_id, 'W09_KODAMANMA_SHIELD', 'CARD', '斬斬人形コダマンマ GS', '斬斬人形コダマンマ GS: 手札に加える自分のシールドを1つ選んでください（S・トリガー不可）', candidates=list(owner.shields), candidate_labels=labels, allow_pass=False, ctx=ctx)
    return True

def _kodamanma_shield_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    popped: CardInstance | None = None
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        sh_idx = next((i for i, sh in enumerate(me.shields) if sh.uid == chosen.uid), None)
        if sh_idx is not None:
            popped = chosen
            engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
    if _kodamanma_maybe_open_gs(engine, me, popped, ctx):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('spdeck13_009', 'ON_PLAY', _kodamanma_on_play, workstream=WS)
register_choice_handler('W09_KODAMANMA_SHIELD', _kodamanma_shield_choice)
register_choice_handler('W09_KODAMANMA_GS', _kodamanma_gs_choice)
register_spec_override('promoy25_039', lambda cd, sp: patch_spec(sp, breakers=2, shield_burn_on_break='GRAVE'), workstream=WS)
register_spec_override('promoy24_085', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _bolshack_taiyo_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id:
        _sync_w09_opt_discounts(engine, player)
        if card.card_def.card_type == CardType.CREATURE and 'ボルシャック' in card.card_def.name and (h_stack.used_once_per_turn.get('bolshack_taiyo_discount') != engine.state.global_turn):
            discounted = min(cost, max(2, cost - 3))
            reduction = max(0, cost - discounted)
            _record_w09_opt_discount(engine, player, card, h_stack, 'bolshack_taiyo_discount', reduction=reduction)
            return discounted
    return cost

def _bolshack_taiyo_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _maybe_open_opt_discount_choice(engine, owner, source_stack, 'bolshack_taiyo_discount', 'ボルシャック・太陽・ルピア', ctx)
register_static_hook('promoy24_085', 'COST_MOD', _bolshack_taiyo_cost_mod, workstream=WS)
register_trigger_handler('promoy24_085', 'ON_ALLY_PLAY', _bolshack_taiyo_on_ally_play, workstream=WS)
register_spec_override('dm26rp4_005', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, night_rush_cost=3, night_rush_civs=Civ.DARKNESS | Civ.FIRE, actions=()), workstream=WS)

def _burn_rescue_can_play_creature(engine: 'BattleEngine', player: 'PlayerZoneState', h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> bool | None:
    lock = _burn_rescue_lock_map(engine)
    if engine.state.turn_player == player.player_id and lock.get(player.player_id) == player.turn_count and (player.creatures_played_this_turn >= 1):
        return False
    return None

def _burn_rescue_open_sac_step(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack_id: int | None, chosen_ids: list[int], ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if s.instance_id != source_stack_id and (not s.is_sealed) and (s.instance_id not in chosen_ids)]
    need = 4 - len(chosen_ids)
    if len(cands) < need:
        return False
    _open_choice(engine, owner.player_id, 'W09_BURN_RESCUE_SAC', 'TARGET_CREATURE', '邪炎 バーン＝レスク', f'邪炎 バーン＝レスク: 破壊する自分の他のエレメントを選択（{len(chosen_ids)}/4）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'[自壊コスト] {s.top_card.name}' for s in cands], allow_pass=len(chosen_ids) == 0, pass_label='破壊しない', ctx=ctx, meta={'source_stack_id': source_stack_id, 'chosen_ids': chosen_ids, 'ctx': ctx})
    return True

def _burn_rescue_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    sid = source_stack.instance_id if source_stack is not None else None
    others = [s for s in owner.battle_zone if s.instance_id != sid and (not s.is_sealed)]
    if len(others) < 4:
        return True
    _burn_rescue_open_sac_step(engine, owner, sid, [], ctx)
    return True

def _burn_rescue_sac_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    sid = pc.meta.get('source_stack_id')
    chosen_ids: list[int] = list(pc.meta.get('chosen_ids') or [])
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        if tid is not None and tid not in chosen_ids:
            chosen_ids.append(tid)
    if len(chosen_ids) < 4:
        if _burn_rescue_open_sac_step(engine, me, sid, chosen_ids, ctx):
            return True
        engine._finish_effect_choice(pc)
        return True
    destroyed_cnt = 0
    for tid in chosen_ids:
        tgt = me.find_stack(tid)
        if tgt is not None and tgt in me.battle_zone:
            engine._destroy_stack(me, tgt)
            if tgt not in me.battle_zone:
                destroyed_cnt += 1
    if destroyed_cnt == 4:
        _burn_rescue_lock_map(engine)[opp.player_id] = opp.turn_count + 1
        engine.state.event_log.append(f'  -> 邪炎 バーン＝レスク: 自分の他のエレメント4つを破壊！ 次の相手ターン中、相手はクリーチャーを1体までしか出せない')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp4_005', 'CAN_PLAY_CREATURE', _burn_rescue_can_play_creature, workstream=WS)
register_trigger_handler('dm26rp4_005', 'ON_ATTACK_END', _burn_rescue_on_attack_end, workstream=WS)
register_choice_handler('W09_BURN_RESCUE_SAC', _burn_rescue_sac_choice)
register_spec_override('dm26rp4_040', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _scorch_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id or source_stack is None or source_stack not in owner.battle_zone:
        return True
    _open_choice(engine, owner.player_id, 'W09_SCORCH_DESTROY', 'MODE', '邪翔 スコーチ＝ストライク', '邪翔 スコーチ＝ストライク(ターン開始時): このクリーチャーを破壊して山札の上1枚を見ますか？', candidate_labels=['このクリーチャーを破壊する'], allow_pass=True, pass_label='破壊しない', ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'ctx': ctx})
    return True

def _scorch_destroy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    src = me.find_stack(pc.meta.get('source_stack_id'))
    if src is None or src not in me.battle_zone:
        engine._finish_effect_choice(pc)
        return True
    engine._destroy_stack(me, src)
    if src in me.battle_zone or not me.deck:
        engine._finish_effect_choice(pc)
        return True
    top = me.deck.pop(0)
    cd = top.card_def
    ctx = dict(pc.meta.get('ctx') or {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if cd.card_type == CardType.CREATURE and cd.cost <= 5:
        _open_choice(engine, me.player_id, 'W09_SCORCH_PLAY', 'MODE', '邪翔 スコーチ＝ストライク', f'邪翔 スコーチ＝ストライク: 《{top.name}》(コスト{cd.cost})を出しますか？', candidate_labels=[f'《{top.name}》をバトルゾーンに出す', f'《{top.name}》を手札に加える'], allow_pass=False, ctx=ctx, meta={'card': top})
        return True
    top.tapped = False
    me.hand.append(top)
    engine.state.event_log.append(f'  -> 邪翔 スコーチ＝ストライク: 《{top.name}》を手札に加えた')
    engine._finish_effect_choice(pc)
    return True

def _scorch_play_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card: CardInstance | None = pc.meta.get('card')
    idx = int(act.get('index', 1))
    ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    if card is not None:
        if idx == 0 and _can_deploy_free_element(me, card):
            paused, deployed = _open_evo_base_choice_or_deploy(engine, me, card, source_card_name='邪翔 スコーチ＝ストライク', from_zone='DECK', ctx=ctx)
            if paused:
                return True
            if deployed is not None:
                engine.state.event_log.append(f'  -> 邪翔 スコーチ＝ストライク: 《{card.name}》をバトルゾーンに出した')
                engine._finish_effect_choice(pc)
                return True
        card.tapped = False
        me.hand.append(card)
        engine.state.event_log.append(f'  -> 邪翔 スコーチ＝ストライク: 《{card.name}》を手札に加えた')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_040', 'ON_TURN_START', _scorch_on_turn_start, workstream=WS)
register_choice_handler('W09_SCORCH_DESTROY', _scorch_destroy_choice)
register_choice_handler('W09_SCORCH_PLAY', _scorch_play_choice)
register_spec_override('dm26rp4_064', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _enen_kensuke_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    _open_choice(engine, owner.player_id, 'W09_ENEN_KENSUKE_WHEEL', 'MODE', '邪兵 エンエン＝ケンスケ', f'邪兵 エンエン＝ケンスケ: 自分の手札（{len(owner.hand)}枚）をすべて捨て、カードを3枚引きますか？', candidate_labels=[f'手札{len(owner.hand)}枚をすべて捨てて3枚引く'], allow_pass=True, pass_label='捨てない', ctx=ctx)
    return True

def _enen_kensuke_wheel_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('action') != 'PASS' and me.hand:
        discarded = list(me.hand)
        me.hand.clear()
        for c in discarded:
            c.tapped = False
            me.graveyard.append(c)
        engine._on_cards_put_to_grave(me, discarded)
        engine._draw(me, 3)
        engine.state.event_log.append(f'  -> 邪兵 エンエン＝ケンスケ: 手札{len(discarded)}枚をすべて捨てて3枚ドロー')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_064', 'ON_PLAY', _enen_kensuke_on_play, workstream=WS)
register_choice_handler('W09_ENEN_KENSUKE_WHEEL', _enen_kensuke_wheel_choice)
register_spec_override('dm26rp4_066', lambda cd, sp: patch_spec(sp, night_rush_cost=2, night_rush_civs=Civ.DARKNESS | Civ.FIRE, must_attack=True, actions=()), workstream=WS)

def _hippi_koppi_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack in owner.battle_zone:
        engine.state.event_log.append('  -> 邪翔 ヒッピ＝コッピ(攻撃の終わり): このクリーチャーを破壊')
        engine._destroy_stack(owner, source_stack)
    return True
register_trigger_handler('dm26rp4_066', 'ON_ATTACK_END', _hippi_koppi_on_attack_end, workstream=WS)
