from __future__ import annotations
import random
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import get_trigger_handler, mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_dsl import CardEffectSpec, EffectAction
from src.battle.effect_executor import _execute_action_list, _execute_free_card, can_be_chokon_raid_source, execute_triggered_effects, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W04_ddd_and_chokon'

def _until_my_next_turn_w04(engine: 'BattleEngine', owner: 'PlayerZoneState') -> int:
    st = engine.state
    return st.global_turn + 1 if owner.player_id == st.turn_player else st.global_turn
MAX_BZ_SLOTS = 7

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _targetable_opp_stacks(engine: 'BattleEngine', opp: 'PlayerZoneState', *, creatures_only: bool=True, pred: Any=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if creatures_only and (not engine._is_stack_creature(opp, s)):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if pred is not None and (not pred(s)):
            continue
        out.append(s)
    return out

def _open_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', *, effect_id: str, choice_kind: str, source_name: str, prompt: str, candidates: list[CardInstance], target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=True, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None, decision_player: int | None=None) -> None:
    st = engine.state
    ctx = ctx or {}
    dp = owner.player_id if decision_player is None else decision_player
    pc = PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=dp, source_card_name=source_name, prompt=prompt, candidates=list(candidates), target_instance_ids=list(target_instance_ids) if target_instance_ids is not None else [None] * len(candidates), candidate_labels=list(candidate_labels) if candidate_labels is not None else [c.name for c in candidates], allow_pass=allow_pass, pass_label=pass_label, return_phase=str(ctx.get('return_phase', st.phase if st.phase != 'EFFECT_CHOICE' else 'MAIN')), pool=list(pool) if pool is not None else [], meta=dict(meta or {}), return_decision_player=ctx.get('return_decision_player', st.decision_player))
    engine._open_effect_choice(pc)

def _mark_ssx_attack_once(engine: 'BattleEngine', source_stack: ElementStack | None, source_card: CardInstance | None, card_id: str) -> bool:
    if source_stack is None or source_card is None or source_card is source_stack.top_card:
        return True
    seen: set[tuple[int, int, int, int, str]] = getattr(engine, '_w04_ssx_atk_seen', set())
    setattr(engine, '_w04_ssx_atk_seen', seen)
    key = (engine.state.global_turn, source_stack.instance_id, getattr(source_stack, 'attacks_this_turn', 0), source_card.uid, card_id)
    if key in seen:
        return False
    seen.add(key)
    return True

def _register_ssx_attack_bridge(card_id: str, handler: Any) -> None:

    def _on_attack_wrapped(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if not _mark_ssx_attack_once(engine, source_stack, source_card, card_id):
            return True
        return bool(handler(engine, owner, source_card, source_stack, ctx))

    def _on_tap_bridge(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if source_stack is None or source_card is None or source_card is source_stack.top_card or (ctx.get('tapped_stack_id') != source_stack.instance_id) or (engine.state.pending_attacker_id != source_stack.instance_id):
            return False
        if not _mark_ssx_attack_once(engine, source_stack, source_card, card_id):
            return False
        handler(engine, owner, source_card, source_stack, ctx)
        return engine._has_active_choice_or_game_over()
    register_trigger_handler(card_id, 'ON_ATTACK', _on_attack_wrapped, workstream=WS)
    register_trigger_handler(card_id, 'ON_TAP', _on_tap_bridge, workstream=WS)

def _enqueue_under_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, count: int) -> None:
    if count <= 0:
        return
    enqueued_ids: set[int] = set()
    if source_stack is not None and (not source_stack.is_sealed) and engine._stack_has_dsl_trigger(owner, source_stack, 'ON_UNDER_LEAVE'):
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=source_stack.top_card, source_stack_id=source_stack.instance_id, payload={'count': count})
        enqueued_ids.add(source_stack.instance_id)
    for ally in list(owner.battle_zone):
        if ally.instance_id in enqueued_ids or ally.is_sealed:
            continue
        if engine._stack_has_dsl_trigger(owner, ally, 'ON_UNDER_LEAVE'):
            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=ally.top_card, source_stack_id=ally.instance_id, payload={'count': count})

def _run_under_ssx(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, source_card: CardInstance | None, trigger: str, ctx: dict[str, Any]) -> bool:
    if engine._has_active_choice_or_game_over() or source_stack is None or (not source_stack.under_cards):
        return engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None
    allow_fr = bool(ctx.get('allow_final_revolution', False))
    allow_ddd = bool(ctx.get('allow_ddd_only', False))
    ssx_acts: list[EffectAction] = []
    for uc in list(source_stack.under_cards):
        uc_fn = get_trigger_handler(uc.card_id, trigger)
        if uc_fn is not None:
            uc_fn(engine, owner, uc, source_stack, ctx)
            if engine._has_active_choice_or_game_over():
                return True
            continue
        uc_spec = get_compiled_spec(uc.card_def)
        for a in uc_spec.ssx_actions:
            if a.trigger == trigger and (not a.is_final_revolution or allow_fr) and (not a.is_ddd_only or allow_ddd):
                ssx_acts.append(a)
    if not ssx_acts:
        return False
    return _execute_action_list(engine, owner, source_stack.top_card.name, ssx_acts, source_stack, source_card=source_card, allow_interactive=bool(ctx.get('allow_interactive', True)), return_phase=str(ctx.get('return_phase', engine.state.phase)), return_decision_player=ctx.get('return_decision_player', engine.state.decision_player), resume_attack_ctx=ctx.get('resume_attack_ctx'))

def _replace_chokon_raid_spec(spec: CardEffectSpec, **extra: Any) -> CardEffectSpec:
    cleaned = [a for a in spec.actions if not (a.trigger == 'ON_PLAY' and a.op in ('REVEAL_TOP_PLAY_OR_BOTTOM', 'CHOKON_RAID'))]
    raid_act = EffectAction(trigger='ON_PLAY', op='CHOKON_RAID', look_n=3, optional=True)
    return patch_spec(spec, chokon_raid=3, actions=(raid_act, *cleaned), **extra)

def _remove_stack_to_zone(engine: 'BattleEngine', target_owner: 'PlayerZoneState', stack: ElementStack, dest: str) -> bool:
    if stack not in target_owner.battle_zone:
        return False
    if dest == 'GRAVE':
        engine._destroy_stack(target_owner, stack)
        return True
    if engine._has_leave_immunity(target_owner, stack):
        return False
    if stack.top_card.card_def.is_g_neo and stack.is_evolution:
        moved = list(stack.under_cards)
        stack.under_cards.clear()
        for c in moved:
            c.tapped = False
            if dest == 'HAND':
                target_owner.hand.append(c)
            elif dest == 'MANA':
                engine._put_to_mana(target_owner, c)
            elif dest == 'SHIELD':
                target_owner.shields.append(c)
            elif dest == 'ABYSS':
                target_owner.abyss_zone.append(c)
            else:
                target_owner.deck.append(c)
        if moved and engine._stack_has_dsl_trigger(target_owner, stack, 'ON_UNDER_LEAVE'):
            engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=stack.top_card, source_stack_id=stack.instance_id, payload={'count': len(moved)})
        return True
    if stack.under_cards and any((get_compiled_spec(c.card_def).ssx_leave_under_to_grave for c in stack.all_cards())):
        moved = list(stack.under_cards)
        stack.under_cards.clear()
        for c in moved:
            c.tapped = False
            target_owner.graveyard.append(c)
        return True
    target_owner.battle_zone.remove(stack)
    target_owner.cannot_leave_until.pop(stack.instance_id, None)
    for c in stack.all_cards():
        c.tapped = False
        if dest == 'HAND':
            target_owner.hand.append(c)
        elif dest == 'MANA':
            engine._put_to_mana(target_owner, c)
        elif dest == 'SHIELD':
            target_owner.shields.append(c)
        elif dest == 'ABYSS':
            target_owner.abyss_zone.append(c)
        else:
            target_owner.deck.append(c)
    return True

def _is_spell_card(cd: CardDef) -> bool:
    return cd.card_type == CardType.SPELL or bool(cd.spell_side_text)

def _is_non_creature_playable(cd: CardDef, max_cost: int) -> bool:
    if cd.card_type != CardType.CREATURE and cd.cost <= max_cost:
        return True
    if cd.spell_side_text and cd.spell_side_cost is not None and (cd.spell_side_cost <= max_cost):
        return True
    return False

def _deploy_card_to_bz(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, src_list: list[CardInstance], from_zone: str, ctx: dict[str, Any], *, tapped: bool=False, suppress_enter: bool=False) -> ElementStack | None:
    if card in src_list:
        src_list.remove(card)
    card.tapped = False
    if suppress_enter:
        if len(owner.battle_zone) >= MAX_BZ_SLOTS:
            src_list.append(card)
            return None
        iid = owner.next_instance_id
        owner.next_instance_id += 1
        stk = ElementStack(instance_id=iid, top_card=card, tapped=tapped, entered_turn=owner.turn_count, entered_global_turn=engine.state.global_turn)
        owner.battle_zone.append(stk)
        return stk
    if card.card_def.card_type == CardType.CREATURE:
        before_ids = {s.instance_id for s in owner.battle_zone}
        engine._deploy_creature_with_neo_choice(owner, card, from_zone=from_zone, return_phase=str(ctx.get('return_phase', engine.state.phase)), return_decision_player=ctx.get('return_decision_player', owner.player_id))
        for s in owner.battle_zone:
            if s.instance_id not in before_ids:
                if tapped:
                    s.tapped = True
                return s
        return owner.battle_zone[-1] if owner.battle_zone else None
    if len(owner.battle_zone) >= MAX_BZ_SLOTS:
        src_list.append(card)
        return None
    iid = owner.next_instance_id
    owner.next_instance_id += 1
    stk = ElementStack(instance_id=iid, top_card=card, tapped=tapped, entered_turn=owner.turn_count, entered_global_turn=engine.state.global_turn)
    owner.battle_zone.append(stk)
    engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=card, source_stack_id=stk.instance_id)
    return stk

