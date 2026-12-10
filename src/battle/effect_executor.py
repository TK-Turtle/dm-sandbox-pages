from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice, PlayerZoneState
from src.battle.effect_dsl import CardEffectSpec, EffectAction, compile_card_effect_spec
from src.engine.models import CardDef, CardInstance, CardType, ElementStack
from src.engine.state import MAX_BZ_SLOTS
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
_SPEC_CACHE: dict[tuple[str, str], CardEffectSpec] = {}

def get_compiled_spec(card_def: CardDef) -> CardEffectSpec:
    key = (card_def.card_id, card_def.text)
    spec = _SPEC_CACHE.get(key)
    if spec is None:
        spec = compile_card_effect_spec(name=card_def.name, card_type=card_def.card_type.value, text=card_def.text)
        _SPEC_CACHE[key] = spec
    return spec

def clear_spec_cache() -> None:
    _SPEC_CACHE.clear()

def _matches_filter_kind(card: CardInstance, filter_kind: str) -> bool:
    if filter_kind == 'ST_CARD':
        return get_compiled_spec(card.card_def).shield_trigger
    if filter_kind == 'CREATURE':
        return card.card_def.card_type == CardType.CREATURE
    if filter_kind == 'SPELL':
        return card.card_def.card_type == CardType.SPELL
    if filter_kind == 'TAMASEED':
        return card.card_def.card_type == CardType.TAMASEED
    return True

def _filter_opp_creatures(opp: PlayerZoneState, *, global_turn: int, max_power: int | None=None, max_cost: int | None=None, untapped_only: bool=False, source_cost: int | None=None) -> list[ElementStack]:
    res: list[ElementStack] = []
    for s in opp.battle_zone:
        if not s.is_creature or s.is_sealed:
            continue
        if s.has_just_diver(global_turn):
            continue
        if source_cost is not None and 'ssx_cost_protection' in s.effective_super_soul_x():
            if source_cost < s.top_card.card_def.cost:
                continue
        if max_power is not None and s.effective_power() > max_power:
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if untapped_only and s.tapped:
            continue
        res.append(s)
    return res

def _apply_target_opp_op(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, op: str, source_name: str) -> None:
    st = engine.state
    if op == 'DESTROY_OPP':
        engine._destroy_stack(opp, target)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》を破壊')
    elif op == 'BOUNCE_OPP':
        engine._remove_specific_opp_element(me, opp, target, 'hand', f'{source_name}効果')
    elif op == 'SEND_OPP_TO_MANA':
        engine._remove_specific_opp_element(me, opp, target, 'mana', f'{source_name}効果')
    elif op == 'SHIELDIZE_OPP':
        engine._remove_specific_opp_element(me, opp, target, 'shield', f'{source_name}効果')
    elif op == 'TAP_OPP':
        engine._set_stack_tapped(opp, target, True)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》をタップ')
    elif op == 'FREEZE_OPP':
        until_turn = st.global_turn + 1 if me.player_id == st.turn_player else st.global_turn
        target.freeze_until_global_turn = max(target.freeze_until_global_turn, until_turn)
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》は攻撃もブロックもできない')
    elif op == 'SEND_TO_ABYSS':
        engine._send_to_abyss(opp, target, f'{source_name}効果')
    elif op == 'ADD_SEAL_OPP':
        engine._add_seals(opp, target, 1, reason=f'{source_name}効果')

