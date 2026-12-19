from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import get_trigger_handler, mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import _execute_free_card, execute_triggered_effects, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack, civ_count
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W07_creatures_light_water'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)
_J_BIG_ONLY_IDS: frozenset[str] = frozenset({'dm26rp3_001', 'dm26rp3_013', 'dm26rp3_030', 'dm26rp3_055'})

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_jokers(cd: CardDef) -> bool:
    return _is_race(cd, 'ジョーカーズ')

def _is_distas(cd: CardDef) -> bool:
    return _is_race(cd, 'ディスタス')

def _is_dispector(cd: CardDef) -> bool:
    return _is_race(cd, 'ディスペクター')

def _next_own_turn_global(engine: 'BattleEngine', owner: 'PlayerZoneState') -> int:
    st = engine.state
    return st.global_turn + (2 if st.turn_player == owner.player_id else 1)

def _until_next_own_turn_inclusive(engine: 'BattleEngine', owner: 'PlayerZoneState') -> int:
    return _next_own_turn_global(engine, owner) - 1

def _find_card_by_uid_in_player(player: 'PlayerZoneState', uid: int | None) -> CardInstance | None:
    if uid is None:
        return None
    for zone in (player.graveyard, player.hand, player.mana_zone, player.shields, player.deck):
        for c in zone:
            if c.uid == uid:
                return c
    for s in player.battle_zone:
        for c in s.all_cards():
            if c.uid == uid:
                return c
    for ucs in player.shield_under_cards.values():
        for c in ucs:
            if c.uid == uid:
                return c
    return None

def _is_card_in_any_zone(engine: 'BattleEngine', card: CardInstance) -> bool:
    for pl in engine.state.players:
        if _find_card_by_uid_in_player(pl, card.uid) is not None:
            return True
    return False

def _can_deploy_creature_card(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance) -> bool:
    cd = card.card_def
    if cd.card_type != CardType.CREATURE:
        return False
    if cd.is_pure_evolution():
        return any((not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(owner, s)) for s in owner.battle_zone))
    return True

def _deploy_card_with_evo(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str, paid_mana: bool, ctx: dict[str, Any], source_name: str, on_complete_meta: dict[str, Any] | None=None) -> tuple[ElementStack | None, bool]:
    cd = card.card_def
    if cd.is_pure_evolution():
        bases = [s for s in owner.battle_zone if not s.is_sealed and s.can_be_evolved_on(cd, is_creature_override=engine._is_stack_creature(owner, s))]
        if not bases:
            return (None, False)
        if len(bases) == 1:
            st = engine._enter_battle_zone(owner, card, from_zone=from_zone, evo_target=bases[0], paid_mana=paid_mana)
            return (st, False)
        _open_choice(engine, owner.player_id, 'W07_PURE_EVO_TARGET', 'STACK', source_name, f'《{card.name}》の進化元となるクリーチャーを1体選んでください', candidates=[s.top_card for s in bases], target_instance_ids=[s.instance_id for s in bases], candidate_labels=[s.top_card.name for s in bases], allow_pass=False, ctx=ctx, pool=[card], meta={'from_zone': from_zone, 'paid_mana': paid_mana, **(on_complete_meta or {})})
        return (None, True)
    if cd.is_neo_creature():
        return engine._deploy_creature_with_neo_choice(owner, card, from_zone=from_zone, paid_mana=paid_mana, return_phase=ctx.get('return_phase'), return_decision_player=ctx.get('return_decision_player'))
    st = engine._enter_battle_zone(owner, card, from_zone=from_zone, paid_mana=paid_mana)
    return (st, False)

def _ch_w07_pure_evo_target(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card = pc.pool[0] if pc.pool else None
    idx = int(act.get('index', 0))
    base = _find_stack_by_id(me, pc.target_instance_ids[idx]) if idx < len(pc.target_instance_ids) else None
    if card is not None and base is not None:
        engine._enter_battle_zone(me, card, from_zone=str(pc.meta.get('from_zone', 'HAND_FREE')), evo_target=base, paid_mana=bool(pc.meta.get('paid_mana', False)))
        bounce_iid = pc.meta.get('shuramaru_bounce_iid')
        if bounce_iid is not None:
            self_st = _find_stack_by_id(me, bounce_iid)
            if self_st is not None:
                _bounce_stack(engine, me, me, self_st, '熱血の名 修羅丸', is_targeted=False)
    rem_uids = list(pc.meta.get('goldran_rem_uids') or [])
    if rem_uids:
        if _deploy_goldran_creatures(engine, me, rem_uids, _ctx_from_pc(pc)):
            return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_PURE_EVO_TARGET', _ch_w07_pure_evo_target)

def _open_deck_bottom_order(engine: 'BattleEngine', owner: 'PlayerZoneState', cards: list[CardInstance], source_name: str, ctx: dict[str, Any]) -> bool:
    rem = list(cards)
    if len(rem) <= 1:
        for c in rem:
            c.tapped = False
            owner.deck.append(c)
        return False
    return _open_choice(engine, owner.player_id, 'W07_DECK_BOTTOM_ORDER', 'CARD', source_name, f'山札の下に置く順序を選んでください（次に一番下に置くカードを選択・残り{len(rem)}枚）', candidates=rem, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in rem], allow_pass=False, ctx=ctx, pool=rem)

def _ch_w07_deck_bottom_order(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = list(pc.pool)
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in rem:
            rem.remove(chosen)
            chosen.tapped = False
            me.deck.append(chosen)
    if len(rem) > 1:
        _open_deck_bottom_order(engine, me, rem, pc.source_card_name, _ctx_from_pc(pc))
        return True
    for c in rem:
        c.tapped = False
        me.deck.append(c)
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_DECK_BOTTOM_ORDER', _ch_w07_deck_bottom_order)

def _skip_repl_key(hook_id: str, target_iid: int) -> tuple[str, int]:
    return (hook_id, target_iid)

def _consume_skip_repl(engine: 'BattleEngine', hook_id: str, target_iid: int) -> bool:
    sk = getattr(engine.state, '_w07_skip_repl_once', None)
    key = _skip_repl_key(hook_id, target_iid)
    return bool(sk and key in sk)

def _reapply_leave_after_pass(engine: 'BattleEngine', me: 'PlayerZoneState', meta: dict[str, Any]) -> None:
    tgt_iid = meta.get('target_iid')
    target = _find_stack_by_id(me, tgt_iid)
    if target is None:
        return
    hook_id = str(meta.get('hook_id', ''))
    sk = getattr(engine.state, '_w07_skip_repl_once', None)
    if sk is None:
        sk = set()
        setattr(engine.state, '_w07_skip_repl_once', sk)
    key = _skip_repl_key(hook_id, tgt_iid)
    sk.add(key)
    try:
        leave_ctx = meta.get('leave_ctx') or {}
        kind = leave_ctx.get('kind', 'DESTROY')
        actor_pid = int(leave_ctx.get('actor_pid', 1 - me.player_id))
        actor = engine.state.players[actor_pid]
        reason = str(leave_ctx.get('reason', '破壊'))
        if kind == 'BOUNCE':
            _bounce_stack(engine, actor, me, target, reason, is_targeted=False)
        elif kind == 'DECK':
            _put_stack_to_deck(engine, actor, me, target, reason, to_top=bool(leave_ctx.get('to_top', False)), is_targeted=False)
        elif kind == 'SHIELD':
            _shieldize_stack(engine, actor, me, target, reason, face_up=bool(leave_ctx.get('face_up', False)), is_targeted=False)
        else:
            engine._destroy_stack(me, target)
    finally:
        sk.discard(key)

def _open_optional_shield_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None, *, hook_id: str, source_name: str, prompt: str, opt_key: str | None=None) -> bool:
    if not owner.shields:
        return False
    if _consume_skip_repl(engine, hook_id, target.instance_id):
        return False
    leave_ctx = getattr(engine.state, '_w07_active_leave_ctx', None)
    _open_choice(engine, owner.player_id, 'W07_OPT_SHIELD_REPL', 'CARD', source_name, prompt, candidates=list(owner.shields), candidate_labels=[f'シールド #{i + 1} を手札に加える' for i in range(len(owner.shields))], allow_pass=True, pass_label='使わない（通常通り処理）', meta={'hook_id': hook_id, 'target_iid': target.instance_id, 'hook_iid': hook_stack.instance_id if hook_stack is not None else None, 'opt_key': opt_key, 'source_name': source_name, 'leave_ctx': dict(leave_ctx) if isinstance(leave_ctx, dict) else {'kind': 'DESTROY'}})
    return True

def _ch_w07_opt_shield_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        _reapply_leave_after_pass(engine, me, pc.meta)
        return True
    idx = int(act.get('index', 0))
    sh_cand = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
    sh_idx = next((i for i, c in enumerate(me.shields) if sh_cand is not None and c.uid == sh_cand.uid), None)
    opt_key = pc.meta.get('opt_key')
    hook_st = _find_stack_by_id(me, pc.meta.get('hook_iid'))
    if sh_idx is not None:
        if opt_key:
            mark_once_per_turn(engine, hook_st, me.player_id, str(opt_key))
        engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
        engine.state.event_log.append(f"  -> 《{pc.meta.get('source_name', pc.source_card_name)}》置換: シールド1枚を手札へ（S・トリガー不可）")
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_OPT_SHIELD_REPL', _ch_w07_opt_shield_repl)

def _open_optional_saber_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack, *, hook_id: str, source_name: str, saber_label: str) -> bool:
    if _consume_skip_repl(engine, hook_id, target.instance_id):
        return False
    _open_choice(engine, owner.player_id, 'W07_OPT_SABER_REPL', 'MODE', source_name, f'{saber_label}：《{target.top_card.name}》のかわりに《{hook_stack.top_card.name}》を破壊しますか？', candidate_labels=[f'《{hook_stack.top_card.name}》をかわりに破壊する', '使わない'], allow_pass=True, pass_label='使わない', meta={'hook_id': hook_id, 'target_iid': target.instance_id, 'hook_iid': hook_stack.instance_id, 'saber_label': saber_label, 'leave_ctx': {'kind': 'DESTROY'}})
    return True

def _ch_w07_opt_saber_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    use_saber = act.get('kind') != 'PASS' and int(act.get('index', 1)) == 0
    hook_st = _find_stack_by_id(me, pc.meta.get('hook_iid'))
    target = _find_stack_by_id(me, pc.meta.get('target_iid'))
    engine._finish_effect_choice(pc)
    if use_saber and hook_st is not None and (hook_st in me.battle_zone):
        t_name = target.top_card.name if target is not None else '対象'
        engine.state.event_log.append(f"  -> {pc.meta.get('saber_label', 'セイバー')}: 《{hook_st.top_card.name}》が《{t_name}》のかわりに破壊される")
        engine._destroy_stack(me, hook_st, by_replacement=True)
        return True
    _reapply_leave_after_pass(engine, me, pc.meta)
    return True
register_choice_handler('W07_OPT_SABER_REPL', _ch_w07_opt_saber_repl)

def _state_map(engine: 'BattleEngine', attr: str) -> dict[Any, Any]:
    m = getattr(engine.state, attr, None)
    if m is None:
        m = {}
        setattr(engine.state, attr, m)
    return m

def _must_be_chosen_filter(engine: 'BattleEngine', target_owner: 'PlayerZoneState', cands: list[ElementStack]) -> list[ElementStack]:
    forced = [s for s in cands if _is_creature_stack(engine, target_owner, s) and get_compiled_spec(s.top_card.card_def).must_be_chosen]
    return forced if forced else cands

def _targetable_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', *, over_mana_only: bool=False, respect_must_be_chosen: bool=True) -> list[ElementStack]:
    mana_cnt = len(opp.mana_zone)
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if not _is_creature_stack(engine, opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if over_mana_only and s.top_card.card_def.cost <= mana_cnt:
            continue
        out.append(s)
    if respect_must_be_chosen:
        out = _must_be_chosen_filter(engine, opp, out)
    return out

def _targetable_opp_elements(engine: 'BattleEngine', opp: 'PlayerZoneState', *, over_mana_only: bool=False) -> list[ElementStack]:
    mana_cnt = len(opp.mana_zone)
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if engine._is_untargetable(opp, s):
            continue
        if over_mana_only and s.top_card.card_def.cost <= mana_cnt:
            continue
        out.append(s)
    return out

def _open_choice(engine: 'BattleEngine', decision_player_id: int, effect_id: str, choice_kind: str, source_card_name: str, prompt: str, *, candidates: list[CardInstance] | None=None, target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    c = ctx or {}
    ret_phase = c.get('return_phase') or st.phase
    ret_dp = c.get('return_decision_player')
    if ret_dp is None:
        ret_dp = st.decision_player
    cand_list = list(candidates or [])
    labels_list = list(candidate_labels or [])
    if not cand_list and labels_list:
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'w07_opt_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    engine._open_effect_choice(PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=labels_list, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {})))
    return True

def _ctx_from_pc(pc: PendingChoice) -> dict[str, Any]:
    return {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}

def _find_stack_by_id(player: 'PlayerZoneState', iid: int | None) -> ElementStack | None:
    if iid is None:
        return None
    return next((s for s in player.battle_zone if s.instance_id == iid), None)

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

def _notify_other_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', left_card: CardInstance) -> None:
    for s in list(owner.battle_zone):
        if s.is_sealed:
            continue
        if engine._stack_has_dsl_trigger(owner, s, 'ON_OTHER_LEAVE'):
            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_OTHER_LEAVE', source_card=s.top_card, source_stack_id=s.instance_id, payload={'left_card': left_card, 'left_card_uid': left_card.uid})

def _try_leave_replacement(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, leave_ctx: dict[str, Any] | None=None) -> bool:
    prev = getattr(engine.state, '_w07_active_leave_ctx', None)
    setattr(engine.state, '_w07_active_leave_ctx', leave_ctx)
    try:
        for _ev_nm in ('ON_LEAVE_REPLACE', 'ON_LEAVE'):
            for hs, fn in engine._iter_plugin_replacement_hooks(owner, _ev_nm):
                if fn(engine, owner, target, hs):
                    return True
        return False
    finally:
        setattr(engine.state, '_w07_active_leave_ctx', prev)

def _bounce_stack(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, reason: str, *, is_targeted: bool=True) -> bool:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> 離れない耐性: 《{target.top_card.name}》（{reason}無効）')
        return False
    if _try_leave_replacement(engine, target_owner, target, {'kind': 'BOUNCE', 'actor_pid': actor.player_id, 'reason': reason}):
        return False
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in moved:
            c.tapped = False
            target_owner.hand.append(c)
        engine.state.event_log.append(f'  -> G-NEO耐性: 《{target.top_card.name}》は場にとどまり下のカード{len(moved)}枚が手札へ（{reason}）')
        return False
    t_spec = get_compiled_spec(target.top_card.card_def)
    if t_spec.star_evolution and (not t_spec.s_max_evolution) and target.under_cards:
        top = target.top_card
        new_top = target.under_cards.pop(0)
        target.top_card = new_top
        top.tapped = False
        target_owner.hand.append(top)
        engine.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ手札へ（{reason}）')
        return True
    if target not in target_owner.battle_zone:
        return False
    has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE')
    engine._restore_copied_card(target)
    target_owner.battle_zone.remove(target)
    target_owner.cannot_leave_until.pop(target.instance_id, None)
    for c in target.all_cards():
        c.tapped = False
        target_owner.hand.append(c)
    engine.state.event_log.append(f'  -> 手札に戻す: 《{target.top_card.name}》（{reason}）')
    if has_on_leave:
        engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)
    _notify_other_leave(engine, target_owner, target.top_card)
    return True

def _put_stack_to_deck(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, reason: str, *, to_top: bool=False, is_targeted: bool=True) -> bool:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> 離れない耐性: 《{target.top_card.name}》（{reason}無効）')
        return False
    if _try_leave_replacement(engine, target_owner, target, {'kind': 'DECK', 'actor_pid': actor.player_id, 'reason': reason, 'to_top': to_top}):
        return False
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        if to_top:
            for c in reversed(moved):
                c.tapped = False
                target_owner.deck.insert(0, c)
        else:
            for c in moved:
                c.tapped = False
                target_owner.deck.append(c)
        engine.state.event_log.append(f'  -> G-NEO耐性: 《{target.top_card.name}》は場にとどまり下のカード{len(moved)}枚が山札へ（{reason}）')
        return False
    t_spec = get_compiled_spec(target.top_card.card_def)
    if t_spec.star_evolution and (not t_spec.s_max_evolution) and target.under_cards:
        top = target.top_card
        new_top = target.under_cards.pop(0)
        target.top_card = new_top
        top.tapped = False
        if to_top:
            target_owner.deck.insert(0, top)
        else:
            target_owner.deck.append(top)
        engine.state.event_log.append(f'  -> スター進化置換(CR 813): 《{top.name}》のみ山札へ（{reason}）')
        return True
    if target not in target_owner.battle_zone:
        return False
    has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE')
    engine._restore_copied_card(target)
    target_owner.battle_zone.remove(target)
    target_owner.cannot_leave_until.pop(target.instance_id, None)
    cards = target.all_cards()
    if to_top:
        for c in reversed(cards):
            c.tapped = False
            target_owner.deck.insert(0, c)
    else:
        for c in cards:
            c.tapped = False
            target_owner.deck.append(c)
    dest = '山札の上' if to_top else '山札の下'
    engine.state.event_log.append(f'  -> {dest}へ: 《{target.top_card.name}》（{reason}）')
    if has_on_leave:
        engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)
    _notify_other_leave(engine, target_owner, target.top_card)
    return True

