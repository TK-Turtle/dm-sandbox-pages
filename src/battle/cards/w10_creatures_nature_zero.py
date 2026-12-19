from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice, canonical_card_id
from src.battle.cards.registry import mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W10_creatures_nature_zero'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_jokers(cd: CardDef) -> bool:
    return _is_race(cd, 'ジョーカーズ')

def _is_dragon(cd: CardDef) -> bool:
    return _is_race(cd, 'ドラゴン')

def _is_element_card(cd: CardDef) -> bool:
    return cd.card_type in _ELEMENT_TYPES

def _has_all_mana_all_civs(owner: 'PlayerZoneState') -> bool:
    for s in owner.battle_zone:
        if s.is_sealed:
            continue
        if get_compiled_spec(s.top_card.card_def).all_mana_all_civs:
            return True
    return False

def _mana_card_has_civ(owner: 'PlayerZoneState', card: CardInstance, civ: Civ) -> bool:
    if owner.is_mana_face_down(card):
        return False
    if _has_all_mana_all_civs(owner):
        return True
    return bool(card.card_def.civs & civ)

def _count_jokers_bz_and_mana(owner: 'PlayerZoneState') -> int:
    bz_cnt = sum((1 for s in owner.battle_zone if not s.is_sealed and _is_jokers(s.top_card.card_def)))
    mana_cnt = sum((1 for c in owner.mana_zone if not owner.is_mana_face_down(c) and _is_jokers(c.card_def)))
    return bz_cnt + mana_cnt

def _count_mana_card_types(owner: 'PlayerZoneState') -> int:
    types: set[CardType] = set()
    for c in owner.mana_zone:
        if owner.is_mana_face_down(c):
            continue
        types.add(c.card_def.card_type)
        if c.card_def.spell_side_text and c.card_def.spell_side_cost is not None:
            types.add(CardType.SPELL)
    return len(types)

def _targetable_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', *, max_cost: int | None=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if not _is_creature_stack(engine, opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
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