def _run_immediate_op(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, source_name: str, action: EffectAction, source_stack: ElementStack | None) -> bool:
    st = engine.state
    op = action.op
    if op == 'DRAW':
        before = len(me.hand)
        engine._draw(me, action.count)
        drawn = len(me.hand) - before
        if st.phase != 'GAME_OVER' and drawn > 0:
            st.event_log.append(f'  -> {source_name}効果: {drawn}枚ドロー')
        return drawn > 0
    if op == 'DISCARD_SELF':
        discarded = 0
        for _ in range(min(action.count, len(me.hand))):
            c = me.hand.pop()
            c.tapped = False
            me.graveyard.append(c)
            discarded += 1
        if discarded > 0:
            st.event_log.append(f'  -> {source_name}効果: 自分の手札を{discarded}枚捨てた')
        return discarded > 0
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
        milled = 0
        for _ in range(min(action.count, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            me.graveyard.append(c)
            milled += 1
        if milled > 0:
            st.event_log.append(f'  -> {source_name}効果: 山札から{milled}枚を墓地へ')
        return milled > 0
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
        discarded = 0
        for _ in range(min(action.count, len(opp.hand))):
            c = opp.hand.pop(0)
            c.tapped = False
            opp.graveyard.append(c)
            discarded += 1
        if discarded > 0:
            st.event_log.append(f'  -> {source_name}効果: 相手の手札を{discarded}枚捨てさせた')
        return discarded > 0
    if op == 'UNTAP_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            engine._set_stack_tapped(me, source_stack, False)
            st.event_log.append(f'  -> {source_name}効果: アンタップ')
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
        broken = engine._pop_shield_card(me, 0, to_hand=True, allow_st=False)
        if broken is not None:
            st.event_log.append(f'  -> {source_name}効果: 自分のシールド《{broken.name}》をブレイク')
        return broken is not None
    if op == 'BREAK_OPP_SHIELD':
        if not opp.shields:
            return False
        broken = engine._pop_shield_card(opp, 0, to_hand=True, allow_st=False)
        if broken is not None:
            me.broke_shield_this_turn = True
            me.turbo_rush_active = True
            st.event_log.append(f'  -> {source_name}効果: 相手のシールド《{broken.name}》をブレイク')
        return broken is not None
    if op == 'ADD_SEAL_SELF':
        if source_stack is not None and source_stack in me.battle_zone:
            engine._add_seals(me, source_stack, action.count, reason=f'{source_name}効果')
            return True
        return False
    if op == 'BATTLE_SELF_AND_OPP':
        my_c = [s for s in me.battle_zone if s.is_creature]
        opp_c = _filter_opp_creatures(opp, global_turn=st.global_turn)
        if not my_c or not opp_c:
            return False
        fighter = max(my_c, key=lambda s: s.effective_power())
        winnable = [s for s in opp_c if s.effective_power() <= fighter.effective_power()]
        target = max(winnable, key=lambda s: s.effective_power()) if winnable else min(opp_c, key=lambda s: s.effective_power())
        fp = fighter.effective_power()
        tp = target.effective_power()
        sg_cands = [s for s in opp.battle_zone if s is not target and s.is_creature and (not s.is_sealed) and (not s.tapped) and get_compiled_spec(s.top_card.card_def).super_guardman]
        if sg_cands:
            guard = max(sg_cands, key=lambda s: s.effective_power())
            engine._set_stack_tapped(opp, guard, True)
            target = guard
            tp = target.effective_power()
            st.event_log.append(f'  -> スーパーガードマン置換: 《{guard.top_card.name}》({tp})が代わりにバトル')
        st.event_log.append(f'  -> {source_name}効果バトル: 《{fighter.top_card.name}》({fp}) vs 《{target.top_card.name}》({tp})')
        f_slayer = engine._stack_has_slayer(fighter)
        t_slayer = engine._stack_has_slayer(target)
        if fp >= tp or f_slayer:
            engine._destroy_stack(opp, target)
        if tp >= fp or t_slayer:
            engine._destroy_stack(me, fighter)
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
        creatures = _filter_opp_creatures(opp, global_turn=st.global_turn)
        if not creatures:
            return False
        killable = [s for s in creatures if s.effective_power() - action.amount <= 0]
        target = max(killable, key=lambda s: s.effective_power()) if killable else max(creatures, key=lambda s: s.effective_power())
        target.power_mod_turn -= action.amount
        st.event_log.append(f'  -> {source_name}効果: 《{target.top_card.name}》のパワーを-{action.amount}')
        if action.zero_kill:
            engine._check_state_based_actions()
        return True
    if op == 'PLAY_FROM_HAND_OR_GRAVE':
        zones: list[tuple[str, list[CardInstance]]] = []
        if action.source in ('HAND', 'HAND_OR_GRAVE'):
            zones.append(('手札', me.hand))
        if action.source in ('GRAVE', 'HAND_OR_GRAVE'):
            zones.append(('墓地', me.graveyard))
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
                new_stack = engine._enter_battle_zone(me, chosen_card, evo_target=None)
                st.event_log.append(f'  -> {source_name}効果: {chosen_zone_label}から《{chosen_card.name}》をコストを支払わずに出した')
                engine._enqueue_trigger(owner_id=me.player_id, trigger_type='ON_PLAY', source_card=chosen_card, source_stack_id=new_stack.instance_id)
            return True
        return False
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
        base_meta: dict[str, Any] = {'op': op, 'remaining_actions': remaining, 'source_stack_id': source_stack.instance_id if source_stack is not None else None, 'source_card': source_card, 'return_phase': return_phase, 'prev_succeeded': prev_succeeded}
        if resume_attack_ctx:
            base_meta.update(resume_attack_ctx)
        if mode_ctx:
            base_meta['mode_ctx'] = mode_ctx
        if op in ('DRAW', 'DISCARD_SELF', 'MANA_BOOST', 'MILL', 'ADD_SHIELD', 'DISCARD_OPP', 'UNTAP_SELF', 'GRANT_SA_ALL', 'POWER_MINUS_OPP', 'PLAY_FROM_HAND_OR_GRAVE', 'ADD_SEAL_SELF'):
            if is_opt and allow_interactive and (source_card is not None):
                op_desc_map = {'DRAW': f'{action.count}枚ドローする', 'DISCARD_SELF': f'手札を{action.count}枚捨てる', 'MANA_BOOST': f'山札上{action.count}枚をマナに置く', 'MILL': f'山札上{action.count}枚を墓地に置く', 'ADD_SHIELD': f'シールドを{action.count}枚追加する', 'DISCARD_OPP': f'相手の手札を{action.count}枚捨てさせる', 'UNTAP_SELF': 'アンタップする', 'GRANT_SA_ALL': 'スピードアタッカーを付与する', 'POWER_MINUS_OPP': f'相手クリーチャーのパワーを-{action.amount}する', 'PLAY_FROM_HAND_OR_GRAVE': 'コストを支払わずに実行する'}
                desc = op_desc_map.get(op, '効果を発動する')
                yes_no_meta = dict(base_meta)
                yes_no_meta['interrupt_type'] = 'YES_NO'
                yes_no_meta['pending_action'] = action
                engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_YES_NO', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}の任意効果：{desc}？（任意）', candidates=[source_card], target_instance_ids=[None], candidate_labels=[f'[発動する] {desc}'], allow_pass=True, pass_label='発動しない', return_phase=return_phase, meta=yes_no_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
                return True
            prev_succeeded = _run_immediate_op(engine, me, opp, source_name, action, source_stack)
            continue
        if op == 'LOOK_TOP_ADD_HAND':
            if not me.deck or (not action.up_to and action.look_n > len(me.deck) and ('ロマノグリラ' in source_name)):
                st.event_log.append(f'  -> {source_name}効果: 山札が{action.look_n}枚未満のため不発')
                prev_succeeded = False
                continue
            look_n = min(max(1, action.look_n), len(me.deck))
            pool = [me.deck.pop(0) for _ in range(look_n)]
            cands = [c for c in pool if _matches_filter_kind(c, action.filter_kind)]
            if not cands:
                me.deck.extend(pool)
                st.event_log.append(f'  -> {source_name}効果: 山札上{look_n}枚に対象なし（山札の下へ）')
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
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_LOOK_TOP_ADD_HAND', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt=f'山札の上{look_n}枚から手札に加えるカードを1枚選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[手札に加える] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=is_opt, pass_label='加えない（すべて山札の下へ）', return_phase=return_phase, pool=pool, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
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
        if op == 'RECOVER_MANA_TO_HAND':
            if not me.mana_zone:
                prev_succeeded = False
                continue
            cands = list(me.mana_zone)
            if not allow_interactive:
                picked = cands[-1]
                me.mana_zone.remove(picked)
                picked.tapped = False
                me.hand.append(picked)
                st.event_log.append(f'  -> {source_name}効果: マナから《{picked.name}》を手札へ回収')
                prev_succeeded = True
                continue
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_RECOVER_MANA', choice_kind='ADD_TO_HAND', source_card_name=source_name, prompt='マナゾーンから手札に加えるカードを1枚選んでください', candidates=cands, target_instance_ids=[None] * len(cands), candidate_labels=[f'[マナ回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=is_opt, pass_label='回収しない', return_phase=return_phase, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
        if op in ('DESTROY_OPP', 'BOUNCE_OPP', 'SEND_OPP_TO_MANA', 'SHIELDIZE_OPP', 'TAP_OPP', 'FREEZE_OPP', 'SEND_TO_ABYSS', 'ADD_SEAL_OPP'):
            if op == 'TAP_OPP':
                targets = _filter_opp_creatures(opp, global_turn=st.global_turn, untapped_only=True) or _filter_opp_creatures(opp, global_turn=st.global_turn)
            else:
                targets = _filter_opp_creatures(opp, global_turn=st.global_turn, max_power=action.max_power, max_cost=action.max_cost)
            if not targets:
                prev_succeeded = False
                continue
            if not allow_interactive:
                best = max(targets, key=lambda s: s.effective_power())
                _apply_target_opp_op(engine, me, opp, best, op, source_name)
                prev_succeeded = True
                continue
            op_jp_map = {'DESTROY_OPP': '破壊', 'BOUNCE_OPP': 'バウンス', 'SEND_OPP_TO_MANA': 'マナ送り', 'SHIELDIZE_OPP': 'シールド化', 'TAP_OPP': 'タップ', 'FREEZE_OPP': '攻撃・ブロック不可付与', 'SEND_TO_ABYSS': '深淵送り', 'ADD_SEAL_OPP': '封印付与'}
            op_jp = op_jp_map[op]
            engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_TARGET_OPP', choice_kind='TARGET_CREATURE', source_card_name=source_name, prompt=f'{op_jp}する相手のクリーチャーを1体選んでください', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[{op_jp}] {s.top_card.name}（P:{s.effective_power()}）' for s in targets], allow_pass=is_opt, pass_label=f'{op_jp}しない', return_phase=return_phase, meta=base_meta, owner_id=me.player_id, return_decision_player=return_decision_player))
            return True
    if mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0:
        if st.pending_triggers:
            st.post_triggers_continuation = {'resume_stage': 'RESUME_MODE_SELECT', 'mode_owner_id': me.player_id, 'mode_source_name': source_name, 'mode_source_card': source_card, 'mode_source_stack_id': source_stack.instance_id if source_stack is not None else None, 'mode_ctx': mode_ctx, 'mode_return_phase': return_phase, 'mode_return_decision_player': return_decision_player, 'resume_attack_ctx': resume_attack_ctx}
            if engine._drain_pending_triggers():
                return True
            st.post_triggers_continuation = None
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
    meta: dict[str, Any] = {'interrupt_type': 'MODE_SELECT', 'mode_ctx': {'modes': modes, 'allow_repeat': allow_repeat, 'selected_indices': selected_indices, 'modes_remaining': modes_remaining}, 'avail_mode_indices': avail_indices, 'source_stack_id': source_stack.instance_id if source_stack is not None else None, 'source_card': source_card, 'return_phase': return_phase}
    if resume_attack_ctx:
        meta.update(resume_attack_ctx)
    engine._open_effect_choice(PendingChoice(effect_id='AUTO_DSL_MODE_SELECT', choice_kind='SELECT_CARD', source_card_name=source_name, prompt=f'{source_name}: モードを選択してください（残り{modes_remaining}回）', candidates=[source_card for _ in avail_indices], target_instance_ids=[None] * len(avail_indices), candidate_labels=[f'[モード{i + 1}] {modes[i][0]}' for i in avail_indices], allow_pass=False, return_phase=return_phase, meta=meta, owner_id=me.player_id, return_decision_player=return_decision_player))
    return True