def _run_chokon_raid_then_followup(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, source_name: str, ctx: dict[str, Any], *, followup_effect_id: str='') -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or (not owner.deck):
        return False
    rev = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    cands = [c for c in rev if can_be_chokon_raid_source(source_stack.top_card.card_def, c.card_def)]
    if not cands:
        for c in rev:
            c.tapped = False
            owner.deck.append(c)
        return False
    if not ctx.get('allow_interactive', True):
        chosen = max(cands, key=lambda c: c.card_def.cost)
        chosen.tapped = False
        source_stack.add_under_cards([chosen])
        for c in rev:
            if c is not chosen:
                c.tapped = False
                owner.deck.append(c)
        return False
    _open_choice(engine, owner, effect_id='W04_CHOKON_RAID', choice_kind='CARD', source_name=source_name, prompt=f'超魂レイド：{source_name}の下に置く進化元カードを1枚選んでください（任意）', candidates=cands, candidate_labels=[f'[下に置く] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='下に置かない（すべて山札の下へ）', ctx=ctx, pool=rev, meta={'stack_id': source_stack.instance_id, 'followup': followup_effect_id})
    return True

def _resolve_w04_chokon_raid(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        chosen = pc.candidates[idx]
        stk = me.find_stack(int(pc.meta.get('stack_id', -1)))
        if stk is not None:
            chosen.tapped = False
            stk.add_under_cards([chosen])
            for rem in pc.pool:
                if rem is not chosen:
                    rem.tapped = False
                    me.deck.append(rem)
        else:
            for rem in pc.pool:
                rem.tapped = False
                me.deck.append(rem)
    else:
        for rem in pc.pool:
            rem.tapped = False
            me.deck.append(rem)
    followup = pc.meta.get('followup', '')
    if followup == 'dm25rp2_s04_destroy_le3':
        cands = _targetable_opp_stacks(engine, opp, pred=lambda s: s.top_card.card_def.cost <= 3)
        if cands:
            _open_choice(engine, me, effect_id='W04_DM25RP2_S04_DESTROY', choice_kind='STACK', source_name=pc.source_card_name, prompt='相手のコスト3以下のクリーチャーを1体選び破壊する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
            return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W04_CHOKON_RAID', _resolve_w04_chokon_raid)
register_spec_override('dm25rp2_or1', lambda cd, sp: _replace_chokon_raid_spec(sp, g_neo=True, mach_fighter=True, slayer=True, breakers=2), workstream=WS)

def _vridgard_on_under_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    count = max(1, int(ctx.get('count', 1)))
    src_sid = source_stack.instance_id if source_stack is not None else -1
    if not ctx.get('allow_interactive', True):
        for _ in range(count):
            if opp.hand:
                c = opp.hand.pop(0)
                c.tapped = False
                opp.graveyard.append(c)
            if opp.shields:
                engine._break_shields(owner, opp, 1, attacker=source_stack, allow_choose=bool(ctx.get('allow_interactive', True)))
        return True
    if opp.hand:
        if len(opp.hand) > 1:
            _open_choice(engine, owner, effect_id='W04_VRIDGARD_OPP_DISCARD', choice_kind='CARD', source_name='究極の虚 ジャシン＝ヴリドガルド', prompt='相手は自身の手札を1枚選んで捨てる', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'remaining': count - 1, 'source_stack_id': src_sid}, decision_player=opp.player_id)
            return True
        c = opp.hand.pop(0)
        c.tapped = False
        opp.graveyard.append(c)
    if opp.shields:
        _open_choice(engine, owner, effect_id='W04_VRIDGARD_OPT_BREAK', choice_kind='MODE', source_name='究極の虚 ジャシン＝ヴリドガルド', prompt='相手のシールドを1つブレイクしますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=['シールドを1つブレイクする'], allow_pass=True, pass_label='ブレイクしない', ctx=ctx, meta={'remaining': count - 1, 'source_stack_id': src_sid})
        return True
    if count > 1:
        next_ctx = dict(ctx)
        next_ctx['count'] = count - 1
        return _vridgard_on_under_leave(engine, owner, source_card, source_stack, next_ctx)
    return True

def _resolve_vridgard_opp_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    chosen = pc.candidates[int(act['index'])]
    if chosen in me.hand:
        me.hand.remove(chosen)
        chosen.tapped = False
        me.graveyard.append(chosen)
    v_owner = engine.state.players[int(pc.meta.get('owner_id', 1 - me.player_id))]
    rem = int(pc.meta.get('remaining', 0))
    src_sid = int(pc.meta.get('source_stack_id', -1))
    if me.shields:
        _open_choice(engine, v_owner, effect_id='W04_VRIDGARD_OPT_BREAK', choice_kind='MODE', source_name=pc.source_card_name, prompt='相手のシールドを1つブレイクしますか？（任意）', candidates=[v_owner.battle_zone[0].top_card] if v_owner.battle_zone else [chosen], candidate_labels=['シールドを1つブレイクする'], allow_pass=True, pass_label='ブレイクしない', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem, 'source_stack_id': src_sid})
        return True
    engine._finish_effect_choice(pc)
    if rem > 0:
        src_stk = v_owner.find_stack(src_sid) if src_sid >= 0 else None
        _vridgard_on_under_leave(engine, v_owner, src_stk.top_card if src_stk else None, src_stk, {'count': rem, 'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True

def _resolve_vridgard_opt_break(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = int(pc.meta.get('remaining', 0))
    src_sid = int(pc.meta.get('source_stack_id', -1))
    src_stk = me.find_stack(src_sid) if src_sid >= 0 else None
    engine._finish_effect_choice(pc)
    if act.get('kind') != 'PASS' and opp.shields:
        engine._break_shields(me, opp, 1, attacker=src_stk)
    if rem > 0 and engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
        _vridgard_on_under_leave(engine, me, src_stk.top_card if src_stk else None, src_stk, {'count': rem, 'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True
register_trigger_handler('dm25rp2_or1', 'ON_UNDER_LEAVE', _vridgard_on_under_leave, workstream=WS)
register_choice_handler('W04_VRIDGARD_OPP_DISCARD', _resolve_vridgard_opp_discard)
register_choice_handler('W04_VRIDGARD_OPT_BREAK', _resolve_vridgard_opt_break)
register_spec_override('dm25rp2_s04', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, breakers=2), workstream=WS)

def _dm25rp2_s04_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    paused = _run_chokon_raid_then_followup(engine, owner, source_stack, '魔誕の邪蹄ベル・ヘル・デ・ガウル', ctx, followup_effect_id='dm25rp2_s04_destroy_le3')
    if paused:
        return True
    cands = _targetable_opp_stacks(engine, opp, pred=lambda s: s.top_card.card_def.cost <= 3)
    if cands:
        if ctx.get('allow_interactive', True) and len(cands) > 1:
            _open_choice(engine, owner, effect_id='W04_DM25RP2_S04_DESTROY', choice_kind='STACK', source_name='魔誕の邪蹄ベル・ヘル・デ・ガウル', prompt='相手のコスト3以下のクリーチャーを1体選び破壊する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
            return True
        engine._destroy_stack(opp, cands[0])
    return True

def _resolve_dm25rp2_s04_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True

def _dm25rp2_s04_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        top = owner.deck.pop(0)
        cd = top.card_def
        is_demon = any(('デーモン・コマンド' in r for r in cd.races))
        if cd.card_type != CardType.SPELL and cd.cost <= 7 and (cd.is_neo_creature() or is_demon):
            _deploy_card_to_bz(engine, owner, top, [], 'DECK', ctx)
        else:
            top.tapped = False
            owner.graveyard.append(top)
    _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK', ctx)
    return True
register_trigger_handler('dm25rp2_s04', 'ON_PLAY', _dm25rp2_s04_on_play, workstream=WS)
register_trigger_handler('dm25rp2_s04', 'ON_ATTACK', _dm25rp2_s04_on_attack, workstream=WS)
register_choice_handler('W04_DM25RP2_S04_DESTROY', _resolve_dm25rp2_s04_destroy)
register_spec_override('dm25rp2_003', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, blocker=True, breakers=2), workstream=WS)

def _dm25rp2_003_snapshot_under(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if target is holder_stack and target.top_card.card_id == 'dm25rp2_003':
        snaps: dict[int, list[int]] = getattr(owner, '_w04_riring_under_uids', {})
        snaps[target.top_card.uid] = [c.uid for c in target.under_cards]
        setattr(owner, '_w04_riring_under_uids', snaps)
    return False

def _dm25rp2_003_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    under_cards: list[CardInstance] = []
    snaps: dict[int, list[int]] = getattr(owner, '_w04_riring_under_uids', {})
    snap_uids = snaps.pop(source_card.uid, None) if source_card is not None else None
    if snap_uids is not None:
        uid_set = set(snap_uids)
        under_cards = [c for c in owner.graveyard if c.uid in uid_set]
    elif source_stack is not None and source_stack.under_cards:
        under_cards = [c for c in source_stack.under_cards if c in owner.graveyard]
    if not under_cards:
        return True
    revivable = [c for c in under_cards if c in owner.graveyard and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= 5)]
    if ctx.get('allow_interactive', True) and revivable and (len(owner.battle_zone) < MAX_BZ_SLOTS):
        _open_choice(engine, owner, effect_id='W04_RIRING_REVIVE', choice_kind='CARD', source_name='深淵の侵鈴 リリン＝リリンカーン', prompt='下にあったカードからコスト合計5以下になるよう好きな数クリーチャーを出してもよい（残りは手札へ）', candidates=revivable, allow_pass=True, pass_label='出さずに残りを手札へ', ctx=ctx, meta={'remaining_uids': [c.uid for c in under_cards], 'budget': 5})
        return True
    rem_budget = 5
    revived: list[CardInstance] = []
    for c in list(under_cards):
        if c in owner.graveyard and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= rem_budget) and (len(owner.battle_zone) < MAX_BZ_SLOTS):
            _deploy_card_to_bz(engine, owner, c, owner.graveyard, 'GRAVE', ctx)
            rem_budget -= c.card_def.cost
            revived.append(c)
    for c in list(under_cards):
        if c not in revived and c in owner.graveyard:
            owner.graveyard.remove(c)
            c.tapped = False
            owner.hand.append(c)
    return True

def _resolve_riring_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem_uids: list[int] = list(pc.meta.get('remaining_uids', []))
    budget = int(pc.meta.get('budget', 0))
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard and chosen.card_def.cost <= budget and (len(me.battle_zone) < MAX_BZ_SLOTS):
            _deploy_card_to_bz(engine, me, chosen, me.graveyard, 'GRAVE', {'return_phase': pc.return_phase})
            budget -= chosen.card_def.cost
            rem_uids = [u for u in rem_uids if u != chosen.uid]
        next_cands = [c for c in me.graveyard if c.uid in rem_uids and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= budget)]
        if next_cands and len(me.battle_zone) < MAX_BZ_SLOTS and (engine.state.phase != 'EFFECT_CHOICE'):
            _open_choice(engine, me, effect_id='W04_RIRING_REVIVE', choice_kind='CARD', source_name=pc.source_card_name, prompt=f'さらに出すクリーチャーを選択（残りコスト合計{budget}以下、パスで残りを手札へ）', candidates=next_cands, allow_pass=True, pass_label='終了して残りを手札へ', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining_uids': rem_uids, 'budget': budget})
            return True
    for c in list(me.graveyard):
        if c.uid in rem_uids:
            me.graveyard.remove(c)
            c.tapped = False
            me.hand.append(c)
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp2_003', 'ON_DESTROY', _dm25rp2_003_snapshot_under, workstream=WS)
register_trigger_handler('dm25rp2_003', 'ON_DESTROY', _dm25rp2_003_on_destroy, workstream=WS)
register_choice_handler('W04_RIRING_REVIVE', _resolve_riring_revive)
register_spec_override('dm25rp2_005', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, powered_breaker=True, power_bonus_per_under_card=8000), workstream=WS)

def _dm25rp2_005_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    gt = engine.state.global_turn
    baruga_pw = engine._stack_effective_power(owner, source_stack) if source_stack is not None else source_card.card_def.power or 0 if source_card is not None else 0
    prev_gt = getattr(owner, '_baruga_protect_gt', -1)
    prev_pw = getattr(owner, '_baruga_power_threshold', 0) if prev_gt == gt else 0
    threshold = max(prev_pw, baruga_pw)
    setattr(owner, '_baruga_protect_gt', gt)
    setattr(owner, '_baruga_power_threshold', threshold)
    if source_stack is not None:
        setattr(owner, '_baruga_stack_id', source_stack.instance_id)
    opp = _opp(engine, owner)
    for os_ in opp.battle_zone:
        if _is_creature_stack(engine, opp, os_) and engine._stack_effective_power(opp, os_) < threshold:
            setattr(os_, 'w03_cant_attack_players_turn', gt)
    _run_chokon_raid_then_followup(engine, owner, source_stack, 'BARUGA-雷増88', ctx)
    return True

def _dm25rp2_005_can_attack_player(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool | None:
    if player.player_id == holder_owner.player_id:
        return None
    gt = engine.state.global_turn
    if getattr(holder_owner, '_baruga_protect_gt', -1) == gt:
        baruga_pw = max(engine._stack_effective_power(holder_owner, holder_stack), int(getattr(holder_owner, '_baruga_power_threshold', 0)))
        if engine._stack_effective_power(player, target) < baruga_pw:
            return False
    return None

def _dm25rp2_005_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool | None:
    if player.player_id == holder_owner.player_id:
        return None
    gt = engine.state.global_turn
    if getattr(holder_owner, '_baruga_protect_gt', -1) == gt:
        baruga_pw = max(engine._stack_effective_power(holder_owner, holder_stack), int(getattr(holder_owner, '_baruga_power_threshold', 0)))
        if engine._stack_effective_power(player, target) < baruga_pw:
            setattr(target, 'w03_cant_attack_players_turn', gt)
    return None
register_trigger_handler('dm25rp2_005', 'ON_PLAY', _dm25rp2_005_on_play, workstream=WS)
register_static_hook('dm25rp2_005', 'CAN_ATTACK', _dm25rp2_005_can_attack, workstream=WS)
register_static_hook('dm25rp2_005', 'CAN_ATTACK_PLAYER', _dm25rp2_005_can_attack_player, workstream=WS)
register_spec_override('dm25rp2_014', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, breakers=2), workstream=WS)

def _dm25rp2_014_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not source_stack.under_cards:
        return True
    targets = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s) and (s.top_card.card_def.is_neo_creature() or s.is_evolution)]
    if not targets:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_DM25RP2_014_MOVE_UNDER', choice_kind='STACK', source_name='～海獣戦車～', prompt='下のカードを移動する自分の他のNEO/進化クリーチャーを選んでください（任意）', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=True, ctx=ctx, meta={'src_stack_id': source_stack.instance_id})
        return True
    moved = list(source_stack.under_cards)
    source_stack.under_cards.clear()
    targets[0].add_under_cards(moved)
    _enqueue_under_leave(engine, owner, source_stack, len(moved))
    _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK_END', ctx)
    return True

def _resolve_dm25rp2_014_move_under(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    src_stk = me.find_stack(int(pc.meta.get('src_stack_id', -1)))
    if act.get('kind') != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        dst_stk = me.find_stack(int(tid)) if tid is not None else None
        if src_stk is not None and dst_stk is not None and src_stk.under_cards:
            moved = list(src_stk.under_cards)
            src_stk.under_cards.clear()
            dst_stk.add_under_cards(moved)
            _enqueue_under_leave(engine, me, src_stk, len(moved))
    engine._finish_effect_choice(pc)
    if src_stk is not None:
        _run_under_ssx(engine, me, src_stk, src_stk.top_card, 'ON_ATTACK_END', {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True
register_trigger_handler('dm25rp2_014', 'ON_ATTACK_END', _dm25rp2_014_on_attack_end, workstream=WS)
register_choice_handler('W04_DM25RP2_014_MOVE_UNDER', _resolve_dm25rp2_014_move_under)
for _cid, _extra in (('dm25rp2_032', {'neo_evolution': True, 'just_diver': True}), ('dm25rp2_036', {'neo_evolution': True, 'summon_from_grave': True, 'breakers': 2}), ('dm25rp2_042', {'neo_evolution': True}), ('dm25rp2_045', {'neo_evolution': True, 'breakers': 2})):
    register_spec_override(_cid, lambda cd, sp, ex=_extra: _replace_chokon_raid_spec(sp, **ex), workstream=WS)
register_spec_override('dm25rp2_050', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, alt_summon_cost=3, alt_summon_civs=Civ.LIGHT | Civ.FIRE | Civ.NATURE, summon_from_mana=False), workstream=WS)

def _dm25rp2_050_can_summon_from_mana(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> bool:
    return card.card_id == 'dm25rp2_050' and len(player.battle_zone) == 0
register_static_hook('dm25rp2_050', 'CAN_SUMMON_FROM_MANA', _dm25rp2_050_can_summon_from_mana, workstream=WS)

def _dm25rp2_050_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> tuple[int, Civ] | None:
    if holder_stack is None and card.card_id == 'dm25rp2_050' and (len(player.battle_zone) == 0):
        return (3, Civ.LIGHT | Civ.FIRE | Civ.NATURE)
    return None
register_static_hook('dm25rp2_050', 'COST_MOD', _dm25rp2_050_cost_mod, workstream=WS)
register_spec_override('dm25rp2_dm1', lambda cd, sp: _replace_chokon_raid_spec(sp, neo_evolution=True, breakers=3, alt_summon_cost=5, alt_summon_civs=Civ.LIGHT | Civ.WATER | Civ.NATURE), workstream=WS)

def _dm25rp2_dm1_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> tuple[int, Civ] | None:
    if holder_stack is None and card.card_id == 'dm25rp2_dm1':
        ac_cnt = sum((1 for c in player.mana_zone if any(('エンジェル・コマンド' in r for r in c.card_def.races))))
        if ac_cnt >= 3:
            return (5, Civ.LIGHT | Civ.WATER | Civ.NATURE)
    return None

def _dm25rp2_dm1_can_cast_spell(engine: 'BattleEngine', player: 'PlayerZoneState', holder_owner: 'PlayerZoneState', holder_stack: ElementStack, spell_cost: int | None=None, spell_card: CardInstance | None=None) -> bool | None:
    if player.player_id == holder_owner.player_id:
        return None
    if spell_card is not None:
        cd = spell_card.card_def if isinstance(spell_card, CardInstance) else spell_card
        sp_civs = cd.spell_side_civs if getattr(cd, 'spell_side_civs', Civ.NONE) else cd.civs
        return bool(sp_civs & Civ.LIGHT)

    def _is_light_spell(c: CardInstance) -> bool:
        if not _is_spell_card(c.card_def):
            return False
        if not bool((c.card_def.spell_side_civs or c.card_def.civs) & Civ.LIGHT):
            return False
        if spell_cost is not None:
            sc = c.card_def.spell_side_cost if c.card_def.spell_side_cost is not None else c.card_def.cost
            return sc == spell_cost
        return True
    return True if any((_is_light_spell(c) for c in player.hand)) else False

def _dm25rp2_dm1_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    draw_n = source_stack.total_cards if source_stack is not None else 1
    if ctx.get('allow_interactive', True) and owner.deck:
        _open_choice(engine, owner, effect_id='W04_ALPHADIOS_OPT_DRAW', choice_kind='MODE', source_name='王導聖霊 アルファディオス', prompt=f'カードを{draw_n}枚引きますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=[f'{draw_n}枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': draw_n, 'source_stack_id': source_stack.instance_id if source_stack else -1})
        return True
    engine._draw(owner, draw_n)
    cands = [c for c in owner.hand if c.card_def.card_type != CardType.SPELL and any(('エンジェル・コマンド' in r for r in c.card_def.races))]
    if cands:
        _deploy_card_to_bz(engine, owner, cands[0], owner.hand, 'HAND', ctx)
    _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK', ctx)
    return True

def _resolve_alphadios_opt_draw(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        engine._draw(me, int(pc.meta.get('draw_n', 1)))
    src_sid = int(pc.meta.get('source_stack_id', -1))
    src_stk = me.find_stack(src_sid) if src_sid >= 0 else None
    cands = [c for c in me.hand if c.card_def.card_type != CardType.SPELL and any(('エンジェル・コマンド' in r for r in c.card_def.races))]
    if cands:
        _open_choice(engine, me, effect_id='W04_ALPHADIOS_PLAY_AC', choice_kind='CARD', source_name=pc.source_card_name, prompt='手札からエンジェル・コマンドを1つ出してもよい（任意）', candidates=cands, allow_pass=True, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'source_stack_id': src_sid})
        return True
    engine._finish_effect_choice(pc)
    if src_stk is not None:
        _run_under_ssx(engine, me, src_stk, src_stk.top_card, 'ON_ATTACK', {'return_phase': pc.return_phase})
    return True

def _resolve_alphadios_play_ac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            _deploy_card_to_bz(engine, me, chosen, me.hand, 'HAND', {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    src_sid = int(pc.meta.get('source_stack_id', -1))
    src_stk = me.find_stack(src_sid) if src_sid >= 0 else None
    if src_stk is not None and engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
        _run_under_ssx(engine, me, src_stk, src_stk.top_card, 'ON_ATTACK', {'return_phase': pc.return_phase})
    return True
register_static_hook('dm25rp2_dm1', 'COST_MOD', _dm25rp2_dm1_cost_mod, workstream=WS)
register_static_hook('dm25rp2_dm1', 'CAN_CAST_SPELL', _dm25rp2_dm1_can_cast_spell, workstream=WS)
register_trigger_handler('dm25rp2_dm1', 'ON_ATTACK', _dm25rp2_dm1_on_attack, workstream=WS)
register_choice_handler('W04_ALPHADIOS_OPT_DRAW', _resolve_alphadios_opt_draw)
register_choice_handler('W04_ALPHADIOS_PLAY_AC', _resolve_alphadios_play_ac)
register_spec_override('dm25rp4_s03', lambda cd, sp: patch_spec(sp, g_neo=True, breakers=3, ddd_alt_cost='GRAVE_13'), workstream=WS)

def _russell_trigger(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    is_evo = source_stack is not None and source_stack.is_evolution
    labels = ['相手のマナ1枚をタップ（次の自分のターン開始までアンタップ不可）', '相手のシールドを1つブレイクする']
    if is_evo:
        labels.append('両方選ぶ')
    if ctx.get('allow_interactive', True):
        dummy = source_card or (source_stack.top_card if source_stack else None)
        _open_choice(engine, owner, effect_id='W04_RUSSELL_MODE', choice_kind='MODE', source_name='危険深淵 デンジャラス＝ラッセル', prompt='モードを選んでください' + ('（進化時は両方可）' if is_evo else ''), candidates=[dummy] * len(labels) if dummy else [], candidate_labels=labels, allow_pass=False, ctx=ctx, meta={'is_evo': is_evo})
        return True
    if is_evo or not opp.shields:
        for mc in opp.mana_zone:
            if not mc.tapped:
                mc.tapped = True
                setattr(mc, 'cannot_untap_until_global_turn', _until_my_next_turn_w04(engine, owner))
                break
    if is_evo or opp.shields:
        if opp.shields:
            engine._break_shields(owner, opp, 1, attacker=source_stack, allow_choose=bool(ctx.get('allow_interactive', True)))
    return True

def _resolve_russell_mode(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    do_mana = idx in (0, 2)
    do_break = idx in (1, 2)
    if do_mana and opp.mana_zone:
        if len(opp.mana_zone) > 1:
            _open_choice(engine, me, effect_id='W04_RUSSELL_MANA_TAP', choice_kind='CARD', source_name=pc.source_card_name, prompt='タップする相手のマナゾーンのカードを1枚選んでください', candidates=list(opp.mana_zone), candidate_labels=[f'[マナタップ] 裏向きマナ#{i + 1}' if opp.is_mana_face_down(c) else f'[マナタップ] {c.name}' for i, c in enumerate(opp.mana_zone)], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'do_break': do_break})
            return True
        target_mc = opp.mana_zone[0]
        target_mc.tapped = True
        setattr(target_mc, 'cannot_untap_until_global_turn', _until_my_next_turn_w04(engine, me))
    engine._finish_effect_choice(pc)
    if do_break and opp.shields:
        engine._break_shields(me, opp, 1)
    return True

def _resolve_russell_mana_tap(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(pc.candidates):
        target_mc = pc.candidates[idx]
        if target_mc in opp.mana_zone:
            target_mc.tapped = True
            setattr(target_mc, 'cannot_untap_until_global_turn', _until_my_next_turn_w04(engine, me))
    do_break = bool(pc.meta.get('do_break', False))
    engine._finish_effect_choice(pc)
    if do_break and opp.shields:
        engine._break_shields(me, opp, 1)
    return True
register_trigger_handler('dm25rp4_s03', 'ON_PLAY', _russell_trigger, workstream=WS)
register_trigger_handler('dm25rp4_s03', 'ON_ATTACK', _russell_trigger, workstream=WS)
register_choice_handler('W04_RUSSELL_MODE', _resolve_russell_mode)
register_choice_handler('W04_RUSSELL_MANA_TAP', _resolve_russell_mana_tap)
register_spec_override('dm25rp4_s04', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, ddd_cost=5, ddd_civs=Civ.FIRE, opp_enter_replacement_dest='GRAVE'), workstream=WS)

def _fumigardo_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> int | None:
    if holder_stack is None and card.card_id == 'dm25rp4_s04':
        gt = engine.state.global_turn
        atk_cnt = sum((1 for pl in engine.state.players for s in pl.battle_zone if s.first_attack_done_turn == gt))
        atk_cnt = max(atk_cnt, int(getattr(engine.state, 'creatures_attacked_this_turn', 0)))
        if atk_cnt > 0:
            return max(1, cost - 2 * atk_cnt)
    return None
register_static_hook('dm25rp4_s04', 'COST_MOD', _fumigardo_cost_mod, workstream=WS)
register_spec_override('dm25rp4_s05', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=3, ddd_cost=12, ddd_civs=Civ.NATURE, must_be_attacked=True), workstream=WS)

def _k999_must_be_attacked(engine: 'BattleEngine', attacker_owner: 'PlayerZoneState', attacker_stack: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool:
    if attacker_owner.player_id == holder_owner.player_id:
        return False
    return getattr(attacker_owner, 'attacks_this_turn', 0) == 0
register_static_hook('dm25rp4_s05', 'MUST_BE_ATTACKED', _k999_must_be_attacked, workstream=WS)

def _k999_eligible_mana_creatures(owner: 'PlayerZoneState') -> list[CardInstance]:
    return [c for c in owner.mana_zone if c.uid not in owner.face_down_mana_uids and c.card_def.card_type == CardType.CREATURE and (not c.card_def.is_pure_evolution())]

def _k999_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_ddd_only'):
        mana_creatures = _k999_eligible_mana_creatures(owner)
        if mana_creatures and len(owner.battle_zone) < MAX_BZ_SLOTS:
            if ctx.get('allow_interactive', True):
                _open_choice(engine, owner, effect_id='W04_K999_MANA_DEPLOY', choice_kind='CARD', source_name='「K」-9+9+9', prompt='マナゾーンから出すクリーチャーを1体選んでもよい（残り最大12体）', candidates=mana_creatures, allow_pass=True, pass_label='これ以上出さない', ctx=ctx, meta={'remaining': 12, 'do_mana_boost': True})
                return True
            for c in mana_creatures[:12]:
                if len(owner.battle_zone) >= MAX_BZ_SLOTS:
                    break
                _deploy_card_to_bz(engine, owner, c, owner.mana_zone, 'MANA', ctx, suppress_enter=True)
    for _ in range(min(2, len(owner.deck))):
        engine._put_to_mana(owner, owner.deck.pop(0))
    return True

def _resolve_k999_mana_deploy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.mana_zone and len(me.battle_zone) < MAX_BZ_SLOTS:
                _deploy_card_to_bz(engine, me, chosen, me.mana_zone, 'MANA', {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, suppress_enter=True)
        remaining = int(pc.meta.get('remaining', 12)) - 1
        next_cands = _k999_eligible_mana_creatures(me)
        if remaining > 0 and next_cands and (len(me.battle_zone) < MAX_BZ_SLOTS):
            _open_choice(engine, me, effect_id='W04_K999_MANA_DEPLOY', choice_kind='CARD', source_name=pc.source_card_name, prompt=f'マナゾーンから出すクリーチャーを1体選んでもよい（残り最大{remaining}体）', candidates=next_cands, allow_pass=True, pass_label='これ以上出さない', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': remaining, 'do_mana_boost': bool(pc.meta.get('do_mana_boost', False))})
            return True
    if pc.meta.get('do_mana_boost'):
        for _ in range(min(2, len(me.deck))):
            engine._put_to_mana(me, me.deck.pop(0))
    engine._finish_effect_choice(pc)
    return True

def _k999_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(min(2, len(owner.deck))):
        engine._put_to_mana(owner, owner.deck.pop(0))
    _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK', ctx)
    return True
register_trigger_handler('dm25rp4_s05', 'ON_PLAY', _k999_on_play, workstream=WS)
register_trigger_handler('dm25rp4_s05', 'ON_ATTACK', _k999_on_attack, workstream=WS)
register_choice_handler('W04_K999_MANA_DEPLOY', _resolve_k999_mana_deploy)
register_spec_override('dm25rp4_005', lambda cd, sp: patch_spec(sp, ddd_cost=5, ddd_civs=Civ.FIRE, neo_cost_minus=0, cost_reduction_amount=0, cost_reduction_target='', peek_top_deck=1, summon_from_deck_top=True), workstream=WS)

def _muroku_deck_top_summon_grant(engine: 'BattleEngine', player: 'PlayerZoneState', holder_owner: 'PlayerZoneState', holder_stack: ElementStack, card: CardInstance | None=None) -> bool:
    if player.player_id != holder_owner.player_id or engine.state.turn_player != holder_owner.player_id:
        return False
    if card is not None:
        return card.card_def.is_neo_creature()
    return bool(player.deck and player.deck[0].card_def.is_neo_creature())
register_static_hook('dm25rp4_005', 'DECK_TOP_SUMMON_GRANT', _muroku_deck_top_summon_grant, workstream=WS)

def _muroku_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> int | None:
    if holder_stack is not None and player.player_id == holder_owner.player_id and card.card_def.is_neo_creature():
        return max(1, cost - 1)
    return None

def _muroku_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_ddd_only') or source_stack is None or source_stack not in owner.battle_zone:
        return True
    cands: list[CardInstance] = []
    sources: list[str] = []
    for c in owner.hand:
        cd = c.card_def
        if cd.cost <= 7 and (cd.is_neo_creature() or cd.is_pure_evolution()) and source_stack.can_be_evolved_on(cd):
            cands.append(c)
            sources.append('HAND')
    if owner.deck:
        top = owner.deck[0]
        cd = top.card_def
        if cd.cost <= 7 and (cd.is_neo_creature() or cd.is_pure_evolution()) and source_stack.can_be_evolved_on(cd):
            cands.append(top)
            sources.append('DECK')
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_MUROKU_EVOLVE', choice_kind='CARD', source_name='仙界の闘神将 ムロク', prompt='ムロクの上に重ねるコスト7以下の進化クリーチャーを選んでください（任意）', candidates=cands, candidate_labels=[f'[{s}] {c.name}（コスト{c.card_def.cost}）' for c, s in zip(cands, sources)], allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id, 'sources': sources})
        return True
    chosen, src_zone = (cands[0], sources[0])
    if src_zone == 'HAND' and chosen in owner.hand:
        owner.hand.remove(chosen)
    elif src_zone == 'DECK' and owner.deck and (owner.deck[0] is chosen):
        owner.deck.pop(0)
    source_stack.evolve_on_top(chosen, owner.turn_count, engine.state.global_turn)
    engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=source_stack.instance_id)
    return True

def _resolve_muroku_evolve(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        chosen = pc.candidates[idx]
        src_zone = pc.meta.get('sources', [])[idx]
        stk = me.find_stack(int(pc.meta.get('stack_id', -1)))
        if stk is not None:
            if src_zone == 'HAND' and chosen in me.hand:
                me.hand.remove(chosen)
            elif src_zone == 'DECK' and me.deck and (me.deck[0] is chosen):
                me.deck.pop(0)
            stk.evolve_on_top(chosen, me.turn_count, engine.state.global_turn)
            engine._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp4_005', 'COST_MOD', _muroku_cost_mod, workstream=WS)
register_trigger_handler('dm25rp4_005', 'ON_PLAY', _muroku_on_play, workstream=WS)
register_choice_handler('W04_MUROKU_EVOLVE', _resolve_muroku_evolve)
register_spec_override('dm25rp4_007', lambda cd, sp: patch_spec(sp, ddd_cost=6, ddd_civs=Civ.LIGHT | Civ.FIRE | Civ.NATURE), workstream=WS)

def _asebi_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_ddd_only'):
        for s in owner.battle_zone:
            if _is_creature_stack(engine, owner, s):
                cur_pw = engine._stack_effective_power(owner, s)
                s.power_mod_turn += cur_pw
                s.powered_breaker_until_turn = max(s.powered_breaker_until_turn, owner.turn_count)
                s.granted_win_all_battles_until_turn = max(s.granted_win_all_battles_until_turn, owner.turn_count)
                setattr(s, '_w04_asebi_pb_global_turn', engine.state.global_turn)
    return True

def _asebi_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int | None:
    if owner.player_id == holder_owner.player_id and getattr(target, '_w04_asebi_pb_global_turn', -1) >= engine.state.global_turn:
        pw = engine._stack_effective_power(owner, target)
        return max(base, 1 + pw // 6000)
    return None

def _asebi_on_opp_free_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    max_cost = int(ctx.get('played_cost', 99))
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= max_cost]
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_ASEBI_MANA_PLAY', choice_kind='CARD', source_name='アセビ with 9OD-2', prompt=f'マナゾーンからコスト{max_cost}以下のクリーチャーを1体出してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    _deploy_card_to_bz(engine, owner, cands[0], owner.mana_zone, 'MANA', ctx)
    return True

def _resolve_asebi_mana_play(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.mana_zone:
            _deploy_card_to_bz(engine, me, chosen, me.mana_zone, 'MANA', {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp4_007', 'BREAKERS_MOD', _asebi_breakers_mod, workstream=WS)
register_trigger_handler('dm25rp4_007', 'ON_PLAY', _asebi_on_play, workstream=WS)
register_trigger_handler('dm25rp4_007', 'ON_OPP_FREE_PLAY', _asebi_on_opp_free_play, workstream=WS)
register_choice_handler('W04_ASEBI_MANA_PLAY', _resolve_asebi_mana_play)
register_spec_override('dm25rp4_015', lambda cd, sp: patch_spec(sp, blocker=True, ddd_cost=6, ddd_civs=Civ.LIGHT | Civ.WATER | Civ.DARKNESS, actions=()), workstream=WS)

def _gaigaku_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_ddd_only'):
        return True
    cands: list[CardInstance] = []
    zones: list[str] = []
    for c in owner.hand:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 6:
            cands.append(c)
            zones.append('HAND')
    for c in owner.graveyard:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 6:
            cands.append(c)
            zones.append('GRAVE')
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_GAIGAKU_SUMMON', choice_kind='CARD', source_name='～その怪物、害悪なり～', prompt='手札または墓地からコスト6以下のクリーチャーを1体召喚してもよい（出た時能力2回発動）', candidates=cands, candidate_labels=[f'[{z}] {c.name}（コスト{c.card_def.cost}）' for c, z in zip(cands, zones)], allow_pass=True, ctx=ctx, meta={'zones': zones})
        return True
    chosen, z = (cands[0], zones[0])
    src_list = owner.hand if z == 'HAND' else owner.graveyard
    stk = _deploy_card_to_bz(engine, owner, chosen, src_list, z, ctx)
    if stk is not None:
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
    return True

def _resolve_gaigaku_summon(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        chosen = pc.candidates[idx]
        z = pc.meta.get('zones', [])[idx]
        src_list = me.hand if z == 'HAND' else me.graveyard
        deploy_zone = 'HAND' if z == 'HAND' else 'GRAVE_SUMMON'
        if chosen in src_list:
            stk = _deploy_card_to_bz(engine, me, chosen, src_list, deploy_zone, {'return_phase': pc.return_phase})
            if stk is not None:
                engine._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen, source_stack_id=stk.instance_id)
    engine._finish_effect_choice(pc)
    return True

def _gaigaku_on_cast_spell(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    caster_id = ctx.get('caster_id')
    if caster_id is None or int(caster_id) != owner.player_id:
        if ctx.get('allow_interactive', True) and owner.deck:
            _open_choice(engine, owner, effect_id='W04_OPT_DRAW_N', choice_kind='MODE', source_name='～その怪物、害悪なり～', prompt='カードを1枚引きますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=['1枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': 1})
            return True
        engine._draw(owner, 1)
    return True

def _resolve_w04_opt_draw_n(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        engine._draw(me, int(pc.meta.get('draw_n', 1)))
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_015', 'ON_PLAY', _gaigaku_on_play, workstream=WS)
register_trigger_handler('dm25rp4_015', 'ON_CAST_SPELL', _gaigaku_on_cast_spell, workstream=WS)
register_choice_handler('W04_GAIGAKU_SUMMON', _resolve_gaigaku_summon)
register_choice_handler('W04_OPT_DRAW_N', _resolve_w04_opt_draw_n)
register_spec_override('dm25rp4_019', lambda cd, sp: patch_spec(sp, slayer=True, ddd_cost=6, ddd_civs=Civ.WATER | Civ.DARKNESS | Civ.FIRE, actions=()), workstream=WS)

def _svelnir_ddd_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_ddd_only'):
        return True
    engine._draw(owner, 2)
    if ctx.get('allow_interactive', True) and len(owner.hand) > 1:
        _open_choice(engine, owner, effect_id='W04_SVELNIR_DISCARD', choice_kind='CARD', source_name='愛馬 デンジャラス=スベルニル', prompt='捨てる自分の手札を1枚選んでください', candidates=list(owner.hand), allow_pass=False, ctx=ctx)
        return True
    if owner.hand:
        disc = owner.hand.pop(0)
        disc.tapped = False
        owner.graveyard.append(disc)
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 8]
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_SVELNIR_REVIVE', choice_kind='CARD', source_name='愛馬 デンジャラス=スベルニル', prompt='墓地からコスト8以下のクリーチャーを1体出し、SAを与えてもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    stk = _deploy_card_to_bz(engine, owner, cands[0], owner.graveyard, 'GRAVE', ctx)
    if stk is not None:
        stk.temp_sa_turn = owner.turn_count
        owner.sa_granted_ids.add(stk.instance_id)
    return True

def _resolve_svelnir_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    chosen = pc.candidates[int(act['index'])]
    if chosen in me.hand:
        me.hand.remove(chosen)
        chosen.tapped = False
        me.graveyard.append(chosen)
    cands = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 8]
    if cands:
        _open_choice(engine, me, effect_id='W04_SVELNIR_REVIVE', choice_kind='CARD', source_name=pc.source_card_name, prompt='墓地からコスト8以下のクリーチャーを1体出し、SAを与えてもよい（任意）', candidates=cands, allow_pass=True, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    engine._finish_effect_choice(pc)
    return True

def _resolve_svelnir_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard:
            stk = _deploy_card_to_bz(engine, me, chosen, me.graveyard, 'GRAVE', {'return_phase': pc.return_phase})
            if stk is not None:
                stk.temp_sa_turn = me.turn_count
                me.sa_granted_ids.add(stk.instance_id)
    engine._finish_effect_choice(pc)
    return True

def _svelnir_on_opp_free_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if opp.hand:
        idx = engine.rng.randrange(len(opp.hand)) if hasattr(engine, 'rng') else 0
        c = opp.hand.pop(idx)
        c.tapped = False
        opp.graveyard.append(c)
    return True
register_trigger_handler('dm25rp4_019', 'ON_PLAY', _svelnir_ddd_on_play, workstream=WS)
register_trigger_handler('dm25rp4_019', 'ON_OPP_FREE_PLAY', _svelnir_on_opp_free_play, workstream=WS)
register_choice_handler('W04_SVELNIR_DISCARD', _resolve_svelnir_discard)
register_choice_handler('W04_SVELNIR_REVIVE', _resolve_svelnir_revive)
register_spec_override('dm25rp4_021', lambda cd, sp: patch_spec(sp, guardman=True, ddd_cost=6, ddd_civs=Civ.DARKNESS | Civ.FIRE | Civ.NATURE, actions=()), workstream=WS)

def _dangerous_worm_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_ddd_only'):
        return True
    grave_cands = [c for c in owner.graveyard if c.card_def.card_type != CardType.SPELL and c.card_def.cost <= 4]
    mana_cands = [c for c in owner.mana_zone if c.card_def.card_type != CardType.SPELL and c.card_def.cost <= 4]
    if ctx.get('allow_interactive', True):
        if grave_cands and len(owner.battle_zone) < MAX_BZ_SLOTS:
            _open_choice(engine, owner, effect_id='W04_WORM_DDD_DEPLOY', choice_kind='CARD', source_name='魔誕妖蟲デンジャラス・ワーム', prompt='墓地からコスト4以下のエレメントを1つ出してもよい（任意）', candidates=grave_cands, allow_pass=True, ctx=ctx, meta={'stage': 'GRAVE'})
            return True
        if mana_cands and len(owner.battle_zone) < MAX_BZ_SLOTS:
            _open_choice(engine, owner, effect_id='W04_WORM_DDD_DEPLOY', choice_kind='CARD', source_name='魔誕妖蟲デンジャラス・ワーム', prompt='マナゾーンからコスト4以下のエレメントを1つ出してもよい（任意）', candidates=mana_cands, allow_pass=True, ctx=ctx, meta={'stage': 'MANA'})
            return True
        return True
    if grave_cands and len(owner.battle_zone) < MAX_BZ_SLOTS:
        _deploy_card_to_bz(engine, owner, grave_cands[0], owner.graveyard, 'GRAVE', ctx)
    if mana_cands and len(owner.battle_zone) < MAX_BZ_SLOTS:
        _deploy_card_to_bz(engine, owner, mana_cands[0], owner.mana_zone, 'MANA', ctx)
    return True

def _resolve_worm_ddd_deploy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    stage = pc.meta.get('stage', 'MANA')
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        src_list = me.graveyard if stage == 'GRAVE' else me.mana_zone
        if chosen in src_list and len(me.battle_zone) < MAX_BZ_SLOTS:
            _deploy_card_to_bz(engine, me, chosen, src_list, stage, {'return_phase': pc.return_phase})
    if stage == 'GRAVE' and engine.state.phase != 'EFFECT_CHOICE' and (len(me.battle_zone) < MAX_BZ_SLOTS):
        mana_cands = [c for c in me.mana_zone if c.card_def.card_type != CardType.SPELL and c.card_def.cost <= 4]
        if mana_cands:
            _open_choice(engine, me, effect_id='W04_WORM_DDD_DEPLOY', choice_kind='CARD', source_name=pc.source_card_name, prompt='マナゾーンからコスト4以下のエレメントを1つ出してもよい（任意）', candidates=mana_cands, allow_pass=True, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'stage': 'MANA'})
            return True
    engine._finish_effect_choice(pc)
    return True

def _dangerous_worm_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_WORM_LEAVE_LOOT', choice_kind='CARD', source_name='魔誕妖蟲デンジャラス・ワーム', prompt='手札を1枚捨ててもよい（そうしたら2枚引く）', candidates=list(owner.hand), allow_pass=True, ctx=ctx)
        return True
    c = owner.hand.pop(0)
    c.tapped = False
    owner.graveyard.append(c)
    engine._draw(owner, 2)
    return True

def _resolve_worm_leave_loot(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            chosen.tapped = False
            me.graveyard.append(chosen)
            engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_021', 'ON_PLAY', _dangerous_worm_on_play, workstream=WS)
register_trigger_handler('dm25rp4_021', 'ON_DESTROY', _dangerous_worm_on_leave, workstream=WS)
register_trigger_handler('dm25rp4_021', 'ON_LEAVE', _dangerous_worm_on_leave, workstream=WS)
register_choice_handler('W04_WORM_DDD_DEPLOY', _resolve_worm_ddd_deploy)
register_choice_handler('W04_WORM_LEAVE_LOOT', _resolve_worm_leave_loot)
register_spec_override('dm25rp4_051', lambda cd, sp: patch_spec(sp, neo_evolution=True, alt_summon_cost=2, ddd_cost_reduction=2), workstream=WS)

def _himegya_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> tuple[int, Civ] | None:
    if holder_stack is None and card.card_id == 'dm25rp4_051':
        need = Civ.LIGHT | Civ.FIRE | Civ.NATURE
        if player.mana_civs() & need == need:
            return (2, Civ.NONE)
    return None
register_static_hook('dm25rp4_051', 'COST_MOD', _himegya_cost_mod, workstream=WS)
register_spec_override('dm25rp4_070', lambda cd, sp: patch_spec(sp, speed_attacker=True, ddd_alt_cost='DISCARD_1', ddd_civs=Civ.FIRE), workstream=WS)
register_spec_override('dm25rp4_dm1', lambda cd, sp: patch_spec(sp, g_neo=True, breakers=3, mach_fighter=False, speed_attacker=False, ddd_cost=8, ddd_civs=Civ.NONE, ddd_requires_mana_civs=Civ.LIGHT | Civ.FIRE | Civ.NATURE, ddd_cost_reduce_by_attacker_cost=True, actions=()), workstream=WS)

def _dogiragon_oudo_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool | None:
    if player.player_id == holder_owner.player_id and target is not holder_stack and _is_creature_stack(engine, player, target) and target.top_card.card_def.is_multicolor():
        if target.entered_turn == player.turn_count:
            target.granted_mf_until_turn = max(getattr(target, 'granted_mf_until_turn', -1), engine.state.global_turn)
        if not target.tapped:
            return True
    return None

def _dogiragon_oudo_grant_mf(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> bool:
    return player.player_id == holder_owner.player_id and target is not holder_stack and _is_creature_stack(engine, player, target) and target.top_card.card_def.is_multicolor()

def _dogiragon_oudo_escape_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if getattr(engine, '_skip_escape_active', False):
        return False
    if target is not holder_stack and _is_creature_stack(engine, owner, target) and target.top_card.card_def.is_multicolor() and owner.shields:
        return engine._open_escape_choice(owner, target, source_name=holder_stack.top_card.name)
    return False

def _dogiragon_oudo_play_or_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands: list[CardInstance] = []
    zones: list[str] = []
    for c in owner.hand:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 7 and c.card_def.is_multicolor():
            cands.append(c)
            zones.append('HAND')
    for c in owner.mana_zone:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 7 and c.card_def.is_multicolor():
            cands.append(c)
            zones.append('MANA')
    if not cands:
        _run_under_ssx(engine, owner, source_stack, source_card, str(ctx.get('trigger', 'ON_PLAY')), ctx)
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_DOGIRAGON_OUDO_PLAY', choice_kind='CARD', source_name='剣轟の団長 ドギラゴン王道', prompt='手札またはマナゾーンからコスト7以下の多色クリーチャーを1体出してもよい（任意）', candidates=cands, candidate_labels=[f'[{z}] {c.name}（コスト{c.card_def.cost}）' for c, z in zip(cands, zones)], allow_pass=True, ctx=ctx, meta={'zones': zones})
        return True
    chosen, z = (cands[0], zones[0])
    _deploy_card_to_bz(engine, owner, chosen, owner.hand if z == 'HAND' else owner.mana_zone, z, ctx)
    return True

def _resolve_dogiragon_oudo_play(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        chosen = pc.candidates[idx]
        z = pc.meta.get('zones', [])[idx]
        src = me.hand if z == 'HAND' else me.mana_zone
        if chosen in src:
            _deploy_card_to_bz(engine, me, chosen, src, z, {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp4_dm1', 'CAN_ATTACK', _dogiragon_oudo_can_attack, workstream=WS)
register_static_hook('dm25rp4_dm1', 'GRANT_MACH_FIGHTER', _dogiragon_oudo_grant_mf, workstream=WS)
register_replacement_hook('dm25rp4_dm1', 'ON_DESTROY', _dogiragon_oudo_escape_repl, workstream=WS)
register_trigger_handler('dm25rp4_dm1', 'ON_PLAY', _dogiragon_oudo_play_or_attack, workstream=WS)
register_trigger_handler('dm25rp4_dm1', 'ON_ATTACK', _dogiragon_oudo_play_or_attack, workstream=WS)
register_choice_handler('W04_DOGIRAGON_OUDO_PLAY', _resolve_dogiragon_oudo_play)
register_spec_override('dm25rp3_s01', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, ddd_cost=3, ddd_civs=Civ.LIGHT, actions=()), workstream=WS)

def _magic_chaos_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    setattr(owner, '_magic_chaos_no_destroy_until_gt', engine.state.global_turn + 1)
    return True

def _magic_chaos_destroy_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    until_gt = int(getattr(owner, '_magic_chaos_no_destroy_until_gt', -1))
    if engine.state.global_turn < until_gt and _is_creature_stack(engine, owner, target):
        return True
    return False

def _magic_chaos_maybe_shieldize(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', source_card: CardInstance | None, ctx: dict[str, Any]) -> bool:
    still_untapped = any((_is_creature_stack(engine, opp, s) and (not s.tapped) for s in opp.battle_zone))
    if not still_untapped and owner.deck:
        if ctx.get('allow_interactive', True):
            cand = source_card or owner.deck[0]
            _open_choice(engine, owner, effect_id='W04_MAGIC_CHAOS_SHIELD', choice_kind='MODE', source_name='魔法カオスマントラ', prompt='相手のアンタップクリーチャーがいません。山札の上から2枚をシールド化しますか？（任意）', candidates=[cand], candidate_labels=['山札上2枚をシールド化する'], allow_pass=True, pass_label='シールド化しない', ctx=ctx, decision_player=owner.player_id)
            return True
        for _ in range(min(2, len(owner.deck))):
            c = owner.deck.pop(0)
            c.tapped = False
            owner.shields.append(c)
    return False

def _magic_chaos_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    gt = engine.state.global_turn
    tracked_ids = getattr(owner, 'untapped_stack_ids_this_turn', None)
    if tracked_ids is not None and getattr(owner, 'untapped_stack_ids_turn', -1) == gt:
        untapped_mine = sum((1 for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and s.instance_id in tracked_ids))
    elif any((getattr(s, 'untapped_on_turn', None) is not None or getattr(s, 'last_untapped_global_turn', None) is not None for s in owner.battle_zone)):
        untapped_mine = sum((1 for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and (getattr(s, 'untapped_on_turn', -1) == gt or getattr(s, 'last_untapped_global_turn', -1) == gt)))
    else:
        untapped_mine = sum((1 for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and (not s.tapped)))
    opp_untapped = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and (not s.tapped)]
    if untapped_mine > 0 and opp_untapped:
        if ctx.get('allow_interactive', True):
            _open_choice(engine, owner, effect_id='W04_MAGIC_CHAOS_OPP_TAP', choice_kind='STACK', source_name='魔法カオスマントラ', prompt=f'タップする自身のクリーチャーを1体選ぶ（残り{min(untapped_mine, len(opp_untapped))}体）', candidates=[s.top_card for s in opp_untapped], target_instance_ids=[s.instance_id for s in opp_untapped], allow_pass=False, ctx=ctx, meta={'remaining': untapped_mine, 'effect_owner_id': owner.player_id}, decision_player=opp.player_id)
            return True
        for s in opp_untapped[:untapped_mine]:
            engine._set_stack_tapped(opp, s, True)
    _magic_chaos_maybe_shieldize(engine, owner, opp, source_card, ctx)
    return True

def _resolve_magic_chaos_opp_tap(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    eff_owner_id = int(pc.meta.get('effect_owner_id', opp.player_id))
    eff_owner = engine.state.players[eff_owner_id]
    tap_player = engine.state.players[1 - eff_owner_id]
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        target = tap_player.find_stack(tid) if tid is not None else None
        if target is not None and (not target.tapped):
            engine._set_stack_tapped(tap_player, target, True)
    remaining = int(pc.meta.get('remaining', 1)) - 1
    next_untapped = [s for s in tap_player.battle_zone if _is_creature_stack(engine, tap_player, s) and (not s.tapped)]
    next_ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'allow_interactive': True}
    if remaining > 0 and next_untapped:
        _open_choice(engine, eff_owner, effect_id='W04_MAGIC_CHAOS_OPP_TAP', choice_kind='STACK', source_name=pc.source_card_name, prompt=f'タップする自身のクリーチャーを1体選ぶ（残り{min(remaining, len(next_untapped))}体）', candidates=[s.top_card for s in next_untapped], target_instance_ids=[s.instance_id for s in next_untapped], allow_pass=False, ctx=next_ctx, meta={'remaining': remaining, 'effect_owner_id': eff_owner_id}, decision_player=tap_player.player_id)
        return True
    if _magic_chaos_maybe_shieldize(engine, eff_owner, tap_player, None, next_ctx):
        return True
    engine._finish_effect_choice(pc)
    return True

def _resolve_magic_chaos_shield(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        for _ in range(min(2, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            me.shields.append(c)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_s01', 'ON_PLAY', _magic_chaos_on_play, workstream=WS)
register_trigger_handler('dm25rp3_s01', 'ON_TURN_START', _magic_chaos_on_turn_start, workstream=WS)
register_replacement_hook('dm25rp3_s01', 'ON_DESTROY', _magic_chaos_destroy_repl, workstream=WS)
register_choice_handler('W04_MAGIC_CHAOS_OPP_TAP', _resolve_magic_chaos_opp_tap)
register_choice_handler('W04_MAGIC_CHAOS_SHIELD', _resolve_magic_chaos_shield)
register_spec_override('dm25rp3_s02', lambda cd, sp: patch_spec(sp, neo_evolution=True, just_diver=True, breakers=2, ddd_cost=4, ddd_civs=Civ.WATER, actions=()), workstream=WS)

def _shindei_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    cands = [c for c in owner.hand if _is_non_creature_playable(c.card_def, 5)]
    if not cands:
        _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK_END', ctx)
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_SHINDEI_FREE_NON_CREATURE', choice_kind='CARD', source_name='～神帝、完成せり～', prompt='手札からコスト5以下のクリーチャーではないカードを1枚実行してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    chosen = cands[0]
    owner.hand.remove(chosen)
    _execute_free_card(engine, owner, chosen, from_zone='HAND', cast_spell_side=chosen.card_def.card_type == CardType.CREATURE)
    return True

def _resolve_shindei_free(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            _execute_free_card(engine, me, chosen, from_zone='HAND', cast_spell_side=chosen.card_def.card_type == CardType.CREATURE)
    engine._finish_effect_choice(pc)
    for s in list(me.battle_zone):
        if s.top_card.card_id == 'dm25rp3_s02' and s.under_cards:
            _run_under_ssx(engine, me, s, s.top_card, 'ON_ATTACK_END', {'return_phase': pc.return_phase})
            break
    return True
register_trigger_handler('dm25rp3_s02', 'ON_ATTACK_END', _shindei_on_attack_end, workstream=WS)
register_choice_handler('W04_SHINDEI_FREE_NON_CREATURE', _resolve_shindei_free)
register_spec_override('dm25rp3_s04', lambda cd, sp: patch_spec(sp, g_neo=True, breakers=2, ddd_cost=5, ddd_civs=Civ.FIRE, actions=()), workstream=WS)

def _grateful_dead_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    blockers = _targetable_opp_stacks(engine, opp, pred=lambda s: engine._stack_has_blocker_for(opp, s))
    if not blockers:
        return True
    if ctx.get('allow_interactive', True) and len(blockers) > 1:
        _open_choice(engine, owner, effect_id='W04_GRATEFUL_DESTROY_BLK', choice_kind='STACK', source_name='悪魔誕グレイトフル・デッド', prompt='相手のブロッカーを1体選び破壊する', candidates=[s.top_card for s in blockers], target_instance_ids=[s.instance_id for s in blockers], allow_pass=False, ctx=ctx)
        return True
    engine._destroy_stack(opp, blockers[0])
    return True

def _resolve_grateful_destroy_blk(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True

def _grateful_dead_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        top = owner.deck.pop(0)
        if top.card_def.card_type == CardType.CREATURE and top.card_def.cost <= 6:
            _deploy_card_to_bz(engine, owner, top, [], 'DECK', ctx)
        else:
            top.tapped = False
            owner.hand.append(top)
    return True
register_trigger_handler('dm25rp3_s04', 'ON_PLAY', _grateful_dead_on_play, workstream=WS)
register_trigger_handler('dm25rp3_s04', 'ON_BREAK', _grateful_dead_on_break, workstream=WS)
register_choice_handler('W04_GRATEFUL_DESTROY_BLK', _resolve_grateful_destroy_blk)
register_spec_override('dm25rp3_s05', lambda cd, sp: patch_spec(sp, g_neo=True, mach_fighter=True, breakers=3, ddd_cost=6, ddd_civs=Civ.NATURE, actions=()), workstream=WS)

def _k99_do_boost_and_play(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    boosted: list[CardInstance] = []
    for _ in range(min(3, len(owner.deck))):
        c = owner.deck.pop(0)
        engine._put_to_mana(owner, c)
        boosted.append(c)
    mana_cnt = len(owner.mana_zone)
    cands = [c for c in boosted if c in owner.mana_zone and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost < mana_cnt)]
    if not cands:
        return False
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_K99_PLAY_BOOSTED', choice_kind='CARD', source_name='「K」-9+9', prompt=f'マナに置いた3枚からコスト{mana_cnt - 1}以下のクリーチャーを1体出してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    _deploy_card_to_bz(engine, owner, max(cands, key=lambda c: c.card_def.cost), owner.mana_zone, 'MANA', ctx)
    return False

def _k99_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive', True):
        top = owner.deck[0]
        _open_choice(engine, owner, effect_id='W04_K99_OPT_BOOST', choice_kind='MODE', source_name='「K」-9+9', prompt='山札の上から3枚をマナゾーンに置きますか？（任意）', candidates=[top], candidate_labels=[f'山札の上から{min(3, len(owner.deck))}枚をマナゾーンに置く'], allow_pass=True, pass_label='置かない', ctx=ctx)
        return True
    _k99_do_boost_and_play(engine, owner, ctx)
    return True

def _resolve_k99_opt_boost(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    opened = _k99_do_boost_and_play(engine, me, {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if not opened:
        engine._finish_effect_choice(pc)
    return True

def _resolve_k99_play_boosted(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.mana_zone:
            _deploy_card_to_bz(engine, me, chosen, me.mana_zone, 'MANA', {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_s05', 'ON_ATTACK_END', _k99_on_attack_end, workstream=WS)
register_choice_handler('W04_K99_PLAY_BOOSTED', _resolve_k99_play_boosted)
register_choice_handler('W04_K99_OPT_BOOST', _resolve_k99_opt_boost)
register_spec_override('dm25rp3_s09', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=4, ddd_cost=7, ddd_civs=Civ.LIGHT | Civ.FIRE | Civ.NATURE, opp_trigger_lock=True), workstream=WS)
register_spec_override('dm25rp3_s10', lambda cd, sp: patch_spec(sp, neo_evolution=True, just_diver=True, breakers=3, ddd_cost=5, ddd_civs=Civ.WATER | Civ.DARKNESS | Civ.FIRE, lose_replacement=False, leave_or_lose_replace_grave_to_deck_bottom=0, actions=()), workstream=WS)

def _denjarashisu_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_stacks(engine, opp)
    if not cands:
        return True
    if ctx.get('allow_interactive', True) and len(cands) > 1:
        _open_choice(engine, owner, effect_id='W04_DENJARASHISU_MINUS_INF', choice_kind='STACK', source_name='邪闘 デンジャラシス', prompt='相手のクリーチャーを1体選び、このターン、パワーを－∞する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
        return True
    tgt = cands[0]
    tgt.power_mod_turn -= 10 ** 9
    if engine._stack_effective_power(opp, tgt) <= 0:
        engine._destroy_stack(opp, tgt)
    return True

def _resolve_denjarashisu_minus_inf(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        stk.power_mod_turn -= 10 ** 9
        if engine._stack_effective_power(opp, stk) <= 0:
            engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True

def _denjarashisu_lose_repl(engine: 'BattleEngine', loser: 'PlayerZoneState', holder_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    if getattr(engine, '_skip_denjarashisu_lose_repl', False):
        return False
    if len(loser.graveyard) >= 5:
        _open_choice(engine, loser, effect_id='W04_DENJARASHISU_LOSE_OPT', choice_kind='MODE', source_name=holder_stack.top_card.name, prompt='敗北するかわりに墓地から5枚を好きな順序で山札の下に置きますか？（任意）', candidates=[holder_stack.top_card], candidate_labels=['墓地5枚を山札の下に置く'], allow_pass=True, pass_label='使わない（敗北する）', meta={'loser_id': loser.player_id, 'by_creature_attack': bool(by_creature_attack)})
        return True
    return False

def _resolve_denjarashisu_lose_opt(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    loser = engine.state.players[int(pc.meta.get('loser_id', me.player_id))]
    if act.get('kind') == 'PASS':
        engine._skip_denjarashisu_lose_repl = True
        try:
            if not engine._try_lose_replacement(loser, by_creature_attack=bool(pc.meta.get('by_creature_attack', False))):
                engine.state.winner = 1 - loser.player_id
                engine.state.win_reason = 'LOSE_DECLINED'
                engine.state.phase = 'GAME_OVER'
                engine.state.event_log.append(f'★ {loser.name} 敗北置換を使用せず敗北')
                return True
        finally:
            engine._skip_denjarashisu_lose_repl = False
        if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
            return True
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, loser, effect_id='W04_DENJARASHISU_LOSE_PICK', choice_kind='SELECT_CARD', source_name=pc.source_card_name, prompt='山札の下に置く墓地のカードを選んでください（1/5枚目・選んだ順に山札の下）', candidates=list(loser.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'loser_id': loser.player_id, 'remaining': 5})
    return True

def _resolve_denjarashisu_lose_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    loser = engine.state.players[int(pc.meta.get('loser_id', me.player_id))]
    chosen = pc.candidates[int(act['index'])]
    if chosen in loser.graveyard:
        loser.graveyard.remove(chosen)
        chosen.tapped = False
        loser.deck.append(chosen)
    remaining = int(pc.meta.get('remaining', 1)) - 1
    if remaining > 0 and loser.graveyard:
        if len(loser.graveyard) == 1 and remaining == 1:
            last_c = loser.graveyard.pop(0)
            last_c.tapped = False
            loser.deck.append(last_c)
        else:
            picked_n = 6 - remaining
            _open_choice(engine, loser, effect_id='W04_DENJARASHISU_LOSE_PICK', choice_kind='SELECT_CARD', source_name=pc.source_card_name, prompt=f'山札の下に置く墓地のカードを選んでください（{picked_n}/5枚目・選んだ順に山札の下）', candidates=list(loser.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'loser_id': loser.player_id, 'remaining': remaining})
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_s10', 'ON_BREAK', _denjarashisu_on_break, workstream=WS)
register_choice_handler('W04_DENJARASHISU_MINUS_INF', _resolve_denjarashisu_minus_inf)
register_choice_handler('W04_DENJARASHISU_LOSE_OPT', _resolve_denjarashisu_lose_opt)
register_choice_handler('W04_DENJARASHISU_LOSE_PICK', _resolve_denjarashisu_lose_pick)
register_replacement_hook('dm25rp3_s10', 'ON_LOSE', _denjarashisu_lose_repl, workstream=WS)
register_spec_override('dm25rp3_001', lambda cd, sp: patch_spec(sp, g_neo=True, blocker=True, breakers=2, ddd_cost=2, ddd_civs=Civ.LIGHT, enters_tapped=True, actions=()), workstream=WS)

def _par_hills_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.tapped = True
        source_stack.cannot_untap_until_global_turn = 999999
    return True

def _par_hills_on_non_creature(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        engine._set_stack_tapped(owner, source_stack, False)
    if owner.deck:
        if ctx.get('allow_interactive', True):
            cand = source_card or (source_stack.top_card if source_stack is not None else owner.deck[0])
            _open_choice(engine, owner, effect_id='W04_OPT_DRAW_N', choice_kind='MODE', source_name='三番龍 マンション&ドラゴン Parヒルズ', prompt='カードを1枚引きますか？（任意）', candidates=[cand], candidate_labels=['1枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': 1})
            return True
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp3_001', 'ON_PLAY', _par_hills_on_play, workstream=WS)
register_trigger_handler('dm25rp3_001', 'ON_CAST_SPELL', _par_hills_on_non_creature, workstream=WS)
register_trigger_handler('dm25rp3_001', 'ON_NON_CREATURE_PLAY', _par_hills_on_non_creature, workstream=WS)
register_spec_override('dm25rp3_008', lambda cd, sp: patch_spec(sp, g_neo=True, blocker=True, speed_attacker=True, mach_fighter=True, breakers=2, ddd_cost=4, ddd_civs=Civ.LIGHT | Civ.FIRE | Civ.NATURE, actions=()), workstream=WS)

def _gt002_on_battle_win(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        top = owner.deck.pop(0)
        if ctx.get('allow_interactive', True):
            _open_choice(engine, owner, effect_id='W04_GT002_TOP_CHOICE', choice_kind='MODE', source_name='「GT」-002', prompt=f'山札の上《{top.name}》を手札に加えるかマナゾーンに置くか選択', candidates=[top, top], candidate_labels=[f'手札に加える（{top.name}）', f'マナゾーンに置く（{top.name}）'], allow_pass=False, ctx=ctx, pool=[top])
            return True
        top.tapped = False
        owner.hand.append(top)
    for mc in owner.mana_zone:
        mc.tapped = False
    return True

def _resolve_gt002_top_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    top = pc.pool[0] if pc.pool else None
    if top is not None:
        if int(act['index']) == 0:
            top.tapped = False
            me.hand.append(top)
        else:
            engine._put_to_mana(me, top)
    for mc in me.mana_zone:
        mc.tapped = False
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_008', 'ON_BATTLE_WIN', _gt002_on_battle_win, workstream=WS)
register_choice_handler('W04_GT002_TOP_CHOICE', _resolve_gt002_top_choice)
register_spec_override('dm25rp3_015', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=2, ddd_civs=Civ.WATER, opp_deck_lock=True, actions=(EffectAction(trigger='ON_PLAY', op='DRAW', count=1),)), workstream=WS)
register_spec_override('dm25rp3_028', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, ddd_cost=4, ddd_civs=Civ.LIGHT, win_all_battles=False, actions=()), workstream=WS)

def _vivakla_on_play_or_evolve(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    is_evolve_trig = ctx.get('trigger') == 'ON_EVOLVE'
    if source_stack is not None and (is_evolve_trig or source_stack.is_evolution):
        source_stack.granted_win_all_battles_until_turn = max(source_stack.granted_win_all_battles_until_turn, owner.turn_count + 1)
    return True
register_trigger_handler('dm25rp3_028', 'ON_PLAY', _vivakla_on_play_or_evolve, workstream=WS)
register_trigger_handler('dm25rp3_028', 'ON_EVOLVE', _vivakla_on_play_or_evolve, workstream=WS)
register_spec_override('dm25rp3_029', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, ddd_cost=2, ddd_civs=Civ.LIGHT, opp_deck_lock=True), workstream=WS)
register_spec_override('dm25rp3_033', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=2, ddd_civs=Civ.WATER, actions=()), workstream=WS)

def _madan_musabori_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') != 'ON_EVOLVE' and (not (source_stack is not None and source_stack.is_evolution)):
        return True
    spells = [c for c in owner.graveyard if _is_spell_card(c.card_def)]
    if not spells:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_MADAN_RECOVER_SPELL', choice_kind='CARD', source_name='～魔弾貪り伯～', prompt='墓地から呪文を1枚手札に戻してもよい（任意）', candidates=spells, allow_pass=True, ctx=ctx)
        return True
    c = spells[0]
    owner.graveyard.remove(c)
    c.tapped = False
    owner.hand.append(c)
    return True

def _resolve_madan_recover(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            chosen.tapped = False
            me.hand.append(chosen)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_033', 'ON_PLAY', _madan_musabori_trig, workstream=WS)
register_trigger_handler('dm25rp3_033', 'ON_EVOLVE', _madan_musabori_trig, workstream=WS)
register_choice_handler('W04_MADAN_RECOVER_SPELL', _resolve_madan_recover)
register_spec_override('dm25rp3_034', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, ddd_cost=1, ddd_civs=Civ.WATER, summon_restriction='NON_CREATURE_FIRST'), workstream=WS)
register_spec_override('dm25rp3_039', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=3, ddd_civs=Civ.DARKNESS, actions=()), workstream=WS)

def _tottoro_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') != 'ON_EVOLVE' and (not (source_stack is not None and source_stack.is_evolution)):
        return True
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 3]
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_TOTTORO_REVIVE', choice_kind='CARD', source_name='デンジャラス=トットロ', prompt='墓地からコスト3以下のクリーチャーを1体出してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    _deploy_card_to_bz(engine, owner, cands[0], owner.graveyard, 'GRAVE', ctx)
    return True

def _resolve_tottoro_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard:
            _deploy_card_to_bz(engine, me, chosen, me.graveyard, 'GRAVE', {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_039', 'ON_PLAY', _tottoro_trig, workstream=WS)
register_trigger_handler('dm25rp3_039', 'ON_EVOLVE', _tottoro_trig, workstream=WS)
register_choice_handler('W04_TOTTORO_REVIVE', _resolve_tottoro_revive)
register_spec_override('dm25rp3_043', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=2, ddd_civs=Civ.FIRE, actions=()), workstream=WS)

def _duranzames_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK_END', ctx)
    if source_stack is not None and mark_once_per_turn(engine, source_stack, owner.player_id, 'dm25rp3_043_first_atk'):
        if ctx.get('allow_interactive', True):
            _open_choice(engine, owner, effect_id='W04_DURANZAMES_UNTAP', choice_kind='MODE', source_name='魔誕戦鬼デュランザメス', prompt='このクリーチャーをアンタップしますか？（任意）', candidates=[source_stack.top_card], target_instance_ids=[source_stack.instance_id], candidate_labels=['アンタップする'], allow_pass=True, pass_label='アンタップしない', ctx=ctx, meta={'stack_id': source_stack.instance_id})
            return True
        engine._set_stack_tapped(owner, source_stack, False)
    return True

def _resolve_duranzames_untap(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        sid = pc.meta.get('stack_id')
        stk = me.find_stack(sid) if sid is not None else None
        if stk is not None:
            engine._set_stack_tapped(me, stk, False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_043', 'ON_ATTACK_END', _duranzames_on_attack_end, workstream=WS)
register_choice_handler('W04_DURANZAMES_UNTAP', _resolve_duranzames_untap)
register_spec_override('dm25rp3_044', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=1, ddd_civs=Civ.FIRE, actions=()), workstream=WS)

def _ja_turbo3_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') != 'ON_EVOLVE' and (not (source_stack is not None and source_stack.is_evolution)):
        return True
    opp = _opp(engine, owner)
    blockers = _targetable_opp_stacks(engine, opp, pred=lambda s: engine._stack_has_blocker_for(opp, s))
    if not blockers:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_JATURBO3_DESTROY_BLK', choice_kind='STACK', source_name='轟速 ジャ・ターボ3', prompt='相手のブロッカーを1体選び破壊してもよい（任意）', candidates=[s.top_card for s in blockers], target_instance_ids=[s.instance_id for s in blockers], allow_pass=True, ctx=ctx)
        return True
    engine._destroy_stack(opp, blockers[0])
    return True

def _resolve_jaturbo3_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        stk = opp.find_stack(int(tid)) if tid is not None else None
        if stk is not None:
            engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_044', 'ON_PLAY', _ja_turbo3_trig, workstream=WS)
register_trigger_handler('dm25rp3_044', 'ON_EVOLVE', _ja_turbo3_trig, workstream=WS)
register_choice_handler('W04_JATURBO3_DESTROY_BLK', _resolve_jaturbo3_destroy)
register_spec_override('dm25rp3_045', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, ddd_cost=3, ddd_civs=Civ.FIRE, actions=()), workstream=WS)

def _black_ganvite_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_c = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    opp_c = _targetable_opp_stacks(engine, opp)
    if not my_c or not opp_c:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_GANVITE_PICK_ALLY', choice_kind='STACK', source_name='魔誕の凶兵ブラック・ガンヴィート', prompt='バトルさせる自分のクリーチャーを1体選んでください（任意）', candidates=[s.top_card for s in my_c], target_instance_ids=[s.instance_id for s in my_c], allow_pass=True, ctx=ctx)
        return True
    ally = source_stack if source_stack in my_c else my_c[0]
    engine._resolve_creature_battle(owner, ally, opp, opp_c[0])
    return True

def _resolve_ganvite_ally(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        ally = me.find_stack(int(tid)) if tid is not None else None
        opp_c = _targetable_opp_stacks(engine, opp)
        if ally is not None and opp_c:
            if len(opp_c) > 1:
                _open_choice(engine, me, effect_id='W04_GANVITE_PICK_OPP', choice_kind='STACK', source_name=pc.source_card_name, prompt='バトルさせる相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in opp_c], target_instance_ids=[s.instance_id for s in opp_c], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'ally_id': ally.instance_id})
                return True
            engine._resolve_creature_battle(me, ally, opp, opp_c[0])
    engine._finish_effect_choice(pc)
    return True

def _resolve_ganvite_opp(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    ally = me.find_stack(int(pc.meta.get('ally_id', -1)))
    tid = pc.target_instance_ids[int(act['index'])]
    target = opp.find_stack(int(tid)) if tid is not None else None
    if ally is not None and target is not None:
        engine._resolve_creature_battle(me, ally, opp, target)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_045', 'ON_PLAY', _black_ganvite_on_play, workstream=WS)
register_choice_handler('W04_GANVITE_PICK_ALLY', _resolve_ganvite_ally)
register_choice_handler('W04_GANVITE_PICK_OPP', _resolve_ganvite_opp)
register_spec_override('dm25rp3_049', lambda cd, sp: patch_spec(sp, neo_evolution=True, ddd_cost=2, ddd_civs=Civ.NATURE, actions=()), workstream=WS)

def _takasugi_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') != 'ON_EVOLVE' and (not (source_stack is not None and source_stack.is_evolution)):
        return True
    if not owner.deck:
        return True
    pool = [owner.deck.pop(0) for _ in range(min(4, len(owner.deck)))]
    cands = [c for c in pool if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        owner.deck.extend(pool)
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_TAKASUGI_PICK', choice_kind='CARD', source_name='TAKASUGI-死合乱闘3000', prompt='山札上4枚からクリーチャーを1体手札に加えてもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx, pool=pool)
        return True
    chosen = cands[0]
    chosen.tapped = False
    owner.hand.append(chosen)
    for rem in pool:
        if rem is not chosen:
            owner.deck.append(rem)
    return True

def _resolve_takasugi_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        chosen.tapped = False
        me.hand.append(chosen)
        for rem in pc.pool:
            if rem is not chosen:
                me.deck.append(rem)
    else:
        me.deck.extend(pc.pool)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_049', 'ON_PLAY', _takasugi_trig, workstream=WS)
register_trigger_handler('dm25rp3_049', 'ON_EVOLVE', _takasugi_trig, workstream=WS)
register_choice_handler('W04_TAKASUGI_PICK', _resolve_takasugi_pick)
register_spec_override('promoy24_spd1201', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, breakers=2, ddd_cost=3, ddd_civs=Civ.DARKNESS), workstream=WS)

def _shiko_abyssbell_destroy_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if getattr(holder_stack, '_skip_shiko_repl', False):
        return False
    if target is holder_stack and len(owner.graveyard) >= 5:
        _open_choice(engine, owner, effect_id='W04_SHIKO_DESTROY_REPL', choice_kind='MODE', source_name=holder_stack.top_card.name, prompt='破壊されるかわりに墓地5枚をシャッフルして山札の下に置きますか？（任意）', candidates=[holder_stack.top_card], target_instance_ids=[holder_stack.instance_id], candidate_labels=['墓地5枚を山札の下に置く'], allow_pass=True, pass_label='使わない（破壊される）', meta={'owner_id': owner.player_id, 'stack_id': target.instance_id})
        return True
    return False

def _resolve_shiko_destroy_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    stk = owner.find_stack(int(pc.meta.get('stack_id', -1)))
    if act.get('kind') == 'PASS':
        if stk is not None and stk in owner.battle_zone:
            setattr(stk, '_skip_shiko_repl', True)
            try:
                engine._destroy_stack(owner, stk)
            finally:
                setattr(stk, '_skip_shiko_repl', False)
            if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
                return True
        engine._finish_effect_choice(pc)
        return True
    if len(owner.graveyard) == 5:
        picked = [owner.graveyard.pop() for _ in range(5)]
        rng = getattr(engine, 'rng', None) or random.Random(engine.state.seed + engine.state.global_turn + len(owner.deck))
        rng.shuffle(picked)
        for c in picked:
            c.tapped = False
            owner.deck.append(c)
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, owner, effect_id='W04_SHIKO_GRAVE_PICK', choice_kind='SELECT_CARD', source_name=pc.source_card_name, prompt='山札の下に置く墓地のカードを5枚選んでください（残り5枚）', candidates=list(owner.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=[], meta={'owner_id': owner.player_id, 'remaining': 5})
    return True

def _resolve_shiko_grave_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    chosen = pc.candidates[int(act['index'])]
    picked = list(pc.pool)
    if chosen in owner.graveyard:
        owner.graveyard.remove(chosen)
        picked.append(chosen)
    remaining = int(pc.meta.get('remaining', 1)) - 1
    if remaining > 0 and owner.graveyard:
        _open_choice(engine, owner, effect_id='W04_SHIKO_GRAVE_PICK', choice_kind='SELECT_CARD', source_name=pc.source_card_name, prompt=f'山札の下に置く墓地のカードを選んでください（残り{remaining}枚）', candidates=list(owner.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=picked, meta={'owner_id': owner.player_id, 'remaining': remaining})
        return True
    rng = getattr(engine, 'rng', None) or random.Random(engine.state.seed + engine.state.global_turn + len(owner.deck))
    rng.shuffle(picked)
    for c in picked:
        c.tapped = False
        owner.deck.append(c)
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('promoy24_spd1201', 'ON_DESTROY', _shiko_abyssbell_destroy_repl, workstream=WS)
register_choice_handler('W04_SHIKO_DESTROY_REPL', _resolve_shiko_destroy_repl)
register_choice_handler('W04_SHIKO_GRAVE_PICK', _resolve_shiko_grave_pick)
register_spec_override('promoy24_spd1202', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, ddd_cost=2, ddd_civs=Civ.DARKNESS, actions=()), workstream=WS)

def _promo_vridgard_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and (not source_stack.is_evolution):
        engine._destroy_stack(owner, source_stack)
    else:
        _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK_END', ctx)
    return True
register_trigger_handler('promoy24_spd1202', 'ON_ATTACK_END', _promo_vridgard_on_attack_end, workstream=WS)
register_spec_override('dm26rp4_001', lambda cd, sp: patch_spec(sp, breakers=3, ddd_alt_cost='TAP_FACE_DOWN_MANA_3', can_attack_player_on_enter=True, actions=()), workstream=WS)

def _starfecy_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    face_up = [c for c in owner.mana_zone if not owner.is_mana_face_down(c)]
    if not face_up:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_STARFECY_FLIP_MANA', choice_kind='CARD', source_name='「水晶」の頂天 スタルフェシー', prompt='マナゾーンの表向きカードを裏向きにする（残り最大3枚・任意）', candidates=face_up, allow_pass=True, pass_label='これ以上裏向きにしない', ctx=ctx, meta={'remaining': 3})
        return True
    for c in face_up[:3]:
        owner.face_down_mana_uids.add(c.uid)
    return True

def _resolve_starfecy_flip(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.mana_zone:
            me.face_down_mana_uids.add(chosen.uid)
        rem = int(pc.meta.get('remaining', 1)) - 1
        face_up = [c for c in me.mana_zone if not me.is_mana_face_down(c)]
        if rem > 0 and face_up:
            _open_choice(engine, me, effect_id='W04_STARFECY_FLIP_MANA', choice_kind='CARD', source_name=pc.source_card_name, prompt=f'マナゾーンの表向きカードを裏向きにする（残り最大{rem}枚・任意）', candidates=face_up, allow_pass=True, pass_label='これ以上裏向きにしない', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem})
            return True
    engine._finish_effect_choice(pc)
    return True

def _starfecy_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    fd_cnt = owner.face_down_mana_count()
    targets = [s for s in list(opp.battle_zone) if _is_creature_stack(engine, opp, s) and s.top_card.card_def.cost <= fd_cnt]
    for s in targets:
        cards_before = list(s.all_cards())
        if _remove_stack_to_zone(engine, opp, s, 'MANA'):
            for c in cards_before:
                if c in opp.mana_zone:
                    opp.face_down_mana_uids.add(c.uid)
    return True
register_trigger_handler('dm26rp4_001', 'ON_PLAY', _starfecy_on_play, workstream=WS)
register_trigger_handler('dm26rp4_001', 'ON_ATTACK', _starfecy_on_attack, workstream=WS)
register_choice_handler('W04_STARFECY_FLIP_MANA', _resolve_starfecy_flip)
register_spec_override('dm25rp4_018', lambda cd, sp: patch_spec(sp, slayer=True, breakers=2, must_attack=True, actions=(), ssx_actions=()), workstream=WS)

def _kinki_abyssbell_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_KINKI_MILL', choice_kind='MODE', source_name='禁忌の昇淵 アビスベル', prompt='自分の山札の上から3枚を墓地に置きますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=['山札上3枚を墓地に置く'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'stage': 1})
        return True
    milled: list[CardInstance] = []
    for _ in range(min(3, len(owner.deck))):
        c = owner.deck.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        milled.append(c)
    if milled:
        engine._on_cards_put_to_grave(owner, milled)
    if len(milled) == 3 and all((any(('アビス' in r for r in c.card_def.races)) for c in milled)):
        milled2: list[CardInstance] = []
        for _ in range(min(3, len(owner.deck))):
            c = owner.deck.pop(0)
            c.tapped = False
            owner.graveyard.append(c)
            milled2.append(c)
        if milled2:
            engine._on_cards_put_to_grave(owner, milled2)
    return True

def _resolve_kinki_mill(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    stage = int(pc.meta.get('stage', 1))
    if act.get('kind') != 'PASS':
        milled: list[CardInstance] = []
        for _ in range(min(3, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            me.graveyard.append(c)
            milled.append(c)
        if milled:
            engine._on_cards_put_to_grave(me, milled)
        if stage == 1 and me.deck and (len(milled) == 3) and all((any(('アビス' in r for r in c.card_def.races)) for c in milled)):
            _open_choice(engine, me, effect_id='W04_KINKI_MILL', choice_kind='MODE', source_name=pc.source_card_name, prompt='すべてアビス・カードでした。さらにもう3枚墓地に置きますか？（任意）', candidates=pc.candidates, candidate_labels=['さらに山札上3枚を墓地に置く'], allow_pass=True, pass_label='置かない', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'stage': 2})
            return True
    engine._finish_effect_choice(pc)
    return True

def _kinki_abyssbell_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    top_name = source_stack.top_card.name if source_stack is not None else source_card.name if source_card else ''
    if len(owner.graveyard) >= 13 and 'アビスラブ' in top_name and ('ジャシン帝' in top_name):
        opp = _opp(engine, owner)
        for s in list(opp.battle_zone):
            _remove_stack_to_zone(engine, opp, s, 'ABYSS')
        for c in list(opp.hand):
            opp.hand.remove(c)
            c.tapped = False
            opp.abyss_zone.append(c)
    return True
register_trigger_handler('dm25rp4_018', 'ON_PLAY', _kinki_abyssbell_on_play, workstream=WS)
register_choice_handler('W04_KINKI_MILL', _resolve_kinki_mill)
_register_ssx_attack_bridge('dm25rp4_018', _kinki_abyssbell_on_attack)
_HAMIRU_GL = (EffectAction(trigger='ON_GRAVE_LEAVE', op='POWER_PLUS_SELF_TURN', amount=3000, once_per_turn=True), EffectAction(trigger='ON_GRAVE_LEAVE', op='DRAW', count=1, optional=True, once_per_turn=True))
register_spec_override('dm25rp4_027', lambda cd, sp: patch_spec(sp, ssx_power_bonus=0, powered_breaker=True, actions=(EffectAction(trigger='ON_PLAY', op='MILL', count=5, optional=True), *_HAMIRU_GL), ssx_actions=_HAMIRU_GL), workstream=WS)

def _ssx_powered_breaker_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int | None:
    if target is holder_stack:
        pw = engine._stack_effective_power(owner, target)
        return max(base, 1 + pw // 6000)
    return None
register_static_hook('dm25rp4_027', 'BREAKERS_MOD', _ssx_powered_breaker_mod, workstream=WS)
_AGUS_GL = (EffectAction(trigger='ON_GRAVE_LEAVE', op='MILL', count=3, optional=True, once_per_turn=True),)
register_spec_override('dm25rp4_039', lambda cd, sp: patch_spec(sp, actions=(EffectAction(trigger='ON_PLAY', op='POWER_MINUS_OPP', amount=2000), *_AGUS_GL), ssx_actions=_AGUS_GL), workstream=WS)
register_spec_override('dm25rp4_072', lambda cd, sp: patch_spec(sp, shield_trigger=True, ssx_power_bonus=0, battle_power_bonus=3000, actions=()), workstream=WS)

def _melteo_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    non_creatures = _targetable_opp_stacks(engine, opp, creatures_only=False, pred=lambda s: not engine._is_stack_creature(opp, s))
    if not non_creatures:
        return True
    if ctx.get('allow_interactive', True) and len(non_creatures) > 1:
        _open_choice(engine, owner, effect_id='W04_MELTEO_DESTROY_NONC', choice_kind='STACK', source_name='メルテオ＝メッテオ', prompt='相手のクリーチャーではないエレメントを1つ選び破壊する', candidates=[s.top_card for s in non_creatures], target_instance_ids=[s.instance_id for s in non_creatures], allow_pass=False, ctx=ctx)
        return True
    engine._destroy_stack(opp, non_creatures[0])
    return True

def _resolve_melteo_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_072', 'ON_PLAY', _melteo_on_play, workstream=WS)
register_choice_handler('W04_MELTEO_DESTROY_NONC', _resolve_melteo_destroy)
_SOZOHAKAI_EOT = (EffectAction(trigger='ON_TURN_END', op='DRAW', count=1, optional=True), EffectAction(trigger='ON_TURN_END', op='DISCARD_SELF', count=1, require_prev_success=True))
register_spec_override('dm25rp3_002', lambda cd, sp: patch_spec(sp, just_diver=True, actions=_SOZOHAKAI_EOT, ssx_actions=_SOZOHAKAI_EOT), workstream=WS)

def _sozohakai_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_stacks(engine, opp)
    if not cands:
        return True
    if ctx.get('allow_interactive', True) and len(cands) > 1:
        _open_choice(engine, owner, effect_id='W04_LOCK_NO_TAP', choice_kind='STACK', source_name='～創造、破壊、そして絶望～', prompt='次の自分のターンのはじめまで攻撃もブロックもできない相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
        return True
    tgt = cands[0]
    until_t = _until_my_next_turn_w04(engine, owner)
    tgt.cannot_attack_until_global_turn = max(tgt.cannot_attack_until_global_turn, until_t)
    tgt.freeze_until_global_turn = max(tgt.freeze_until_global_turn, until_t)
    return True

def _resolve_lock_no_tap(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        until_t = _until_my_next_turn_w04(engine, me)
        stk.cannot_attack_until_global_turn = max(stk.cannot_attack_until_global_turn, until_t)
        stk.freeze_until_global_turn = max(stk.freeze_until_global_turn, until_t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_002', 'ON_PLAY', _sozohakai_on_play, workstream=WS)
register_choice_handler('W04_LOCK_NO_TAP', _resolve_lock_no_tap)
register_spec_override('dm25rp3_012', lambda cd, sp: patch_spec(sp, shield_trigger=True, ssx_shield_leave_under_to_grave=True, actions=(EffectAction(trigger='ON_PLAY', op='TAP_OPP', target_all=True),)), workstream=WS)

def _kuroken_destroy_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if target is holder_stack and target.under_cards:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in moved:
            c.tapped = False
            owner.graveyard.append(c)
        _enqueue_under_leave(engine, owner, target, len(moved))
        return True
    return False
register_spec_override('dm25rp3_013', lambda cd, sp: patch_spec(sp, ssx_leave_under_to_grave=True, actions=()), workstream=WS)

def _elunagnir_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    pool = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    cands = [c for c in pool if _is_spell_card(c.card_def) or c.card_def.is_neo_creature()]
    if not cands:
        owner.deck.extend(pool)
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_TAKASUGI_PICK', choice_kind='CARD', source_name='黒喜剣 エルナグニル', prompt='山札上2枚から呪文またはNEOクリーチャーを1枚手札に加えてもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx, pool=pool)
        return True
    chosen = cands[0]
    chosen.tapped = False
    owner.hand.append(chosen)
    for rem in pool:
        if rem is not chosen:
            owner.deck.append(rem)
    return True
register_trigger_handler('dm25rp3_013', 'ON_PLAY', _elunagnir_on_play, workstream=WS)
register_replacement_hook('dm25rp3_013', 'ON_DESTROY', _kuroken_destroy_repl, workstream=WS)
register_spec_override('dm25rp3_017', lambda cd, sp: patch_spec(sp, slayer=True, ssx_slayer=True, actions=(EffectAction(trigger='ON_PLAY', op='MILL', count=1),)), workstream=WS)

def _jacker_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard:
        return True
    gt = engine.state.global_turn
    atk_cnt = sum((1 for pl in engine.state.players for s in pl.battle_zone if s.first_attack_done_turn == gt))
    atk_cnt = max(atk_cnt, int(ctx.get('attacks_this_turn', 0)))
    if atk_cnt >= 2:
        if ctx.get('allow_interactive', True):
            _open_choice(engine, owner, effect_id='W04_JACKER_REVIVE', choice_kind='MODE', source_name='轟速 ジャッカー', prompt='墓地から《轟速 ジャッカー》をタップして出しますか？（任意）', candidates=[source_card], candidate_labels=['タップして出す'], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'card_uid': source_card.uid})
            return True
        _deploy_card_to_bz(engine, owner, source_card, owner.graveyard, 'GRAVE', ctx, tapped=True)
    return True

def _resolve_jacker_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        uid = pc.meta.get('card_uid')
        card = next((c for c in me.graveyard if c.uid == uid), None)
        if card is not None:
            _deploy_card_to_bz(engine, me, card, me.graveyard, 'GRAVE', {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'allow_interactive': True}, tapped=True)
            if engine.state.pending_choice is not None:
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_017', 'ON_TURN_END', _jacker_on_turn_end, workstream=WS)
register_choice_handler('W04_JACKER_REVIVE', _resolve_jacker_revive)
register_spec_override('dm25rp3_019', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=(), ssx_actions=()), workstream=WS)

def _infer_felt_on_any_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    gt = engine.state.global_turn
    attacked = any((s.first_attack_done_turn == gt for pl in engine.state.players for s in pl.battle_zone))
    if (attacked or ctx.get('attacked_this_turn')) and owner.deck:
        if ctx.get('allow_interactive', True):
            cand = source_card or (source_stack.top_card if source_stack is not None else owner.deck[0])
            _open_choice(engine, owner, effect_id='W04_OPT_DRAW_N', choice_kind='MODE', source_name='インフェル＝フェルト', prompt='カードを1枚引きますか？（任意）', candidates=[cand], candidate_labels=['1枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': 1})
            return True
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp3_019', 'ON_ANY_PLAY', _infer_felt_on_any_play, workstream=WS)
register_spec_override('dm25rp3_035', lambda cd, sp: patch_spec(sp, just_diver=True, ssx_leave_under_to_grave=True), workstream=WS)
register_replacement_hook('dm25rp3_035', 'ON_DESTROY', _kuroken_destroy_repl, workstream=WS)
register_spec_override('dm25rp3_041', lambda cd, sp: patch_spec(sp, ssx_leave_under_to_grave=True, actions=(EffectAction(trigger='ON_PLAY', op='DISCARD_OPP', count=1, random_discard=True),)), workstream=WS)
register_replacement_hook('dm25rp3_041', 'ON_DESTROY', _kuroken_destroy_repl, workstream=WS)
register_spec_override('dm25rp3_046', lambda cd, sp: patch_spec(sp, ssx_leave_under_to_grave=True, actions=(EffectAction(trigger='ON_PLAY', op='DISCARD_SELF', count=1, optional=True), EffectAction(trigger='ON_PLAY', op='DRAW', count=1, require_prev_success=True))), workstream=WS)
register_replacement_hook('dm25rp3_046', 'ON_DESTROY', _kuroken_destroy_repl, workstream=WS)
register_spec_override('dm25rp3_051', lambda cd, sp: patch_spec(sp, ssx_leave_under_to_grave=True, actions=()), workstream=WS)

def _shinnagnir_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands: list[tuple[PlayerZoneState, ElementStack]] = []
    for s in _targetable_opp_stacks(engine, opp, creatures_only=False, pred=lambda x: x.top_card.card_def.cost <= 4):
        cands.append((opp, s))
    for s in owner.battle_zone:
        if not s.is_sealed and s.top_card.card_def.cost <= 4:
            cands.append((owner, s))
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_SHINNAGNIR_TO_MANA', choice_kind='STACK', source_name='黒哀剣 シンナグニル', prompt='コスト4以下のエレメントを1つ選び持ち主のマナゾーンに置いてもよい（任意）', candidates=[s.top_card for _, s in cands], target_instance_ids=[s.instance_id for _, s in cands], allow_pass=True, ctx=ctx, meta={'owners': [pl.player_id for pl, _ in cands]})
        return True
    pl, stk = cands[0]
    _remove_stack_to_zone(engine, pl, stk, 'MANA')
    return True

def _resolve_shinnagnir_mana(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        pl = engine.state.players[int(pc.meta.get('owners', [])[idx])]
        tid = pc.target_instance_ids[idx]
        stk = pl.find_stack(int(tid)) if tid is not None else None
        if stk is not None:
            _remove_stack_to_zone(engine, pl, stk, 'MANA')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_051', 'ON_PLAY', _shinnagnir_on_play, workstream=WS)
register_choice_handler('W04_SHINNAGNIR_TO_MANA', _resolve_shinnagnir_mana)
register_replacement_hook('dm25rp3_051', 'ON_DESTROY', _kuroken_destroy_repl, workstream=WS)
register_spec_override('dm25rp3_061', lambda cd, sp: patch_spec(sp, cant_attack=True, blocker=True, ssx_blocker=True), workstream=WS)
register_static_hook('dm25rp3_061', 'CAN_BLOCK', lambda e, owner, target, h_owner, h_stack: True if target is h_stack else None, workstream=WS)
register_spec_override('dm25rp2_s03', lambda cd, sp: patch_spec(sp, actions=(), ssx_actions=()), workstream=WS)

def _bohi_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if opp.hand:
        idx = engine.rng.randrange(len(opp.hand)) if hasattr(engine, 'rng') else 0
        disc = opp.hand.pop(idx)
        disc.tapped = False
        opp.graveyard.append(disc)
        engine._on_opp_cards_discarded(owner, opp, [disc])
        mill_n = min(disc.card_def.cost, len(owner.deck))
        if mill_n > 0:
            if ctx.get('allow_interactive', True):
                cand = source_card or (source_stack.top_card if source_stack is not None else owner.deck[0])
                _open_choice(engine, owner, effect_id='W04_BOHI_OPT_MILL', choice_kind='MODE', source_name='～墓碑に刻まれし魔弾の名～', prompt=f'自分の山札の上から{mill_n}枚を墓地に置きますか？（任意）', candidates=[cand], candidate_labels=[f'山札上{mill_n}枚を墓地に置く'], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'mill_n': mill_n})
                return True
            milled: list[CardInstance] = []
            for _ in range(mill_n):
                mc = owner.deck.pop(0)
                mc.tapped = False
                owner.graveyard.append(mc)
                milled.append(mc)
            if milled:
                engine._on_cards_put_to_grave(owner, milled)
    return True

def _resolve_bohi_opt_mill(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        mill_n = min(int(pc.meta.get('mill_n', 0)), len(me.deck))
        milled: list[CardInstance] = []
        for _ in range(mill_n):
            mc = me.deck.pop(0)
            mc.tapped = False
            me.graveyard.append(mc)
            milled.append(mc)
        if milled:
            engine._on_cards_put_to_grave(me, milled)
    engine._finish_effect_choice(pc)
    return True

def _bohi_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    self_cost = source_stack.top_card.card_def.cost if source_stack is not None else 4
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < self_cost]
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_BOHI_REVIVE', choice_kind='CARD', source_name='～墓碑に刻まれし魔弾の名～', prompt=f'墓地からコスト{self_cost - 1}以下のクリーチャーを1体出してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    stk = _deploy_card_to_bz(engine, owner, cands[0], owner.graveyard, 'GRAVE', ctx)
    if stk is not None:
        stk.temp_sa_turn = owner.turn_count
        owner.return_to_deck_bottom_eot_ids.append(stk.instance_id)
    return True

def _resolve_bohi_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard:
            stk = _deploy_card_to_bz(engine, me, chosen, me.graveyard, 'GRAVE', {'return_phase': pc.return_phase})
            if stk is not None:
                stk.temp_sa_turn = me.turn_count
                me.return_to_deck_bottom_eot_ids.append(stk.instance_id)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_s03', 'ON_PLAY', _bohi_on_play, workstream=WS)
_register_ssx_attack_bridge('dm25rp2_s03', _bohi_on_attack)
register_choice_handler('W04_BOHI_REVIVE', _resolve_bohi_revive)
register_choice_handler('W04_BOHI_OPT_MILL', _resolve_bohi_opt_mill)
register_spec_override('dm25rp2_004', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _dozou_age_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, pred=lambda s: s.top_card.card_def.cost <= 9)
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_AGE_DESTROY', choice_kind='STACK', source_name='怒像アゲ', prompt='コスト合計9以下になるよう相手クリーチャーを2体まで選び破壊（残りコスト9）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, ctx=ctx, meta={'budget': 9, 'picks_left': 2})
        return True
    budget = 9
    picks = 0
    for s in sorted(cands, key=lambda x: x.top_card.card_def.cost, reverse=True):
        if picks < 2 and s.top_card.card_def.cost <= budget:
            budget -= s.top_card.card_def.cost
            picks += 1
            engine._destroy_stack(opp, s)
    return True

def _resolve_age_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        stk = opp.find_stack(int(tid)) if tid is not None else None
        budget = int(pc.meta.get('budget', 9))
        picks_left = int(pc.meta.get('picks_left', 2)) - 1
        if stk is not None:
            budget -= stk.top_card.card_def.cost
            engine._destroy_stack(opp, stk)
        if picks_left > 0 and budget > 0:
            rem_cands = _targetable_opp_stacks(engine, opp, pred=lambda s: s.top_card.card_def.cost <= budget)
            if rem_cands:
                _open_choice(engine, me, effect_id='W04_AGE_DESTROY', choice_kind='STACK', source_name=pc.source_card_name, prompt=f'2体目を選択（残りコスト{budget}・任意）', candidates=[s.top_card for s in rem_cands], target_instance_ids=[s.instance_id for s in rem_cands], allow_pass=True, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'budget': budget, 'picks_left': picks_left})
                return True
    engine._finish_effect_choice(pc)
    return True

def _dozou_age_lose_repl(engine: 'BattleEngine', loser: 'PlayerZoneState', holder_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    if getattr(engine, '_skip_age_lose_repl', False):
        return False
    if holder_stack.is_evolution and holder_stack.under_cards:
        _open_choice(engine, loser, effect_id='W04_AGE_LOSE_REPL', choice_kind='MODE', source_name='怒像アゲ', prompt=f'敗北するかわりに《{holder_stack.top_card.name}》の下にあるカードをすべて墓地に置きますか？（任意）', candidates=[holder_stack.top_card], target_instance_ids=[holder_stack.instance_id], candidate_labels=['下のカードをすべて墓地に置く'], allow_pass=True, pass_label='使わない（敗北する）', meta={'loser_id': loser.player_id, 'stack_id': holder_stack.instance_id, 'by_creature_attack': bool(by_creature_attack)})
        return True
    return False

def _resolve_age_lose_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    loser = engine.state.players[int(pc.meta.get('loser_id', me.player_id))]
    if act.get('kind') == 'PASS':
        engine._skip_age_lose_repl = True
        try:
            if not engine._try_lose_replacement(loser, by_creature_attack=bool(pc.meta.get('by_creature_attack', False))):
                engine.state.winner = 1 - loser.player_id
                engine.state.win_reason = 'LOSE_DECLINED'
                engine.state.phase = 'GAME_OVER'
                engine.state.event_log.append(f'★ {loser.name} 敗北置換を使用せず敗北')
                return True
        finally:
            engine._skip_age_lose_repl = False
        if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
            return True
        engine._finish_effect_choice(pc)
        return True
    stk = loser.find_stack(int(pc.meta.get('stack_id', -1)))
    if stk is not None and stk.under_cards:
        moved = list(stk.under_cards)
        stk.under_cards.clear()
        for c in moved:
            c.tapped = False
            loser.graveyard.append(c)
        _enqueue_under_leave(engine, loser, stk, len(moved))
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_004', 'ON_PLAY', _dozou_age_on_play, workstream=WS)
register_choice_handler('W04_AGE_DESTROY', _resolve_age_destroy)
register_choice_handler('W04_AGE_LOSE_REPL', _resolve_age_lose_repl)
register_replacement_hook('dm25rp2_004', 'ON_LOSE', _dozou_age_lose_repl, workstream=WS)
register_spec_override('dm25rp2_006', lambda cd, sp: patch_spec(sp, blocker=True, ssx_leave_shield_to_hand=True, actions=()), workstream=WS)

def _fadioal_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    pool = [owner.deck.pop(0) for _ in range(min(4, len(owner.deck)))]
    cands = [c for c in pool if c.card_def.is_neo_creature() or any(('エンジェル・コマンド' in r for r in c.card_def.races))]
    if not cands:
        owner.deck.extend(pool)
        return True
    if ctx.get('allow_interactive', True) and len(cands) > 1:
        _open_choice(engine, owner, effect_id='W04_TAKASUGI_PICK', choice_kind='CARD', source_name='王座の精霊 ファディオアル', prompt='山札上4枚からNEOクリーチャーまたはエンジェル・コマンドを1枚手札に加える', candidates=cands, allow_pass=False, ctx=ctx, pool=pool)
        return True
    chosen = cands[0]
    chosen.tapped = False
    owner.hand.append(chosen)
    for rem in pool:
        if rem is not chosen:
            owner.deck.append(rem)
    return True

def _fadioal_leave_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if getattr(holder_stack, '_skip_fadioal_repl', False):
        return False
    if target is holder_stack and owner.shields and (getattr(holder_stack, '_w04_fadioal_used_gt', -1) != engine.state.global_turn):
        lctx = getattr(engine.state, '_active_leave_ctx', None) or {'kind': 'DESTROY', 'to_top': False}
        labels = [f'[置換] シールド#{i + 1}（表: {sc.name}）' if sc.uid in owner.face_up_shield_uids else f'[置換] シールド#{i + 1}（裏向き）' for i, sc in enumerate(owner.shields)]
        _open_choice(engine, owner, effect_id='W04_FADIOAL_LEAVE_REPL', choice_kind='CARD', source_name='王座の精霊 ファディオアル', prompt=f'《{holder_stack.top_card.name}》が離れるかわりに自分のシールドを1つ手札に加えますか？（任意・S・トリガー不可）', candidates=list(owner.shields), candidate_labels=labels, allow_pass=True, pass_label='使わない（場を離れる）', meta={'owner_id': owner.player_id, 'stack_id': target.instance_id, 'holder_stack_id': holder_stack.instance_id, 'leave_ctx': dict(lctx)})
        return True
    return False

def _resolve_fadioal_leave_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    stk = owner.find_stack(int(pc.meta.get('stack_id', -1)))
    holder_stk = owner.find_stack(int(pc.meta.get('holder_stack_id', -1)))
    if act.get('kind') == 'PASS':
        if stk is not None and stk in owner.battle_zone:
            target_holder = holder_stk or stk
            setattr(target_holder, '_skip_fadioal_repl', True)
            try:
                lctx = pc.meta.get('leave_ctx') or {'kind': 'DESTROY', 'to_top': False}
                lkind = str(lctx.get('kind', 'DESTROY'))
                if lkind == 'DESTROY':
                    engine._destroy_stack(owner, stk)
                else:
                    dest_map = {'BOUNCE': 'hand', 'MANA': 'mana', 'DECK_BOTTOM': 'deck_bottom', 'DECK_TOP': 'deck_top', 'SHIELD': 'shield'}
                    dest = dest_map.get(lkind, 'hand')
                    engine._remove_specific_opp_element(engine.state.players[1 - owner.player_id], owner, stk, dest, '離脱再開', is_targeted=False)
            finally:
                setattr(target_holder, '_skip_fadioal_repl', False)
            if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
                return True
        engine._finish_effect_choice(pc)
        return True
    chosen_sh = pc.candidates[int(act['index'])]
    sh_idx = next((i for i, sc in enumerate(owner.shields) if sc.uid == chosen_sh.uid), None)
    if sh_idx is not None:
        if holder_stk is not None:
            setattr(holder_stk, '_w04_fadioal_used_gt', engine.state.global_turn)
        engine._pop_shield_card(owner, sh_idx, to_hand=True, allow_st=False, by_replacement=True)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_006', 'ON_PLAY', _fadioal_on_play, workstream=WS)
register_choice_handler('W04_FADIOAL_LEAVE_REPL', _resolve_fadioal_leave_repl)
register_replacement_hook('dm25rp2_006', 'ON_LEAVE_REPLACE', _fadioal_leave_repl, workstream=WS)
register_spec_override('dm25rp2_007', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=(), ssx_actions=()), workstream=WS)

def _argen_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    elems = _targetable_opp_stacks(engine, opp, creatures_only=False)
    if not elems:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_ARGEN_PLAY_PICK', choice_kind='STACK', source_name='アルジェン・ゴルギーニ', prompt='マナゾーンに置く相手のエレメントを1つ選んでください（2つまで・任意）', candidates=[s.top_card for s in elems], target_instance_ids=[s.instance_id for s in elems], allow_pass=True, pass_label='選ばない', ctx=ctx, meta={'stage': 'MANA'})
        return True
    _remove_stack_to_zone(engine, opp, elems[0], 'MANA')
    if len(elems) >= 2 and elems[1] in opp.battle_zone:
        _remove_stack_to_zone(engine, opp, elems[1], 'SHIELD')
    return True

def _resolve_argen_play_pick(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    stage = pc.meta.get('stage', 'SHIELD')
    tid = pc.target_instance_ids[int(act['index'])]
    target = opp.find_stack(int(tid)) if tid is not None else None
    if target is not None:
        _remove_stack_to_zone(engine, opp, target, stage)
    if stage == 'MANA':
        rem = _targetable_opp_stacks(engine, opp, creatures_only=False)
        if rem:
            _open_choice(engine, me, effect_id='W04_ARGEN_PLAY_PICK', choice_kind='STACK', source_name=pc.source_card_name, prompt='シールド化する相手のエレメントを1つ選んでください（任意）', candidates=[s.top_card for s in rem], target_instance_ids=[s.instance_id for s in rem], allow_pass=True, pass_label='これ以上選ばない', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'stage': 'SHIELD'})
            return True
    engine._finish_effect_choice(pc)
    return True

def _argen_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    pending_attacker_id = ctx.get('attacker_id', getattr(engine.state, 'pending_attacker_id', None))
    if source_stack is not None and pending_attacker_id is not None and (source_stack.instance_id != pending_attacker_id):
        return True
    if not owner.deck:
        return True
    top = owner.deck[0]
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_ARGEN_BREAK_TOP', choice_kind='MODE', source_name='アルジェン・ゴルギーニ', prompt=f'山札の上《{top.name}》をどうしますか？', candidates=[top, top], candidate_labels=[f'マナゾーンに置く（{top.name}）', f'裏向きでシールド化する（{top.name}）'], allow_pass=True, pass_label='山札の上に残す', ctx=ctx)
        return True
    c = owner.deck.pop(0)
    c.tapped = False
    owner.shields.append(c)
    return True

def _resolve_argen_break_top(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        top = me.deck.pop(0)
        if int(act['index']) == 0:
            engine._put_to_mana(me, top)
        else:
            top.tapped = False
            me.shields.append(top)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_007', 'ON_PLAY', _argen_on_play, workstream=WS)
register_trigger_handler('dm25rp2_007', 'ON_BEFORE_BREAK', _argen_on_break, workstream=WS)
register_choice_handler('W04_ARGEN_PLAY_PICK', _resolve_argen_play_pick)
register_choice_handler('W04_ARGEN_BREAK_TOP', _resolve_argen_break_top)
_SOKTO_ATK = (EffectAction(trigger='ON_ATTACK', op='DRAW', count=2), EffectAction(trigger='ON_ATTACK', op='DISCARD_SELF', count=1), EffectAction(trigger='ON_ATTACK', op='DISCARD_OPP', count=1, random_discard=False, opp_chooses=True))
register_spec_override('dm25rp2_008', lambda cd, sp: patch_spec(sp, guard_strike=True, just_diver=True, actions=_SOKTO_ATK, ssx_actions=_SOKTO_ATK), workstream=WS)
register_spec_override('dm25rp2_009', lambda cd, sp: patch_spec(sp, speed_attacker=True, actions=(EffectAction(trigger='ON_PLAY', op='RECOVER_GRAVE_TO_HAND', filter_kind='CREATURE', optional=True),), ssx_actions=()), workstream=WS)

def _kizou_el_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not source_stack.under_cards:
        return True
    opp = _opp(engine, owner)
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_KIZOU_EL_BURN', choice_kind='CARD', source_name='喜像エル', prompt='下にあるカードを1枚墓地に置いてもよい（そうしたら相手のシールドを1つ焼却）', candidates=list(source_stack.under_cards), allow_pass=True, ctx=ctx, meta={'stack_id': source_stack.instance_id})
        return True
    uc = source_stack.under_cards.pop(0)
    uc.tapped = False
    owner.graveyard.append(uc)
    _enqueue_under_leave(engine, owner, source_stack, 1)
    if opp.shields:
        burned = engine._pop_shield_card(opp, 0, to_hand=False, allow_st=False)
        if burned is not None:
            burned.tapped = False
            opp.graveyard.append(burned)
    return True

def _resolve_kizou_el_burn(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        stk = me.find_stack(int(pc.meta.get('stack_id', -1)))
        chosen = pc.candidates[int(act['index'])]
        if stk is not None and chosen in stk.under_cards:
            stk.under_cards.remove(chosen)
            chosen.tapped = False
            me.graveyard.append(chosen)
            _enqueue_under_leave(engine, me, stk, 1)
            if opp.shields:
                burned = engine._pop_shield_card(opp, 0, to_hand=False, allow_st=False)
                if burned is not None:
                    burned.tapped = False
                    opp.graveyard.append(burned)
    engine._finish_effect_choice(pc)
    return True
_register_ssx_attack_bridge('dm25rp2_009', _kizou_el_on_attack)
register_choice_handler('W04_KIZOU_EL_BURN', _resolve_kizou_el_burn)
_BAKURYU_TGT = (EffectAction(trigger='ON_TARGETED', op='PLAY_FROM_HAND_OR_GRAVE', max_cost=3, source='MANA', optional=True),)
register_spec_override('dm25rp2_010', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, actions=_BAKURYU_TGT, ssx_actions=_BAKURYU_TGT), workstream=WS)

def _bakuryu_destroy_blk(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    blockers = _targetable_opp_stacks(engine, opp, pred=lambda s: engine._stack_has_blocker_for(opp, s))
    if blockers:
        if ctx.get('allow_interactive', True) and len(blockers) > 1:
            _open_choice(engine, owner, effect_id='W04_DM25RP2_S04_DESTROY', choice_kind='STACK', source_name='BAKURYU-厳磁XX', prompt='破壊する相手のブロッカーを1体選んでください', candidates=[s.top_card for s in blockers], target_instance_ids=[s.instance_id for s in blockers], allow_pass=False, ctx=ctx)
            return True
        engine._destroy_stack(opp, blockers[0])
    if ctx.get('trigger') == 'ON_ATTACK':
        _run_under_ssx(engine, owner, source_stack, source_card, 'ON_ATTACK', ctx)
    return True
register_trigger_handler('dm25rp2_010', 'ON_PLAY', _bakuryu_destroy_blk, workstream=WS)
register_trigger_handler('dm25rp2_010', 'ON_ATTACK', _bakuryu_destroy_blk, workstream=WS)
register_spec_override('dm25rp2_022', lambda cd, sp: patch_spec(sp, guard_strike=True, meta_no_non_hand_enter=True, ssx_power_bonus=0, power_mod_dynamic=''), workstream=WS)

def _goyama_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int:
    if target is holder_stack and target.total_cards >= 3:
        return 6000
    return 0

def _goyama_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int | None:
    if target is holder_stack and target.total_cards >= 3:
        pw = engine._stack_effective_power(owner, target)
        return max(base, 1 + pw // 6000)
    return None
register_static_hook('dm25rp2_022', 'POWER_MOD', _goyama_power_mod, workstream=WS)
register_static_hook('dm25rp2_022', 'BREAKERS_MOD', _goyama_breakers_mod, workstream=WS)
_C0BR4_EOT = (EffectAction(trigger='ON_TURN_END', op='UNTAP_SELF'),)
register_spec_override('dm25rp2_030', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, ssx_blocker=True, untap_end_of_turn=True, actions=(EffectAction(trigger='ON_PLAY', op='TAP_OPP', count=3, up_to=True), *_C0BR4_EOT), ssx_actions=_C0BR4_EOT), workstream=WS)
register_static_hook('dm25rp2_030', 'CAN_BLOCK', lambda e, owner, target, h_owner, h_stack: True if target is h_stack else None, workstream=WS)
register_spec_override('dm25rp2_031', lambda cd, sp: patch_spec(sp, blocker=True, cant_attack_players=True, actions=(), ssx_actions=()), workstream=WS)

def _pure1_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.total_cards >= 3:
        opp = _opp(engine, owner)
        untapped = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and (not s.tapped)]
        if not untapped:
            return True
        if ctx.get('allow_interactive', True) and len(untapped) > 2:
            _open_choice(engine, owner, effect_id='W04_PURE1_OPP_TAP', choice_kind='STACK', source_name='PURE1-不行地', prompt='タップする自身のアンタップしているクリーチャーを1体選んでください（1/2体目）', candidates=[s.top_card for s in untapped], target_instance_ids=[s.instance_id for s in untapped], allow_pass=False, ctx=ctx, meta={'remaining': 2, 'effect_owner_id': owner.player_id}, decision_player=opp.player_id)
            return True
        for s in untapped[:2]:
            engine._set_stack_tapped(opp, s, True)
            s.skip_next_untap_step = True
    return True

def _resolve_pure1_opp_tap(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    eff_owner_id = int(pc.meta.get('effect_owner_id', opp.player_id))
    eff_owner = engine.state.players[eff_owner_id]
    tap_player = engine.state.players[1 - eff_owner_id]
    tid = pc.target_instance_ids[int(act['index'])]
    target = tap_player.find_stack(int(tid)) if tid is not None else None
    if target is not None and (not target.tapped):
        engine._set_stack_tapped(tap_player, target, True)
        target.skip_next_untap_step = True
    remaining = int(pc.meta.get('remaining', 1)) - 1
    next_untapped = [s for s in tap_player.battle_zone if _is_creature_stack(engine, tap_player, s) and (not s.tapped)]
    if remaining > 0 and next_untapped:
        if len(next_untapped) <= remaining:
            for s in next_untapped[:remaining]:
                engine._set_stack_tapped(tap_player, s, True)
                s.skip_next_untap_step = True
        else:
            _open_choice(engine, eff_owner, effect_id='W04_PURE1_OPP_TAP', choice_kind='STACK', source_name=pc.source_card_name, prompt='タップする自身のアンタップしているクリーチャーを1体選んでください（2/2体目）', candidates=[s.top_card for s in next_untapped], target_instance_ids=[s.instance_id for s in next_untapped], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': remaining, 'effect_owner_id': eff_owner_id}, decision_player=tap_player.player_id)
            return True
    engine._finish_effect_choice(pc)
    return True
_register_ssx_attack_bridge('dm25rp2_031', _pure1_on_attack)
register_choice_handler('W04_PURE1_OPP_TAP', _resolve_pure1_opp_tap)
register_spec_override('dm25rp2_035', lambda cd, sp: patch_spec(sp, guard_strike=True, blocker=True, actions=(), ssx_actions=()), workstream=WS)

def _squall_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.total_cards >= 3:
        if ctx.get('allow_interactive', True) and owner.deck:
            _open_choice(engine, owner, effect_id='W04_OPT_DRAW_N', choice_kind='MODE', source_name='スコール＝シャコル', prompt='カードを2枚引きますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=['2枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': 2})
            return True
        engine._draw(owner, 2)
    return True
register_trigger_handler('dm25rp2_035', 'ON_TURN_END', _squall_on_turn_end, workstream=WS)
register_spec_override('dm25rp2_039', lambda cd, sp: patch_spec(sp, actions=(EffectAction(trigger='ON_PLAY', op='POWER_MINUS_OPP', amount=3000),), ssx_actions=()), workstream=WS)

def _rakuzou_fumi_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.total_cards >= 3:
        opp = _opp(engine, owner)
        cands = _targetable_opp_stacks(engine, opp)
        if cands:
            if ctx.get('allow_interactive', True) and len(cands) > 1:
                _open_choice(engine, owner, effect_id='W04_FUMI_MINUS_9000', choice_kind='STACK', source_name='楽像フミ', prompt='相手のクリーチャーを1体選びパワーを-9000する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
                return True
            cands[0].power_mod_turn -= 9000
            if engine._stack_effective_power(opp, cands[0]) <= 0:
                engine._destroy_stack(opp, cands[0])
    return True

def _resolve_fumi_minus_9000(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    stk = opp.find_stack(int(tid)) if tid is not None else None
    if stk is not None:
        stk.power_mod_turn -= 9000
        if engine._stack_effective_power(opp, stk) <= 0:
            engine._destroy_stack(opp, stk)
    engine._finish_effect_choice(pc)
    return True
_register_ssx_attack_bridge('dm25rp2_039', _rakuzou_fumi_on_attack)
register_choice_handler('W04_FUMI_MINUS_9000', _resolve_fumi_minus_9000)
register_spec_override('dm25rp2_043', lambda cd, sp: patch_spec(sp, actions=(), ssx_actions=()), workstream=WS)

def _larva_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive', True) and len(owner.hand) > 1:
        _open_choice(engine, owner, effect_id='W04_LARVA_DISCARD', choice_kind='CARD', source_name='ラーヴァ＝アーヴァ', prompt='捨てる自分の手札を1枚選んでください（その後2枚引く）', candidates=list(owner.hand), allow_pass=False, ctx=ctx)
        return True
    if owner.hand:
        c = owner.hand.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
    engine._draw(owner, 2)
    return True

def _resolve_larva_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    chosen = pc.candidates[int(act['index'])]
    if chosen in me.hand:
        me.hand.remove(chosen)
        chosen.tapped = False
        me.graveyard.append(chosen)
    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True

def _larva_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.total_cards >= 3:
        opp = _opp(engine, owner)
        cands = _targetable_opp_stacks(engine, opp, creatures_only=False, pred=lambda s: s.top_card.card_def.cost <= 6)
        if cands:
            if ctx.get('allow_interactive', True) and len(cands) > 1:
                _open_choice(engine, owner, effect_id='W04_DM25RP2_S04_DESTROY', choice_kind='STACK', source_name='ラーヴァ＝アーヴァ', prompt='破壊する相手のコスト6以下のエレメントを1つ選んでください', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
                return True
            engine._destroy_stack(opp, cands[0])
    return True
register_trigger_handler('dm25rp2_043', 'ON_PLAY', _larva_on_play, workstream=WS)
register_choice_handler('W04_LARVA_DISCARD', _resolve_larva_discard)
_register_ssx_attack_bridge('dm25rp2_043', _larva_on_attack)
_COASTER_END = (EffectAction(trigger='ON_ATTACK_END', op='DRAW', count=1, per_stack_card=True), EffectAction(trigger='ON_ATTACK_END', op='DESTROY_SELF'))
register_spec_override('dm25rp2_066', lambda cd, sp: patch_spec(sp, actions=_COASTER_END, ssx_actions=_COASTER_END), workstream=WS)
register_spec_override('dm25rp1_s01', lambda cd, sp: patch_spec(sp, escape=True, actions=(), ssx_actions=()), workstream=WS)

def _sho_chaos_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    max_cost = source_stack.top_card.card_def.cost if source_stack is not None else 2
    cands = [c for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= max_cost]
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_SHO_CHAOS_PLAY', choice_kind='CARD', source_name='昇カオスマントラ', prompt=f'手札からコスト{max_cost}以下のクリーチャーを1体出してもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx)
        return True
    _deploy_card_to_bz(engine, owner, cands[0], owner.hand, 'HAND', ctx)
    return True

def _resolve_sho_chaos_play(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            _deploy_card_to_bz(engine, me, chosen, me.hand, 'HAND', {'return_phase': pc.return_phase})
    engine._finish_effect_choice(pc)
    return True
_register_ssx_attack_bridge('dm25rp1_s01', _sho_chaos_on_attack)
register_choice_handler('W04_SHO_CHAOS_PLAY', _resolve_sho_chaos_play)
_DESMONARCH_END = (EffectAction(trigger='ON_ATTACK_END', op='UNTAP_SELF', once_per_turn=True),)
register_spec_override('dm25rp1_s04', lambda cd, sp: patch_spec(sp, actions=(), ssx_actions=_DESMONARCH_END), workstream=WS)

def _desmonarch_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    pool = [owner.deck.pop(0) for _ in range(min(4, len(owner.deck)))]
    cands = [c for c in pool if c.card_def.is_neo_creature() or c.card_def.is_pure_evolution()]
    if not cands:
        owner.deck.extend(pool)
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_TAKASUGI_PICK', choice_kind='CARD', source_name='魔誕の悪魔デスモナーク', prompt='山札上4枚からNEOクリーチャーまたは進化クリーチャーを1体手札に加えてもよい（任意）', candidates=cands, allow_pass=True, ctx=ctx, pool=pool)
        return True
    chosen = cands[0]
    chosen.tapped = False
    owner.hand.append(chosen)
    for rem in pool:
        if rem is not chosen:
            owner.deck.append(rem)
    return True

def _desmonarch_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and mark_once_per_turn(engine, source_stack, owner.player_id, 'dm25rp1_s04_first_atk'):
        source_stack.tapped = False
    return True
register_trigger_handler('dm25rp1_s04', 'ON_PLAY', _desmonarch_on_play, workstream=WS)
register_trigger_handler('dm25rp1_s04', 'ON_ATTACK_END', _desmonarch_on_attack_end, workstream=WS)
register_spec_override('dm25rp1_002', lambda cd, sp: patch_spec(sp, blocker=True, ssx_grant_shield_st=True, grant_shield_st=True, actions=(EffectAction(trigger='ON_PLAY', op='ADD_SHIELD', count=1, optional=True),)), workstream=WS)
register_spec_override('dm25rp1_004', lambda cd, sp: patch_spec(sp, actions=(EffectAction(trigger='ON_PLAY', op='DRAW', count=1, optional=True),), ssx_actions=()), workstream=WS)

def _rekishi_destroy_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_stack: ElementStack) -> bool:
    if target is holder_stack and target.top_card.card_id == 'dm25rp1_004' and (target in owner.battle_zone):
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        top = target.top_card
        top.tapped = False
        owner.hand.append(top)
        for uc in target.under_cards:
            uc.tapped = False
            owner.graveyard.append(uc)
        return True
    return False

def _rekishi_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.top_card.card_id != 'dm25rp1_004':
        top_c = source_stack.top_card
        top_spec = get_compiled_spec(top_c.card_def)
        on_play_acts = [a for a in top_spec.actions if a.trigger == 'ON_PLAY']
        has_custom = get_trigger_handler(top_c.card_id, 'ON_PLAY') is not None
        if not has_custom and (not on_play_acts):
            return True
        if ctx.get('allow_interactive', True):
            if not has_custom and len(on_play_acts) > 1:
                labels = [f'[出た時#{i + 1}] {a.op}' for i, a in enumerate(on_play_acts)]
                cands = [top_c] * len(on_play_acts)
            else:
                labels = [f'《{top_c.name}》の「出た時」能力を使う']
                cands = [top_c]
            _open_choice(engine, owner, effect_id='W04_REKISHI_REUSE', choice_kind='MODE', source_name='～歴史ある王騎士～', prompt=f'《{top_c.name}》の「このクリーチャーが出た時」で始まる能力を1つ使いますか？（任意）', candidates=cands, candidate_labels=labels, allow_pass=True, pass_label='使わない', ctx=ctx, meta={'stack_id': source_stack.instance_id, 'multi_dsl': not has_custom and len(on_play_acts) > 1})
            return True
        execute_triggered_effects(engine, owner.player_id, top_c.card_def, 'ON_PLAY', source_stack=source_stack, source_card=top_c, allow_interactive=False, return_phase=str(ctx.get('return_phase', engine.state.phase)), return_decision_player=ctx.get('return_decision_player', engine.state.decision_player))
        return True
    if ctx.get('allow_interactive', True) and owner.deck:
        _open_choice(engine, owner, effect_id='W04_OPT_DRAW_N', choice_kind='MODE', source_name='～歴史ある王騎士～', prompt='出た時能力を再使用してカードを1枚引きますか？（任意）', candidates=[source_card] if source_card else [], candidate_labels=['1枚引く'], allow_pass=True, pass_label='引かない', ctx=ctx, meta={'draw_n': 1})
        return True
    engine._draw(owner, 1)
    return True

def _resolve_rekishi_reuse(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    stk = me.find_stack(int(pc.meta.get('stack_id', -1)))
    if act.get('kind') != 'PASS' and stk is not None:
        top_c = stk.top_card
        ret_phase = pc.return_phase
        ret_dp = pc.return_decision_player
        engine._finish_effect_choice(pc)
        if pc.meta.get('multi_dsl'):
            top_spec = get_compiled_spec(top_c.card_def)
            on_play_acts = [a for a in top_spec.actions if a.trigger == 'ON_PLAY']
            idx = int(act.get('index', 0))
            if 0 <= idx < len(on_play_acts):
                _execute_action_list(engine, me, top_c.name, [on_play_acts[idx]], stk, source_card=top_c, allow_interactive=True, return_phase=ret_phase, return_decision_player=ret_dp)
        else:
            execute_triggered_effects(engine, me.player_id, top_c.card_def, 'ON_PLAY', source_stack=stk, source_card=top_c, allow_interactive=True, return_phase=ret_phase, return_decision_player=ret_dp)
        return True
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp1_004', 'ON_DESTROY', _rekishi_destroy_repl, workstream=WS)
register_choice_handler('W04_REKISHI_REUSE', _resolve_rekishi_reuse)
_register_ssx_attack_bridge('dm25rp1_004', _rekishi_on_attack)
register_spec_override('dm25rp1_006', lambda cd, sp: patch_spec(sp, slayer=True, ssx_grant_grave_summon=True, actions=(EffectAction(trigger='ON_PLAY', op='MILL', count=3, optional=True),)), workstream=WS)
register_spec_override('dm25rp1_010', lambda cd, sp: patch_spec(sp, mach_fighter=True, ssx_power_bonus=0, actions=(EffectAction(trigger='ON_PLAY', op='MANA_BOOST', count=1, optional=True),), ssx_actions=()), workstream=WS)

def _yunagi_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s):
            s.power_mod_turn += 4000
            s.powered_breaker_until_turn = max(s.powered_breaker_until_turn, engine.state.global_turn)
    return True
_register_ssx_attack_bridge('dm25rp1_010', _yunagi_on_attack)
register_spec_override('dm25rp1_015', lambda cd, sp: patch_spec(sp, shield_trigger=True, ssx_spell_untargetable=True, actions=(EffectAction(trigger='ON_PLAY', op='DRAW', count=1), EffectAction(trigger='ON_PLAY', op='DISCARD_SELF', count=1), EffectAction(trigger='ON_PLAY', op='BOUNCE_OPP', count=1, optional=True))), workstream=WS)
_BERYUGADES_ATK = (EffectAction(trigger='ON_ATTACK', op='DISCARD_OPP', count=1, random_discard=True),)
register_spec_override('dm25rp1_017', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=_BERYUGADES_ATK, ssx_actions=_BERYUGADES_ATK), workstream=WS)

def _beryugades_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    untapped = _targetable_opp_stacks(engine, opp, pred=lambda s: not s.tapped)
    if not untapped:
        return True
    if ctx.get('allow_interactive', True) and len(untapped) > 1:
        _open_choice(engine, owner, effect_id='W04_DM25RP2_S04_DESTROY', choice_kind='STACK', source_name='魔誕の穿将ベリュガデス', prompt='相手のアンタップしているクリーチャーを1体選び破壊する', candidates=[s.top_card for s in untapped], target_instance_ids=[s.instance_id for s in untapped], allow_pass=False, ctx=ctx)
        return True
    engine._destroy_stack(opp, untapped[0])
    return True
register_trigger_handler('dm25rp1_017', 'ON_PLAY', _beryugades_on_play, workstream=WS)
register_spec_override('dm25rp1_020', lambda cd, sp: patch_spec(sp, shield_trigger=True, ssx_power_bonus=0, battle_power_bonus=5000, actions=(EffectAction(trigger='ON_PLAY', op='BATTLE_SELF_AND_OPP', optional=True),)), workstream=WS)
register_spec_override('dm25rp1_033', lambda cd, sp: patch_spec(sp, just_diver=True, actions=(), ssx_actions=()), workstream=WS)
_register_ssx_attack_bridge('dm25rp1_033', _sozohakai_on_play)
_KUROUMA_ATK = (EffectAction(trigger='ON_ATTACK', op='RECOVER_GRAVE_TO_HAND', filter_kind='CREATURE', optional=True),)
register_spec_override('dm25rp1_038', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=_KUROUMA_ATK, ssx_actions=_KUROUMA_ATK), workstream=WS)

def _kurouma_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> int | None:
    if holder_stack is None and card.card_id == 'dm25rp1_038' and player.graveyard:
        return max(1, cost - len(player.graveyard))
    return None
register_static_hook('dm25rp1_038', 'COST_MOD', _kurouma_cost_mod, workstream=WS)
_KOKKO_WIN = (EffectAction(trigger='ON_BATTLE_WIN', op='BATTLE_SELF_AND_OPP', optional=True, once_per_turn=True),)
register_spec_override('dm25rp1_041', lambda cd, sp: patch_spec(sp, evo_cost_reduction=2, actions=_KOKKO_WIN, ssx_actions=_KOKKO_WIN), workstream=WS)

def _kokko_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, req_civs: Civ, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> int | None:
    if holder_stack is not None and holder_stack.top_card.card_id == 'dm25rp1_041' and (evo_target is holder_stack) and (player.player_id == holder_owner.player_id):
        return max(1, cost - 2)
    return None

def _kokko_on_battle_win(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not mark_once_per_turn(engine, source_stack, owner.player_id, 'dm25rp1_041_win'):
        return True
    opp = _opp(engine, owner)
    cands = _targetable_opp_stacks(engine, opp)
    if not cands:
        return True
    if ctx.get('allow_interactive', True):
        _open_choice(engine, owner, effect_id='W04_GANVITE_PICK_OPP', choice_kind='STACK', source_name='コッコ・超魂・ルピア', prompt='バトルさせる相手のクリーチャーを1体選んでください（任意）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, ctx=ctx, meta={'ally_id': source_stack.instance_id})
        return True
    engine._resolve_creature_battle(owner, source_stack, opp, cands[0])
    return True
register_static_hook('dm25rp1_041', 'COST_MOD', _kokko_cost_mod, workstream=WS)
register_trigger_handler('dm25rp1_041', 'ON_BATTLE_WIN', _kokko_on_battle_win, workstream=WS)
_MOSTERIO_ATK = (EffectAction(trigger='ON_ATTACK', op='RECOVER_MANA_TO_HAND', optional=True),)
register_spec_override('dm25rp1_045', lambda cd, sp: patch_spec(sp, actions=(EffectAction(trigger='ON_PLAY', op='MANA_BOOST', count=1), *_MOSTERIO_ATK), ssx_actions=_MOSTERIO_ATK), workstream=WS)
register_spec_override('dm25rp1_055', lambda cd, sp: patch_spec(sp, blocker=True, ssx_blocker=True), workstream=WS)
register_static_hook('dm25rp1_055', 'CAN_BLOCK', lambda e, owner, target, h_owner, h_stack: True if target is h_stack else None, workstream=WS)
register_spec_override('dm25rp1_072', lambda cd, sp: patch_spec(sp, power_attacker=4000, powered_breaker=True), workstream=WS)

def _blaze_earring_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int:
    if target is holder_stack and holder_stack.top_card.card_id != 'dm25rp1_072' and (engine.state.pending_attacker_id == target.instance_id):
        return 4000
    return 0
register_static_hook('dm25rp1_072', 'POWER_MOD', _blaze_earring_power_mod, workstream=WS)
register_static_hook('dm25rp1_072', 'BREAKERS_MOD', _ssx_powered_breaker_mod, workstream=WS)
register_spec_override('dm25rp1_077', lambda cd, sp: patch_spec(sp, guardman=True, cant_attack=True, ssx_power_bonus=0, opp_turn_power_bonus=5000), workstream=WS)

def _paco85_power_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, holder_owner: 'PlayerZoneState', holder_stack: ElementStack) -> int:
    if target is holder_stack and holder_stack.top_card.card_id != 'dm25rp1_077' and (engine.state.turn_player != owner.player_id):
        return 5000
    return 0
register_static_hook('dm25rp1_077', 'POWER_MOD', _paco85_power_mod, workstream=WS)