def _open_choice(engine: 'BattleEngine', decision_player_id: int, effect_id: str, choice_kind: str, source_card_name: str, prompt: str, *, candidates: list[CardInstance] | None=None, target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    c = ctx or {}
    ret_phase = c.get('return_phase') or st.phase
    if ret_phase == 'EFFECT_CHOICE':
        ret_phase = 'MAIN'
    ret_dp = c.get('return_decision_player')
    if ret_dp is None:
        ret_dp = st.decision_player
    cand_list = list(candidates or [])
    labels_list = list(candidate_labels or [])
    if not cand_list and labels_list:
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'w10_mode_opt_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    engine._open_effect_choice(PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=labels_list, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {})))
    return True

def _find_stack_by_id(player: 'PlayerZoneState', instance_id: int | None) -> ElementStack | None:
    if instance_id is None:
        return None
    return next((s for s in player.battle_zone if s.instance_id == instance_id), None)

def _is_pass_act(act: dict[str, Any]) -> bool:
    return act.get('kind') == 'PASS' or act.get('type') == 'PASS' or act.get('action') == 'PASS'

def _detach_cross_gears(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack) -> None:
    for g in owner.battle_zone:
        if g.is_cross_gear and g.crossed_to_id == stack.instance_id:
            g.crossed_to_id = None
            engine.state.event_log.append(f'  -> クロスギア(CR 303.5): 《{g.top_card.name}》は未クロス状態で場に残る')

def _should_open_replace_choice(engine: 'BattleEngine') -> bool:
    return engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER')

def _capture_active_leave_ctx(engine: 'BattleEngine') -> dict[str, Any]:
    raw = getattr(engine.state, '_w07_active_leave_ctx', None) or getattr(engine.state, '_active_leave_ctx', None)
    return dict(raw) if isinstance(raw, dict) else {'kind': 'DESTROY'}

def _reapply_w10_leave_after_pass(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, leave_ctx: dict[str, Any] | None) -> None:
    if target not in owner.battle_zone:
        return
    ctx = leave_ctx if isinstance(leave_ctx, dict) else {}
    kind = str(ctx.get('kind', 'DESTROY')).upper()
    if kind in ('BOUNCE', 'HAND'):
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        _detach_cross_gears(engine, owner, target)
        for c in target.all_cards():
            c.tapped = False
            owner.hand.append(c)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    elif kind == 'MANA':
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        _detach_cross_gears(engine, owner, target)
        for c in target.all_cards():
            c.tapped = False
            engine._put_to_mana(owner, c)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    elif kind in ('DECK', 'DECK_BOTTOM', 'DECK_TOP'):
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        _detach_cross_gears(engine, owner, target)
        to_top = bool(ctx.get('to_top', False)) or kind == 'DECK_TOP'
        for c in target.all_cards():
            c.tapped = False
            if to_top:
                owner.deck.insert(0, c)
            else:
                owner.deck.append(c)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    elif kind == 'SHIELD':
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        _detach_cross_gears(engine, owner, target)
        face_up = bool(ctx.get('face_up', False))
        for c in target.all_cards():
            c.tapped = False
            owner.shields.append(c)
            if face_up:
                owner.face_up_shield_uids.add(c.uid)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    else:
        engine._destroy_stack(owner, target)

def _resolve_mana_put_card(owner: 'PlayerZoneState', ctx: dict[str, Any]) -> CardInstance | None:
    mana_owner_id = ctx.get('mana_owner_id')
    if mana_owner_id is not None and int(mana_owner_id) != owner.player_id:
        return None
    placed: CardInstance | None = ctx.get('card')
    if placed is not None:
        return placed if placed in owner.mana_zone else None
    card_uid = ctx.get('card_uid')
    if card_uid is not None:
        uid_int = int(card_uid)
        return next((c for c in owner.mana_zone if c.uid == uid_int), None)
    return owner.mana_zone[-1] if owner.mana_zone else None

def _power_gachinko_judge(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', source_name: str) -> bool:
    my_revealed = bool(owner.deck)
    opp_revealed = bool(opp.deck)
    if my_revealed:
        my_c = owner.deck.pop(0)
        owner.deck.append(my_c)
        my_pw = int(my_c.card_def.power or 0) if my_c.card_def.card_type == CardType.CREATURE else 0
        my_lbl = f'《{my_c.name}》({my_pw})'
    else:
        my_pw = 0
        my_lbl = '(山札0枚:表向き不可)'
    if opp_revealed:
        opp_c = opp.deck.pop(0)
        opp.deck.append(opp_c)
        opp_pw = int(opp_c.card_def.power or 0) if opp_c.card_def.card_type == CardType.CREATURE else 0
        opp_lbl = f'《{opp_c.name}》({opp_pw})'
    else:
        opp_pw = 0
        opp_lbl = '(山札0枚:表向き不可)'
    won = my_revealed and (not opp_revealed or my_pw >= opp_pw)
    engine.state.event_log.append(f"  -> パワー・ガチンコ・ジャッジ({source_name}): {owner.name}{my_lbl} vs {opp.name}{opp_lbl} -> {('勝利' if won else '敗北')}")
    return won

def _ctx_from_pc(pc: PendingChoice) -> dict[str, Any]:
    return {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'allow_interactive': True}
_SANDAITEIO_LABELS = ['相手のクリーチャーを1体選び、持ち主のマナゾーンに置く', '自分の山札の上から1枚をマナゾーンに置く', 'クリーチャーを1体、自分のマナゾーンから手札に戻す']

def _sandaiteio_resolve_next(engine: 'BattleEngine', owner: 'PlayerZoneState', queue: list[int], source_name: str, ctx: dict[str, Any], pc_to_finish: PendingChoice | None=None) -> bool:
    opp = _opp(engine, owner)
    interactive = bool(ctx.get('allow_interactive', True))
    while queue:
        mode = queue.pop(0)
        if mode == 0:
            cands = _targetable_opp_creatures(engine, opp)
            if not cands:
                continue
            if interactive and len(cands) > 1:
                return _open_choice(engine, owner.player_id, 'W10_SANDAITEIO_OPP_TO_MANA', 'STACK', source_name, '持ち主のマナゾーンに置く相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx, meta={'queue': queue, 'source_name': source_name})
            tgt = max(cands, key=lambda s: engine._stack_effective_power(opp, s))
            engine._remove_specific_opp_element(owner, opp, tgt, 'mana', f'{source_name}効果', is_targeted=True)
        elif mode == 1:
            if owner.deck:
                top = owner.deck.pop(0)
                engine._put_to_mana(owner, top)
                engine.state.event_log.append(f'  -> {source_name}効果: 《{top.name}》をマナゾーンに置いた')
        elif mode == 2:
            mana_cr = [c for c in owner.mana_zone if not owner.is_mana_face_down(c) and c.card_def.card_type == CardType.CREATURE]
            if not mana_cr:
                continue
            if interactive and len(mana_cr) > 1:
                return _open_choice(engine, owner.player_id, 'W10_SANDAITEIO_MANA_CREATURE', 'CARD', source_name, '手札に戻すクリーチャーを自分のマナゾーンから1体選んでください', candidates=mana_cr, allow_pass=False, ctx=ctx, meta={'queue': queue, 'source_name': source_name})
            pick = max(mana_cr, key=lambda c: c.card_def.cost)
            owner.mana_zone.remove(pick)
            pick.tapped = False
            owner.hand.append(pick)
            engine.state.event_log.append(f'  -> {source_name}効果: マナの《{pick.name}》を手札に戻した')
    if pc_to_finish is not None:
        engine._finish_effect_choice(pc_to_finish)
    return True

def _sandaiteio_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = source_card.name if source_card else '闘帝合体 サンダイテイオー'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_SANDAITEIO_PICK_MODE', 'MODE', name, 'モードを選んでください（1/3回目・重複可）', candidate_labels=_SANDAITEIO_LABELS, allow_pass=False, ctx=ctx, meta={'chosen': [], 'source_name': name})
    opp = _opp(engine, owner)
    chosen: list[int] = []
    opp_cnt = len(_targetable_opp_creatures(engine, opp))
    for _ in range(min(3, opp_cnt)):
        chosen.append(0)
    while len(chosen) < 3:
        chosen.append(1)
    chosen.sort()
    return _sandaiteio_resolve_next(engine, owner, chosen, name, ctx)

def _sandaiteio_pick_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    chosen: list[int] = list(pc.meta.get('chosen', []))
    chosen.append(max(0, min(2, idx)))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    ctx = _ctx_from_pc(pc)
    if len(chosen) < 3:
        return _open_choice(engine, me.player_id, 'W10_SANDAITEIO_PICK_MODE', 'MODE', name, f'モードを選んでください（{len(chosen) + 1}/3回目・重複可）', candidate_labels=_SANDAITEIO_LABELS, allow_pass=False, ctx=ctx, meta={'chosen': chosen, 'source_name': name})
    chosen.sort()
    return _sandaiteio_resolve_next(engine, me, chosen, name, ctx, pc_to_finish=pc)

def _sandaiteio_opp_to_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if tgt is not None:
            engine._remove_specific_opp_element(me, opp, tgt, 'mana', f'{pc.source_card_name}効果', is_targeted=True)
    queue: list[int] = list(pc.meta.get('queue', []))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    return _sandaiteio_resolve_next(engine, me, queue, name, _ctx_from_pc(pc), pc_to_finish=pc)

def _sandaiteio_mana_creature_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        pick = pc.candidates[idx]
        if pick in me.mana_zone and (not me.is_mana_face_down(pick)) and (pick.card_def.card_type == CardType.CREATURE):
            me.mana_zone.remove(pick)
            pick.tapped = False
            me.hand.append(pick)
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: マナの《{pick.name}》を手札に戻した')
    queue: list[int] = list(pc.meta.get('queue', []))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    return _sandaiteio_resolve_next(engine, me, queue, name, _ctx_from_pc(pc), pc_to_finish=pc)

def _sandaiteio_cond_st(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool:
    return _count_jokers_bz_and_mana(owner) >= 7
register_spec_override('dm26rp3_s006', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=3, mode_count=0, mode_allow_repeat=False, modes=(), conditional_shield_trigger=True, actions=()), workstream=WS)
register_static_hook('dm26rp3_s006', 'CONDITIONAL_SHIELD_TRIGGER', _sandaiteio_cond_st, workstream=WS)
register_trigger_handler('dm26rp3_s006', 'ON_PLAY', _sandaiteio_on_play, workstream=WS)
register_choice_handler('W10_SANDAITEIO_PICK_MODE', _sandaiteio_pick_mode_choice)
register_choice_handler('W10_SANDAITEIO_OPP_TO_MANA', _sandaiteio_opp_to_mana_choice)
register_choice_handler('W10_SANDAITEIO_MANA_CREATURE', _sandaiteio_mana_creature_choice)

def _gekiatsu_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> tuple[int, Civ] | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if _is_jokers(card.card_def):
        min_civ_cost = bin(int(req_civs)).count('1') if req_civs != Civ.NONE else 0
        return (max(cost, min_civ_cost), Civ.NONE)
    return None

def _gekiatsu_on_shield_add(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    target_pid = ctx.get('target_player_id', ctx.get('shield_owner_id'))
    if target_pid is not None and int(target_pid) != 1 - owner.player_id:
        return True
    name = source_card.name if source_card else '激アツポンの助'
    if not owner.deck:
        return True
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_GEKIATSU_DRAW', 'MODE', name, '相手のシールドゾーンにカードが置かれました。カードを1枚引きますか？', candidate_labels=['カードを1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    return True

def _gekiatsu_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_012', lambda cd, sp: patch_spec(sp, guard_strike=True, cant_attack=True, cant_attack_players=True, all_mana_all_civs=False, actions=()), workstream=WS)
register_static_hook('dm26rp3_012', 'COST_MOD', _gekiatsu_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_012', 'ON_SHIELD_ADD', _gekiatsu_on_shield_add, workstream=WS)
register_choice_handler('W10_GEKIATSU_DRAW', _gekiatsu_draw_choice)

def _granted_sasageru2_map(engine: 'BattleEngine') -> dict[tuple[int, int], int]:
    m = getattr(engine.state, '_w10_granted_sasageru2', None)
    if m is None:
        m = {}
        setattr(engine.state, '_w10_granted_sasageru2', m)
    return m

def _sasageru2_available_stacks(engine: 'BattleEngine', player: 'PlayerZoneState') -> list[tuple[ElementStack, int]]:
    granted = _granted_sasageru2_map(engine)
    gturn = engine.state.global_turn
    out: list[tuple[ElementStack, int]] = []
    for s in player.battle_zone:
        if s.is_sealed:
            continue
        cid = canonical_card_id(s.top_card.card_id)
        val = 2 if cid in ('dm26rp3_020', 'dm26rp3_073') else 0
        if granted.get((player.player_id, s.instance_id)) == gturn:
            val += 2
        if val > 0:
            out.append((s, val))
    return out

def consume_sasageru_elements(engine: 'BattleEngine', player: 'PlayerZoneState', chosen_stacks: list[ElementStack]) -> int:
    total_reduction = 0
    avail = {s.instance_id: v for s, v in _sasageru2_available_stacks(engine, player)}
    for st_obj in list(chosen_stacks):
        val = avail.get(st_obj.instance_id, 0)
        if val <= 0 or st_obj not in player.battle_zone:
            continue
        engine._destroy_stack(player, st_obj, defer_triggers=True)
        total_reduction += val
    return total_reduction

def _w10_opt_cost_declined(engine: 'BattleEngine', *keys: str, ctx: dict[str, Any] | None=None) -> bool:
    for container in (getattr(engine, '_decline_opt_cost_ids', None), getattr(engine.state, '_decline_opt_cost_ids', None), ctx.get('decline_opt_cost_ids') if isinstance(ctx, dict) else None):
        if container:
            for k in keys:
                if k in container:
                    return True
    return False

def _w10_sasageru_declined(engine: 'BattleEngine', stack: ElementStack) -> bool:
    if getattr(engine.state, '_w10_sasageru_decline', False):
        return True
    if _w10_opt_cost_declined(engine, 'SASAGERU', canonical_card_id(stack.top_card.card_id)):
        return True
    active_uids = getattr(engine, '_active_sasageru_uids', None)
    if active_uids is not None:
        if stack.top_card.uid not in active_uids and stack.instance_id not in active_uids:
            return True
    return False

def _sasageru2_pending_map(engine: 'BattleEngine') -> dict[int, tuple[int, int]]:
    m = getattr(engine.state, '_w10_sasageru2_pending', None)
    if m is None:
        m = {}
        setattr(engine.state, '_w10_sasageru2_pending', m)
    return m

def _sasageru2_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if card.card_def.card_type != CardType.CREATURE:
        return None
    if not _is_race(card.card_def, 'ディスペクター'):
        return None
    if _w10_sasageru_declined(engine, hook_stack) or getattr(card, '_skip_sasageru_destroy', False) or 'SASAGERU' in (getattr(card, '_decline_opt_cost_ids', set()) or set()):
        return None
    reduction = 2
    granted = _granted_sasageru2_map(engine)
    gturn = engine.state.global_turn
    if granted.get((player.player_id, hook_stack.instance_id)) == gturn:
        reduction += 2
    first_sas = next((s for s in player.battle_zone if not s.is_sealed and canonical_card_id(s.top_card.card_id) in ('dm26rp3_020', 'dm26rp3_073')), None)
    if first_sas is hook_stack:
        for other in player.battle_zone:
            if other.is_sealed or canonical_card_id(other.top_card.card_id) in ('dm26rp3_020', 'dm26rp3_073'):
                continue
            if granted.get((player.player_id, other.instance_id)) == gturn:
                reduction += 2
    _sasageru2_pending_map(engine)[hook_stack.instance_id] = (gturn, card.uid)
    return max(1, cost - reduction)

def _sasageru2_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    played_id = ctx.get('played_stack_id')
    played_st = _find_stack_by_id(owner, played_id) if played_id is not None else None
    if played_st is None or played_st is source_stack:
        return True
    if not _is_race(played_st.top_card.card_def, 'ディスペクター'):
        return True
    pending = getattr(engine.state, '_w10_sasageru2_pending', None) or {}
    from_zone = ctx.get('from_zone')
    if _w10_sasageru_declined(engine, source_stack) or getattr(played_st, '_skip_sasageru_destroy', False) or 'SASAGERU' in (getattr(played_st, '_decline_opt_cost_ids', set()) or set()) or (ctx.get('is_summon') is False) or (ctx.get('paid_mana') is False) or (from_zone is not None and from_zone not in ('HAND', 'HAND_SUMMON', 'MANA_SUMMON', 'GRAVE_SUMMON', 'DDD', 'ST_SUMMON')):
        pending.pop(source_stack.instance_id, None)
        return True
    rec = pending.get(source_stack.instance_id)
    if rec and rec[0] == engine.state.global_turn and (rec[1] == played_st.top_card.uid):
        pending.pop(source_stack.instance_id, None)
        engine.state.event_log.append(f'  -> ササゲール2: 《{played_st.top_card.name}》召喚のため《{source_stack.top_card.name}》を破壊')
        engine._destroy_stack(owner, source_stack)
        granted = _granted_sasageru2_map(engine)
        gturn = engine.state.global_turn
        for other in list(owner.battle_zone):
            if other is played_st or other.is_sealed:
                continue
            if granted.get((owner.player_id, other.instance_id)) == gturn:
                granted.pop((owner.player_id, other.instance_id), None)
                engine._destroy_stack(owner, other)
    return True

def _kondama_on_mana_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    placed = _resolve_mana_put_card(owner, ctx)
    if placed is None or owner.is_mana_face_down(placed):
        return True
    if _is_race(placed.card_def, 'ディスタス') or _is_race(placed.card_def, 'ディスペクター'):
        placed.tapped = False
        engine.state.event_log.append(f'  -> 大地 コンダマ-2効果: マナの《{placed.name}》をアンタップした')
    return True

def _kondama_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if not s.is_sealed]
    if not cands:
        return True
    name = source_card.name if source_card else '大地 コンダマ-2'
    if ctx.get('allow_interactive', True) and len(cands) > 1:
        return _open_choice(engine, owner.player_id, 'W10_KONDAMA_SASAGERU', 'STACK', name, 'このターン「ササゲール2」を与える自分のエレメントを1つ選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
    tgt = cands[0]
    _granted_sasageru2_map(engine)[owner.player_id, tgt.instance_id] = engine.state.global_turn
    engine.state.event_log.append(f'  -> {name}効果: 《{tgt.top_card.name}》にこのターン「ササゲール2」を付与')
    return True

def _kondama_sasageru_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack_by_id(me, pc.target_instance_ids[idx])
        if tgt is not None:
            _granted_sasageru2_map(engine)[me.player_id, tgt.instance_id] = engine.state.global_turn
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{tgt.top_card.name}》にこのターン「ササゲール2」を付与')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_020', lambda cd, sp: patch_spec(sp, guard_strike=True, sasageru=0, actions=()), workstream=WS)
register_static_hook('dm26rp3_020', 'COST_MOD', _sasageru2_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_020', 'ON_ALLY_PLAY', _sasageru2_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_020', 'ON_MANA_PUT', _kondama_on_mana_put, workstream=WS)
register_trigger_handler('dm26rp3_020', 'ON_TURN_START', _kondama_on_turn_start, workstream=WS)
register_choice_handler('W10_KONDAMA_SASAGERU', _kondama_sasageru_choice)

def _execute_j_change(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack, pick: CardInstance, source_name: str) -> bool:
    if source_stack not in owner.battle_zone or pick not in owner.mana_zone:
        return False
    can_swap, block_reason = engine._can_execute_swap(owner, source_stack, pick, from_zone='MANA', leave_dest='MANA', is_summon=False, paid_mana=False)
    if not can_swap:
        engine.state.event_log.append(f'  -> Jチェンジ({source_name})不発(CR 701.26b): 《{pick.name}》（{block_reason}により入れ替え失敗）')
        return False
    was_attacker = engine.state.pending_attacker_id == source_stack.instance_id
    owner.mana_zone.remove(pick)
    engine._restore_copied_card(source_stack)
    owner.battle_zone.remove(source_stack)
    owner.cannot_leave_until.pop(source_stack.instance_id, None)
    _detach_cross_gears(engine, owner, source_stack)
    for c in source_stack.all_cards():
        c.tapped = False
        engine._put_to_mana(owner, c)
    pick.tapped = True
    engine.state.event_log.append(f'  -> Jチェンジ({source_name}): マナの《{pick.name}》と入れ替え')
    new_stack, opened_neo = engine._deploy_creature_with_neo_choice(owner, pick, from_zone='MANA', tapped=True, log_prefix=f'Jチェンジ({source_name})')
    if was_attacker and new_stack is not None:
        engine.state.pending_attacker_id = new_stack.instance_id
    return opened_neo

def _make_j_change_on_attack(max_cost: int):

    def _on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if source_stack is None or source_stack not in owner.battle_zone:
            return True
        cands = [c for c in owner.mana_zone if not owner.is_mana_face_down(c) and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= max_cost) and _is_jokers(c.card_def)]
        if not cands:
            return True
        name = source_card.name if source_card else f'Jチェンジ{max_cost}'
        if ctx.get('allow_interactive', True):
            return _open_choice(engine, owner.player_id, 'W10_J_CHANGE', 'CARD', name, f'Jチェンジ{max_cost}: 入れ替えるマナゾーンのコスト{max_cost}以下のジョーカーズ・クリーチャーを選んでください（任意）', candidates=cands, allow_pass=True, pass_label='入れ替えない', ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'source_name': name})
        pick = max(cands, key=lambda c: c.card_def.cost)
        _execute_j_change(engine, owner, source_stack, pick, name)
        return True
    return _on_attack

def _j_change_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    opened_neo = False
    if not _is_pass_act(act):
        idx = int(act.get('index', -1))
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if src is not None and 0 <= idx < len(pc.candidates):
            opened_neo = _execute_j_change(engine, me, src, pc.candidates[idx], str(pc.meta.get('source_name', pc.source_card_name)))
    if not opened_neo:
        engine._finish_effect_choice(pc)
    return True
register_choice_handler('W10_J_CHANGE', _j_change_choice)

def _qji_on_destroy_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is not hook_stack or stack not in owner.battle_zone:
        return False
    engine._restore_copied_card(stack)
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    _detach_cross_gears(engine, owner, stack)
    for c in stack.all_cards():
        c.tapped = False
        engine._put_to_mana(owner, c)
    engine.state.event_log.append(f'  -> Q字工事置換: 破壊のかわりに《{stack.top_card.name}》をマナゾーンに置いた')
    return True
register_spec_override('dm26rp3_047', lambda cd, sp: patch_spec(sp, guardman=False, super_guardman=True, j_change=6, leave_replacement_dest='', actions=()), workstream=WS)
register_replacement_hook('dm26rp3_047', 'ON_DESTROY', _qji_on_destroy_replace, workstream=WS)
register_trigger_handler('dm26rp3_047', 'ON_ATTACK', _make_j_change_on_attack(6), workstream=WS)

def _watan_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return True
    name = source_card.name if source_card else '大地 ワタン-2'
    if ctx.get('allow_interactive', True) and len(cands) > 1:
        return _open_choice(engine, owner.player_id, 'W10_WATAN_GRANT_MF', 'STACK', name, 'このターン「マッハファイター」を与える自分のクリーチャーを1体選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
    tgt = cands[0]
    tgt.granted_mf_until_turn = max(tgt.granted_mf_until_turn, engine.state.global_turn)
    engine.state.event_log.append(f'  -> {name}効果: 《{tgt.top_card.name}》にマッハファイターを付与')
    return True

def _watan_grant_mf_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack_by_id(me, pc.target_instance_ids[idx])
        if tgt is not None:
            tgt.granted_mf_until_turn = max(tgt.granted_mf_until_turn, engine.state.global_turn)
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{tgt.top_card.name}》にマッハファイターを付与')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp3_073', lambda cd, sp: patch_spec(sp, mach_fighter=True, sasageru=0, actions=()), workstream=WS)
register_static_hook('dm26rp3_073', 'COST_MOD', _sasageru2_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_073', 'ON_ALLY_PLAY', _sasageru2_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_073', 'ON_DESTROY', _watan_on_leave, workstream=WS)
register_trigger_handler('dm26rp3_073', 'ON_LEAVE', _watan_on_leave, workstream=WS)
register_choice_handler('W10_WATAN_GRANT_MF', _watan_grant_mf_choice)

def _hottareman_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    if hook_stack is None or player is not hook_owner or s is not hook_stack:
        return None
    if _count_jokers_bz_and_mana(player) < 5:
        return False
    return None
register_spec_override('dm26rp3_074', lambda cd, sp: patch_spec(sp, cant_attack=False, cant_attack_players=False, j_change=4, actions=()), workstream=WS)
register_static_hook('dm26rp3_074', 'CAN_ATTACK', _hottareman_can_attack, workstream=WS)
register_trigger_handler('dm26rp3_074', 'ON_ATTACK', _make_j_change_on_attack(4), workstream=WS)

def _zoro_delayed_store(engine: 'BattleEngine') -> dict[int, list[CardInstance]]:
    store = getattr(engine.state, '_w10_zoro_delayed', None)
    if store is None:
        store = {0: [], 1: []}
        setattr(engine.state, '_w10_zoro_delayed', store)
    return store

def _zoro_eternal_omega_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is not hook_stack or stack not in owner.battle_zone:
        return False
    engine._restore_copied_card(stack)
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    _detach_cross_gears(engine, owner, stack)
    for c in stack.all_cards():
        c.tapped = False
        owner.hand.append(c)
    engine.state.event_log.append(f'  -> エターナル・Ω: 《{stack.top_card.name}》は離れるかわりに手札に戻った')
    return True

def _zoro_replace_opp_enter(engine: 'BattleEngine', opp: 'PlayerZoneState', card: CardInstance, hook_stack: ElementStack | None, *, from_zone: str='HAND') -> bool:
    if hook_stack is None:
        return False
    hook_owner_id = 1 - opp.player_id
    if engine.state.turn_player != opp.player_id:
        return False
    if card.card_def.card_type != CardType.CREATURE or from_zone == 'HYPERSPATIAL':
        return False
    card.tapped = False
    _zoro_delayed_store(engine)[opp.player_id].append(card)
    engine.state.event_log.append(f'  -> ゾロ・ア・スタート置換: {opp.name}の《{card.name}》は出るかわりに超次元ゾーンへ（次のターン開始時に出る）')
    return True

def _zoro_release_delayed_on_opp_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    delayed = _zoro_delayed_store(engine)[opp.player_id]
    if not delayed:
        return True
    to_deploy = list(delayed)
    delayed.clear()
    for idx_d, c in enumerate(to_deploy):
        _, opened_neo = engine._deploy_creature_with_neo_choice(opp, c, from_zone='HYPERSPATIAL', log_prefix='ゾロ・ア・スタート遅延着地')
        if opened_neo and idx_d + 1 < len(to_deploy):
            delayed.extend(to_deploy[idx_d + 1:])
            if source_card is not None:
                engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_OPP_TURN_START', source_card=source_card, source_stack_id=source_stack.instance_id if source_stack is not None else None)
            break
    return True
register_spec_override('dm26rp2_s001', lambda cd, sp: patch_spec(sp, world_breaker=True, breakers=5, has_rev_change=True, rev_change_civs=Civ.NONE, rev_change_min_power=12000, eternal_omega=True, actions=()), workstream=WS)
register_replacement_hook('dm26rp2_s001', 'ON_DESTROY', _zoro_eternal_omega_destroy, workstream=WS)
register_replacement_hook('dm26rp2_s001', 'ON_LEAVE_REPLACE', _zoro_eternal_omega_destroy, workstream=WS)
register_replacement_hook('dm26rp2_s001', 'ON_OPP_ENTER', _zoro_replace_opp_enter, workstream=WS)
register_trigger_handler('dm26rp2_s001', 'ON_OPP_TURN_START', _zoro_release_delayed_on_opp_turn_start, workstream=WS)

def _onimaru_v_start_opp_sacs(engine: 'BattleEngine', owner: 'PlayerZoneState', wins: int, source_name: str, ctx: dict[str, Any], pc_to_finish: PendingChoice | None=None) -> bool:
    opp = _opp(engine, owner)
    interactive = bool(ctx.get('allow_interactive', True))
    remaining = wins
    while remaining > 0:
        opp_cr = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
        opp_sh = list(opp.shields)
        if not opp_cr and (not opp_sh):
            break
        if interactive:
            cands: list[CardInstance] = []
            labels: list[str] = []
            kinds: list[tuple[str, int]] = []
            for s in opp_cr:
                cands.append(s.top_card)
                labels.append(f'[クリーチャー] 《{s.top_card.name}》')
                kinds.append(('CREATURE', s.instance_id))
            for sh_idx, sh in enumerate(opp_sh):
                cands.append(sh)
                lbl = f'[シールド{sh_idx + 1}] 表向き《{sh.name}》' if sh.uid in opp.face_up_shield_uids else f'[シールド{sh_idx + 1}] 裏向き'
                labels.append(lbl)
                kinds.append(('SHIELD', sh.uid))
            return _open_choice(engine, opp.player_id, 'W10_ONIMARU_V_OPP_SAC', 'CARD', source_name, f'持ち主のマナゾーンに置く自身のクリーチャーまたはシールドを1つ選んでください（残り{remaining}回）', candidates=cands, candidate_labels=labels, allow_pass=False, ctx=ctx, meta={'remaining': remaining, 'kinds': kinds, 'owner_id': owner.player_id, 'source_name': source_name})
        if opp_cr:
            sac = min(opp_cr, key=lambda s: engine._stack_effective_power(opp, s))
            engine._remove_specific_opp_element(owner, opp, sac, 'mana', f'{source_name}効果', is_targeted=False)
        elif opp_sh:
            sh = engine._pop_shield_card(opp, 0, to_hand=False, allow_st=False)
            if sh is not None:
                engine._put_to_mana(opp, sh)
                engine.state.event_log.append(f'  -> {source_name}効果: {opp.name}はシールド1枚をマナゾーンに置いた')
        remaining -= 1
    if pc_to_finish is not None:
        engine._finish_effect_choice(pc_to_finish)
    return True

def _onimaru_v_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    name = source_card.name if source_card else '勝利宣言 鬼丸「V」'
    if not owner.deck and (not opp.deck):
        return True
    interactive = bool(ctx.get('allow_interactive', True))
    if interactive:
        won = _power_gachinko_judge(engine, owner, opp, name)
        if not won:
            return True
        if owner.deck or opp.deck:
            return _open_choice(engine, owner.player_id, 'W10_ONIMARU_V_CONTINUE', 'MODE', name, 'パワー・ガチンコ・ジャッジに勝利しました（現在1勝）。続けますか？', candidate_labels=['続ける（もう一度パワー・ガチンコ・ジャッジ）', '中止して1回効果を使う'], allow_pass=False, ctx=ctx, meta={'wins': 1, 'source_name': name})
        return _onimaru_v_start_opp_sacs(engine, owner, 1, name, ctx)
    wins = 0
    cap = max(1, min(10, len(opp.battle_zone) + len(opp.shields)))
    while wins < cap and owner.deck and opp.deck:
        if _power_gachinko_judge(engine, owner, opp, name):
            wins += 1
        else:
            break
    if wins > 0:
        return _onimaru_v_start_opp_sacs(engine, owner, wins, name, ctx)
    return True

def _onimaru_v_continue_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 1))
    wins = int(pc.meta.get('wins', 0))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    ctx = _ctx_from_pc(pc)
    if idx == 0 and (me.deck or opp.deck):
        if _power_gachinko_judge(engine, me, opp, name):
            wins += 1
            if me.deck or opp.deck:
                return _open_choice(engine, me.player_id, 'W10_ONIMARU_V_CONTINUE', 'MODE', name, f'パワー・ガチンコ・ジャッジに勝利しました（現在{wins}勝）。続けますか？', candidate_labels=['続ける（もう一度パワー・ガチンコ・ジャッジ）', f'中止して{wins}回効果を使う'], allow_pass=False, ctx=ctx, meta={'wins': wins, 'source_name': name})
    return _onimaru_v_start_opp_sacs(engine, me, wins, name, ctx, pc_to_finish=pc)