def execute_triggered_effects(engine: BattleEngine, player_id: int, card_def: CardDef, trigger: str, source_stack: ElementStack | None=None, *, source_card: CardInstance | None=None, resume_attack_ctx: dict[str, Any] | None=None, return_phase: str | None=None, return_decision_player: int | None=None, allow_interactive: bool | None=None, allow_final_revolution: bool=False) -> bool:
    st = engine.state
    if st.phase == 'GAME_OVER':
        return False
    spec = get_compiled_spec(card_def)
    me = st.players[player_id]
    eff_return_phase = return_phase or ('ATTACK_DECLARE' if resume_attack_ctx else st.phase)
    eff_return_dp = st.decision_player if return_decision_player is None else return_decision_player
    eff_interactive = allow_interactive if allow_interactive is not None else trigger != 'ON_DESTROY' or st.decision_player == player_id
    if trigger in ('SPELL_RESOLVE', 'ON_PLAY') and spec.mode_count > 0 and spec.modes and (source_card is not None):
        mode_ctx = {'modes': spec.modes, 'allow_repeat': spec.mode_allow_repeat, 'selected_indices': [], 'modes_remaining': spec.mode_count}
        if eff_interactive:
            return _open_next_mode_choice(engine, me, source_name=card_def.name, source_card=source_card, source_stack=source_stack, mode_ctx=mode_ctx, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)
        all_acts: list[EffectAction] = []
        for i in range(min(spec.mode_count, len(spec.modes))):
            all_acts.extend(spec.modes[i][1])
        return _execute_action_list(engine, me, card_def.name, all_acts, source_stack, source_card=source_card, allow_interactive=False, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)
    matching = [a for a in spec.actions if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution)]
    if source_stack is not None and source_stack.is_hyper_active(me.turn_count):
        matching.extend((a for a in spec.hyper_actions if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution)))
    if source_stack is not None and source_stack.under_cards:
        for uc in source_stack.under_cards:
            uc_spec = get_compiled_spec(uc.card_def)
            for a in uc_spec.ssx_actions:
                if a.trigger == trigger and (not a.is_final_revolution or allow_final_revolution):
                    matching.append(a)
    if not matching:
        return False
    return _execute_action_list(engine, me, card_def.name, matching, source_stack, source_card=source_card, allow_interactive=eff_interactive, return_phase=eff_return_phase, return_decision_player=eff_return_dp, resume_attack_ctx=resume_attack_ctx)