def _shieldize_stack(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, reason: str, *, face_up: bool=False, is_targeted: bool=True) -> bool:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> 離れない耐性: 《{target.top_card.name}》（{reason}無効）')
        return False
    if _try_leave_replacement(engine, target_owner, target, {'kind': 'SHIELD', 'actor_pid': actor.player_id, 'reason': reason, 'face_up': face_up}):
        return False
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in moved:
            c.tapped = False
            target_owner.shields.append(c)
            if face_up:
                target_owner.face_up_shield_uids.add(c.uid)
        engine.state.event_log.append(f'  -> G-NEO耐性: 《{target.top_card.name}》は場にとどまる（{reason}）')
        return False
    if target not in target_owner.battle_zone:
        return False
    has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE')
    engine._restore_copied_card(target)
    target_owner.battle_zone.remove(target)
    target_owner.cannot_leave_until.pop(target.instance_id, None)
    for c in target.all_cards():
        c.tapped = False
        target_owner.shields.append(c)
        if face_up:
            target_owner.face_up_shield_uids.add(c.uid)
    engine.state.event_log.append(f'  -> シールド化: 《{target.top_card.name}》（{reason}）')
    if has_on_leave:
        engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None)
    _notify_other_leave(engine, target_owner, target.top_card)
    return True

def _apply_cant_attack_or_block(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, reason: str) -> None:
    until_gt = _next_own_turn_global(engine, owner)
    until_inc = _until_next_own_turn_inclusive(engine, owner)
    target.cannot_attack_until_global_turn = max(target.cannot_attack_until_global_turn, until_inc)
    target.cannot_block_until_global_turn = max(getattr(target, 'cannot_block_until_global_turn', -1), until_inc)
    cb_map = _state_map(engine, '_w07_cant_block_until')
    cb_map[target.instance_id] = max(int(cb_map.get(target.instance_id, -1)), until_gt)
    engine.state.event_log.append(f'  -> 《{reason}》: 《{target.top_card.name}》は次の自分のターンのはじめまで攻撃もブロックもできない')