def _onimaru_v_opp_sac_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    kinds: list[tuple[str, int]] = list(pc.meta.get('kinds', []))
    remaining = int(pc.meta.get('remaining', 1))
    orig_owner_id = int(pc.meta.get('owner_id', 1 - me.player_id))
    orig_owner = engine.state.players[orig_owner_id]
    name = str(pc.meta.get('source_name', pc.source_card_name))
    if 0 <= idx < len(kinds):
        kind, ident = kinds[idx]
        if kind == 'CREATURE':
            st_obj = _find_stack_by_id(me, ident)
            if st_obj is not None:
                engine._remove_specific_opp_element(orig_owner, me, st_obj, 'mana', f'{name}効果', is_targeted=False)
        elif kind == 'SHIELD':
            sh_i = next((i for i, sc in enumerate(me.shields) if sc.uid == ident), None)
            if sh_i is not None:
                sh = engine._pop_shield_card(me, sh_i, to_hand=False, allow_st=False)
                if sh is not None:
                    engine._put_to_mana(me, sh)
                    engine.state.event_log.append(f'  -> {name}効果: {me.name}はシールド1枚をマナゾーンに置いた')
    remaining -= 1
    if remaining > 0:
        return _onimaru_v_start_opp_sacs(engine, orig_owner, remaining, name, _ctx_from_pc(pc), pc_to_finish=pc)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_009', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=2, battle_power_bonus=5000, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_009', 'ON_ATTACK_END', _onimaru_v_on_attack_end, workstream=WS)
register_choice_handler('W10_ONIMARU_V_CONTINUE', _onimaru_v_continue_choice)
register_choice_handler('W10_ONIMARU_V_OPP_SAC', _onimaru_v_opp_sac_choice)

def _gachi_deadman_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not owner.deck and (not opp.deck):
        return True
    name = source_card.name if source_card else '虹暴の面 ガチ=ザ＝デッドマン'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_GACHI_DEADMAN_GJ', 'MODE', name, '自分のターンのはじめに、相手とパワー・ガチンコ・ジャッジしますか？（勝ったら1マナブースト）', candidate_labels=['パワー・ガチンコ・ジャッジする', 'しない'], allow_pass=False, ctx=ctx)
    if _power_gachinko_judge(engine, owner, opp, name) and owner.deck:
        top = owner.deck.pop(0)
        engine._put_to_mana(owner, top)
        engine.state.event_log.append(f'  -> {name}効果: 《{top.name}》をマナゾーンに置いた')
    return True