def resolve_dsl_effect_choice(engine: BattleEngine, me: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> None:
    st = engine.state
    opp = st.players[1 - me.player_id]
    effect_id = pc.effect_id
    src_stack_id = pc.meta.get('source_stack_id')
    src_stack = me.find_stack(int(src_stack_id)) if src_stack_id is not None else None
    src_card: CardInstance | None = pc.meta.get('source_card')
    mode_ctx: dict[str, Any] | None = pc.meta.get('mode_ctx')
    prev_succeeded = bool(pc.meta.get('prev_succeeded', True))
    resume_attack_ctx: dict[str, Any] | None = None
    if pc.meta.get('resume_attack'):
        resume_attack_ctx = {'resume_attack': True, 'attacker_id': pc.meta.get('attacker_id'), 'target_id': pc.meta.get('target_id')}
    if effect_id == 'AUTO_DSL_MODE_SELECT':
        avail_indices: list[int] = list(pc.meta.get('avail_mode_indices') or [])
        chosen_mode_idx = avail_indices[act['index']]
        assert mode_ctx is not None
        modes = mode_ctx['modes']
        label, mode_actions = modes[chosen_mode_idx]
        next_mode_ctx = {'modes': modes, 'allow_repeat': mode_ctx.get('allow_repeat', False), 'selected_indices': [*mode_ctx.get('selected_indices', []), chosen_mode_idx], 'modes_remaining': int(mode_ctx.get('modes_remaining', 1)) - 1}
        st.event_log.append(f'  -> {pc.source_card_name}モード選択: {label}')
        opened = _execute_action_list(engine, me, pc.source_card_name, list(mode_actions), src_stack, source_card=src_card, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx, prev_succeeded=True, mode_ctx=next_mode_ctx)
        if opened or st.phase == 'GAME_OVER':
            return
        engine._finish_effect_choice(pc)
        return
    if effect_id == 'AUTO_DSL_YES_NO':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}任意効果: 発動しない')
            prev_succeeded = False
        else:
            pending_act: EffectAction | None = pc.meta.get('pending_action')
            if pending_act is not None:
                prev_succeeded = _run_immediate_op(engine, me, opp, pc.source_card_name, pending_act, src_stack)
            else:
                prev_succeeded = True
    elif effect_id == 'AUTO_DSL_LOOK_TOP_ADD_HAND':
        if act['kind'] == 'PASS':
            me.deck.extend(pc.pool)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 加えず山札の下へ戻した')
            prev_succeeded = False
        else:
            chosen = pc.candidates[act['index']]
            chosen.tapped = False
            me.hand.append(chosen)
            for rem in pc.pool:
                if rem is not chosen:
                    me.deck.append(rem)
            st.event_log.append(f'  -> {pc.source_card_name}効果: 《{chosen.name}》を手札に加え、残りを山札の下へ')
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
            chosen.tapped = False
            me.hand.append(chosen)
            st.event_log.append(f'  -> {pc.source_card_name}効果: マナから《{chosen.name}》を手札へ回収')
            prev_succeeded = True
    elif effect_id == 'AUTO_DSL_TARGET_OPP':
        if act['kind'] == 'PASS':
            st.event_log.append(f'  -> {pc.source_card_name}効果: 対象を選ばない')
            prev_succeeded = False
        else:
            tid = pc.target_instance_ids[act['index']]
            target = opp.find_stack(tid) if tid is not None else None
            if target is not None:
                _apply_target_opp_op(engine, me, opp, target, str(pc.meta.get('op', 'DESTROY_OPP')), pc.source_card_name)
                prev_succeeded = True
            else:
                prev_succeeded = False
    if st.phase == 'GAME_OVER':
        return
    remaining: list[EffectAction] = list(pc.meta.get('remaining_actions') or [])
    if remaining or (mode_ctx and int(mode_ctx.get('modes_remaining', 0)) > 0):
        opened = _execute_action_list(engine, me, pc.source_card_name, remaining, src_stack, source_card=src_card, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, resume_attack_ctx=resume_attack_ctx, prev_succeeded=prev_succeeded, mode_ctx=mode_ctx)
        if opened or st.phase == 'GAME_OVER':
            return
    engine._finish_effect_choice(pc)