def _w07_cant_block_static(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    cb_map = getattr(engine.state, '_w07_cant_block_until', None)
    if not cb_map:
        return None
    until_gt = int(cb_map.get(s.instance_id, -1))
    if until_gt > engine.state.global_turn:
        return False
    return None

def _sba_zero_power(engine: 'BattleEngine', target_owner: 'PlayerZoneState') -> None:
    for s in list(target_owner.battle_zone):
        if not _is_creature_stack(engine, target_owner, s):
            continue
        if engine._stack_effective_power(target_owner, s) <= 0:
            if not engine._has_conditional_zero_power_immunity(target_owner, s):
                engine._destroy_stack(target_owner, s, ignore_opp_leave_immunity=True)

def _power_gachinko_judge(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState') -> tuple[bool, CardInstance | None, CardInstance | None]:
    my_c = owner.deck.pop(0) if owner.deck else None
    opp_c = opp.deck.pop(0) if opp.deck else None
    my_pw = my_c.card_def.power or 0 if my_c is not None and my_c.card_def.card_type == CardType.CREATURE else 0
    opp_pw = opp_c.card_def.power or 0 if opp_c is not None and opp_c.card_def.card_type == CardType.CREATURE else 0
    if opp_c is not None:
        opp_c.tapped = False
        opp.deck.append(opp_c)
    won = my_c is not None and my_pw >= opp_pw
    my_name = my_c.name if my_c else 'なし'
    opp_name = opp_c.name if opp_c else 'なし'
    engine.state.event_log.append(f"  -> パワー・ガチンコ・ジャッジ: 自分《{my_name}》({my_pw}) vs 相手《{opp_name}》({opp_pw}) → {('勝ち！' if won else '負け')}")
    return (won, my_c, opp_c)

def _eligible_j_big_targets(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in owner.battle_zone:
        if s is source_stack or s.is_sealed:
            continue
        if not _is_jokers(s.top_card.card_def):
            continue
        cid = s.top_card.card_id
        if cid in _J_BIG_ONLY_IDS:
            out.append(s)
            continue
        sp = get_compiled_spec(s.top_card.card_def)
        has_cip = get_trigger_handler(cid, 'ON_PLAY') is not None or any((a.trigger == 'ON_PLAY' and a.op != 'J_BIG' for a in sp.actions)) or (sp.mode_count > 0 and sp.mode_trigger in ('', 'ON_PLAY'))
        if has_cip:
            out.append(s)
    return out

def _open_j_big_1(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, source_name: str, ctx: dict[str, Any]) -> bool:
    cands = _eligible_j_big_targets(engine, owner, source_stack)
    if not cands:
        engine.state.event_log.append(f'  -> Jビッグ1（{source_name}）: 対象となる他のジョーカーズなし')
        return False
    return _open_choice(engine, owner.player_id, 'W07_J_BIG_1', 'STACK', source_name, 'Jビッグ1：出た時能力を使う自分の他のジョーカーズを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _ch_w07_j_big_1(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = _find_stack_by_id(me, iid)
    if target is None:
        engine._finish_effect_choice(pc)
        return True
    engine.state.event_log.append(f'  -> Jビッグ1: 《{target.top_card.name}》の出た時能力を使用！')
    setattr(engine.state, '_w07_in_j_big', True)
    try:
        opened = execute_triggered_effects(engine, me.player_id, target.top_card.card_def, 'ON_PLAY', source_stack=target, source_card=target.top_card, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
    finally:
        setattr(engine.state, '_w07_in_j_big', False)
    if not opened:
        engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_J_BIG_1', _ch_w07_j_big_1)

def _is_non_creature_playable(cd: CardDef, max_cost: int | None=None) -> tuple[bool, bool]:
    if cd.card_type != CardType.CREATURE:
        if max_cost is None or cd.cost <= max_cost:
            return (True, False)
        return (False, False)
    if cd.spell_side_text and cd.spell_side_cost is not None:
        if max_cost is None or cd.spell_side_cost <= max_cost:
            return (True, True)
    return (False, False)

def _clear_actions_for(spec: Any, triggers: set[str]) -> tuple[Any, ...]:
    return tuple((a for a in spec.actions if a.trigger not in triggers))

def _spec_fujisanpping(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, blocker=True, just_diver=True, breakers=2, actions=_clear_actions_for(sp, {'ON_PLAY', 'ON_TURN_END', 'ON_OTHER_LEAVE'}))

def _on_play_fujisanpping(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    pool: list[CardInstance] = []
    for _ in range(3):
        if owner.deck:
            pool.append(owner.deck.pop(0))
    if not pool:
        return True
    return _open_fujisanpping_pick(engine, owner, pool, ctx)

def _open_fujisanpping_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', pool: list[CardInstance], ctx: dict[str, Any]) -> bool:
    jokers = [c for c in pool if _is_jokers(c.card_def)]
    if not jokers:
        _open_deck_bottom_order(engine, owner, pool, 'Dr.富士山ッピング', ctx)
        return True
    return _open_choice(engine, owner.player_id, 'W07_FUJISAN_PICK', 'CARD', 'Dr.富士山ッピング', '手札に加えるジョーカーズ・カードを選んでください（スキップで残りを山札の下へ）', candidates=jokers, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in jokers], allow_pass=True, pass_label='これ以上加えない（残りを山札の下へ）', ctx=ctx, pool=pool)

def _ch_fujisan_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = list(pc.pool)
    if act.get('kind') == 'PASS':
        if not _open_deck_bottom_order(engine, me, rem, 'Dr.富士山ッピング', _ctx_from_pc(pc)):
            engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    chosen = pc.candidates[idx]
    if chosen in rem:
        rem.remove(chosen)
        chosen.tapped = False
        me.hand.append(chosen)
        engine.state.event_log.append(f'  -> 《Dr.富士山ッピング》: 《{chosen.name}》を手札に加えた')
    if any((_is_jokers(c.card_def) for c in rem)):
        _open_fujisanpping_pick(engine, me, rem, _ctx_from_pc(pc))
        return True
    if not _open_deck_bottom_order(engine, me, rem, 'Dr.富士山ッピング', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _on_turn_end_fujisanpping(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.hand:
        return True
    jokers_bz = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and _is_jokers(s.top_card.card_def)]
    if sum((s.top_card.card_def.cost for s in jokers_bz)) < 7:
        return True
    return _open_choice(engine, owner.player_id, 'W07_FUJISAN_EOT_BOUNCE', 'STACK', 'Dr.富士山ッピング', 'ターン終了時：コスト合計7以上になるよう手札に戻すジョーカーズを選んでください（合計0/7）', candidates=[s.top_card for s in jokers_bz], target_instance_ids=[s.instance_id for s in jokers_bz], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in jokers_bz], allow_pass=True, pass_label='出さない（スキップ）', ctx=ctx, meta={'self_uid': source_card.uid, 'selected_iids': [], 'cost_sum': 0})

def _ch_fujisan_eot_bounce(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    self_uid = pc.meta.get('self_uid')
    selected_iids: list[int] = list(pc.meta.get('selected_iids') or [])
    cost_sum = int(pc.meta.get('cost_sum', 0))
    if act.get('kind') == 'PASS':
        if cost_sum >= 7 and selected_iids:
            self_card = next((c for c in me.hand if c.uid == self_uid), None)
            if self_card is not None:
                bounced_cost = 0
                for iid in selected_iids:
                    st_obj = _find_stack_by_id(me, iid)
                    if st_obj is not None:
                        c_cost = st_obj.top_card.card_def.cost
                        if _bounce_stack(engine, me, me, st_obj, 'Dr.富士山ッピング', is_targeted=False):
                            bounced_cost += c_cost
                if bounced_cost >= 7 and self_card in me.hand:
                    me.hand.remove(self_card)
                    engine._enter_battle_zone(me, self_card, from_zone='HAND_FREE', paid_mana=False)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    st_obj = _find_stack_by_id(me, iid)
    if st_obj is not None and iid not in selected_iids:
        selected_iids.append(iid)
        cost_sum += st_obj.top_card.card_def.cost
    rem = [s for s in me.battle_zone if _is_creature_stack(engine, me, s) and _is_jokers(s.top_card.card_def) and (s.instance_id not in selected_iids)]
    if rem:
        _open_choice(engine, me.player_id, 'W07_FUJISAN_EOT_BOUNCE', 'STACK', 'Dr.富士山ッピング', f'さらに戻すジョーカーズを選ぶか完了してください（現在合計{cost_sum}/7）', candidates=[s.top_card for s in rem], target_instance_ids=[s.instance_id for s in rem], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in rem], allow_pass=True, pass_label='これで決定して出す' if cost_sum >= 7 else 'やめる（スキップ）', ctx=_ctx_from_pc(pc), meta={'self_uid': self_uid, 'selected_iids': selected_iids, 'cost_sum': cost_sum})
        return True
    if cost_sum >= 7 and selected_iids:
        self_card = next((c for c in me.hand if c.uid == self_uid), None)
        if self_card is not None:
            bounced_cost = 0
            for siid in selected_iids:
                so = _find_stack_by_id(me, siid)
                if so is not None:
                    c_cost = so.top_card.card_def.cost
                    if _bounce_stack(engine, me, me, so, 'Dr.富士山ッピング', is_targeted=False):
                        bounced_cost += c_cost
            if bounced_cost >= 7 and self_card in me.hand:
                me.hand.remove(self_card)
                engine._enter_battle_zone(me, self_card, from_zone='HAND_FREE', paid_mana=False)
    engine._finish_effect_choice(pc)
    return True

def _on_other_leave_fujisanpping(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    left_card: CardInstance | None = ctx.get('left_card')
    if left_card is None and ctx.get('left_card_uid') is not None:
        left_card = _find_card_by_uid_in_player(owner, int(ctx['left_card_uid']))
    if left_card is None or not _is_jokers(left_card.card_def):
        return True
    if source_card is not None and left_card.uid == source_card.uid:
        return True
    if source_stack is not None:
        if source_stack.used_once_per_turn.get('fujisanpping_other_leave') == engine.state.global_turn:
            return True
    elif owner.used_once_per_turn.get('fujisanpping_other_leave') == engine.state.global_turn:
        return True
    return _open_choice(engine, owner.player_id, 'W07_FUJISAN_LEAVE_CIP', 'MODE', 'Dr.富士山ッピング', f'離れた《{left_card.name}》の出た時能力を使いますか？', candidate_labels=[f'《{left_card.name}》の出た時能力を使う', '使わない'], allow_pass=False, ctx=ctx, pool=[left_card], meta={'source_stack_id': source_stack.instance_id if source_stack is not None else None})

def _ch_fujisan_leave_cip(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0 and pc.pool:
        src_st = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if mark_once_per_turn(engine, src_st, me.player_id, 'fujisanpping_other_leave'):
            left_card = pc.pool[0]
            opened = execute_triggered_effects(engine, me.player_id, left_card.card_def, 'ON_PLAY', source_stack=None, source_card=left_card, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            if opened:
                return True
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_s003', _spec_fujisanpping, workstream=WS)
register_trigger_handler('dm26rp3_s003', 'ON_PLAY', _on_play_fujisanpping, workstream=WS)
register_trigger_handler('dm26rp3_s003', 'ON_TURN_END', _on_turn_end_fujisanpping, workstream=WS)
register_trigger_handler('dm26rp3_s003', 'ON_OTHER_LEAVE', _on_other_leave_fujisanpping, workstream=WS)
register_choice_handler('W07_FUJISAN_PICK', _ch_fujisan_pick)
register_choice_handler('W07_FUJISAN_EOT_BOUNCE', _ch_fujisan_eot_bounce)
register_choice_handler('W07_FUJISAN_LEAVE_CIP', _ch_fujisan_leave_cip)

def _spec_kentonark(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, blocker=True, mode_count=0, modes=(), actions=())

def _on_play_kentonark(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w07_in_j_big', False):
        _add_shield_from_deck(engine, owner, 1)
        engine.state.event_log.append('  -> 《ヒトリダチ ケントナーク》: 山札の上から1枚シールド化')
        return True
    return _open_choice(engine, owner.player_id, 'W07_KENTONARK_MODE', 'MODE', 'ヒトリダチ ケントナーク', '次の中から1回選んでください', candidate_labels=['自分の山札の上から1枚をシールド化する', 'Jビッグ1する'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})

def _ch_kentonark_mode(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        _add_shield_from_deck(engine, me, 1)
        engine.state.event_log.append('  -> 《ヒトリダチ ケントナーク》: 山札の上から1枚シールド化')
        engine._finish_effect_choice(pc)
        return True
    src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
    if not _open_j_big_1(engine, me, src, 'ヒトリダチ ケントナーク', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _repl_leave_kentonark(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    if not _is_jokers(target.top_card.card_def):
        return False
    if not owner.shields:
        return False
    if hook_stack is not None:
        if hook_stack.used_once_per_turn.get('kentonark_leave_repl') == engine.state.global_turn:
            return False
    elif owner.used_once_per_turn.get('kentonark_leave_repl') == engine.state.global_turn:
        return False
    return _open_optional_shield_repl(engine, owner, target, hook_stack, hook_id='kentonark_leave_repl', source_name='ヒトリダチ ケントナーク', prompt=f'《{target.top_card.name}》が離れるかわりに自分のシールドを1つ手札に加えますか？（S・トリガー不可）', opt_key='kentonark_leave_repl')
register_spec_override('dm26rp3_001', _spec_kentonark, workstream=WS)
register_trigger_handler('dm26rp3_001', 'ON_PLAY', _on_play_kentonark, workstream=WS)
register_replacement_hook('dm26rp3_001', 'ON_DESTROY', _repl_leave_kentonark, workstream=WS)
register_replacement_hook('dm26rp3_001', 'ON_LEAVE', _repl_leave_kentonark, workstream=WS)
register_choice_handler('W07_KENTONARK_MODE', _ch_kentonark_mode)

def _spec_niyaniyah(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, shield_trigger=True, mode_count=0, modes=(), actions=())

def _tap_all_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', source_name: str) -> None:
    cnt = 0
    for s in opp.battle_zone:
        if _is_creature_stack(engine, opp, s) and (not s.tapped):
            engine._set_stack_tapped(opp, s, True)
            cnt += 1
    engine.state.event_log.append(f'  -> 《{source_name}》: 相手のクリーチャーをすべてタップ（{cnt}体）')

def _on_play_niyaniyah(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w07_in_j_big', False):
        _tap_all_opp_creatures(engine, _opp(engine, owner), 'にやにYAH')
        return True
    return _open_choice(engine, owner.player_id, 'W07_NIYANIYAH_MODE', 'MODE', 'にやにYAH', '次の中から1回選んでください', candidate_labels=['相手のクリーチャーをすべてタップする', 'Jビッグ1する'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})

def _ch_niyaniyah_mode(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        _tap_all_opp_creatures(engine, opp, 'にやにYAH')
        engine._finish_effect_choice(pc)
        return True
    src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
    if not _open_j_big_1(engine, me, src, 'にやにYAH', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_013', _spec_niyaniyah, workstream=WS)
register_trigger_handler('dm26rp3_013', 'ON_PLAY', _on_play_niyaniyah, workstream=WS)
register_choice_handler('W07_NIYANIYAH_MODE', _ch_niyaniyah_mode)

def _spec_shimp2(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, sasageru=0, actions=())

def _on_play_shimp2(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1)
    engine.state.event_log.append('  -> 《輝晶 シンプ-2》: 山札の上から1枚をシールド化')
    return True

def _on_leave_shimp2(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_SHIMP2_BLOCKER', 'STACK', '輝晶 シンプ-2', '次の自分のターンのはじめまで「ブロッカー」を与える自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _ch_shimp2_blocker(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(me, pc.target_instance_ids[idx])
        if target is not None:
            until_gt = _next_own_turn_global(engine, me)
            until_inc = _until_next_own_turn_inclusive(engine, me)
            target.granted_blocker_until_global_turn = max(getattr(target, 'granted_blocker_until_global_turn', -1), until_inc)
            gb = _state_map(engine, '_w07_temp_blocker_until')
            gb[target.instance_id] = max(int(gb.get(target.instance_id, -1)), until_gt)
            engine.state.event_log.append(f'  -> 《輝晶 シンプ-2》: 《{target.top_card.name}》に次の自分のターンのはじめまでブロッカーを付与')
    engine._finish_effect_choice(pc)
    return True

def _w07_temp_blocker_static(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    gb = getattr(engine.state, '_w07_temp_blocker_until', None)
    if gb and int(gb.get(s.instance_id, -1)) > engine.state.global_turn:
        return True
    return None

def _w07_sasageru_declined(engine: 'BattleEngine', stack: ElementStack) -> bool:
    decline_ids = getattr(engine, '_decline_opt_cost_ids', None) or getattr(engine.state, '_decline_opt_cost_ids', None) or set()
    if 'SASAGERU' in decline_ids or stack.top_card.card_id in decline_ids:
        return True
    active_uids = getattr(engine, '_active_sasageru_uids', None)
    if active_uids is not None:
        if stack.top_card.uid not in active_uids and stack.instance_id not in active_uids:
            return True
    return False

def _cost_mod_sasageru_2(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if card.card_def.card_type != CardType.CREATURE or not _is_dispector(card.card_def):
        return None
    if _w07_sasageru_declined(engine, hook_stack):
        return None
    used_map = _state_map(engine, '_w07_sasageru2_pending')
    used_map[hook_stack.instance_id] = (engine.state.global_turn, card.uid)
    return max(1, cost - 2)

def _on_ally_play_sasageru_2(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    played_id = ctx.get('played_stack_id')
    played_st = _find_stack_by_id(owner, played_id) if played_id is not None else None
    if played_st is None or played_st is source_stack:
        return True
    if not _is_dispector(played_st.top_card.card_def):
        return True
    used_map = getattr(engine.state, '_w07_sasageru2_pending', None) or {}
    from_zone = ctx.get('from_zone')
    if _w07_sasageru_declined(engine, source_stack) or getattr(played_st, '_skip_sasageru_destroy', False) or (from_zone is not None and from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST_SUMMON')):
        used_map.pop(source_stack.instance_id, None)
        return True
    rec = used_map.get(source_stack.instance_id)
    if rec and rec[0] == engine.state.global_turn and (rec[1] == played_st.top_card.uid):
        used_map.pop(source_stack.instance_id, None)
        engine.state.event_log.append(f'  -> ササゲール2: 《{played_st.top_card.name}》召喚のため《{source_stack.top_card.name}》を破壊')
        engine._destroy_stack(owner, source_stack)
    return True
register_spec_override('dm26rp3_029', _spec_shimp2, workstream=WS)
register_trigger_handler('dm26rp3_029', 'ON_PLAY', _on_play_shimp2, workstream=WS)
register_trigger_handler('dm26rp3_029', 'ON_LEAVE', _on_leave_shimp2, workstream=WS)
register_static_hook('dm26rp3_029', 'CAN_BLOCK', _w07_temp_blocker_static, workstream=WS)
register_static_hook('dm26rp3_029', 'COST_MOD', _cost_mod_sasageru_2, workstream=WS)
register_trigger_handler('dm26rp3_029', 'ON_ALLY_PLAY', _on_ally_play_sasageru_2, workstream=WS)
register_choice_handler('W07_SHIMP2_BLOCKER', _ch_shimp2_blocker)

def _spec_canbero(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, mode_count=0, modes=(), actions=())

def _open_canbero_battle_prot(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return False
    return _open_choice(engine, owner.player_id, 'W07_CANBERO_PROT', 'STACK', 'ヒトリダチ キャンベロ', '次の自分のターンのはじめまでバトル中破壊されないクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _on_play_canbero(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w07_in_j_big', False):
        _open_canbero_battle_prot(engine, owner, ctx)
        return True
    return _open_choice(engine, owner.player_id, 'W07_CANBERO_MODE', 'MODE', 'ヒトリダチ キャンベロ', '次の中から1回選んでください', candidate_labels=['自分のクリーチャー1体は次の自分のターンのはじめまでバトル中破壊されない', 'Jビッグ1する'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})

def _ch_canbero_mode(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        if not _open_canbero_battle_prot(engine, me, _ctx_from_pc(pc)):
            engine._finish_effect_choice(pc)
        return True
    src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
    if not _open_j_big_1(engine, me, src, 'ヒトリダチ キャンベロ', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _ch_canbero_prot(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(me, pc.target_instance_ids[idx])
        if target is not None:
            until_gt = _next_own_turn_global(engine, me)
            bp = _state_map(engine, '_w07_battle_indestructible_until')
            bp[target.instance_id] = max(int(bp.get(target.instance_id, -1)), until_gt)
            engine.state.event_log.append(f'  -> 《ヒトリダチ キャンベロ》: 《{target.top_card.name}》は次の自分のターンのはじめまでバトル中破壊されない')
    engine._finish_effect_choice(pc)
    return True

def _on_opp_over_mana_canbero(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    mana_cnt = len(opp.mana_zone)
    entered_id = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
    tgt = _find_stack_by_id(opp, entered_id) if entered_id is not None else None
    if tgt is not None and (not _is_creature_stack(engine, opp, tgt) or tgt.top_card.card_def.cost <= mana_cnt):
        tgt = None
    if tgt is None:
        over = [s for s in reversed(opp.battle_zone) if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn and (s.top_card.card_def.cost > mana_cnt)]
        if not over:
            return True
        tgt = over[0]
    _put_stack_to_deck(engine, owner, opp, tgt, 'ヒトリダチ キャンベロ', to_top=False, is_targeted=False)
    return True

def _repl_battle_destroy_canbero(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    bp = getattr(engine.state, '_w07_battle_indestructible_until', None)
    if not bp or int(bp.get(target.instance_id, -1)) <= engine.state.global_turn:
        return False
    st = engine.state
    in_combat_pair = st.pending_attacker_id is not None and st.pending_attack_target_id is not None and (target.instance_id in (st.pending_attacker_id, st.pending_attack_target_id)) and (st.phase not in ('MAIN', 'EFFECT_CHOICE'))
    if in_combat_pair and engine._stack_effective_power(owner, target) > 0:
        engine.state.event_log.append(f'  -> 《ヒトリダチ キャンベロ》耐性: 《{target.top_card.name}》はバトル中破壊されない')
        return True
    return False
register_spec_override('dm26rp3_030', _spec_canbero, workstream=WS)
register_trigger_handler('dm26rp3_030', 'ON_PLAY', _on_play_canbero, workstream=WS)
register_trigger_handler('dm26rp3_030', 'ON_OPP_OVER_MANA_PLAY', _on_opp_over_mana_canbero, workstream=WS)
register_replacement_hook('dm26rp3_030', 'ON_DESTROY', _repl_battle_destroy_canbero, workstream=WS)
register_choice_handler('W07_CANBERO_MODE', _ch_canbero_mode)
register_choice_handler('W07_CANBERO_PROT', _ch_canbero_prot)

def _spec_marhav2(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, grant_escape_others=False, sasageru=0, actions=())

def _repl_destroy_marhav2(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    if engine.state.turn_player == owner.player_id:
        return False
    if not _is_creature_stack(engine, owner, target) or not _is_distas(target.top_card.card_def):
        return False
    if not owner.shields:
        return False
    return _open_optional_shield_repl(engine, owner, target, hook_stack, hook_id='marhav2_escape', source_name='輝晶 マルハヴ-2', prompt=f'エスケープ：《{target.top_card.name}》が破壊されるかわりに自分のシールドを1つ手札に加えますか？（S・トリガー不可）')
register_spec_override('dm26rp3_031', _spec_marhav2, workstream=WS)
register_replacement_hook('dm26rp3_031', 'ON_DESTROY', _repl_destroy_marhav2, workstream=WS)
register_static_hook('dm26rp3_031', 'COST_MOD', _cost_mod_sasageru_2, workstream=WS)
register_trigger_handler('dm26rp3_031', 'ON_ALLY_PLAY', _on_ally_play_sasageru_2, workstream=WS)

def _spec_suido(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, shield_trigger=True, actions=())

def _open_suido_lock_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', remaining: int, picked_iids: list[int], ctx: dict[str, Any]) -> bool:
    raw = [s for s in _targetable_opp_creatures(engine, opp, respect_must_be_chosen=False) if s.instance_id not in picked_iids]
    cands = _must_be_chosen_filter(engine, opp, raw)
    if not cands or remaining <= 0:
        return False
    return _open_choice(engine, owner.player_id, 'W07_SUIDO_LOCK', 'STACK', 'スイドー・ド・デショー', f'攻撃もブロックもできなくする相手のクリーチャーを選んでください（残り最大{remaining}体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='これ以上選ばない', ctx=ctx, meta={'remaining': remaining, 'picked_iids': picked_iids})

def _on_play_suido(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _open_suido_lock_pick(engine, owner, _opp(engine, owner), 2, [], ctx)
    return True

def _ch_suido_lock(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = _find_stack_by_id(opp, iid)
    picked = list(pc.meta.get('picked_iids') or [])
    rem = int(pc.meta.get('remaining', 1)) - 1
    if target is not None:
        engine._notify_creature_targeted_by_opp(opp, target)
        _apply_cant_attack_or_block(engine, me, target, 'スイドー・ド・デショー')
        picked.append(iid)
    if rem > 0 and _open_suido_lock_pick(engine, me, opp, rem, picked, _ctx_from_pc(pc)):
        return True
    engine._finish_effect_choice(pc)
    return True

def _on_attack_suido(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s) and _is_jokers(s.top_card.card_def)]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_SUIDO_JTORNADO', 'STACK', 'スイドー・ド・デショー', 'Jトルネード：手札に戻す自分の他のジョーカーズ・クリーチャーを1体選んでもよい（戻したら3ドロー1捨て）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='Jトルネードを使わない', ctx=ctx)

def _ch_suido_jtornado(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    target = _find_stack_by_id(me, pc.target_instance_ids[idx])
    if target is None or not _bounce_stack(engine, me, me, target, 'Jトルネード', is_targeted=False):
        engine._finish_effect_choice(pc)
        return True
    engine._draw(me, 3)
    if not me.hand:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_DISCARD_ONE_SELF', 'CARD', 'スイドー・ド・デショー', '自分の手札を1枚選んで捨ててください', candidates=list(me.hand), candidate_labels=[c.name for c in me.hand], allow_pass=False, ctx=_ctx_from_pc(pc))
    return True

def _ch_discard_one_self(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and pc.candidates:
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.hand:
            me.hand.remove(card)
            card.tapped = False
            me.graveyard.append(card)
            engine._on_cards_put_to_grave(me, [card])
            engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{card.name}》を捨てた')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_033', _spec_suido, workstream=WS)
register_trigger_handler('dm26rp3_033', 'ON_PLAY', _on_play_suido, workstream=WS)
register_trigger_handler('dm26rp3_033', 'ON_ATTACK', _on_attack_suido, workstream=WS)
register_static_hook('dm26rp3_033', 'CAN_BLOCK', _w07_cant_block_static, workstream=WS)
register_choice_handler('W07_SUIDO_LOCK', _ch_suido_lock)
register_choice_handler('W07_SUIDO_JTORNADO', _ch_suido_jtornado)
register_choice_handler('W07_DISCARD_ONE_SELF', _ch_discard_one_self)

def _spec_usukuchi(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, guard_strike=True, cost_reduction_amount=0, cost_reduction_target='', actions=())

def _on_play_usukuchi(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    return True

def _cost_mod_usukuchi(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if card.card_def.card_type != CardType.CREATURE or not _is_jokers(card.card_def):
        return None
    return max(1, cost - 1)
register_spec_override('dm26rp3_034', _spec_usukuchi, workstream=WS)
register_trigger_handler('dm26rp3_034', 'ON_PLAY', _on_play_usukuchi, workstream=WS)
register_static_hook('dm26rp3_034', 'COST_MOD', _cost_mod_usukuchi, workstream=WS)

def _spec_ryushuu(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, breakers=3, actions=())

def _on_opp_attack_ryushuu(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not source_stack.tapped or source_stack.is_sealed:
        return True
    if engine.state.global_turn <= source_stack.cannot_untap_until_global_turn:
        return True
    targets = [source_stack] + [s for s in owner.battle_zone if s is not source_stack and s.tapped and _is_creature_stack(engine, owner, s)]
    return _open_choice(engine, owner.player_id, 'W07_RYUSHUU_REDIRECT', 'STACK', '祝の瞬き 流終', 'このクリーチャーをアンタップして攻撃先を変更しますか？（攻撃先となるクリーチャーを選択）', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'{s.top_card.name} に変更' for s in targets], allow_pass=True, pass_label='変更しない', ctx=ctx, meta={'self_iid': source_stack.instance_id})

def _ch_ryushuu_redirect(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        self_st = _find_stack_by_id(me, pc.meta.get('self_iid'))
        idx = int(act['index'])
        new_tgt = _find_stack_by_id(me, pc.target_instance_ids[idx])
        if self_st is not None and self_st.tapped and (engine.state.global_turn > self_st.cannot_untap_until_global_turn) and (new_tgt is not None):
            engine._set_stack_tapped(me, self_st, False)
            engine.state.pending_attack_target_id = new_tgt.instance_id
            cont = engine.state.post_triggers_continuation
            if isinstance(cont, dict) and 'target_id' in cont:
                cont['target_id'] = new_tgt.instance_id
            engine.state.event_log.append(f'  -> 《祝の瞬き 流終》: 自身をアンタップし攻撃先を《{new_tgt.top_card.name}》に変更！')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_053', _spec_ryushuu, workstream=WS)
register_trigger_handler('dm26rp3_053', 'ON_OPP_ATTACK', _on_opp_attack_ryushuu, workstream=WS)
register_choice_handler('W07_RYUSHUU_REDIRECT', _ch_ryushuu_redirect)

def _spec_monkid(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, shield_trigger=True, mode_count=0, modes=(), actions=())

def _open_monkid_tap_untap(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    own_cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    raw_opp = _targetable_opp_creatures(engine, opp, respect_must_be_chosen=False)
    forced_opp = [s for s in raw_opp if _is_creature_stack(engine, opp, s) and get_compiled_spec(s.top_card.card_def).must_be_chosen]
    if forced_opp:
        all_cands: list[tuple[int, ElementStack]] = [(opp.player_id, s) for s in forced_opp]
    else:
        all_cands = [(owner.player_id, s) for s in own_cands] + [(opp.player_id, s) for s in raw_opp]
    if not all_cands:
        return False
    return _open_choice(engine, owner.player_id, 'W07_MONKID_TARGET', 'STACK', 'ヒトリダチ モンキッド', 'タップまたはアンタップするクリーチャーを1体選んでください', candidates=[s.top_card for _, s in all_cands], target_instance_ids=[s.instance_id for _, s in all_cands], candidate_labels=[f"{('自分' if pid == owner.player_id else '相手')}: {s.top_card.name} ({('タップ' if s.tapped else 'アンタップ')})" for pid, s in all_cands], allow_pass=False, ctx=ctx, meta={'owner_pids': [pid for pid, _ in all_cands]})

def _on_play_monkid(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w07_in_j_big', False):
        _open_monkid_tap_untap(engine, owner, ctx)
        return True
    return _open_choice(engine, owner.player_id, 'W07_MONKID_MODE', 'MODE', 'ヒトリダチ モンキッド', '次の中から1回選んでください', candidate_labels=['クリーチャーを1体選び、タップまたはアンタップする', 'Jビッグ1する'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})

def _ch_monkid_mode(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        if not _open_monkid_tap_untap(engine, me, _ctx_from_pc(pc)):
            engine._finish_effect_choice(pc)
        return True
    src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
    if not _open_j_big_1(engine, me, src, 'ヒトリダチ モンキッド', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _ch_monkid_target(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    tgt_pid = int((pc.meta.get('owner_pids') or [me.player_id])[idx])
    iid = pc.target_instance_ids[idx]
    tgt_owner = engine.state.players[tgt_pid]
    target = _find_stack_by_id(tgt_owner, iid)
    if target is None:
        engine._finish_effect_choice(pc)
        return True
    if tgt_pid != me.player_id:
        engine._notify_creature_targeted_by_opp(tgt_owner, target)
    _open_choice(engine, me.player_id, 'W07_MONKID_ACTION', 'MODE', 'ヒトリダチ モンキッド', f'《{target.top_card.name}》をタップしますか？アンタップしますか？', candidate_labels=['タップする', 'アンタップする'], allow_pass=False, ctx=_ctx_from_pc(pc), meta={'tgt_pid': tgt_pid, 'tgt_iid': iid})
    return True

def _ch_monkid_action(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tgt_owner = engine.state.players[int(pc.meta['tgt_pid'])]
    target = _find_stack_by_id(tgt_owner, pc.meta['tgt_iid'])
    if target is not None:
        if int(act.get('index', 0)) == 0:
            engine._set_stack_tapped(tgt_owner, target, True)
            engine.state.event_log.append(f'  -> 《ヒトリダチ モンキッド》: 《{target.top_card.name}》をタップ')
        elif engine.state.global_turn > target.cannot_untap_until_global_turn:
            engine._set_stack_tapped(tgt_owner, target, False)
            engine.state.event_log.append(f'  -> 《ヒトリダチ モンキッド》: 《{target.top_card.name}》をアンタップ')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_055', _spec_monkid, workstream=WS)
register_trigger_handler('dm26rp3_055', 'ON_PLAY', _on_play_monkid, workstream=WS)
register_choice_handler('W07_MONKID_MODE', _ch_monkid_mode)
register_choice_handler('W07_MONKID_TARGET', _ch_monkid_target)
register_choice_handler('W07_MONKID_ACTION', _ch_monkid_action)

def _spec_guguppy(cd: CardDef, sp: Any) -> Any:
    return patch_spec(sp, shield_trigger=True, actions=())

def _on_play_guguppy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_elements(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_GUGUPPY_TARGET', 'STACK', '覇王になる男 ググッピー', '相手のエレメントを1つ選んでください（相手はそれを山札の上か下に置く）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _ch_guguppy_target(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = _find_stack_by_id(opp, iid)
    if target is None:
        engine._finish_effect_choice(pc)
        return True
    engine._notify_creature_targeted_by_opp(opp, target)
    _open_choice(engine, opp.player_id, 'W07_GUGUPPY_TOP_OR_BOT', 'MODE', '覇王になる男 ググッピー', f'《{target.top_card.name}》を自分の山札の上に置きますか？下に置きますか？', candidate_labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, ctx=_ctx_from_pc(pc), meta={'actor_pid': me.player_id, 'target_iid': iid})
    return True

def _ch_guguppy_top_or_bot(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[int(pc.meta['actor_pid'])]
    target = _find_stack_by_id(me, pc.meta['target_iid'])
    if target is not None:
        to_top = int(act.get('index', 1)) == 0
        _put_stack_to_deck(engine, actor, me, target, '覇王になる男 ググッピー', to_top=to_top, is_targeted=False)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_059', _spec_guguppy, workstream=WS)
register_trigger_handler('dm26rp3_059', 'ON_PLAY', _on_play_guguppy, workstream=WS)
register_choice_handler('W07_GUGUPPY_TARGET', _ch_guguppy_target)
register_choice_handler('W07_GUGUPPY_TOP_OR_BOT', _ch_guguppy_top_or_bot)

def _open_single_cant_attack_or_block(engine: 'BattleEngine', owner: 'PlayerZoneState', source_name: str, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_SINGLE_NO_ATK_BLK', 'STACK', source_name, '次の自分のターンのはじめまで攻撃もブロックもできなくする相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _ch_single_no_atk_blk(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            engine._notify_creature_targeted_by_opp(opp, target)
            _apply_cant_attack_or_block(engine, me, target, pc.source_card_name)
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_SINGLE_NO_ATK_BLK', _ch_single_no_atk_blk)
register_spec_override('dm26rp3_060', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm26rp3_060', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, 'ビーチボーイズ・Ⅱ・メン', ctx), workstream=WS)
register_trigger_handler('dm26rp3_060', 'ON_LEAVE', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, 'ビーチボーイズ・Ⅱ・メン', ctx), workstream=WS)
register_trigger_handler('dm26rp3_060', 'ON_DESTROY', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, 'ビーチボーイズ・Ⅱ・メン', ctx), workstream=WS)
register_static_hook('dm26rp3_060', 'CAN_BLOCK', _w07_cant_block_static, workstream=WS)
register_spec_override('dm26rp2_059', lambda cd, sp: patch_spec(sp, just_diver=True, has_rev_change=True, rev_change_civs=Civ.WATER, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_059', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, '【問銃】テック', ctx), workstream=WS)
register_static_hook('dm26rp2_059', 'CAN_BLOCK', _w07_cant_block_static, workstream=WS)
register_spec_override('dm26rp1_015', lambda cd, sp: patch_spec(sp, shield_trigger=True, just_diver=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_015', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, '電磁麗姫ガルリー', ctx), workstream=WS)
register_trigger_handler('dm26rp1_015', 'ON_ATTACK', lambda eng, ow, sc, ss, ctx: _open_single_cant_attack_or_block(eng, ow, '電磁麗姫ガルリー', ctx), workstream=WS)
register_static_hook('dm26rp1_015', 'CAN_BLOCK', _w07_cant_block_static, workstream=WS)

def _card_type_options(cd: CardDef) -> list[str]:
    types = [cd.card_type.value]
    if cd.spell_side_text and 'SPELL' not in types:
        types.append('SPELL')
    return types

def _can_assign_distinct_types(type_lists: list[list[str]]) -> bool:
    match_type: dict[str, int] = {}

    def _dfs(i: int, seen: set[str]) -> bool:
        for t in type_lists[i]:
            if t in seen:
                continue
            seen.add(t)
            if t not in match_type or _dfs(match_type[t], seen):
                match_type[t] = i
                return True
        return False
    for i in range(len(type_lists)):
        if not _dfs(i, set()):
            return False
    return True

def _open_qed_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', pool: list[CardInstance], picked_type_lists: list[list[str]], ctx: dict[str, Any]) -> bool:
    eligible = [c for c in pool if _can_assign_distinct_types(picked_type_lists + [_card_type_options(c.card_def)])]
    if not eligible:
        _open_deck_bottom_order(engine, owner, pool, '龍V王 Q.E.D.', ctx)
        return True
    return _open_choice(engine, owner.player_id, 'W07_QED_PICK', 'CARD', '龍V王 Q.E.D.', '異なるカードタイプになるように手札に加えるカードを選んでください', candidates=eligible, candidate_labels=[f"{c.name} ({'/'.join(_card_type_options(c.card_def))})" for c in eligible], allow_pass=True, pass_label='これ以上加えない（残りを山札の下へ）', ctx=ctx, pool=pool, meta={'picked_type_lists': [list(tl) for tl in picked_type_lists]})

def _on_play_qed(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    pool: list[CardInstance] = []
    for _ in range(5):
        if owner.deck:
            pool.append(owner.deck.pop(0))
    if not pool:
        return True
    return _open_qed_pick(engine, owner, pool, [], ctx)

def _ch_qed_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = list(pc.pool)
    picked_type_lists: list[list[str]] = [list(tl) for tl in pc.meta.get('picked_type_lists') or []]
    if act.get('kind') == 'PASS':
        if not _open_deck_bottom_order(engine, me, rem, '龍V王 Q.E.D.', _ctx_from_pc(pc)):
            engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    chosen = pc.candidates[idx]
    if chosen in rem:
        rem.remove(chosen)
        chosen.tapped = False
        me.hand.append(chosen)
        picked_type_lists.append(_card_type_options(chosen.card_def))
        engine.state.event_log.append(f'  -> 《龍V王 Q.E.D.》: 《{chosen.name}》を手札に加えた')
    if any((_can_assign_distinct_types(picked_type_lists + [_card_type_options(c.card_def)]) for c in rem)):
        _open_qed_pick(engine, me, rem, picked_type_lists, _ctx_from_pc(pc))
        return True
    if not _open_deck_bottom_order(engine, me, rem, '龍V王 Q.E.D.', _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _on_leave_qed(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    cands: list[CardInstance] = []
    use_spell_flags: list[bool] = []
    for c in owner.hand:
        ok, use_sp = _is_non_creature_playable(c.card_def, max_cost=6)
        if not ok:
            continue
        is_spell = use_sp or c.card_def.card_type == CardType.SPELL
        if is_spell:
            sp_cost = c.card_def.spell_side_cost if use_sp else c.card_def.cost
            if not engine._can_player_cast_spell(owner, spell_cost=sp_cost):
                continue
        cands.append(c)
        use_spell_flags.append(use_sp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_QED_LEAVE_EXEC', 'CARD', '龍V王 Q.E.D.', '手札からコスト6以下のクリーチャーではないカードを1枚無料で実行してもよい', candidates=cands, candidate_labels=[f'{(c.card_def.spell_side_name or c.name if sp_f else c.name)}' for c, sp_f in zip(cands, use_spell_flags)], allow_pass=True, pass_label='実行しない', ctx=ctx, meta={'use_spell_flags': use_spell_flags})

def _ch_qed_leave_exec(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        use_sp = bool((pc.meta.get('use_spell_flags') or [False])[idx])
        if card in me.hand:
            me.hand.remove(card)
            _execute_free_card(engine, me, card, from_zone='HAND_FREE', cast_spell_side=use_sp)
            if not _is_card_in_any_zone(engine, card):
                card.tapped = False
                me.hand.append(card)
    if engine.state.phase != 'EFFECT_CHOICE':
        engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_s003', lambda cd, sp: patch_spec(sp, blocker=True, just_diver=True, breakers=2, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_s003', 'ON_PLAY', _on_play_qed, workstream=WS)
register_trigger_handler('dm26rp2_s003', 'ON_LEAVE', _on_leave_qed, workstream=WS)
register_choice_handler('W07_QED_PICK', _ch_qed_pick)
register_choice_handler('W07_QED_LEAVE_EXEC', _ch_qed_leave_exec)

def _on_turn_start_shuramaru(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W07_SHURAMARU_GJ', 'MODE', '熱血の名 修羅丸', '相手とパワー・ガチンコ・ジャッジしますか？', candidate_labels=['パワー・ガチンコ・ジャッジする', 'しない'], allow_pass=False, ctx=ctx, meta={'self_iid': source_stack.instance_id if source_stack else None})

def _ch_shuramaru_gj(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) != 0:
        engine._finish_effect_choice(pc)
        return True
    won, my_c, _ = _power_gachinko_judge(engine, me, opp)
    if my_c is None:
        engine._finish_effect_choice(pc)
        return True
    if won and _can_deploy_creature_card(engine, me, my_c) and engine._can_player_play_creature(me):
        _open_choice(engine, me.player_id, 'W07_SHURAMARU_SUMMON', 'MODE', '熱血の名 修羅丸', f'表向きにした《{my_c.name}》をコストを支払わずに召喚しますか？（召喚したら修羅丸を手札に戻す）', candidate_labels=[f'《{my_c.name}》を召喚する', '召喚せず山札の下に置く'], allow_pass=False, ctx=_ctx_from_pc(pc), pool=[my_c], meta={'self_iid': pc.meta.get('self_iid')})
        return True
    my_c.tapped = False
    me.deck.append(my_c)
    engine._finish_effect_choice(pc)
    return True

def _ch_shuramaru_summon(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    my_c = pc.pool[0] if pc.pool else None
    if my_c is not None:
        if int(act.get('index', 1)) == 0 and engine._can_player_play_creature(me) and _can_deploy_creature_card(engine, me, my_c):
            _, opened = _deploy_card_with_evo(engine, me, my_c, from_zone='ST_SUMMON', paid_mana=False, ctx=_ctx_from_pc(pc), source_name='熱血の名 修羅丸', on_complete_meta={'shuramaru_bounce_iid': pc.meta.get('self_iid')})
            if opened:
                return True
            self_st = _find_stack_by_id(me, pc.meta.get('self_iid'))
            if self_st is not None:
                _bounce_stack(engine, me, me, self_st, '熱血の名 修羅丸', is_targeted=False)
        else:
            my_c.tapped = False
            me.deck.append(my_c)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_004', lambda cd, sp: patch_spec(sp, blocker=True, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_004', 'ON_TURN_START', _on_turn_start_shuramaru, workstream=WS)
register_choice_handler('W07_SHURAMARU_GJ', _ch_shuramaru_gj)
register_choice_handler('W07_SHURAMARU_SUMMON', _ch_shuramaru_summon)

def _open_delzarbara_play(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.hand if _can_deploy_creature_card(engine, owner, c) and c.card_def.civs & Civ.LIGHT and (c.card_def.cost <= 4)]
    if not cands or not engine._can_player_play_creature(owner):
        return False
    return _open_choice(engine, owner.player_id, 'W07_DELZARBARA_PLAY', 'CARD', '連戦の精霊龍 デルザルバーラ', '手札から光のコスト4以下のクリーチャーを1体出してもよい', candidates=cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in cands], allow_pass=True, pass_label='出さない', ctx=ctx)

def _on_play_delzarbara(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    light_cnt = sum((1 for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and s.top_card.card_def.civs & Civ.LIGHT))
    max_draw = min(light_cnt, len(owner.deck))
    if max_draw <= 0:
        _open_delzarbara_play(engine, owner, ctx)
        return True
    return _open_choice(engine, owner.player_id, 'W07_DELZARBARA_DRAW', 'MODE', '連戦の精霊龍 デルザルバーラ', f'自分の光のクリーチャー{light_cnt}体：何枚カードを引きますか？（0〜{max_draw}枚）', candidate_labels=[f'{k}枚引く' for k in range(max_draw + 1)], allow_pass=False, ctx=ctx)

def _ch_delzarbara_draw(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    n_draw = int(act.get('index', 0))
    if n_draw > 0:
        engine._draw(me, n_draw)
    if not _open_delzarbara_play(engine, me, _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _ch_delzarbara_play(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.hand and engine._can_player_play_creature(me) and _can_deploy_creature_card(engine, me, card):
            me.hand.remove(card)
            _, opened = _deploy_card_with_evo(engine, me, card, from_zone='HAND_FREE', paid_mana=False, ctx=_ctx_from_pc(pc), source_name=pc.source_card_name)
            if opened:
                return True
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_012', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_012', 'ON_PLAY', _on_play_delzarbara, workstream=WS)
register_choice_handler('W07_DELZARBARA_DRAW', _ch_delzarbara_draw)
register_choice_handler('W07_DELZARBARA_PLAY', _ch_delzarbara_play)

def _has_mana_arms(owner: 'PlayerZoneState', civ: Civ, threshold: int) -> bool:
    return sum((1 for c in owner.mana_zone if c.card_def.civs & civ)) >= threshold

def _open_tap_de_rayu_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', remaining: int, picked_iids: list[int], ctx: dict[str, Any]) -> bool:
    raw = [s for s in _targetable_opp_creatures(engine, opp, respect_must_be_chosen=False) if s.instance_id not in picked_iids]
    cands = _must_be_chosen_filter(engine, opp, raw)
    if not cands or remaining <= 0:
        return False
    return _open_choice(engine, owner.player_id, 'W07_TAP_RAYU', 'STACK', '護英雄 タップ・ド・レイユ', f'タップする相手のクリーチャーを選んでください（残り{remaining}体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx, meta={'remaining': remaining, 'picked_iids': picked_iids})

def _ch_tap_rayu(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = _find_stack_by_id(opp, iid)
    picked = list(pc.meta.get('picked_iids') or [])
    rem = int(pc.meta.get('remaining', 1)) - 1
    if target is not None:
        engine._notify_creature_targeted_by_opp(opp, target)
        engine._set_stack_tapped(opp, target, True)
        picked.append(iid)
        engine.state.event_log.append(f'  -> 《護英雄 タップ・ド・レイユ》: 《{target.top_card.name}》をタップ')
    if rem > 0 and _open_tap_de_rayu_pick(engine, me, opp, rem, picked, _ctx_from_pc(pc)):
        return True
    engine._finish_effect_choice(pc)
    return True

def _power_mod_mana_arms_light3(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int:
    if s is hook_stack and _has_mana_arms(hook_owner, Civ.LIGHT, 3):
        return 4000
    return 0

def _breakers_mod_mana_arms_light3(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, base: int, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if s is hook_stack:
        if _has_mana_arms(hook_owner, Civ.LIGHT, 3):
            return max(base, 2)
        return max(base, 1)
    return None
register_spec_override('dm26rp2_028', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, breakers=1, mana_arms_threshold=3, mana_arms_civ=Civ.LIGHT, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_028', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_tap_de_rayu_pick(eng, ow, _opp(eng, ow), 2, [], ctx) or True, workstream=WS)
register_static_hook('dm26rp2_028', 'POWER_MOD', _power_mod_mana_arms_light3, workstream=WS)
register_static_hook('dm26rp2_028', 'BREAKERS_MOD', _breakers_mod_mana_arms_light3, workstream=WS)
register_choice_handler('W07_TAP_RAYU', _ch_tap_rayu)

def _on_play_paras_cupid(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_CUPID_FREEZE', 'STACK', '鎧亜寄生パラス・キューピッド', 'タップし次の自分のターンのはじめまでアンタップしない相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=False, ctx=ctx)

def _ch_cupid_freeze(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
    if target is not None:
        engine._notify_creature_targeted_by_opp(opp, target)
        engine._set_stack_tapped(opp, target, True)
        until_inc = _until_next_own_turn_inclusive(engine, me)
        target.cannot_untap_until_global_turn = max(target.cannot_untap_until_global_turn, until_inc)
        engine.state.event_log.append(f'  -> 《鎧亜寄生パラス・キューピッド》: 《{target.top_card.name}》をタップ＆次自ターン開始までアンタップ不可')
    engine._finish_effect_choice(pc)
    return True

def _on_mana_put_paras_cupid(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    mana_owner_id = ctx.get('mana_owner_id')
    if mana_owner_id is not None and int(mana_owner_id) != owner.player_id:
        return True
    put_card: CardInstance | None = ctx.get('mana_card')
    if put_card is None and ctx.get('card_uid') is not None:
        uid = int(ctx['card_uid'])
        put_card = next((c for c in owner.mana_zone if c.uid == uid), None)
    if put_card is None:
        put_card = owner.mana_zone[-1] if owner.mana_zone else None
    if put_card is None or not put_card.card_def.civs & Civ.DARKNESS:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_CUPID_SC_DARK', 'STACK', '鎧亜寄生パラス・キューピッド', 'スペース・チャージ闇：パワーを-2000する相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='使わない', ctx=ctx)

def _ch_cupid_sc_dark(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            engine._notify_creature_targeted_by_opp(opp, target)
            target.power_mod_turn -= 2000
            engine.state.event_log.append(f'  -> スペース・チャージ闇: 《{target.top_card.name}》のパワーを-2000')
            _sba_zero_power(engine, opp)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_029', lambda cd, sp: patch_spec(sp, space_charge_civs=Civ.DARKNESS, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_029', 'ON_PLAY', _on_play_paras_cupid, workstream=WS)
register_trigger_handler('dm26rp2_029', 'ON_MANA_PUT', _on_mana_put_paras_cupid, workstream=WS)
register_choice_handler('W07_CUPID_FREEZE', _ch_cupid_freeze)
register_choice_handler('W07_CUPID_SC_DARK', _ch_cupid_sc_dark)

def _on_turn_start_gachi_maria(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W07_GACHI_MARIA_GJ', 'MODE', '光器セイント・ガチ・マリア', 'パワー・ガチンコ・ジャッジしますか？（勝ったら山札の上から1枚をシールド化）', candidate_labels=['パワー・ガチンコ・ジャッジする', 'しない'], allow_pass=False, ctx=ctx)

def _ch_gachi_maria_gj(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        won, my_c, _ = _power_gachinko_judge(engine, me, opp)
        if my_c is not None:
            my_c.tapped = False
            me.deck.append(my_c)
        if won:
            _add_shield_from_deck(engine, me, 1)
            engine.state.event_log.append('  -> 《光器セイント・ガチ・マリア》: GJ勝利により山札上1枚をシールド化')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_030', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_030', 'ON_TURN_START', _on_turn_start_gachi_maria, workstream=WS)
register_choice_handler('W07_GACHI_MARIA_GJ', _ch_gachi_maria_gj)

def _open_kogito_bounce(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', remaining: int, ctx: dict[str, Any], picked_iids: list[int] | None=None) -> bool:
    picked = list(picked_iids or [])
    raw = [s for s in _targetable_opp_creatures(engine, opp, respect_must_be_chosen=False) if s.instance_id not in picked]
    cands = _must_be_chosen_filter(engine, opp, raw)
    if not cands or remaining <= 0:
        return False
    return _open_choice(engine, owner.player_id, 'W07_KOGITO_BOUNCE', 'STACK', '理英雄 コギトL', f'手札に戻す相手のクリーチャーを選んでください（残り最大{remaining}体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='これ以上戻さない', ctx=ctx, meta={'remaining': remaining, 'picked_iids': picked})

def _ch_kogito_bounce(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = _find_stack_by_id(opp, iid)
    picked = list(pc.meta.get('picked_iids') or [])
    rem = int(pc.meta.get('remaining', 1)) - 1
    if target is not None:
        picked.append(iid)
        _bounce_stack(engine, me, opp, target, '理英雄 コギトL', is_targeted=True)
    if rem > 0 and _open_kogito_bounce(engine, me, opp, rem, _ctx_from_pc(pc), picked):
        return True
    engine._finish_effect_choice(pc)
    return True

def _power_mod_mana_arms_water3(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int:
    if s is hook_stack and _has_mana_arms(hook_owner, Civ.WATER, 3):
        return 4000
    return 0

def _breakers_mod_mana_arms_water3(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, base: int, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if s is hook_stack:
        if _has_mana_arms(hook_owner, Civ.WATER, 3):
            return max(base, 2)
        return max(base, 1)
    return None
register_spec_override('dm26rp2_032', lambda cd, sp: patch_spec(sp, shield_trigger=True, breakers=1, mana_arms_threshold=3, mana_arms_civ=Civ.WATER, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_032', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_kogito_bounce(eng, ow, _opp(eng, ow), 2, ctx) or True, workstream=WS)
register_static_hook('dm26rp2_032', 'POWER_MOD', _power_mod_mana_arms_water3, workstream=WS)
register_static_hook('dm26rp2_032', 'BREAKERS_MOD', _breakers_mod_mana_arms_water3, workstream=WS)
register_choice_handler('W07_KOGITO_BOUNCE', _ch_kogito_bounce)

def _on_destroy_shield_go(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard:
        return True
    owner.graveyard.remove(source_card)
    source_card.tapped = False
    owner.shields.append(source_card)
    owner.face_up_shield_uids.add(source_card.uid)
    engine.state.event_log.append(f'  -> シールド・ゴー(CR 702.99): 《{source_card.name}》を墓地から表向きでシールド化')
    return True

def _on_shield_leave_shield_go(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None:
        return True
    owner.face_up_shield_uids.discard(source_card.uid)
    for zone in (owner.hand, owner.mana_zone, owner.deck):
        if source_card in zone:
            zone.remove(source_card)
            source_card.tapped = False
            owner.graveyard.append(source_card)
            engine._on_cards_put_to_grave(owner, [source_card])
            engine.state.event_log.append(f'  -> シールド・ゴー置換(CR 702.99): 表向きシールド《{source_card.name}》はかわりに墓地へ')
            break
    return True

def _repl_shield_leave_shield_go(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, h_stack: ElementStack | None=None) -> bool:
    if card.uid not in owner.face_up_shield_uids:
        return False
    if card in owner.shields:
        owner.shields.remove(card)
    owner.face_up_shield_uids.discard(card.uid)
    under_cards = owner.shield_under_cards.pop(card.uid, [])
    card.tapped = False
    moved = [card]
    owner.graveyard.append(card)
    for uc in under_cards:
        uc.tapped = False
        owner.graveyard.append(uc)
        moved.append(uc)
    engine._on_cards_put_to_grave(owner, moved)
    engine.state.event_log.append(f'  -> シールド・ゴー置換(CR 702.99): 表向きシールド《{card.name}》はかわりに墓地へ')
    return True
register_spec_override('dm26rp2_033', lambda cd, sp: patch_spec(sp, shield_go=False, must_be_chosen=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_033', 'ON_DESTROY', _on_destroy_shield_go, workstream=WS)
register_trigger_handler('dm26rp2_033', 'ON_SHIELD_LEAVE', _on_shield_leave_shield_go, workstream=WS)
register_replacement_hook('dm26rp2_033', 'ON_SHIELD_LEAVE', _repl_shield_leave_shield_go, workstream=WS)
register_spec_override('dm26rp2_055', lambda cd, sp: patch_spec(sp, blocker=True, shield_go=False, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_055', 'ON_DESTROY', _on_destroy_shield_go, workstream=WS)
register_trigger_handler('dm26rp2_055', 'ON_SHIELD_LEAVE', _on_shield_leave_shield_go, workstream=WS)
register_replacement_hook('dm26rp2_055', 'ON_SHIELD_LEAVE', _repl_shield_leave_shield_go, workstream=WS)

def _on_mana_put_paras_boxer(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    mana_owner_id = ctx.get('mana_owner_id')
    if mana_owner_id is not None and int(mana_owner_id) != owner.player_id:
        return True
    put_card: CardInstance | None = ctx.get('mana_card')
    if put_card is None and ctx.get('card_uid') is not None:
        uid = int(ctx['card_uid'])
        put_card = next((c for c in owner.mana_zone if c.uid == uid), None)
    if put_card is None:
        put_card = owner.mana_zone[-1] if owner.mana_zone else None
    if put_card is None or not put_card.card_def.civs & Civ.FIRE:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_BOXER_SC_FIRE', 'STACK', '鎧亜寄生パラス・ボクサー', 'スペース・チャージ火：次の自分のターンのはじめまで可能なら攻撃する相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='使わない', ctx=ctx)

def _ch_boxer_sc_fire(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            engine._notify_creature_targeted_by_opp(opp, target)
            until_gt = _next_own_turn_global(engine, me)
            ma = _state_map(engine, '_w07_must_attack_until')
            ma[target.instance_id] = max(int(ma.get(target.instance_id, -1)), until_gt)
            setattr(engine, '_w07_must_attack_until', ma)
            engine.state.event_log.append(f'  -> スペース・チャージ火: 《{target.top_card.name}》は次の自分のターンのはじめまで可能なら攻撃する')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_034', lambda cd, sp: patch_spec(sp, blocker=True, powered_blocker=8000, space_charge_civs=Civ.FIRE, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_034', 'ON_MANA_PUT', _on_mana_put_paras_boxer, workstream=WS)
register_choice_handler('W07_BOXER_SC_FIRE', _ch_boxer_sc_fire)

def _on_play_doremi(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    until_gt = _next_own_turn_global(engine, owner)
    lock_map = _state_map(engine, '_w07_spell_max_cost_lock')
    prev = lock_map.get(opp.player_id)
    if prev is None or until_gt > prev['until_gt']:
        lock_map[opp.player_id] = {'max_cost': 3, 'until_gt': until_gt}
    engine.state.event_log.append('  -> 《タイム槍 ドレミ》: 次の自分のターンのはじめまで、相手はコスト3以下の呪文を唱えられない')
    return True

def _can_cast_spell_doremi(engine: 'BattleEngine', player: 'PlayerZoneState', hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None, *, spell_cost: int | None=None) -> bool | None:
    lock_map = getattr(engine.state, '_w07_spell_max_cost_lock', None)
    if not lock_map:
        return None
    entry = lock_map.get(player.player_id)
    if not entry or engine.state.global_turn >= int(entry['until_gt']):
        return None
    max_c = int(entry['max_cost'])
    if spell_cost is not None:
        return False if spell_cost <= max_c else None
    has_castable_higher = any((c.card_def.card_type == CardType.SPELL and c.card_def.cost > max_c or (c.card_def.spell_side_cost is not None and c.card_def.spell_side_cost > max_c) for c in player.hand))
    if not has_castable_higher:
        return False
    return None
register_spec_override('dm26rp2_053', lambda cd, sp: patch_spec(sp, blocker=True, has_rev_change=True, rev_change_civs=Civ.LIGHT, meta_spell_lock_max_cost=None, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_053', 'ON_PLAY', _on_play_doremi, workstream=WS)
register_static_hook('dm26rp2_053', 'CAN_CAST_SPELL', _can_cast_spell_doremi, workstream=WS)

def _can_attack_rhapsody(engine: 'BattleEngine', player: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    if s is not hook_stack:
        return None
    non_creature_elems = max(0, engine.state.elements_entered_this_turn[player.player_id] - player.creatures_played_this_turn)
    extra = int(_state_map(engine, '_w07_non_creature_exec_turn').get(player.player_id, -1) == engine.state.global_turn)
    if player.spells_cast_this_turn > 0 or getattr(player, 'non_creature_cards_executed_this_turn', 0) > 0 or non_creature_elems > 0 or extra:
        return None
    return False
register_spec_override('dm26rp2_056', lambda cd, sp: patch_spec(sp, blocker=True, cant_attack=False, cant_attack_players=False, actions=()), workstream=WS)
register_static_hook('dm26rp2_056', 'CAN_ATTACK', _can_attack_rhapsody, workstream=WS)

def _on_play_or_leave_variasky(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_OPT_BOUNCE_OPP', 'STACK', '宇宙 バリアスキー', '持ち主の手札に戻す相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='戻さない', ctx=ctx)

def _ch_opt_bounce_opp(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            _bounce_stack(engine, me, opp, target, pc.source_card_name, is_targeted=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_058', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_058', 'ON_PLAY', _on_play_or_leave_variasky, workstream=WS)
register_trigger_handler('dm26rp2_058', 'ON_LEAVE', _on_play_or_leave_variasky, workstream=WS)
register_choice_handler('W07_OPT_BOUNCE_OPP', _ch_opt_bounce_opp)

def _on_draw_pepper(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    first_pepper = next((s for s in owner.battle_zone if not s.is_sealed and s.top_card.card_id == 'dm26rp2_060'), None)
    if first_pepper is not None and source_stack is not None and (source_stack is not first_pepper):
        return True
    dm = _state_map(engine, '_w07_draws_this_turn')
    key = (owner.player_id, engine.state.global_turn)
    dm[key] = int(dm.get(key, 0)) + 1
    return True

def _can_attack_pepper(engine: 'BattleEngine', player: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    if s is not hook_stack:
        return None
    dm = getattr(engine.state, '_w07_draws_this_turn', {})
    draws = max(int(dm.get((player.player_id, engine.state.global_turn), 0)), int(getattr(player, 'cards_drawn_this_turn', 0)))
    if draws >= 2:
        return None
    return False
register_spec_override('dm26rp2_060', lambda cd, sp: patch_spec(sp, just_diver=True, cant_attack=False, cant_attack_players=False, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_060', 'ON_DRAW', _on_draw_pepper, workstream=WS)
register_static_hook('dm26rp2_060', 'CAN_ATTACK', _can_attack_pepper, workstream=WS)

def _on_cast_spell_hook(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    caster_id = ctx.get('caster_id')
    if caster_id is not None and int(caster_id) != owner.player_id:
        return True
    if source_stack is not None and (not source_stack.is_sealed):
        source_stack.power_mod_turn += 3000
        engine.state.event_log.append(f'  -> 《アクア秘務官 ロバート・フック》: このターン、パワー+3000')
    return True
register_spec_override('dm26rp2_061', lambda cd, sp: patch_spec(sp, powered_breaker=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_061', 'ON_CAST_SPELL', _on_cast_spell_hook, workstream=WS)

def _on_play_invincible_galaxy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not owner.shields:
        return True
    sf_map = getattr(engine.state, '_w07_shield_force_uid', None)
    if sf_map and sf_map.get(source_stack.instance_id) is not None:
        return True
    return _open_choice(engine, owner.player_id, 'W07_GALAXY_SF', 'CARD', '叡智のW インビンシブル・ギャラクシー', 'シールド・フォース：紐づける自分のシールドを1つ選んでもよい', candidates=list(owner.shields), candidate_labels=[f'シールド #{i + 1}' for i in range(len(owner.shields))], allow_pass=True, pass_label='選ばない', ctx=ctx, meta={'stack_iid': source_stack.instance_id})

def _ch_galaxy_sf(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        sh = pc.candidates[idx]
        sf_map = _state_map(engine, '_w07_shield_force_uid')
        sf_map[pc.meta['stack_iid']] = sh.uid
        engine.state.event_log.append('  -> シールド・フォース: 《叡智のW インビンシブル・ギャラクシー》にシールドを紐づけ（自分のクリーチャーは離れない）')
    engine._finish_effect_choice(pc)
    return True

def _leave_immune_galaxy(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or owner is not hook_owner or (not _is_creature_stack(engine, owner, stack)):
        return False
    sf_map = getattr(engine.state, '_w07_shield_force_uid', None)
    if not sf_map:
        return False
    linked_uid = sf_map.get(hook_stack.instance_id)
    if linked_uid is None:
        return False
    return any((sh.uid == linked_uid for sh in hook_owner.shields))

def _on_atk_or_blk_galaxy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _open_choice(engine, owner.player_id, 'W07_GALAXY_STEP1_DRAW', 'MODE', '叡智のW インビンシブル・ギャラクシー', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)

def _open_galaxy_step2(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return _open_galaxy_step3(engine, owner, ctx)
    return _open_choice(engine, owner.player_id, 'W07_GALAXY_STEP2_SHIELD', 'CARD', '叡智のW インビンシブル・ギャラクシー', '自分のシールドを1つ手札に加えてもよい（S・トリガー不可）', candidates=list(owner.shields), candidate_labels=[f'シールド #{i + 1}' for i in range(len(owner.shields))], allow_pass=True, pass_label='加えない', ctx=ctx)

def _open_galaxy_step3(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return False
    return _open_choice(engine, owner.player_id, 'W07_GALAXY_STEP3_HAND', 'CARD', '叡智のW インビンシブル・ギャラクシー', '手札を1枚、表向きまたは裏向きでシールド化してもよい', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=True, pass_label='シールド化しない', ctx=ctx)

def _ch_galaxy_step1(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        engine._draw(me, 1)
    if not _open_galaxy_step2(engine, me, _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _ch_galaxy_step2(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        sh = pc.candidates[idx]
        sh_idx = next((i for i, c in enumerate(me.shields) if c.uid == sh.uid), None)
        if sh_idx is not None:
            engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
    if not _open_galaxy_step3(engine, me, _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _ch_galaxy_step3(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    card = pc.candidates[idx]
    if card not in me.hand:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_GALAXY_STEP3_FACE', 'MODE', '叡智のW インビンシブル・ギャラクシー', f'《{card.name}》を表向きでシールド化しますか？裏向きにしますか？', candidate_labels=['表向きでシールド化', '裏向きでシールド化'], allow_pass=False, ctx=_ctx_from_pc(pc), pool=[card])
    return True

def _ch_galaxy_step3_face(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    card = pc.pool[0] if pc.pool else None
    if card is not None and card in me.hand:
        me.hand.remove(card)
        card.tapped = False
        me.shields.append(card)
        face_up = int(act.get('index', 1)) == 0
        if face_up:
            me.face_up_shield_uids.add(card.uid)
        engine.state.event_log.append(f"  -> 《叡智のW インビンシブル・ギャラクシー》: 手札1枚を{('表向き' if face_up else '裏向き')}でシールド化")
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_s001', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, shield_force=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_s001', 'ON_PLAY', _on_play_invincible_galaxy, workstream=WS)
register_trigger_handler('dm26rp1_s001', 'ON_ATTACK', _on_atk_or_blk_galaxy, workstream=WS)
register_trigger_handler('dm26rp1_s001', 'ON_BLOCK', _on_atk_or_blk_galaxy, workstream=WS)
register_static_hook('dm26rp1_s001', 'LEAVE_IMMUNE', _leave_immune_galaxy, workstream=WS)
register_choice_handler('W07_GALAXY_SF', _ch_galaxy_sf)
register_choice_handler('W07_GALAXY_STEP1_DRAW', _ch_galaxy_step1)
register_choice_handler('W07_GALAXY_STEP2_SHIELD', _ch_galaxy_step2)
register_choice_handler('W07_GALAXY_STEP3_HAND', _ch_galaxy_step3)
register_choice_handler('W07_GALAXY_STEP3_FACE', _ch_galaxy_step3_face)

def _on_play_woods(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_elements(engine, opp, over_mana_only=True)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_DECK_BOTTOM_OPP_ELEM', 'STACK', '雷遁の開眼者ウッズ', f'相手のマナ枚数({len(opp.mana_zone)})よりコストが大きい相手のエレメントを1つ選び山札の下に置いてください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=False, ctx=ctx)

def _ch_deck_bottom_opp_elem(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            _put_stack_to_deck(engine, me, opp, target, pc.source_card_name, to_top=False, is_targeted=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_029', lambda cd, sp: patch_spec(sp, ninja_strike_mana=4, ninja_strike_civ=Civ.LIGHT, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_029', 'ON_PLAY', _on_play_woods, workstream=WS)
register_choice_handler('W07_DECK_BOTTOM_OPP_ELEM', _ch_deck_bottom_opp_elem)

def _on_play_mirzam_kid(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields or not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W07_SHIELD_PLUS', 'CARD', '幸せの精霊ミルザム・キッド', 'シールド・プラス：山札の上から1枚を下に置く自分のシールドを1つ選んでもよい', candidates=list(owner.shields), candidate_labels=[f'シールド #{i + 1}' for i in range(len(owner.shields))], allow_pass=True, pass_label='置かない', ctx=ctx)

def _ch_shield_plus(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        idx = int(act['index'])
        sh = pc.candidates[idx]
        if any((c.uid == sh.uid for c in me.shields)):
            tucked = me.deck.pop(0)
            tucked.tapped = False
            me.shield_under_cards.setdefault(sh.uid, []).append(tucked)
            engine.state.event_log.append(f'  -> シールド・プラス: 山札の上1枚を既存シールドの下に重ねた（シールド総数:{len(me.shields)}のまま）')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_053', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_053', 'ON_PLAY', _on_play_mirzam_kid, workstream=WS)
register_choice_handler('W07_SHIELD_PLUS', _ch_shield_plus)

def _open_memotta_copy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, *, fire_cip: bool, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_MEMOTTA_COPY', 'STACK', '謎の存在 メモッタ', 'このターンの終わりまでコピーする相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name} (P:{engine._stack_effective_power(opp, s)})' for s in cands], allow_pass=True, pass_label='コピーしない', ctx=ctx, meta={'self_iid': source_stack.instance_id, 'fire_cip': fire_cip})

def _ch_memotta_copy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
    self_st = _find_stack_by_id(me, pc.meta.get('self_iid'))
    if target is None or self_st is None:
        engine._finish_effect_choice(pc)
        return True
    engine._notify_creature_targeted_by_opp(opp, target)
    if self_st.original_card_def is None:
        self_st.original_card_def = self_st.top_card.card_def
    self_st.top_card.card_def = target.top_card.card_def
    cmap = _state_map(engine, '_w07_memotta_copy_until')
    cmap[self_st.instance_id] = engine.state.global_turn
    engine.state.event_log.append(f'  -> 《謎の存在 メモッタ》: ターン終了時まで《{target.top_card.name}》のコピーになった')
    if pc.meta.get('fire_cip'):
        opened = execute_triggered_effects(engine, me.player_id, self_st.top_card.card_def, 'ON_PLAY', source_stack=self_st, source_card=self_st.top_card, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
        if opened:
            return True
    engine._finish_effect_choice(pc)
    return True

def _restore_memotta_copy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cmap = getattr(engine.state, '_w07_memotta_copy_until', None) or {}
    targets: list[ElementStack] = []
    if source_stack is not None and source_stack.original_card_def is not None:
        targets.append(source_stack)
    for pl in engine.state.players:
        for s in pl.battle_zone:
            if s.original_card_def is not None and s.instance_id in cmap and (engine.state.global_turn >= int(cmap[s.instance_id])) and (s not in targets):
                targets.append(s)
    for st_obj in targets:
        st_obj.top_card.card_def = st_obj.original_card_def
        st_obj.original_card_def = None
        cmap.pop(st_obj.instance_id, None)
        engine.state.event_log.append('  -> 《謎の存在 メモッタ》: ターン終了によりコピー解除')
    return True
register_spec_override('dm25rp4_002', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp4_002', 'ON_PLAY', lambda eng, ow, sc, ss, ctx: _open_memotta_copy(eng, ow, ss, fire_cip=True, ctx=ctx), workstream=WS)
register_trigger_handler('dm25rp4_002', 'ON_TURN_START', lambda eng, ow, sc, ss, ctx: _open_memotta_copy(eng, ow, ss, fire_cip=False, ctx=ctx), workstream=WS)
register_trigger_handler('dm25rp4_002', 'ON_TURN_END', _restore_memotta_copy, workstream=WS)
register_trigger_handler('dm25rp4_002', 'ON_OPP_TURN_END', _restore_memotta_copy, workstream=WS)
register_choice_handler('W07_MEMOTTA_COPY', _ch_memotta_copy)

def _cost_mod_blizzard_zard(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is not None or card.card_id != 'dm25rp4_035':
        return None
    other_hand = sum((1 for c in player.hand if c.uid != card.uid))
    disc_n = min(3, other_hand)
    if disc_n <= 0:
        return None
    req_map = _state_map(engine, '_w07_blizzard_disc_req')
    req_map[player.player_id] = (engine.state.global_turn, disc_n)
    return max(1, cost - 2 * disc_n)

def _on_play_blizzard_zard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    from_zone = ctx.get('from_zone')
    if from_zone is not None and from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD'):
        return True
    if not owner.hand:
        return True
    req_map = getattr(engine.state, '_w07_blizzard_disc_req', None) or {}
    rec = req_map.pop(owner.player_id, None)
    if rec and rec[0] == engine.state.global_turn:
        req_n = min(int(rec[1]), len(owner.hand))
        return _open_blizzard_discard(engine, owner, req_n, ctx, mandatory=True)
    return _open_blizzard_discard(engine, owner, min(3, len(owner.hand)), ctx, mandatory=False)

def _open_blizzard_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', rem: int, ctx: dict[str, Any], *, mandatory: bool=True) -> bool:
    if rem <= 0 or not owner.hand:
        return False
    untapped_cnt = sum((1 for mc in owner.mana_zone if not mc.tapped))
    can_pass = not mandatory or untapped_cnt >= 2 * rem
    pass_lbl = 'これ以上捨てない' if not mandatory else f'これ以上捨てない（追加マナ+{2 * rem}で支払い）'
    return _open_choice(engine, owner.player_id, 'W07_BLIZZARD_DISC', 'CARD', 'ブリザド＝ザルド', f'コスト軽減のため捨てる手札を選んでください（残り{rem}枚）', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=can_pass, pass_label=pass_lbl, ctx=ctx, meta={'rem': rem, 'mandatory': mandatory})

def _ch_blizzard_disc(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        if pc.meta.get('mandatory'):
            rem = int(pc.meta.get('rem', 0))
            need_mana = 2 * rem
            untapped = [mc for mc in me.mana_zone if not mc.tapped]
            if need_mana > 0 and len(untapped) >= need_mana:
                for mc in untapped[:need_mana]:
                    mc.tapped = True
                engine.state.event_log.append(f'  -> 《ブリザド＝ザルド》: 捨札を温存し追加マナ{need_mana}をタップ')
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    card = pc.candidates[idx]
    if card in me.hand:
        me.hand.remove(card)
        card.tapped = False
        me.graveyard.append(card)
        engine._on_cards_put_to_grave(me, [card])
    rem = int(pc.meta.get('rem', 1)) - 1
    mandatory = bool(pc.meta.get('mandatory', False))
    if rem > 0 and _open_blizzard_discard(engine, me, rem, _ctx_from_pc(pc), mandatory=mandatory):
        return True
    engine._finish_effect_choice(pc)
    return True

def _on_turn_start_blizzard_zard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    return True
register_spec_override('dm25rp4_035', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_static_hook('dm25rp4_035', 'COST_MOD', _cost_mod_blizzard_zard, workstream=WS)
register_trigger_handler('dm25rp4_035', 'ON_PLAY', _on_play_blizzard_zard, workstream=WS)
register_trigger_handler('dm25rp4_035', 'ON_TURN_START', _on_turn_start_blizzard_zard, workstream=WS)
register_choice_handler('W07_BLIZZARD_DISC', _ch_blizzard_disc)

def _on_play_penalty_fleet(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp, over_mana_only=True)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_DECK_BOTTOM_OPP_ELEM', 'STACK', '星姫械 ペナルティフリート', f'相手のマナ枚数({len(opp.mana_zone)})よりコストが大きい相手のクリーチャーを1体選び山札の下に置いてください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=False, ctx=ctx)
register_spec_override('dm25rp4_056', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp4_056', 'ON_PLAY', _on_play_penalty_fleet, workstream=WS)

def _make_exec_civ_discount(civ_mask: Civ):

    def _cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
        if hook_stack is None or player is not hook_owner:
            return None
        if card.card_def.civs & civ_mask:
            return max(1, cost - 1)
        return None
    return _cost_mod

def _repl_saber_multicolor_elem(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or target is hook_stack:
        return False
    if civ_count(target.top_card.card_def.civs) < 2:
        return False
    if hook_stack not in owner.battle_zone:
        return False
    return _open_optional_saber_repl(engine, owner, target, hook_stack, hook_id=f'saber_mc_{hook_stack.instance_id}', source_name=hook_stack.top_card.name, saber_label='セイバー：多色エレメント')
register_spec_override('dm25rp4_057', lambda cd, sp: patch_spec(sp, saber_target='', actions=()), workstream=WS)
register_static_hook('dm25rp4_057', 'COST_MOD', _make_exec_civ_discount(Civ.WATER | Civ.NATURE), workstream=WS)
register_replacement_hook('dm25rp4_057', 'ON_DESTROY', _repl_saber_multicolor_elem, workstream=WS)
register_spec_override('dm25rp4_061', lambda cd, sp: patch_spec(sp, saber_target='', actions=()), workstream=WS)
register_static_hook('dm25rp4_061', 'COST_MOD', _make_exec_civ_discount(Civ.LIGHT | Civ.DARKNESS), workstream=WS)
register_replacement_hook('dm25rp4_061', 'ON_DESTROY', _repl_saber_multicolor_elem, workstream=WS)

def _on_play_dawn_of_light(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1)
    engine.state.event_log.append('  -> 《～光の夜明け～》: 山札の上から1枚をシールド化')
    return True

def _on_leave_dawn_of_light(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_DAWN_SHIELDIZE', 'STACK', '～光の夜明け～', 'シールド化する相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='シールド化しない', ctx=ctx)

def _ch_dawn_shieldize(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        target = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if target is not None:
            _shieldize_stack(engine, me, opp, target, '～光の夜明け～', face_up=False, is_targeted=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp3_030', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp3_030', 'ON_PLAY', _on_play_dawn_of_light, workstream=WS)
register_trigger_handler('dm25rp3_030', 'ON_LEAVE', _on_leave_dawn_of_light, workstream=WS)
register_choice_handler('W07_DAWN_SHIELDIZE', _ch_dawn_shieldize)

def _on_play_or_atk_taifun(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    valid_pids: list[int] = []
    labels: list[str] = []
    if len(owner.graveyard) >= 2:
        valid_pids.append(owner.player_id)
        labels.append(f'自分の墓地（{len(owner.graveyard)}枚）から2枚山札の下へ')
    if len(opp.graveyard) >= 2:
        valid_pids.append(opp.player_id)
        labels.append(f'相手の墓地（{len(opp.graveyard)}枚）から2枚山札の下へ')
    if not valid_pids:
        return True
    return _open_choice(engine, owner.player_id, 'W07_TAIFUN_PLAYER', 'MODE', 'タイフン＝フインタ', '墓地からカードを2枚山札の下に置くプレイヤーを選んでもよい（置いたら1ドロー）', candidate_labels=labels, allow_pass=True, pass_label='使わない', ctx=ctx, meta={'valid_pids': valid_pids})

def _ch_taifun_player(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    tgt_pid = int(pc.meta['valid_pids'][idx])
    tgt_pl = engine.state.players[tgt_pid]
    if len(tgt_pl.graveyard) < 2:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_TAIFUN_PICK', 'CARD', 'タイフン＝フインタ', '山札の下に置くカードを1枚目選んでください', candidates=list(tgt_pl.graveyard), candidate_labels=[c.name for c in tgt_pl.graveyard], allow_pass=False, ctx=_ctx_from_pc(pc), meta={'tgt_pid': tgt_pid, 'remaining': 2})
    return True

def _ch_taifun_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tgt_pid = int(pc.meta['tgt_pid'])
    tgt_pl = engine.state.players[tgt_pid]
    rem = int(pc.meta['remaining'])
    idx = int(act['index'])
    card = pc.candidates[idx]
    if card in tgt_pl.graveyard:
        tgt_pl.graveyard.remove(card)
        card.tapped = False
        tgt_pl.deck.append(card)
        rem -= 1
    if rem > 0 and tgt_pl.graveyard:
        _open_choice(engine, me.player_id, 'W07_TAIFUN_PICK', 'CARD', 'タイフン＝フインタ', '山札の下に置くカードを2枚目選んでください', candidates=list(tgt_pl.graveyard), candidate_labels=[c.name for c in tgt_pl.graveyard], allow_pass=False, ctx=_ctx_from_pc(pc), meta={'tgt_pid': tgt_pid, 'remaining': rem})
        return True
    if rem == 0:
        engine._draw(me, 1)
        engine.state.event_log.append('  -> 《タイフン＝フインタ》: 墓地2枚を山札の下へ置き1ドロー')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp3_059', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm25rp3_059', 'ON_PLAY', _on_play_or_atk_taifun, workstream=WS)
register_trigger_handler('dm25rp3_059', 'ON_ATTACK', _on_play_or_atk_taifun, workstream=WS)
register_choice_handler('W07_TAIFUN_PLAYER', _ch_taifun_player)
register_choice_handler('W07_TAIFUN_PICK', _ch_taifun_pick)

def _repl_escape_kyoui(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    if target is not hook_stack or not owner.shields:
        return False
    return _open_optional_shield_repl(engine, owner, target, hook_stack, hook_id='kyoui_escape', source_name='～強意の矛～', prompt='エスケープ：破壊されるかわりに自分のシールドを1つ手札に加えますか？（S・トリガー不可）')
register_spec_override('dm25rp2_055', lambda cd, sp: patch_spec(sp, escape=False, actions=()), workstream=WS)
register_replacement_hook('dm25rp2_055', 'ON_DESTROY', _repl_escape_kyoui, workstream=WS)

def _on_bz_to_grave_afex(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    if source_card is None or source_card not in owner.graveyard or (not owner.deck):
        return True
    return _open_choice(engine, owner.player_id, 'W07_AFEX_SHIELD', 'MODE', 'A・フェックス', '自分の山札の上から1枚をシールド化しますか？', candidate_labels=['シールド化する', 'しない'], allow_pass=False, ctx=ctx)

def _ch_afex_shield(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        _add_shield_from_deck(engine, me, 1)
        engine.state.event_log.append('  -> 《A・フェックス》: 山札の上から1枚をシールド化')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp2_056', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp2_056', 'ON_LEAVE', _on_bz_to_grave_afex, workstream=WS)
register_trigger_handler('dm25rp2_056', 'ON_BZ_TO_GRAVE', _on_bz_to_grave_afex, workstream=WS)
register_trigger_handler('dm25rp2_056', 'ON_UNDER_LEAVE', _on_bz_to_grave_afex, workstream=WS)
register_choice_handler('W07_AFEX_SHIELD', _ch_afex_shield)

def _on_bz_to_grave_haguruma(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    if source_card is None or source_card not in owner.graveyard:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W07_OPT_BOUNCE_OPP', 'STACK', '～戦え！歯車のために～', '持ち主の手札に戻す相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name}' for s in cands], allow_pass=True, pass_label='戻さない', ctx=ctx)
register_spec_override('dm25rp2_060', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp2_060', 'ON_LEAVE', _on_bz_to_grave_haguruma, workstream=WS)
register_trigger_handler('dm25rp2_060', 'ON_BZ_TO_GRAVE', _on_bz_to_grave_haguruma, workstream=WS)
register_trigger_handler('dm25rp2_060', 'ON_UNDER_LEAVE', _on_bz_to_grave_haguruma, workstream=WS)

def _on_play_kuusou_kishi(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if not owner.hand:
        return True
    return _open_choice(engine, owner.player_id, 'W07_DISCARD_ONE_SELF', 'CARD', '～空想騎士人形～', '自分の手札を1枚選んで捨ててください', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=False, ctx=ctx)
register_spec_override('dm25rp2_061', lambda cd, sp: patch_spec(sp, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp2_061', 'ON_PLAY', _on_play_kuusou_kishi, workstream=WS)

def _on_opp_over_mana_senda(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    mana_cnt = len(opp.mana_zone)
    entered_id = ctx.get('entered_stack_id') or ctx.get('played_stack_id')
    tgt = _find_stack_by_id(opp, entered_id) if entered_id is not None else None
    if tgt is not None and (not _is_creature_stack(engine, opp, tgt) or tgt.top_card.card_def.cost <= mana_cnt):
        tgt = None
    if tgt is None:
        over = [s for s in reversed(opp.battle_zone) if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn and (s.top_card.card_def.cost > mana_cnt)]
        if not over:
            return True
        tgt = over[0]
    return _open_choice(engine, owner.player_id, 'W07_SENDA_BOUNCE', 'MODE', '洗打の妖精', f'相手のマナ枚数({mana_cnt})よりコストが大きい《{tgt.top_card.name}》を持ち主の手札に戻しますか？', candidate_labels=[f'《{tgt.top_card.name}》を手札に戻す', '戻さない'], allow_pass=False, ctx=ctx, meta={'tgt_iid': tgt.instance_id})

def _ch_senda_bounce(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        tgt = _find_stack_by_id(opp, pc.meta.get('tgt_iid'))
        if tgt is not None:
            _bounce_stack(engine, me, opp, tgt, '洗打の妖精', is_targeted=False)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp1_034', lambda cd, sp: patch_spec(sp, guard_strike=True, just_diver=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_034', 'ON_OPP_OVER_MANA_PLAY', _on_opp_over_mana_senda, workstream=WS)
register_choice_handler('W07_SENDA_BOUNCE', _ch_senda_bounce)

def _on_play_revecloud(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.hand if _can_deploy_creature_card(engine, owner, c) and c.card_def.civs & (Civ.WATER | Civ.NATURE) and (c.card_def.cost <= 4)]
    if not cands or not engine._can_player_play_creature(owner):
        return True
    return _open_choice(engine, owner.player_id, 'W07_DELZARBARA_PLAY', 'CARD', 'レヴェクラウド-C10', '手札から水または自然のコスト4以下のクリーチャーを1体出してもよい', candidates=cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in cands], allow_pass=True, pass_label='出さない', ctx=ctx)
register_spec_override('dm25rp1_054', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_054', 'ON_PLAY', _on_play_revecloud, workstream=WS)

def _repl_saber_evo(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or target is hook_stack:
        return False
    if not target.is_evolution:
        return False
    if hook_stack not in owner.battle_zone:
        return False
    return _open_optional_saber_repl(engine, owner, target, hook_stack, hook_id=f'saber_evo_{hook_stack.instance_id}', source_name=hook_stack.top_card.name, saber_label='セイバー：進化クリーチャー')
register_spec_override('dm25rp1_056', lambda cd, sp: patch_spec(sp, blocker=True, cant_attack_players=True, saber_target='', actions=()), workstream=WS)
register_replacement_hook('dm25rp1_056', 'ON_DESTROY', _repl_saber_evo, workstream=WS)

def _make_once_per_turn_civ_creature_discount(civ_mask: Civ, key: str):

    def _cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
        if hook_stack is None or player is not hook_owner:
            return None
        if card.card_def.card_type != CardType.CREATURE or not card.card_def.civs & civ_mask:
            return None
        if hook_stack.used_once_per_turn.get(key) == engine.state.global_turn:
            return None
        new_cost = max(1, cost - 1)
        if new_cost < cost:
            pmap = _state_map(engine, '_w07_opt_civ_disc_pending')
            pkey = (hook_stack.instance_id, key, engine.state.global_turn)
            uids = pmap.get(pkey)
            if uids is None:
                uids = set()
                pmap[pkey] = uids
            uids.add(card.uid)
        return new_cost
    return _cost_mod

def _ch_w07_opt_civ_disc_save(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
    key = str(pc.meta.get('opt_key', ''))
    if idx == 0:
        if src is not None and key:
            src.used_once_per_turn[key] = engine.state.global_turn
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: コスト-1軽減を使用')
    else:
        untapped = next((mc for mc in me.mana_zone if not mc.tapped), None)
        if untapped is not None:
            untapped.tapped = True
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 追加マナ1をタップしコスト-1軽減を温存')
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W07_OPT_CIV_DISCOUNT_SAVE', _ch_w07_opt_civ_disc_save)

def _make_once_per_turn_civ_mark(civ_mask: Civ, key: str):

    def _on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if source_stack is None or source_stack.is_sealed:
            return True
        if source_stack.used_once_per_turn.get(key) == engine.state.global_turn:
            return True
        from_zone = ctx.get('from_zone')
        if from_zone is not None and from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST_SUMMON'):
            return True
        played_id = ctx.get('played_stack_id')
        played_st = _find_stack_by_id(owner, played_id) if played_id is not None else None
        if played_st is None or played_st is source_stack:
            return True
        if not (played_st.top_card.card_def.card_type == CardType.CREATURE and played_st.top_card.card_def.civs & civ_mask):
            return True
        pmap = getattr(engine.state, '_w07_opt_civ_disc_pending', None) or {}
        pkey = (source_stack.instance_id, key, engine.state.global_turn)
        uids = pmap.get(pkey)
        if not uids or played_st.top_card.uid not in uids:
            return True
        uids.discard(played_st.top_card.uid)
        if any((not mc.tapped for mc in owner.mana_zone)):
            src_name = source_stack.top_card.name
            return _open_choice(engine, owner.player_id, 'W07_OPT_CIV_DISCOUNT_SAVE', 'MODE', src_name, f'《{src_name}》のコスト-1軽減（各ターン1度）を使いますか？', candidate_labels=['軽減を使う（このターン使用済み）', '温存する（追加マナ1をタップ）'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'opt_key': key})
        source_stack.used_once_per_turn[key] = engine.state.global_turn
        return True
    return _on_ally_play
register_spec_override('dm25rp1_057', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)
register_static_hook('dm25rp1_057', 'COST_MOD', _make_once_per_turn_civ_creature_discount(Civ.LIGHT | Civ.WATER | Civ.NATURE, 'venus_opt'), workstream=WS)
register_trigger_handler('dm25rp1_057', 'ON_ALLY_PLAY', _make_once_per_turn_civ_mark(Civ.LIGHT | Civ.WATER | Civ.NATURE, 'venus_opt'), workstream=WS)
register_spec_override('dm25rp1_060', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)
register_static_hook('dm25rp1_060', 'COST_MOD', _make_once_per_turn_civ_creature_discount(Civ.LIGHT | Civ.WATER | Civ.DARKNESS, 'merkuri_opt'), workstream=WS)
register_trigger_handler('dm25rp1_060', 'ON_ALLY_PLAY', _make_once_per_turn_civ_mark(Civ.LIGHT | Civ.WATER | Civ.DARKNESS, 'merkuri_opt'), workstream=WS)

def _on_play_arms_dealer(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    revealed: list[CardInstance] = []
    for _ in range(3):
        if owner.deck:
            revealed.append(owner.deck.pop(0))
    if not revealed:
        return True
    matching = [c for c in revealed if c.card_def.civs & (Civ.LIGHT | Civ.DARKNESS)]
    if not matching:
        for c in revealed:
            c.tapped = False
            owner.graveyard.append(c)
        engine._on_cards_put_to_grave(owner, revealed)
        return True
    names = '、'.join((c.name for c in matching))
    return _open_choice(engine, owner.player_id, 'W07_ARMS_DEALER', 'MODE', '～悪意の武器商人～', f'表向き3枚中の光/闇カード（{names}）をすべて手札に加えますか？（残りは墓地へ）', candidate_labels=[f'すべて手札に加える（{len(matching)}枚）', '加えない（3枚すべて墓地へ）'], allow_pass=False, ctx=ctx, pool=revealed)

def _ch_arms_dealer(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    take_all = int(act.get('index', 1)) == 0
    to_grave: list[CardInstance] = []
    for c in pc.pool:
        c.tapped = False
        if take_all and c.card_def.civs & (Civ.LIGHT | Civ.DARKNESS):
            me.hand.append(c)
        else:
            me.graveyard.append(c)
            to_grave.append(c)
    if to_grave:
        engine._on_cards_put_to_grave(me, to_grave)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp1_059', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_059', 'ON_PLAY', _on_play_arms_dealer, workstream=WS)
register_choice_handler('W07_ARMS_DEALER', _ch_arms_dealer)

def _on_play_hiou_memotta(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.memotta_linked_shield_uid is None and owner.shields:
        top_sh = owner.shields[-1]
        recent_logs = engine.state.event_log[-6:]
        expected = f'メモッタ効果: 山札上《{top_sh.name}》を表向きシールドとして追加'
        if top_sh.uid in owner.face_up_shield_uids and any((expected in lg for lg in recent_logs)):
            source_stack.memotta_linked_shield_uid = top_sh.uid
    return True

def _on_shield_leave_hiou_memotta(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    linked_uid = source_stack.memotta_linked_shield_uid
    if linked_uid is None:
        return True
    if any((sh.uid == linked_uid for sh in owner.shields)):
        return True
    source_stack.memotta_linked_shield_uid = None
    _bounce_stack(engine, owner, owner, source_stack, '秘王邪伏 メモッタ', is_targeted=False)
    return True
register_spec_override('dm26rp4_or001', lambda cd, sp: patch_spec(sp, blocker=True, untap_end_of_turn=True, memotta_copy_from_shield=True, actions=_clear_actions_for(sp, {'ON_SHIELD_LEAVE'})), workstream=WS)
register_trigger_handler('dm26rp4_or001', 'ON_PLAY', _on_play_hiou_memotta, workstream=WS)
register_trigger_handler('dm26rp4_or001', 'ON_SHIELD_LEAVE', _on_shield_leave_hiou_memotta, workstream=WS)

def _open_goldran_opp_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', remaining: int, picked_uids: list[int], ctx: dict[str, Any]) -> bool:
    rem_shields = [sh for sh in owner.shields if sh.uid not in picked_uids]
    if not rem_shields or remaining <= 0:
        return False
    masked_cands: list[CardInstance] = []
    labels: list[str] = []
    for i, sh in enumerate(rem_shields):
        if sh.uid in owner.face_up_shield_uids:
            masked_cands.append(sh)
            labels.append(f'相手の表向きシールド #{i + 1}: {sh.name}')
        else:
            masked_cands.append(CardInstance(uid=-(i + 1), card_def=CardDef(card_id='hidden_shield', numeric_id=0, name=f'裏向きシールド #{i + 1}', cost=0, civs=Civ.NONE, card_type=CardType.SPELL)))
            labels.append(f'相手のシールド #{i + 1}')
    return _open_choice(engine, opp.player_id, 'W07_GOLDRAN_OPP_PICK', 'CARD', '深淵天使 ゴルド＝ゴルドラン', f'相手のシールドから墓地に置くシールドを選んでください（残り{remaining}枚）', candidates=masked_cands, candidate_labels=labels, allow_pass=False, ctx=ctx, meta={'owner_pid': owner.player_id, 'remaining': remaining, 'picked_uids': picked_uids, 'candidate_uids': [sh.uid for sh in rem_shields]})

def _deploy_goldran_creatures(engine: 'BattleEngine', owner: 'PlayerZoneState', creature_uids: list[int], ctx: dict[str, Any]) -> bool:
    rem = list(creature_uids)
    while rem:
        uid = rem.pop(0)
        c = next((x for x in owner.graveyard if x.uid == uid), None)
        if c is None or not engine._can_player_play_creature(owner):
            continue
        if not _can_deploy_creature_card(engine, owner, c):
            continue
        owner.graveyard.remove(c)
        _, opened = _deploy_card_with_evo(engine, owner, c, from_zone='GRAVE', paid_mana=False, ctx=ctx, source_name='深淵天使 ゴルド＝ゴルドラン', on_complete_meta={'goldran_rem_uids': rem})
        if opened:
            return True
    return False

def _resolve_goldran_burn(engine: 'BattleEngine', owner: 'PlayerZoneState', picked_uids: list[int], ctx: dict[str, Any]) -> bool:
    to_grave: list[CardInstance] = []
    for uid in picked_uids:
        sh_idx = next((i for i, c in enumerate(owner.shields) if c.uid == uid), None)
        if sh_idx is not None:
            c = engine._pop_shield_card(owner, sh_idx, to_hand=False, allow_st=False)
            if c is not None:
                c.tapped = False
                owner.graveyard.append(c)
                to_grave.append(c)
    if to_grave:
        engine._on_cards_put_to_grave(owner, to_grave)
    creature_uids = [c.uid for c in to_grave if c.card_def.card_type == CardType.CREATURE]
    return _deploy_goldran_creatures(engine, owner, creature_uids, ctx)

def _on_play_goldran(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    pick_n = min(2, len(owner.shields))
    if pick_n <= 0:
        return True
    return _open_goldran_opp_pick(engine, owner, opp, pick_n, [], ctx)

def _ch_goldran_opp_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta['owner_pid'])]
    picked = list(pc.meta.get('picked_uids') or [])
    rem = int(pc.meta.get('remaining', 1)) - 1
    idx = int(act['index'])
    cand_uids = pc.meta.get('candidate_uids')
    uid = int(cand_uids[idx]) if cand_uids and idx < len(cand_uids) else pc.candidates[idx].uid
    picked.append(uid)
    if rem > 0 and _open_goldran_opp_pick(engine, owner, me, rem, picked, _ctx_from_pc(pc)):
        return True
    if not _resolve_goldran_burn(engine, owner, picked, _ctx_from_pc(pc)):
        engine._finish_effect_choice(pc)
    return True

def _on_turn_end_goldran(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W07_GOLDRAN_EOT', 'MODE', '深淵天使 ゴルド＝ゴルドラン', '山札の上から2枚をシールド化しますか？', candidate_labels=['2枚シールド化する', 'しない'], allow_pass=False, ctx=ctx)

def _ch_goldran_eot(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        _add_shield_from_deck(engine, me, 2)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_s002', lambda cd, sp: patch_spec(sp, breakers=2, cost_minus_per_distinct_grave_creature_cost=2, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_s002', 'ON_PLAY', _on_play_goldran, workstream=WS)
register_trigger_handler('dm26rp4_s002', 'ON_TURN_END', _on_turn_end_goldran, workstream=WS)
register_choice_handler('W07_GOLDRAN_OPP_PICK', _ch_goldran_opp_pick)
register_choice_handler('W07_GOLDRAN_EOT', _ch_goldran_eot)

def _on_play_or_atk_yonk(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W07_YONK_LOOK_OPT', 'MODE', '邪富 ヨンク＝ドラン', '山札の上から2枚を見ますか？（1枚をシールド化し、もう1枚を手札に加える）', candidate_labels=['2枚見る', '見ない'], allow_pass=False, ctx=ctx)

def _ch_yonk_look_opt(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) != 0 or not me.deck:
        engine._finish_effect_choice(pc)
        return True
    seen: list[CardInstance] = []
    for _ in range(2):
        if me.deck:
            seen.append(me.deck.pop(0))
    if len(seen) == 1:
        seen[0].tapped = False
        me.shields.append(seen[0])
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_YONK_PICK_SHIELD', 'CARD', '邪富 ヨンク＝ドラン', 'シールド化する1枚を選んでください（もう1枚は手札に加わる）', candidates=seen, candidate_labels=[c.name for c in seen], allow_pass=False, ctx=_ctx_from_pc(pc), pool=seen)
    return True

def _ch_yonk_pick_shield(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    sh_card = pc.candidates[idx]
    for c in pc.pool:
        c.tapped = False
        if c is sh_card:
            me.shields.append(c)
        else:
            me.hand.append(c)
    engine._finish_effect_choice(pc)
    return True

def _on_exec_st_yonk(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.is_sealed:
        return True
    caster_id = ctx.get('caster_id')
    if caster_id is not None and int(caster_id) != owner.player_id:
        return True
    exec_card: CardInstance | None = ctx.get('executed_card')
    if exec_card is None and ctx.get('spell_uid') is not None:
        suid = int(ctx['spell_uid'])
        exec_card = next((c for c in engine.state.resolving_zone if c.uid == suid), None)
        if exec_card is None:
            exec_card = _find_card_by_uid_in_player(owner, suid)
    if exec_card is None and ctx.get('played_stack_id') is not None:
        pst = _find_stack_by_id(owner, int(ctx['played_stack_id']))
        if pst is not None:
            exec_card = pst.top_card
    if exec_card is None or not get_compiled_spec(exec_card.card_def).shield_trigger:
        return True
    if engine.state.global_turn > source_stack.cannot_untap_until_global_turn:
        engine._set_stack_tapped(owner, source_stack, False)
    owner.cannot_leave_until[source_stack.instance_id] = max(owner.cannot_leave_until.get(source_stack.instance_id, 0), owner.turn_count + 1)
    engine.state.event_log.append('  -> 《邪富 ヨンク＝ドラン》: S・トリガー持ち実行により自身をアンタップ＆次自ターン開始まで離れない！')
    return True
register_spec_override('dm26rp4_002', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_002', 'ON_PLAY', _on_play_or_atk_yonk, workstream=WS)
register_trigger_handler('dm26rp4_002', 'ON_ATTACK', _on_play_or_atk_yonk, workstream=WS)
register_trigger_handler('dm26rp4_002', 'ON_CAST_SPELL', _on_exec_st_yonk, workstream=WS)
register_trigger_handler('dm26rp4_002', 'ON_ALLY_PLAY', _on_exec_st_yonk, workstream=WS)
register_choice_handler('W07_YONK_LOOK_OPT', _ch_yonk_look_opt)
register_choice_handler('W07_YONK_PICK_SHIELD', _ch_yonk_pick_shield)

def _on_turn_start_naruko(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    return _open_choice(engine, owner.player_id, 'W07_NARUKO_SAC', 'MODE', '邪具 ナルコ＝ナルコ', 'このクリーチャーを破壊しますか？（破壊したら山札上3枚を見て1枚盾・1枚手札・1枚墓地）', candidate_labels=['破壊する', '破壊しない'], allow_pass=False, ctx=ctx, meta={'self_iid': source_stack.instance_id})

def _ch_naruko_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) != 0:
        engine._finish_effect_choice(pc)
        return True
    self_st = _find_stack_by_id(me, pc.meta.get('self_iid'))
    if self_st is None:
        engine._finish_effect_choice(pc)
        return True
    engine._destroy_stack(me, self_st)
    if self_st in me.battle_zone or not me.deck:
        engine._finish_effect_choice(pc)
        return True
    seen: list[CardInstance] = []
    for _ in range(3):
        if me.deck:
            seen.append(me.deck.pop(0))
    if len(seen) == 1:
        seen[0].tapped = False
        me.shields.append(seen[0])
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_NARUKO_SHIELD', 'CARD', '邪具 ナルコ＝ナルコ', 'シールド化する1枚を選んでください', candidates=seen, candidate_labels=[c.name for c in seen], allow_pass=False, ctx=_ctx_from_pc(pc), pool=seen)
    return True

def _ch_naruko_shield(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    sh_card = pc.candidates[idx]
    rem = [c for c in pc.pool if c is not sh_card]
    sh_card.tapped = False
    me.shields.append(sh_card)
    if len(rem) == 1:
        rem[0].tapped = False
        me.hand.append(rem[0])
        engine._finish_effect_choice(pc)
        return True
    if not rem:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W07_NARUKO_HAND', 'CARD', '邪具 ナルコ＝ナルコ', '手札に加える1枚を選んでください（残りは墓地へ）', candidates=rem, candidate_labels=[c.name for c in rem], allow_pass=False, ctx=_ctx_from_pc(pc), pool=rem)
    return True

def _ch_naruko_hand(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    h_card = pc.candidates[idx]
    to_grave: list[CardInstance] = []
    for c in pc.pool:
        c.tapped = False
        if c is h_card:
            me.hand.append(c)
        else:
            me.graveyard.append(c)
            to_grave.append(c)
    if to_grave:
        engine._on_cards_put_to_grave(me, to_grave)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_028', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_028', 'ON_TURN_START', _on_turn_start_naruko, workstream=WS)
register_choice_handler('W07_NARUKO_SAC', _ch_naruko_sac)
register_choice_handler('W07_NARUKO_SHIELD', _ch_naruko_shield)
register_choice_handler('W07_NARUKO_HAND', _ch_naruko_hand)

def _on_turn_start_tansan(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    return _open_choice(engine, owner.player_id, 'W07_TANSAN_SAC', 'MODE', '邪蛙 タンサン＝ケローラ', 'このクリーチャーを破壊しますか？（破壊したらカードを3枚引く）', candidate_labels=['破壊して3枚引く', '破壊しない'], allow_pass=False, ctx=ctx, meta={'self_iid': source_stack.instance_id})

def _ch_tansan_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        self_st = _find_stack_by_id(me, pc.meta.get('self_iid'))
        if self_st is not None:
            engine._destroy_stack(me, self_st)
            if self_st not in me.battle_zone:
                engine._draw(me, 3)
                engine.state.event_log.append('  -> 《邪蛙 タンサン＝ケローラ》: 自身を破壊して3ドロー')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_031', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_031', 'ON_TURN_START', _on_turn_start_tansan, workstream=WS)
register_choice_handler('W07_TANSAN_SAC', _ch_tansan_sac)

def _can_attack_laura_arde(engine: 'BattleEngine', player: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    if s is not hook_stack:
        return None
    if s.entered_global_turn == engine.state.global_turn and s.instance_id in player.return_to_deck_bottom_eot_ids:
        _state_map(engine, '_w07_night_rush_player_only')[s.instance_id] = engine.state.global_turn
        s.player_only_attack_turn = player.turn_count
        return True
    return None
register_spec_override('dm26rp4_055', lambda cd, sp: patch_spec(sp, blocker=True, night_rush_cost=2, night_rush_civs=Civ.LIGHT | Civ.DARKNESS, can_attack_player_on_enter=False, actions=()), workstream=WS)
register_static_hook('dm26rp4_055', 'CAN_ATTACK', _can_attack_laura_arde, workstream=WS)