def _gachi_deadman_gj_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0 and (me.deck or opp.deck):
        if _power_gachinko_judge(engine, me, opp, pc.source_card_name) and me.deck:
            top = me.deck.pop(0)
            engine._put_to_mana(me, top)
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{top.name}》をマナゾーンに置いた')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_020', lambda cd, sp: patch_spec(sp, all_mana_all_civs=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_020', 'ON_TURN_START', _gachi_deadman_on_turn_start, workstream=WS)
register_choice_handler('W10_GACHI_DEADMAN_GJ', _gachi_deadman_gj_choice)

def _may_enter_tapped_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.tapped:
        return True
    if getattr(source_stack, '_may_enter_tapped_handled', False):
        return True
    name = source_card.name if source_card else source_stack.top_card.name
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_MAY_ENTER_TAPPED', 'MODE', name, f'《{name}》をタップして出しますか？', candidate_labels=['タップして出す', 'アンタップのまま出す'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    if engine.state.turn_player != owner.player_id:
        source_stack.tapped = True
        engine.state.event_log.append(f'  -> {name}効果: タップして場に出た')
    return True

def _may_enter_tapped_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if src is not None:
            src.tapped = True
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: タップして場に出た')
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W10_MAY_ENTER_TAPPED', _may_enter_tapped_choice)

def _has_nature_mana_arms_3(owner: 'PlayerZoneState') -> bool:
    return sum((1 for c in owner.mana_zone if _mana_card_has_civ(owner, c, Civ.NATURE))) >= 3

def _awaza_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int:
    if hook_stack is None or owner is not hook_owner or s is not hook_stack:
        return 0
    return 4000 if _has_nature_mana_arms_3(owner) else 0

def _awaza_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack, base: int, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or owner is not hook_owner or s is not hook_stack:
        return None
    if _has_nature_mana_arms_3(owner):
        return max(base, 2)
    return max(base, 1)
register_spec_override('dm26rp2_044', lambda cd, sp: patch_spec(sp, shield_trigger=True, breakers=1, must_be_attacked=True, may_enter_tapped=True, mana_arms_threshold=0, mana_arms_civ=Civ.NONE, actions=()), workstream=WS)
register_static_hook('dm26rp2_044', 'POWER_MOD', _awaza_power_mod, workstream=WS)
register_static_hook('dm26rp2_044', 'BREAKERS_MOD', _awaza_breakers_mod, workstream=WS)
register_trigger_handler('dm26rp2_044', 'ON_PLAY', _may_enter_tapped_on_play, workstream=WS)

def _paras_piero_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    name = source_card.name if source_card else '鎧亜寄生パラス・ピエロ'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_PARAS_PIERO_BOOST', 'MODE', name, '攻撃時効果: 山札の上から1枚をマナゾーンに置きますか？', candidate_labels=['マナゾーンに置く', '置かない'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack is not None else None})
    top = owner.deck.pop(0)
    engine._put_to_mana(owner, top)
    engine.state.event_log.append(f'  -> {name}効果: 《{top.name}》をマナゾーンに置いた')
    if source_stack is not None:
        engine.state.pending_triggers = [t for t in engine.state.pending_triggers if not (t.trigger_type == 'ON_MANA_PUT' and t.owner_id == owner.player_id and (t.source_stack_id == source_stack.instance_id) and (t.payload.get('card_uid') == top.uid))]
    if _mana_card_has_civ(owner, top, Civ.WATER) and owner.deck:
        engine._draw(owner, 1)
        engine.state.event_log.append(f'  -> スペース・チャージ水({name}): カードを1枚引いた')
    return True

def _paras_piero_boost_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0 and me.deck:
        top = me.deck.pop(0)
        engine._put_to_mana(me, top)
        engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{top.name}》をマナゾーンに置いた')
        src_sid = pc.meta.get('source_stack_id')
        if src_sid is not None:
            engine.state.pending_triggers = [t for t in engine.state.pending_triggers if not (t.trigger_type == 'ON_MANA_PUT' and t.owner_id == me.player_id and (t.source_stack_id == src_sid) and (t.payload.get('card_uid') == top.uid))]
        if _mana_card_has_civ(me, top, Civ.WATER) and me.deck:
            return _open_choice(engine, me.player_id, 'W10_PARAS_PIERO_SC_WATER', 'MODE', pc.source_card_name, 'スペース・チャージ水: カードを1枚引きますか？', candidate_labels=['カードを1枚引く', '引かない'], allow_pass=False, ctx=_ctx_from_pc(pc))
    engine._finish_effect_choice(pc)
    return True

def _paras_piero_on_mana_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    placed = _resolve_mana_put_card(owner, ctx)
    if placed is None or not _mana_card_has_civ(owner, placed, Civ.WATER) or (not owner.deck):
        return True
    name = source_card.name if source_card else '鎧亜寄生パラス・ピエロ'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_PARAS_PIERO_SC_WATER', 'MODE', name, 'スペース・チャージ水: カードを1枚引きますか？', candidate_labels=['カードを1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    engine.state.event_log.append(f'  -> スペース・チャージ水({name}): カードを1枚引いた')
    return True

def _paras_piero_sc_water_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0 and me.deck:
        engine._draw(me, 1)
        engine.state.event_log.append(f'  -> スペース・チャージ水({pc.source_card_name}): カードを1枚引いた')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_045', lambda cd, sp: patch_spec(sp, space_charge_civs=Civ.WATER, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_045', 'ON_ATTACK', _paras_piero_on_attack, workstream=WS)
register_trigger_handler('dm26rp2_045', 'ON_MANA_PUT', _paras_piero_on_mana_put, workstream=WS)
register_choice_handler('W10_PARAS_PIERO_BOOST', _paras_piero_boost_choice)
register_choice_handler('W10_PARAS_PIERO_SC_WATER', _paras_piero_sc_water_choice)

def _erikatchu_on_opp_non_hand_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    opp = _opp(engine, owner)
    target: ElementStack | None = ctx.get('entered_stack')
    if target is None:
        entered_sid = ctx.get('entered_stack_id')
        if entered_sid is not None:
            target = _find_stack_by_id(opp, int(entered_sid))
        else:
            opp_cr = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
            target = opp_cr[-1] if opp_cr else None
    if target is None or target not in opp.battle_zone or (not _is_creature_stack(engine, opp, target)):
        return True
    name = source_card.name if source_card else '雪精 エリカッチュ。'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_ERIKATCHU_BATTLE', 'MODE', name, f'手札以外から出た相手の《{target.top_card.name}》とバトルさせますか？', candidate_labels=[f'《{target.top_card.name}》とバトルさせる', 'バトルしない'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'target_stack_id': target.instance_id})
    if engine._battle_power_for(owner, source_stack) >= engine._battle_power_for(opp, target):
        engine._resolve_creature_battle(owner, source_stack, opp, target, defer_drain=True)
    return True

def _erikatchu_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        tgt = _find_stack_by_id(opp, pc.meta.get('target_stack_id'))
        if src is not None and tgt is not None:
            engine._resolve_creature_battle(me, src, opp, tgt, defer_drain=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp2_046', lambda cd, sp: patch_spec(sp, guardman=False, super_guardman=True, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_046', 'ON_OPP_NON_HAND_PLAY', _erikatchu_on_opp_non_hand_play, workstream=WS)
register_choice_handler('W10_ERIKATCHU_BATTLE', _erikatchu_battle_choice)

def _hamukatsu_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    name = source_card.name if source_card else '風の1号 ハムカツマン逆'
    revealed = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    eligible = [c for c in revealed if c.card_def.card_type == CardType.CREATURE and int(c.card_def.power or 0) >= 6000]
    if not eligible:
        engine.state.event_log.append(f'  -> {name}効果: パワー6000以上のクリーチャーなし（山札の下へ）')
        return _hamukatsu_put_bottom_with_order(engine, owner, revealed, name, ctx)
    if ctx.get('allow_interactive', True) and len(eligible) > 1:
        return _open_choice(engine, owner.player_id, 'W10_HAMUKATSU_PICK', 'CARD', name, '手札に加えるパワー6000以上のクリーチャーを1体選んでください', candidates=eligible, pool=revealed, allow_pass=False, ctx=ctx)
    pick = max(eligible, key=lambda c: int(c.card_def.power or 0))
    pick.tapped = False
    owner.hand.append(pick)
    rem = [r for r in revealed if r is not pick]
    engine.state.event_log.append(f'  -> {name}効果: 《{pick.name}》を手札に加えた')
    return _hamukatsu_put_bottom_with_order(engine, owner, rem, name, ctx)

def _hamukatsu_put_bottom_with_order(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining: list[CardInstance], source_name: str, ctx: dict[str, Any], pc_to_finish: PendingChoice | None=None) -> bool:
    if len(remaining) > 1 and ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_HAMUKATSU_BOTTOM_ORDER', 'CARD', source_name, f'山札の下に置くカードの順序を選んでください（残り{len(remaining)}枚・選んだ順に下へ）', candidates=list(remaining), pool=list(remaining), allow_pass=False, ctx=ctx, meta={'source_name': source_name})
    for r in remaining:
        owner.deck.append(r)
    if pc_to_finish is not None:
        engine._finish_effect_choice(pc_to_finish)
    return True

def _hamukatsu_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    pick = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else pc.candidates[0]
    pick.tapped = False
    me.hand.append(pick)
    rem = [r for r in pc.pool if r is not pick]
    engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{pick.name}》を手札に加えた')
    return _hamukatsu_put_bottom_with_order(engine, me, rem, pc.source_card_name, _ctx_from_pc(pc), pc_to_finish=pc)

def _hamukatsu_bottom_order_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    cands = list(pc.candidates)
    pick = cands[idx] if 0 <= idx < len(cands) else cands[0]
    me.deck.append(pick)
    rem = [r for r in cands if r is not pick]
    name = str(pc.meta.get('source_name', pc.source_card_name))
    return _hamukatsu_put_bottom_with_order(engine, me, rem, name, _ctx_from_pc(pc), pc_to_finish=pc)
register_spec_override('dm26rp2_074', lambda cd, sp: patch_spec(sp, mach_fighter=True, has_rev_change=True, rev_change_civs=Civ.NATURE, actions=()), workstream=WS)
register_trigger_handler('dm26rp2_074', 'ON_PLAY', _hamukatsu_on_play, workstream=WS)
register_choice_handler('W10_HAMUKATSU_PICK', _hamukatsu_pick_choice)
register_choice_handler('W10_HAMUKATSU_BOTTOM_ORDER', _hamukatsu_bottom_order_choice)

def _inca_shield_go_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard:
        return True
    owner.graveyard.remove(source_card)
    source_card.tapped = False
    owner.shields.append(source_card)
    owner.face_up_shield_uids.add(source_card.uid)
    fu_set = getattr(engine.state, '_w10_inca_face_up_uids', None)
    if fu_set is None:
        fu_set = set()
        setattr(engine.state, '_w10_inca_face_up_uids', fu_set)
    fu_set.add(source_card.uid)
    engine.state.event_log.append(f'  -> シールド・ゴー({source_card.name}): 墓地から表向きでシールドゾーンに置いた')
    return True
register_spec_override('dm26rp2_075', lambda cd, sp: patch_spec(sp, must_be_attacked=True, may_enter_tapped=True, shield_go=False, actions=()), workstream=WS)

def _inca_on_shield_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    card: CardInstance | None = ctx.get('card') or source_card
    if card is None:
        return True
    was_face_up = bool(ctx.get('was_face_up', False) or ctx.get('face_up', False))
    if not was_face_up and card.uid not in getattr(engine.state, '_w10_inca_face_up_uids', set()):
        return True
    getattr(engine.state, '_w10_inca_face_up_uids', set()).discard(card.uid)
    for zone in (owner.hand, owner.mana_zone, owner.deck):
        if card in zone:
            zone.remove(card)
            owner.face_down_mana_uids.discard(card.uid)
            card.tapped = False
            owner.graveyard.append(card)
            engine._on_cards_put_to_grave(owner, [card])
            engine.state.event_log.append(f'  -> シールド・ゴー({card.name}): 表向きでシールドを離れるかわりに墓地に置いた')
            break
    return True
register_trigger_handler('dm26rp2_075', 'ON_PLAY', _may_enter_tapped_on_play, workstream=WS)
register_trigger_handler('dm26rp2_075', 'ON_DESTROY', _inca_shield_go_on_destroy, workstream=WS)
register_trigger_handler('dm26rp2_075', 'ON_SHIELD_LEAVE', _inca_on_shield_leave, workstream=WS)

def _million_vegeta_leave_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or hook_stack not in owner.battle_zone or hook_stack.is_sealed:
        return False
    if not _is_creature_stack(engine, owner, stack):
        return False
    if len(owner.mana_zone) < 3:
        return False
    if getattr(engine.state, '_w10_million_vegeta_decline', False):
        return False
    declined_ids: set[int] = getattr(engine.state, '_w10_mv_declined_stack_ids', set())
    if stack.instance_id in declined_ids:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, owner.player_id, 'W10_MILLION_VEGETA_REPLACE', 'CARD', hook_stack.top_card.name, f'暴龍のT ミリオンベジータ置換: 《{stack.top_card.name}》を守るため墓地に置くマナを選んでください（1/3枚目・任意）', candidates=list(owner.mana_zone), allow_pass=True, pass_label='置換しない（離れさせる）', meta={'target_stack_id': stack.instance_id, 'picked_uids': [], 'remaining': 3, 'leave_ctx': _capture_active_leave_ctx(engine)})
        return True
    ordered = sorted(owner.mana_zone, key=lambda c: (not c.tapped, c.card_def.cost))
    to_drop = ordered[:3]
    for mc in to_drop:
        owner.mana_zone.remove(mc)
        owner.face_down_mana_uids.discard(mc.uid)
        mc.tapped = False
        owner.graveyard.append(mc)
    engine._on_cards_put_to_grave(owner, to_drop)
    engine.state.event_log.append(f'  -> 暴龍のT ミリオンベジータ置換: マナ3枚を墓地に置き《{stack.top_card.name}》は場にとどまる')
    return True

def _million_vegeta_replace_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tgt_id = pc.meta.get('target_stack_id')
    picked_uids: list[int] = list(pc.meta.get('picked_uids', []))
    rem = int(pc.meta.get('remaining', 3))
    if _is_pass_act(act):
        tgt = _find_stack_by_id(me, tgt_id)
        if tgt is not None:
            declined = getattr(engine.state, '_w10_mv_declined_stack_ids', None)
            if declined is None:
                declined = set()
                setattr(engine.state, '_w10_mv_declined_stack_ids', declined)
            declined.add(tgt.instance_id)
            try:
                _reapply_w10_leave_after_pass(engine, me, tgt, pc.meta.get('leave_ctx'))
            finally:
                declined.discard(tgt.instance_id)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', -1))
    if 0 <= idx < len(pc.candidates):
        picked_uids.append(pc.candidates[idx].uid)
        rem -= 1
    if rem > 0:
        avail = [c for c in me.mana_zone if c.uid not in picked_uids]
        if len(avail) >= rem:
            return _open_choice(engine, me.player_id, 'W10_MILLION_VEGETA_REPLACE', 'CARD', pc.source_card_name, f'暴龍のT ミリオンベジータ置換: 墓地に置くマナを選んでください（{4 - rem}/3枚目）', candidates=avail, allow_pass=False, ctx=_ctx_from_pc(pc), meta={'target_stack_id': tgt_id, 'picked_uids': picked_uids, 'remaining': rem})
    dropped: list[CardInstance] = []
    for uid in picked_uids:
        mc = next((c for c in me.mana_zone if c.uid == uid), None)
        if mc is not None:
            me.mana_zone.remove(mc)
            me.face_down_mana_uids.discard(mc.uid)
            mc.tapped = False
            me.graveyard.append(mc)
            dropped.append(mc)
    if dropped:
        engine._on_cards_put_to_grave(me, dropped)
        tgt = _find_stack_by_id(me, tgt_id)
        tname = tgt.top_card.name if tgt is not None else 'クリーチャー'
        engine.state.event_log.append(f'  -> 暴龍のT ミリオンベジータ置換: マナ{len(dropped)}枚を墓地に置き《{tname}》は場にとどまる')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_s008', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=4, summon_from_mana=True, meta_no_non_hand_enter=True, actions=()), workstream=WS)
register_replacement_hook('dm26rp1_s008', 'ON_DESTROY', _million_vegeta_leave_replace, workstream=WS)
register_replacement_hook('dm26rp1_s008', 'ON_LEAVE_REPLACE', _million_vegeta_leave_replace, workstream=WS)
register_choice_handler('W10_MILLION_VEGETA_REPLACE', _million_vegeta_replace_choice)

def _leopards_horn_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> tuple[int, Civ] | None:
    if hook_stack is not None:
        return None
    if getattr(engine.state, '_w10_decline_g_zero', False) or _w10_opt_cost_declined(engine, 'G_ZERO', 'LEOPARDS_HORN_G_ZERO', 'dm26rp1_006'):
        return None
    total_creatures = sum((1 for pl in engine.state.players for s in pl.battle_zone if _is_creature_stack(engine, pl, s)))
    if total_creatures >= 7:
        return (0, Civ.NONE)
    return None

def _leopards_horn_mana_value_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', *args: Any) -> int | None:
    if len(args) == 2:
        hook_owner, hook_stack = args
    elif len(args) >= 3:
        hook_owner, hook_stack = (args[-2], args[-1])
    else:
        return None
    if hook_stack is None or owner is not hook_owner:
        return None
    if hook_stack not in hook_owner.battle_zone or hook_stack.is_sealed:
        return None
    if _count_mana_card_types(owner) >= 4:
        return 2
    return None
register_spec_override('dm26rp1_006', lambda cd, sp: patch_spec(sp, mach_fighter=True, powered_breaker=True, double_mana_value=False, power_mod_dynamic='MANA_1000', actions=()), workstream=WS)
register_static_hook('dm26rp1_006', 'COST_MOD', _leopards_horn_cost_mod, workstream=WS)
register_static_hook('dm26rp1_006', 'MANA_VALUE_MOD', _leopards_horn_mana_value_mod, workstream=WS)

def _juton_on_shield_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    dest = ctx.get('dest')
    if dest is not None and str(dest).upper() not in ('HAND', 'LEAVE', 'GRAVE', 'GRAVEYARD'):
        return True
    moved_card: CardInstance | None = ctx.get('card')
    if moved_card is None:
        card_uid = ctx.get('card_uid')
        if card_uid is not None:
            uid_int = int(card_uid)
            moved_card = next((c for c in owner.hand if c.uid == uid_int), None) or next((c for c in owner.graveyard if c.uid == uid_int), None)
    if moved_card is None:
        return True
    zone_src = ''
    if moved_card in owner.hand:
        zone_src = 'HAND'
    elif moved_card in owner.graveyard:
        zone_src = 'GRAVE'
    else:
        return True
    name = source_card.name if source_card else '呪遁の化身'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_JUTON_TO_MANA', 'MODE', name, f'《{name}》: シールドゾーンから移動した《{moved_card.name}》をマナゾーンに置きますか？', candidate_labels=[f'《{moved_card.name}》をマナゾーンに置く', '置かない'], allow_pass=False, ctx=ctx, meta={'card_uid': moved_card.uid, 'zone_src': zone_src, 'source_stack_id': source_stack.instance_id})
    if zone_src == 'HAND' and moved_card in owner.hand:
        owner.hand.remove(moved_card)
        engine._put_to_mana(owner, moved_card)
    elif zone_src == 'GRAVE' and moved_card in owner.graveyard:
        owner.graveyard.remove(moved_card)
        engine._put_to_mana(owner, moved_card)
    return True

def _juton_to_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if src is not None and (not src.is_sealed):
            uid = pc.meta.get('card_uid')
            zone_src = pc.meta.get('zone_src')
            zone = me.hand if zone_src == 'HAND' else me.graveyard
            c = next((x for x in zone if x.uid == uid), None)
            if c is not None:
                zone.remove(c)
                engine._put_to_mana(me, c)
                engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 《{c.name}》をマナゾーンに置いた')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_020', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=2, ninja_strike_mana=2, ninja_strike_civ=Civ.NATURE, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_020', 'ON_SHIELD_LEAVE', _juton_on_shield_leave, workstream=WS)
register_choice_handler('W10_JUTON_TO_MANA', _juton_to_mana_choice)

def _gargatan_step2(engine: 'BattleEngine', owner: 'PlayerZoneState', source_name: str, ctx: dict[str, Any], pc_to_finish: PendingChoice | None=None) -> bool:
    opp = _opp(engine, owner)
    my_cnt = sum((1 for s in owner.battle_zone if _is_creature_stack(engine, owner, s)))
    cands = _targetable_opp_creatures(engine, opp, max_cost=my_cnt)
    if cands:
        if ctx.get('allow_interactive', True):
            return _open_choice(engine, owner.player_id, 'W10_GARGATAN_OPP_MANA', 'STACK', source_name, f'コスト{my_cnt}以下の相手のクリーチャーを1体選び、持ち主のマナゾーンに置けます（任意）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, pass_label='選ばない', ctx=ctx)
        tgt = max(cands, key=lambda s: engine._stack_effective_power(opp, s))
        engine._remove_specific_opp_element(owner, opp, tgt, 'mana', f'{source_name}効果', is_targeted=True)
    if pc_to_finish is not None:
        engine._finish_effect_choice(pc_to_finish)
    return True

def _gargatan_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = str(ctx.get('source_name') or (source_card.name if source_card else 'ジェネラル・ガルガタン'))
    if ctx.get('w10_gargatan_step2_only'):
        return _gargatan_step2(engine, owner, name, ctx)
    mana_cands = [c for c in owner.mana_zone if not owner.is_mana_face_down(c) and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= 2)]
    if mana_cands:
        if ctx.get('allow_interactive', True):
            return _open_choice(engine, owner.player_id, 'W10_GARGATAN_SUMMON', 'CARD', name, 'マナゾーンから出すコスト2以下のクリーチャーを選んでください（任意）', candidates=mana_cands, allow_pass=True, pass_label='出さない', ctx=ctx, meta={'source_name': name, 'source_card': source_card})
        pick = max(mana_cands, key=lambda c: c.card_def.cost)
        owner.mana_zone.remove(pick)
        _, opened_neo = engine._deploy_creature_with_neo_choice(owner, pick, from_zone='MANA', log_prefix=f'{name}効果')
        if opened_neo:
            if source_card is not None:
                engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=source_card, source_stack_id=None, payload={'w10_gargatan_step2_only': True, 'source_name': name})
            return True
    return _gargatan_step2(engine, owner, name, ctx)

def _gargatan_summon_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    name = str(pc.meta.get('source_name', pc.source_card_name))
    if not _is_pass_act(act):
        idx = int(act.get('index', -1))
        if 0 <= idx < len(pc.candidates):
            pick = pc.candidates[idx]
            if pick in me.mana_zone:
                me.mana_zone.remove(pick)
                _, opened_neo = engine._deploy_creature_with_neo_choice(me, pick, from_zone='MANA', log_prefix=f'{name}効果', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
                if opened_neo:
                    src_card = pc.meta.get('source_card') or next((s.top_card for s in me.battle_zone if canonical_card_id(s.top_card.card_id) == 'dm26rp1_022'), None)
                    if src_card is not None:
                        engine._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=src_card, source_stack_id=None, payload={'w10_gargatan_step2_only': True, 'source_name': name})
                    return True
    return _gargatan_step2(engine, me, name, _ctx_from_pc(pc), pc_to_finish=pc)

def _gargatan_opp_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass_act(act):
        idx = int(act.get('index', -1))
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack_by_id(opp, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._remove_specific_opp_element(me, opp, tgt, 'mana', f'{pc.source_card_name}効果', is_targeted=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp1_022', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_022', 'ON_PLAY', _gargatan_on_play, workstream=WS)
register_choice_handler('W10_GARGATAN_SUMMON', _gargatan_summon_choice)
register_choice_handler('W10_GARGATAN_OPP_MANA', _gargatan_opp_mana_choice)

def _shinran_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is not None:
        return None
    if card in player.hand:
        return cost + 3
    return None
register_spec_override('dm26rp1_044', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=4, actions=()), workstream=WS)
register_static_hook('dm26rp1_044', 'COST_MOD', _shinran_cost_mod, workstream=WS)

def _negio_nasuo_on_blocked(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not opp.shields:
        return True
    name = source_card.name if source_card else 'ノーガルディ・ネギオ＆ガルダンディ・ナスオ'
    engine._break_shields(owner, opp, 2, reason=f'{name}効果（ブロック時）', attacker=source_stack, allow_choose=bool(ctx.get('allow_interactive', True)))
    return True
register_spec_override('dm26rp1_074', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_074', 'ON_BLOCKED', _negio_nasuo_on_blocked, workstream=WS)

def _gogeki63_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', s: ElementStack, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> bool | None:
    if hook_stack is None or player is not hook_owner or s is not hook_stack:
        return None
    has_evo = any((_is_creature_stack(engine, player, x) and x.is_evolution for x in player.battle_zone))
    if not has_evo:
        return False
    return None
register_spec_override('dm25rp4_046', lambda cd, sp: patch_spec(sp, breakers=3, cant_attack=False, cant_attack_players=False, actions=()), workstream=WS)
register_static_hook('dm25rp4_046', 'CAN_ATTACK', _gogeki63_can_attack, workstream=WS)

def _yupibukka_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if bool(card.card_def.civs & (Civ.LIGHT | Civ.FIRE)):
        return max(1, cost - 1)
    return None

def _yupibukka_saber_multicolor(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is hook_stack or hook_stack not in owner.battle_zone or hook_stack.is_sealed:
        return False
    if not stack.top_card.card_def.is_multicolor():
        return False
    if getattr(engine.state, '_w10_yupibukka_decline', False):
        return False
    guard: set[int] = getattr(engine.state, '_w10_saber_guard_ids', set())
    if stack.instance_id in guard or hook_stack.instance_id in guard:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, owner.player_id, 'W10_YUPIBUKKA_SABER', 'MODE', hook_stack.top_card.name, f'セイバー：多色エレメント — 《{stack.top_card.name}》のかわりに《{hook_stack.top_card.name}》を破壊しますか？', candidate_labels=[f'かわりに《{hook_stack.top_card.name}》を破壊する', '破壊しない'], allow_pass=True, pass_label='破壊しない', meta={'target_stack_id': stack.instance_id, 'hook_stack_id': hook_stack.instance_id})
        return True
    guard_set = getattr(engine.state, '_w10_saber_guard_ids', None)
    if guard_set is None:
        guard_set = set()
        setattr(engine.state, '_w10_saber_guard_ids', guard_set)
    guard_set.add(hook_stack.instance_id)
    try:
        engine._destroy_stack(owner, hook_stack, defer_triggers=True, by_replacement=True)
    finally:
        guard_set.discard(hook_stack.instance_id)
    engine.state.event_log.append(f'  -> セイバー：多色エレメント(看護妖精ユピブッカ): 身代わりに破壊し《{stack.top_card.name}》は場にとどまる')
    return True

def _yupibukka_saber_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tgt = _find_stack_by_id(me, pc.meta.get('target_stack_id'))
    hs = _find_stack_by_id(me, pc.meta.get('hook_stack_id'))
    guard_set = getattr(engine.state, '_w10_saber_guard_ids', None)
    if guard_set is None:
        guard_set = set()
        setattr(engine.state, '_w10_saber_guard_ids', guard_set)
    if not _is_pass_act(act) and int(act.get('index', 1)) == 0 and (hs is not None):
        guard_set.add(hs.instance_id)
        try:
            engine._destroy_stack(me, hs, defer_triggers=True, by_replacement=True)
        finally:
            guard_set.discard(hs.instance_id)
        if tgt is not None:
            engine.state.event_log.append(f'  -> セイバー：多色エレメント(看護妖精ユピブッカ): 身代わりに破壊し《{tgt.top_card.name}》は場にとどまる')
    elif tgt is not None:
        guard_set.add(tgt.instance_id)
        try:
            engine._destroy_stack(me, tgt)
        finally:
            guard_set.discard(tgt.instance_id)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp4_075', lambda cd, sp: patch_spec(sp, saber_target='', actions=()), workstream=WS)
register_static_hook('dm25rp4_075', 'COST_MOD', _yupibukka_cost_mod, workstream=WS)
register_replacement_hook('dm25rp4_075', 'ON_DESTROY', _yupibukka_saber_multicolor, workstream=WS)
register_choice_handler('W10_YUPIBUKKA_SABER', _yupibukka_saber_choice)

def _dark_gios_on_ally_attack_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.mana_zone or owner.is_mana_face_down(source_card):
        return True
    atk_cnt = int(ctx.get('attack_count_this_turn', getattr(owner, 'attacks_this_turn', 0)))
    if atk_cnt != 2:
        return True
    has_same = any((not s.is_sealed and (canonical_card_id(s.top_card.card_id) == 'dm25rp3_020' or s.top_card.name == '黒魔誕ダーク・ジオス') for s in owner.battle_zone))
    if has_same:
        return True
    name = source_card.name
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_DARK_GIOS_MANA_ENTER', 'MODE', name, f'このターン2度目の攻撃です。マナゾーンから《{name}》を出しますか？', candidate_labels=[f'《{name}》をマナゾーンから出す', '出さない'], allow_pass=False, ctx=ctx, meta={'card_uid': source_card.uid})
    owner.mana_zone.remove(source_card)
    engine._deploy_creature_with_neo_choice(owner, source_card, from_zone='MANA', log_prefix=f'{name}効果')
    return True

def _dark_gios_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    opened_neo = False
    if int(act.get('index', 1)) == 0:
        uid = pc.meta.get('card_uid')
        c = next((x for x in me.mana_zone if x.uid == uid), None)
        if c is not None:
            me.mana_zone.remove(c)
            _, opened_neo = engine._deploy_creature_with_neo_choice(me, c, from_zone='MANA', log_prefix=f'{pc.source_card_name}効果', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
    if not opened_neo:
        engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp3_020', lambda cd, sp: patch_spec(sp, guard_strike=True, mach_fighter=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp3_020', 'ON_ALLY_ATTACK_MANA', _dark_gios_on_ally_attack_mana, workstream=WS)
register_choice_handler('W10_DARK_GIOS_MANA_ENTER', _dark_gios_choice)

def _javelde_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    entered_this_turn = source_stack.entered_global_turn > 0 and source_stack.entered_global_turn == engine.state.global_turn or (source_stack.entered_global_turn == 0 and source_stack.entered_turn == owner.turn_count)
    if not entered_this_turn:
        return True
    tapped_mana = [c for c in owner.mana_zone if c.tapped]
    if not tapped_mana:
        return True
    name = source_card.name if source_card else '轟速 ジャ・ヴェルデ'
    if len(tapped_mana) <= 2 or not ctx.get('allow_interactive', True):
        for mc in tapped_mana[:2]:
            mc.tapped = False
        engine.state.event_log.append(f'  -> {name}効果: マナを{min(2, len(tapped_mana))}枚アンタップした')
        return True
    return _open_choice(engine, owner.player_id, 'W10_JAVELDE_UNTAP', 'CARD', name, 'アンタップするマナを選んでください（1/2枚目）', candidates=tapped_mana, allow_pass=False, ctx=ctx, meta={'remaining': 2})

def _javelde_untap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        pc.candidates[idx].tapped = False
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0:
        tapped_mana = [c for c in me.mana_zone if c.tapped]
        if len(tapped_mana) > 1:
            return _open_choice(engine, me.player_id, 'W10_JAVELDE_UNTAP', 'CARD', pc.source_card_name, 'アンタップするマナを選んでください（2/2枚目）', candidates=tapped_mana, allow_pass=False, ctx=_ctx_from_pc(pc), meta={'remaining': rem})
        if tapped_mana:
            tapped_mana[0].tapped = False
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp3_021', lambda cd, sp: patch_spec(sp, mach_fighter=True, all_mana_all_civs=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp3_021', 'ON_ATTACK', _javelde_on_attack, workstream=WS)
register_choice_handler('W10_JAVELDE_UNTAP', _javelde_untap_choice)

def _aqrotation_on_destroy_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is not hook_stack or stack not in owner.battle_zone:
        return False
    if getattr(engine.state, '_w10_aqrotation_decline', False):
        return False
    declined: set[int] = getattr(engine.state, '_w10_aq_declined_ids', set())
    if stack.instance_id in declined:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, owner.player_id, 'W10_AQROTATION_REPLACE', 'MODE', stack.top_card.name, f'AQrotation置換: 《{stack.top_card.name}》を墓地のかわりにマナゾーンに置きますか？', candidate_labels=['マナゾーンに置く', '墓地に置く'], allow_pass=True, pass_label='墓地に置く', meta={'stack_id': stack.instance_id})
        return True
    engine._restore_copied_card(stack)
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    _detach_cross_gears(engine, owner, stack)
    for c in stack.all_cards():
        c.tapped = False
        engine._put_to_mana(owner, c)
    engine.state.event_log.append(f'  -> AQrotation置換: 破壊のかわりに《{stack.top_card.name}》をマナゾーンに置いた')
    return True

def _aqrotation_replace_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    st_obj = _find_stack_by_id(me, pc.meta.get('stack_id'))
    if st_obj is not None:
        if not _is_pass_act(act) and int(act.get('index', 1)) == 0:
            engine._restore_copied_card(st_obj)
            me.battle_zone.remove(st_obj)
            me.cannot_leave_until.pop(st_obj.instance_id, None)
            _detach_cross_gears(engine, me, st_obj)
            for c in st_obj.all_cards():
                c.tapped = False
                engine._put_to_mana(me, c)
            engine.state.event_log.append(f'  -> AQrotation置換: 破壊のかわりに《{st_obj.top_card.name}》をマナゾーンに置いた')
        else:
            declined = getattr(engine.state, '_w10_aq_declined_ids', None)
            if declined is None:
                declined = set()
                setattr(engine.state, '_w10_aq_declined_ids', declined)
            declined.add(st_obj.instance_id)
            try:
                engine._destroy_stack(me, st_obj)
            finally:
                declined.discard(st_obj.instance_id)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp3_074', lambda cd, sp: patch_spec(sp, mach_fighter=True, leave_replacement_dest='', actions=()), workstream=WS)
register_replacement_hook('dm25rp3_074', 'ON_DESTROY', _aqrotation_on_destroy_replace, workstream=WS)
register_choice_handler('W10_AQROTATION_REPLACE', _aqrotation_replace_choice)

def _korai_on5_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    left_uid = ctx.get('left_card_uid')
    if left_uid is not None and source_card is not None and (int(left_uid) != source_card.uid):
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_elements(engine, opp, max_cost=5)
    if not cands:
        return True
    name = source_card.name if source_card else '孤雷-ON5'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_KORAI_ON5_MANA', 'STACK', name, '持ち主のマナゾーンに置く相手のコスト5以下のエレメントを1つ選んでください（任意）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, pass_label='選ばない', ctx=ctx)
    tgt = max(cands, key=lambda s: s.top_card.card_def.cost)
    engine._remove_specific_opp_element(owner, opp, tgt, 'mana', f'{name}効果', is_targeted=True)
    return True

def _korai_on5_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass_act(act):
        idx = int(act.get('index', -1))
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack_by_id(opp, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._remove_specific_opp_element(me, opp, tgt, 'mana', f'{pc.source_card_name}効果', is_targeted=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp2_075', lambda cd, sp: patch_spec(sp, guardman=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp2_075', 'ON_DESTROY', _korai_on5_on_destroy, workstream=WS)
register_trigger_handler('dm25rp2_075', 'ON_BZ_TO_GRAVE', _korai_on5_on_destroy, workstream=WS)
register_trigger_handler('dm25rp2_075', 'ON_SELF_BZ_TO_GRAVE', _korai_on5_on_destroy, workstream=WS)
register_choice_handler('W10_KORAI_ON5_MANA', _korai_on5_choice)

def _across_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is not None:
        return None
    opp = _opp(engine, player)
    return max(1, cost - len(opp.mana_zone))

def _across_smaller_mana_elements(owner: 'PlayerZoneState', max_cost_exclusive: int) -> list[CardInstance]:
    return [c for c in owner.mana_zone if not owner.is_mana_face_down(c) and _is_element_card(c.card_def) and (c.card_def.cost < max_cost_exclusive)]

def _across_perform_swap(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target_stack: ElementStack, mana_card: CardInstance, source_name: str) -> bool:
    if target_stack not in target_owner.battle_zone or mana_card not in target_owner.mana_zone:
        return False
    orig_top_uid = target_stack.top_card.uid
    engine._remove_specific_opp_element(actor, target_owner, target_stack, 'mana', f'{source_name}効果', is_targeted=False)
    if target_stack in target_owner.battle_zone and target_stack.top_card.uid == orig_top_uid:
        return False
    if mana_card not in target_owner.mana_zone:
        return False
    target_owner.mana_zone.remove(mana_card)
    engine.state.event_log.append(f'  -> {source_name}効果: 《{target_stack.top_card.name}》とマナの《{mana_card.name}》を入れ替えた')
    if mana_card.card_def.card_type == CardType.CREATURE:
        _, opened_neo = engine._deploy_creature_with_neo_choice(target_owner, mana_card, from_zone='MANA', log_prefix=f'{source_name}効果')
        return opened_neo
    new_stack = engine._enter_battle_zone(target_owner, mana_card, from_zone='MANA')
    if new_stack is not None:
        engine._finalize_deployed_creature(target_owner, mana_card, new_stack, enqueue_on_play=True)
    return False

def _across_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    valid_pairs: list[tuple[PlayerZoneState, ElementStack]] = []
    for pl in (opp, owner):
        for s in pl.battle_zone:
            if s.is_sealed:
                continue
            if pl is opp and engine._is_untargetable(opp, s):
                continue
            if _across_smaller_mana_elements(pl, s.top_card.card_def.cost):
                valid_pairs.append((pl, s))
    if not valid_pairs:
        return True
    name = source_card.name if source_card else '十四番龍 アクロスラピュタズ Par青天井'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_ACROSS_PICK_BZ', 'STACK', name, '入れ替えるバトルゾーンのエレメントを1つ選んでください（任意・自他可）', candidates=[s.top_card for _, s in valid_pairs], target_instance_ids=[s.instance_id for _, s in valid_pairs], candidate_labels=[f"[{('相手' if pl is opp else '自分')}] 《{s.top_card.name}》(コスト{s.top_card.card_def.cost})" for pl, s in valid_pairs], allow_pass=True, pass_label='入れ替えない', ctx=ctx, meta={'owner_ids': [pl.player_id for pl, _ in valid_pairs], 'source_name': name})
    opp_pairs = [(pl, s) for pl, s in valid_pairs if pl is opp]
    if opp_pairs:
        pl, tgt = max(opp_pairs, key=lambda x: x[1].top_card.card_def.cost)
        mana_cands = _across_smaller_mana_elements(pl, tgt.top_card.card_def.cost)
        pick = min(mana_cands, key=lambda c: c.card_def.cost)
        if _is_creature_stack(engine, opp, tgt):
            engine._notify_creature_targeted_by_opp(opp, tgt)
        _across_perform_swap(engine, owner, pl, tgt, pick, name)
    return True

def _across_pick_bz_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass_act(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    owner_ids: list[int] = list(pc.meta.get('owner_ids', []))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    opened_neo = False
    if 0 <= idx < len(pc.target_instance_ids) and idx < len(owner_ids):
        target_owner = engine.state.players[owner_ids[idx]]
        tgt = _find_stack_by_id(target_owner, pc.target_instance_ids[idx])
        if tgt is not None:
            if target_owner is opp and _is_creature_stack(engine, opp, tgt):
                engine._notify_creature_targeted_by_opp(opp, tgt)
            mana_cands = _across_smaller_mana_elements(target_owner, tgt.top_card.card_def.cost)
            if len(mana_cands) > 1:
                return _open_choice(engine, me.player_id, 'W10_ACROSS_PICK_MANA', 'CARD', name, f'《{tgt.top_card.name}》と入れ替えるコスト{tgt.top_card.card_def.cost - 1}以下のエレメントを選んでください', candidates=mana_cands, allow_pass=False, ctx=_ctx_from_pc(pc), meta={'target_owner_id': target_owner.player_id, 'target_stack_id': tgt.instance_id, 'source_name': name})
            if mana_cands:
                opened_neo = _across_perform_swap(engine, me, target_owner, tgt, mana_cands[0], name)
    if not opened_neo:
        engine._finish_effect_choice(pc)
    return True

def _across_pick_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    target_owner = engine.state.players[int(pc.meta.get('target_owner_id', me.player_id))]
    tgt = _find_stack_by_id(target_owner, pc.meta.get('target_stack_id'))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    opened_neo = False
    if tgt is not None and 0 <= idx < len(pc.candidates):
        opened_neo = _across_perform_swap(engine, me, target_owner, tgt, pc.candidates[idx], name)
    if not opened_neo:
        engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp1_s05', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=4, sympathy_target='', actions=()), workstream=WS)
register_static_hook('dm25rp1_s05', 'COST_MOD', _across_cost_mod, workstream=WS)
register_trigger_handler('dm25rp1_s05', 'ON_ATTACK', _across_on_attack, workstream=WS)
register_choice_handler('W10_ACROSS_PICK_BZ', _across_pick_bz_choice)
register_choice_handler('W10_ACROSS_PICK_MANA', _across_pick_mana_choice)

def _ponpon_untap_fire(engine: 'BattleEngine', owner: 'PlayerZoneState', exclude_uid: int | None, source_name: str, ctx: dict[str, Any], pc_to_finish: PendingChoice | None=None) -> bool:
    tapped_fire = [c for c in owner.mana_zone if c.tapped and c.uid != exclude_uid and _mana_card_has_civ(owner, c, Civ.FIRE)]
    if len(tapped_fire) > 1 and ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_PONPON_FIRE', 'CARD', source_name, 'アンタップする火のマナカードを1枚選んでください', candidates=tapped_fire, allow_pass=False, ctx=ctx)
    if tapped_fire:
        tapped_fire[0].tapped = False
        engine.state.event_log.append(f'  -> {source_name}効果: 火マナ《{tapped_fire[0].name}》をアンタップした')
    if pc_to_finish is not None:
        engine._finish_effect_choice(pc_to_finish)
    return True

def _ponpon_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = source_card.name if source_card else 'ポンポン・ルピア'
    tapped_light = [c for c in owner.mana_zone if c.tapped and _mana_card_has_civ(owner, c, Civ.LIGHT)]
    if len(tapped_light) > 1 and ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_PONPON_LIGHT', 'CARD', name, 'アンタップする光のマナカードを1枚選んでください', candidates=tapped_light, allow_pass=False, ctx=ctx, meta={'source_name': name})
    excl: int | None = None
    if tapped_light:
        pure_light = [c for c in tapped_light if not _mana_card_has_civ(owner, c, Civ.FIRE)]
        pick = pure_light[0] if pure_light else tapped_light[0]
        pick.tapped = False
        excl = pick.uid
        engine.state.event_log.append(f'  -> {name}効果: 光マナ《{pick.name}》をアンタップした')
    return _ponpon_untap_fire(engine, owner, excl, name, ctx)

def _ponpon_light_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    excl: int | None = None
    name = str(pc.meta.get('source_name', pc.source_card_name))
    if 0 <= idx < len(pc.candidates):
        pick = pc.candidates[idx]
        pick.tapped = False
        excl = pick.uid
        engine.state.event_log.append(f'  -> {name}効果: 光マナ《{pick.name}》をアンタップした')
    return _ponpon_untap_fire(engine, me, excl, name, _ctx_from_pc(pc), pc_to_finish=pc)

def _ponpon_fire_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        pick = pc.candidates[idx]
        pick.tapped = False
        engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 火マナ《{pick.name}》をアンタップした')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp1_044', lambda cd, sp: patch_spec(sp, mach_fighter=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_044', 'ON_PLAY', _ponpon_on_play, workstream=WS)
register_choice_handler('W10_PONPON_LIGHT', _ponpon_light_choice)
register_choice_handler('W10_PONPON_FIRE', _ponpon_fire_choice)

def _deathcatch_on_cast_spell(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    caster_id = ctx.get('caster_id')
    if caster_id is not None and int(caster_id) != 1 - owner.player_id:
        return True
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_creatures(engine, opp)
    if not cands:
        return True
    name = source_card.name if source_card else 'デスキャッチ・ビートル'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_DEATHCATCH_BATTLE', 'STACK', name, 'バトルさせる相手のクリーチャーを1体選んでください（任意）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, pass_label='選ばない', ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    my_pw = engine._battle_power_for(owner, source_stack)
    winnable = [s for s in cands if engine._battle_power_for(opp, s) < my_pw]
    if winnable:
        tgt = max(winnable, key=lambda s: engine._battle_power_for(opp, s))
        engine._notify_creature_targeted_by_opp(opp, tgt)
        engine._resolve_creature_battle(owner, source_stack, opp, tgt, defer_drain=True)
    return True

def _deathcatch_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass_act(act):
        idx = int(act.get('index', -1))
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if src is not None and 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack_by_id(opp, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._notify_creature_targeted_by_opp(opp, tgt)
                engine._resolve_creature_battle(me, src, opp, tgt, defer_drain=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm25rp1_046', lambda cd, sp: patch_spec(sp, guardman=True, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_046', 'ON_CAST_SPELL', _deathcatch_on_cast_spell, workstream=WS)
register_choice_handler('W10_DEATHCATCH_BATTLE', _deathcatch_battle_choice)

def _baruga_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    has_other_dragon = any((s is not source_stack and (not s.is_sealed) and _is_dragon(s.top_card.card_def) for s in owner.battle_zone))
    if has_other_dragon:
        return True
    engine._remove_specific_opp_element(owner, owner, source_stack, 'mana', f'{source_stack.top_card.name}効果（他ドラゴンなし）', is_targeted=False)
    return True
register_spec_override('dm25rp1_075', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)
register_trigger_handler('dm25rp1_075', 'ON_PLAY', _baruga_on_play, workstream=WS)

def _yupi_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is None or player is not hook_owner:
        return None
    if card.card_def.card_type != CardType.CREATURE:
        return None
    if not bool(card.card_def.civs & (Civ.LIGHT | Civ.FIRE | Civ.NATURE)):
        return None
    if getattr(engine.state, '_w10_yupi_decline', False) or _w10_opt_cost_declined(engine, 'YUPI', 'dm25rp1_076'):
        return None
    if hook_stack.used_once_per_turn.get('w10_yupi_cost_mod') == engine.state.global_turn:
        return None
    return max(1, cost - 1)

def mark_yupi_cost_reduction_used(engine: 'BattleEngine', hook_stack: ElementStack, owner_id: int) -> bool:
    return mark_once_per_turn(engine, hook_stack, owner_id, 'w10_yupi_cost_mod')
register_spec_override('dm25rp1_076', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _yupi_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.is_sealed:
        return True
    if getattr(engine.state, '_w10_yupi_decline', False) or _w10_opt_cost_declined(engine, 'YUPI', 'dm25rp1_076', ctx=ctx):
        return True
    if source_stack.used_once_per_turn.get('w10_yupi_cost_mod') == engine.state.global_turn:
        return True
    if ctx.get('paid_mana') is False:
        return True
    played_id = ctx.get('played_stack_id')
    played_st = _find_stack_by_id(owner, played_id) if played_id is not None else None
    if played_st is None or played_st is source_stack:
        return True
    if played_st.top_card.card_def.card_type == CardType.CREATURE and bool(played_st.top_card.card_def.civs & (Civ.LIGHT | Civ.FIRE | Civ.NATURE)):
        mark_yupi_cost_reduction_used(engine, source_stack, owner.player_id)
    return True
register_static_hook('dm25rp1_076', 'COST_MOD', _yupi_cost_mod, workstream=WS)
register_trigger_handler('dm25rp1_076', 'ON_ALLY_PLAY', _yupi_on_ally_play, workstream=WS)

def _kris_tabla_eternal_k_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is not hook_stack or stack not in owner.battle_zone:
        return False
    face_down = [c for c in owner.mana_zone if owner.is_mana_face_down(c)]
    if len(face_down) < 3:
        return False
    if getattr(engine.state, '_w10_eternal_k_decline', False):
        return False
    declined: set[int] = getattr(engine.state, '_w10_ek_declined_ids', set())
    if stack.instance_id in declined:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, owner.player_id, 'W10_KRIS_TABLA_ETERNAL_K', 'CARD', stack.top_card.name, f'エターナル・Κ置換: 表向きにする裏向きマナを選んでください（1/3枚目・任意）', candidates=face_down, allow_pass=True, pass_label='置換しない（離れさせる）', meta={'stack_id': stack.instance_id, 'picked_uids': [], 'remaining': 3, 'leave_ctx': _capture_active_leave_ctx(engine)})
        return True
    for mc in face_down[:3]:
        owner.face_down_mana_uids.discard(mc.uid)
    engine.state.event_log.append(f'  -> エターナル・Κ置換: 裏向きマナ3枚を表向きにして《{stack.top_card.name}》は場にとどまる')
    return True

def _kris_tabla_eternal_k_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    sid = pc.meta.get('stack_id')
    picked_uids: list[int] = list(pc.meta.get('picked_uids', []))
    rem = int(pc.meta.get('remaining', 3))
    if _is_pass_act(act):
        st_obj = _find_stack_by_id(me, sid)
        if st_obj is not None:
            declined = getattr(engine.state, '_w10_ek_declined_ids', None)
            if declined is None:
                declined = set()
                setattr(engine.state, '_w10_ek_declined_ids', declined)
            declined.add(st_obj.instance_id)
            try:
                _reapply_w10_leave_after_pass(engine, me, st_obj, pc.meta.get('leave_ctx'))
            finally:
                declined.discard(st_obj.instance_id)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', -1))
    if 0 <= idx < len(pc.candidates):
        picked_uids.append(pc.candidates[idx].uid)
        rem -= 1
    if rem > 0:
        avail = [c for c in me.mana_zone if me.is_mana_face_down(c) and c.uid not in picked_uids]
        if len(avail) >= rem:
            return _open_choice(engine, me.player_id, 'W10_KRIS_TABLA_ETERNAL_K', 'CARD', pc.source_card_name, f'エターナル・Κ置換: 表向きにする裏向きマナを選んでください（{4 - rem}/3枚目）', candidates=avail, allow_pass=False, ctx=_ctx_from_pc(pc), meta={'stack_id': sid, 'picked_uids': picked_uids, 'remaining': rem})
    for uid in picked_uids:
        me.face_down_mana_uids.discard(uid)
    st_obj = _find_stack_by_id(me, sid)
    tname = st_obj.top_card.name if st_obj is not None else pc.source_card_name
    engine.state.event_log.append(f'  -> エターナル・Κ置換: 裏向きマナ{len(picked_uids)}枚を表向きにして《{tname}》は場にとどまる')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_s001', lambda cd, sp: patch_spec(sp, blocker=True, world_breaker=True, breakers=5, crystal_soul=3, eternal_k=0, opp_low_cost_cant_attack_by_face_down_mana=True, actions=()), workstream=WS)
register_replacement_hook('dm26rp4_s001', 'ON_DESTROY', _kris_tabla_eternal_k_replace, workstream=WS)
register_replacement_hook('dm26rp4_s001', 'ON_LEAVE_REPLACE', _kris_tabla_eternal_k_replace, workstream=WS)
register_choice_handler('W10_KRIS_TABLA_ETERNAL_K', _kris_tabla_eternal_k_choice)

def _golf_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.graveyard:
        return True
    name = source_card.name if source_card else '深淵首領 ゴルフ＝ゴルファンタジスタ'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_GOLF_GRAVE_TO_MANA', 'CARD', name, 'タップしてマナゾーンに置く墓地のカードを選んでください（好きな枚数・任意）', candidates=list(owner.graveyard), allow_pass=True, pass_label='終了する', ctx=ctx)
    moved = list(owner.graveyard)
    owner.graveyard.clear()
    for gc in moved:
        engine._put_to_mana(owner, gc, force_tapped=True)
    engine.state.event_log.append(f'  -> {name}効果: 墓地{len(moved)}枚をタップしてマナゾーンに置いた')
    return True

def _golf_grave_to_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass_act(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', -1))
    if 0 <= idx < len(pc.candidates):
        pick = pc.candidates[idx]
        if pick in me.graveyard:
            me.graveyard.remove(pick)
            engine._put_to_mana(me, pick, force_tapped=True)
            engine.state.event_log.append(f'  -> {pc.source_card_name}効果: 墓地の《{pick.name}》をタップしてマナゾーンに置いた')
    if me.graveyard:
        return _open_choice(engine, me.player_id, 'W10_GOLF_GRAVE_TO_MANA', 'CARD', pc.source_card_name, 'さらにタップしてマナゾーンに置く墓地のカードを選びますか？', candidates=list(me.graveyard), allow_pass=True, pass_label='終了する', ctx=_ctx_from_pc(pc))
    engine._finish_effect_choice(pc)
    return True

def _golf_drop_5_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', reason: str) -> bool:
    if len(owner.mana_zone) < 5 or getattr(engine.state, '_w10_golf_decline', False):
        return False
    ordered = sorted(owner.mana_zone, key=lambda c: (not c.tapped, c.card_def.cost))
    dropped = ordered[:5]
    for mc in dropped:
        owner.mana_zone.remove(mc)
        owner.face_down_mana_uids.discard(mc.uid)
        mc.tapped = False
        owner.graveyard.append(mc)
    engine._on_cards_put_to_grave(owner, dropped)
    engine.state.event_log.append(f'  -> 深淵首領 ゴルフ＝ゴルファンタジスタ置換: マナ5枚を墓地に置き{reason}')
    return True

def _golf_on_destroy_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, hook_stack: ElementStack | None) -> bool:
    if hook_stack is None or stack is not hook_stack or stack not in owner.battle_zone:
        return False
    if len(owner.mana_zone) < 5 or getattr(engine.state, '_w10_golf_decline', False):
        return False
    declined: set[int] = getattr(engine.state, '_w10_golf_declined_ids', set())
    if stack.instance_id in declined:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, owner.player_id, 'W10_GOLF_REPLACE', 'CARD', stack.top_card.name, f'ゴルフ＝ゴルファンタジスタ置換: 墓地に置くマナを選んでください（1/5枚目・任意）', candidates=list(owner.mana_zone), allow_pass=True, pass_label='置換しない（離れさせる）', meta={'mode': 'LEAVE', 'stack_id': stack.instance_id, 'picked_uids': [], 'remaining': 5, 'leave_ctx': _capture_active_leave_ctx(engine)})
        return True
    return _golf_drop_5_mana(engine, owner, f'《{stack.top_card.name}》は場にとどまる')

def _golf_on_lose_replace(engine: 'BattleEngine', loser: 'PlayerZoneState', hook_stack: ElementStack | None, *, by_creature_attack: bool=False) -> bool:
    if hook_stack is None or hook_stack not in loser.battle_zone or hook_stack.is_sealed:
        return False
    declined_lose = getattr(engine.state, '_w10_golf_lose_declined_ids', None) or set()
    if len(loser.mana_zone) < 5 or getattr(engine.state, '_w10_golf_decline', False) or hook_stack.instance_id in declined_lose:
        return False
    if _should_open_replace_choice(engine):
        _open_choice(engine, loser.player_id, 'W10_GOLF_REPLACE', 'CARD', hook_stack.top_card.name, 'ゴルフ＝ゴルファンタジスタ敗北置換: 墓地に置くマナを選んでください（1/5枚目・任意）', candidates=list(loser.mana_zone), allow_pass=True, pass_label='置換しない（敗北する）', meta={'mode': 'LOSE', 'stack_id': hook_stack.instance_id, 'picked_uids': [], 'remaining': 5, 'by_creature_attack': bool(by_creature_attack)})
        return True
    return _golf_drop_5_mana(engine, loser, '敗北を回避した')

def _golf_replace_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    mode = str(pc.meta.get('mode', 'LEAVE'))
    sid = pc.meta.get('stack_id')
    picked_uids: list[int] = list(pc.meta.get('picked_uids', []))
    rem = int(pc.meta.get('remaining', 5))
    if _is_pass_act(act):
        if mode == 'LEAVE':
            st_obj = _find_stack_by_id(me, sid)
            if st_obj is not None:
                declined = getattr(engine.state, '_w10_golf_declined_ids', None)
                if declined is None:
                    declined = set()
                    setattr(engine.state, '_w10_golf_declined_ids', declined)
                declined.add(st_obj.instance_id)
                try:
                    _reapply_w10_leave_after_pass(engine, me, st_obj, pc.meta.get('leave_ctx'))
                finally:
                    declined.discard(st_obj.instance_id)
        else:
            declined_lose = getattr(engine.state, '_w10_golf_lose_declined_ids', None)
            if declined_lose is None:
                declined_lose = set()
                setattr(engine.state, '_w10_golf_lose_declined_ids', declined_lose)
            if sid is not None:
                declined_lose.add(sid)
            try:
                engine._finish_effect_choice(pc)
                prevented = engine._try_lose_replacement(me, by_creature_attack=bool(pc.meta.get('by_creature_attack', False)))
            finally:
                if sid is not None:
                    declined_lose.discard(sid)
            if not prevented and engine.state.phase != 'EFFECT_CHOICE':
                engine.state.winner = 1 - me.player_id
                engine.state.win_reason = engine.state.win_reason or 'LOSE_DECLINED'
                engine.state.phase = 'GAME_OVER'
            return True
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', -1))
    if 0 <= idx < len(pc.candidates):
        picked_uids.append(pc.candidates[idx].uid)
        rem -= 1
    if rem > 0:
        avail = [c for c in me.mana_zone if c.uid not in picked_uids]
        if len(avail) >= rem:
            return _open_choice(engine, me.player_id, 'W10_GOLF_REPLACE', 'CARD', pc.source_card_name, f'ゴルフ＝ゴルファンタジスタ置換: 墓地に置くマナを選んでください（{6 - rem}/5枚目）', candidates=avail, allow_pass=False, ctx=_ctx_from_pc(pc), meta={'mode': mode, 'stack_id': sid, 'picked_uids': picked_uids, 'remaining': rem})
    dropped: list[CardInstance] = []
    for uid in picked_uids:
        mc = next((c for c in me.mana_zone if c.uid == uid), None)
        if mc is not None:
            me.mana_zone.remove(mc)
            me.face_down_mana_uids.discard(mc.uid)
            mc.tapped = False
            me.graveyard.append(mc)
            dropped.append(mc)
    if dropped:
        engine._on_cards_put_to_grave(me, dropped)
        reason = '敗北を回避した' if mode == 'LOSE' else f'《{pc.source_card_name}》は場にとどまる'
        engine.state.event_log.append(f'  -> 深淵首領 ゴルフ＝ゴルファンタジスタ置換: マナ{len(dropped)}枚を墓地に置き{reason}')
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_s006', lambda cd, sp: patch_spec(sp, guardman=False, super_guardman=True, breakers=3, self_mana_summon_min_grave=5, self_mana_summon_cost=6, self_mana_summon_civs=Civ.NATURE, grant_mana_summon_once_per_turn=True, lose_replacement=False, leave_or_lose_replace_mana_to_grave=0, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_s006', 'ON_PLAY', _golf_on_play, workstream=WS)
register_replacement_hook('dm26rp4_s006', 'ON_DESTROY', _golf_on_destroy_replace, workstream=WS)
register_replacement_hook('dm26rp4_s006', 'ON_LEAVE_REPLACE', _golf_on_destroy_replace, workstream=WS)
register_replacement_hook('dm26rp4_s006', 'ON_LOSE', _golf_on_lose_replace, workstream=WS)
register_choice_handler('W10_GOLF_GRAVE_TO_MANA', _golf_grave_to_mana_choice)
register_choice_handler('W10_GOLF_REPLACE', _golf_replace_choice)

def _kappa_do_sac_and_boost(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack, source_name: str) -> None:
    if source_stack not in owner.battle_zone:
        return
    engine._destroy_stack(owner, source_stack)
    if source_stack not in owner.battle_zone:
        boosted = 0
        for _ in range(2):
            if not owner.deck:
                break
            top = owner.deck.pop(0)
            engine._put_to_mana(owner, top, force_tapped=True)
            boosted += 1
        engine.state.event_log.append(f'  -> {source_name}効果: 自壊して山札の上から{boosted}枚をタップしてマナゾーンに置いた')

def _kappa_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    name = source_card.name if source_card else '邪撲 カッパ＝オシカツ'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_KAPPA_SAC_BOOST', 'MODE', name, f'《{name}》を破壊して山札の上から2枚をタップしてマナゾーンに置きますか？', candidate_labels=['破壊して2枚タップインでマナブースト', 'しない'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'source_name': name})
    if len(owner.deck) >= 2:
        _kappa_do_sac_and_boost(engine, owner, source_stack, name)
    return True

def _kappa_sac_boost_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 1)) == 0:
        src = _find_stack_by_id(me, pc.meta.get('source_stack_id'))
        if src is not None:
            _kappa_do_sac_and_boost(engine, me, src, str(pc.meta.get('source_name', pc.source_card_name)))
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_042', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_042', 'ON_TURN_START', _kappa_on_turn_start, workstream=WS)
register_choice_handler('W10_KAPPA_SAC_BOOST', _kappa_sac_boost_choice)

def _amarashiki_reveal_top(engine: 'BattleEngine', owner: 'PlayerZoneState', source_name: str) -> None:
    if not owner.deck:
        return
    top = owner.deck.pop(0)
    if _is_race(top.card_def, 'ゼニス') or top.card_def.civs == Civ.NONE:
        top.tapped = False
        owner.hand.append(top)
        engine.state.event_log.append(f'  -> {source_name}効果: 《{top.name}》を表向きにして手札に加えた')
    else:
        owner.deck.append(top)
        engine.state.event_log.append(f'  -> {source_name}効果: 《{top.name}》を表向きにして山札の下に置いた')

def _amarashiki_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = source_card.name if source_card else '水晶のサトリ アマラシキ'
    face_up = [c for c in owner.mana_zone if not owner.is_mana_face_down(c)]
    if len(face_up) > 1 and ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_AMARASHIKI_FLIP', 'CARD', name, '裏向きにする自分のマナゾーンのカードを1枚選んでください', candidates=face_up, allow_pass=False, ctx=ctx, meta={'source_name': name})
    if face_up:
        owner.face_down_mana_uids.add(face_up[0].uid)
        engine.state.event_log.append(f'  -> {name}効果: マナの《{face_up[0].name}》を裏向きにした')
    _amarashiki_reveal_top(engine, owner, name)
    return True

def _amarashiki_flip_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    if 0 <= idx < len(pc.candidates):
        pick = pc.candidates[idx]
        if pick in me.mana_zone:
            me.face_down_mana_uids.add(pick.uid)
            engine.state.event_log.append(f'  -> {name}効果: マナの《{pick.name}》を裏向きにした')
    _amarashiki_reveal_top(engine, me, name)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_053', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_053', 'ON_PLAY', _amarashiki_on_play, workstream=WS)
register_choice_handler('W10_AMARASHIKI_FLIP', _amarashiki_flip_choice)

def _sunakake_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, hook_owner: 'PlayerZoneState', hook_stack: ElementStack | None) -> int | None:
    if hook_stack is not None:
        return None
    grave_creatures = sum((1 for c in player.graveyard if c.card_def.card_type == CardType.CREATURE))
    return max(1, cost - grave_creatures)
register_spec_override('dm26rp4_067', lambda cd, sp: patch_spec(sp, breakers=2, sympathy_target='', actions=()), workstream=WS)
register_static_hook('dm26rp4_067', 'COST_MOD', _sunakake_cost_mod, workstream=WS)

def _nekomata_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    opp_cands = _targetable_opp_creatures(engine, opp)
    if not my_cands or not opp_cands:
        return True
    name = source_card.name if source_card else '邪精 ネコマタ＝サイネリア'
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W10_NEKOMATA_MY', 'STACK', name, 'バトルさせる自分のクリーチャーを1体選んでください（任意）', candidates=[s.top_card for s in my_cands], target_instance_ids=[s.instance_id for s in my_cands], allow_pass=True, pass_label='バトルしない', ctx=ctx, meta={'source_name': name})
    fighter = max(my_cands, key=lambda s: engine._battle_power_for(owner, s))
    fp = engine._battle_power_for(owner, fighter)
    winnable = [s for s in opp_cands if engine._battle_power_for(opp, s) < fp]
    if winnable:
        tgt = max(winnable, key=lambda s: engine._battle_power_for(opp, s))
        engine._notify_creature_targeted_by_opp(opp, tgt)
        engine._resolve_creature_battle(owner, fighter, opp, tgt, defer_drain=True)
    return True

def _nekomata_my_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass_act(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    name = str(pc.meta.get('source_name', pc.source_card_name))
    if 0 <= idx < len(pc.target_instance_ids):
        fighter = _find_stack_by_id(me, pc.target_instance_ids[idx])
        opp_cands = _targetable_opp_creatures(engine, opp)
        if fighter is not None and opp_cands:
            if len(opp_cands) > 1:
                return _open_choice(engine, me.player_id, 'W10_NEKOMATA_OPP', 'STACK', name, f'《{fighter.top_card.name}》とバトルさせる相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in opp_cands], target_instance_ids=[s.instance_id for s in opp_cands], allow_pass=False, ctx=_ctx_from_pc(pc), meta={'fighter_id': fighter.instance_id})
            tgt = opp_cands[0]
            engine._notify_creature_targeted_by_opp(opp, tgt)
            engine._resolve_creature_battle(me, fighter, opp, tgt, defer_drain=True)
    engine._finish_effect_choice(pc)
    return True

def _nekomata_opp_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    fighter = _find_stack_by_id(me, pc.meta.get('fighter_id'))
    if fighter is not None and 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack_by_id(opp, pc.target_instance_ids[idx])
        if tgt is not None:
            engine._notify_creature_targeted_by_opp(opp, tgt)
            engine._resolve_creature_battle(me, fighter, opp, tgt, defer_drain=True)
    engine._finish_effect_choice(pc)
    return True
register_spec_override('dm26rp4_068', lambda cd, sp: patch_spec(sp, night_rush_cost=2, night_rush_civs=Civ.DARKNESS | Civ.NATURE, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_068', 'ON_PLAY', _nekomata_on_play, workstream=WS)
register_choice_handler('W10_NEKOMATA_MY', _nekomata_my_choice)
register_choice_handler('W10_NEKOMATA_OPP', _nekomata_opp_choice)
