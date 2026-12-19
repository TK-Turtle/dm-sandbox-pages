from __future__ import annotations
import random
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.engine.state import MAX_BZ_SLOTS
from src.battle.cards.registry import get_trigger_handler, mark_once_per_turn, patch_spec, register_card_meta, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler, get_replacement_hooks
from src.battle.effect_dsl import EffectAction
from src.battle.effect_executor import _execute_action_list, _execute_free_card, execute_triggered_effects, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W06_creatures_multicolor'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _det_rng(engine: 'BattleEngine') -> random.Random:
    rng = getattr(engine, '_w06_rng', None)
    if rng is None:
        rng = random.Random(int(getattr(engine.state, 'seed', 0)) ^ 22278)
        setattr(engine, '_w06_rng', rng)
    return rng

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_element_card(cd: CardDef) -> bool:
    return cd.card_type in _ELEMENT_TYPES

def _is_multicolor(cd: CardDef) -> bool:
    return bin(int(cd.civs)).count('1') >= 2

def _is_spell_or_twinpact_spell(cd: CardDef, max_cost: int | None=None) -> tuple[bool, bool]:
    if cd.card_type == CardType.SPELL:
        if max_cost is None or cd.cost <= max_cost:
            return (True, False)
        return (False, False)
    if cd.spell_side_text and cd.spell_side_cost is not None:
        if max_cost is None or cd.spell_side_cost <= max_cost:
            return (True, True)
    return (False, False)

def _is_non_creature_playable(cd: CardDef, max_cost: int | None=None) -> tuple[bool, bool]:
    if cd.card_type != CardType.CREATURE:
        if max_cost is None or cd.cost <= max_cost:
            return (True, False)
        return (False, False)
    if cd.spell_side_text and cd.spell_side_cost is not None:
        if max_cost is None or cd.spell_side_cost <= max_cost:
            return (True, True)
    return (False, False)

def _targetable_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', *, max_cost: int | None=None, max_power: int | None=None, blocker_only: bool=False, untapped_only: bool=False) -> list[ElementStack]:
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
        if blocker_only and (not engine._stack_has_blocker_for(opp, s)):
            continue
        if untapped_only and s.tapped:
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

def _is_pass(act: dict[str, Any]) -> bool:
    return act.get('kind') == 'PASS' or act.get('action') == 'PASS' or act.get('type') == 'EFFECT_PASS'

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
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'w06_mode_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    engine._open_effect_choice(PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=labels_list, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {})))
    return True

def _discard_card(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, *, by_opp_of: 'PlayerZoneState | None'=None) -> bool:
    if card not in player.hand:
        return False
    if engine.state.turn_player != player.player_id:
        for fn in _MADNESS_HANDLERS.get(card.card_def.card_id, ()):
            if fn(engine, player, card):
                return True
    player.hand.remove(card)
    card.tapped = False
    player.graveyard.append(card)
    engine._on_cards_put_to_grave(player, [card])
    if by_opp_of is not None:
        engine._on_opp_cards_discarded(by_opp_of, player, [card])
    return True
_MADNESS_HANDLERS: dict[str, list[Any]] = {}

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

def _sba_zero_power(engine: 'BattleEngine', target_owner: 'PlayerZoneState') -> None:
    for s in list(target_owner.battle_zone):
        if not _is_creature_stack(engine, target_owner, s):
            continue
        if engine._stack_effective_power(target_owner, s) <= 0:
            if not engine._has_conditional_zero_power_immunity(target_owner, s):
                engine._destroy_stack(target_owner, s, ignore_opp_leave_immunity=True)

def _restore_card_to_zone(owner: 'PlayerZoneState', card: CardInstance, zone: str) -> None:
    card.tapped = False
    if zone == 'HAND':
        if card not in owner.hand:
            owner.hand.append(card)
    elif zone == 'GRAVE':
        if card not in owner.graveyard:
            owner.graveyard.append(card)
    elif zone == 'MANA':
        if card not in owner.mana_zone:
            owner.mana_zone.append(card)
    elif zone == 'DECK_TOP':
        if card not in owner.deck:
            owner.deck.insert(0, card)
    elif zone in ('DECK', 'DECK_BOTTOM'):
        if card not in owner.deck:
            owner.deck.append(card)
    elif zone == 'SHIELD':
        if card not in owner.shields:
            owner.shields.append(card)

def _has_used_once_per_turn(engine: 'BattleEngine', stack: ElementStack | None, owner_id: int, key: str) -> bool:
    gturn = engine.state.global_turn
    if stack is not None:
        return stack.used_once_per_turn.get(key) == gturn
    p = engine.state.players[owner_id]
    p_map = getattr(p, 'used_once_per_turn', None)
    return isinstance(p_map, dict) and p_map.get(key) == gturn

def _is_externally_attack_locked(engine: 'BattleEngine', target: ElementStack) -> bool:
    gt = engine.state.global_turn
    if gt <= max(target.cannot_attack_until_global_turn, target.freeze_until_global_turn):
        return True
    if _check_cant_atk_blk(engine, target):
        return True
    return False

def _deploy_from_zone(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str='HAND', tapped: bool=False, restore_zone: str | None=None) -> ElementStack | None:
    rz = from_zone if restore_zone is None else restore_zone
    if card.card_def.card_type == CardType.CREATURE and (not engine._can_player_play_creature(owner)):
        if rz:
            _restore_card_to_zone(owner, card, rz)
        return None
    st = engine._enter_battle_zone(owner, card, tapped=tapped, from_zone=from_zone, paid_mana=False)
    if st is None:
        if rz:
            _restore_card_to_zone(owner, card, rz)
        return None
    setattr(st, '_w06_from_zone', from_zone)
    return st

def _execute_free_card_safe(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str='HAND', cast_spell_side: bool=False, restore_zone: str | None=None, spell_to_deck_bottom: bool=False, allow_interactive: bool | None=None) -> bool:
    rz = from_zone if restore_zone is None else restore_zone
    is_spell = cast_spell_side or card.card_def.card_type == CardType.SPELL
    if is_spell:
        if hasattr(engine, '_can_player_cast_spell') and (not engine._can_player_cast_spell(owner)):
            if rz:
                _restore_card_to_zone(owner, card, rz)
            return False
    elif card.card_def.card_type == CardType.CREATURE:
        if not engine._can_player_play_creature(owner):
            if rz:
                _restore_card_to_zone(owner, card, rz)
            return False
    kwargs: dict[str, Any] = {'from_zone': from_zone, 'cast_spell_side': cast_spell_side, 'spell_to_deck_bottom': spell_to_deck_bottom}
    if allow_interactive is not None:
        kwargs['allow_interactive'] = allow_interactive
    _execute_free_card(engine, owner, card, **kwargs)
    return True

def _open_deck_bottom_order_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', cards: list[CardInstance], source_card_name: str, ctx: dict[str, Any], *, prompt_prefix: str='山札の下に置くカードを選ぶ', after_action: dict[str, Any] | None=None) -> bool:
    if not cards:
        return False
    if len(cards) == 1:
        owner.deck.append(cards[0])
        return False
    return _open_choice(engine, owner.player_id, 'W06_DECK_BOTTOM_ORDER', 'CARD', source_card_name, f'{prompt_prefix}（先に選んだカードほど上側・残り{len(cards)}枚）', candidates=list(cards), allow_pass=False, ctx=ctx, pool=list(cards), meta={'prompt_prefix': prompt_prefix, 'after_action': after_action})

def _deck_bottom_order_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pool):
        chosen = pool.pop(idx)
        me.deck.append(chosen)
    if len(pool) >= 2:
        _open_choice(engine, me.player_id, 'W06_DECK_BOTTOM_ORDER', 'CARD', pc.source_card_name, f"{pc.meta.get('prompt_prefix', '山札の下に置くカードを選ぶ')}（残り{len(pool)}枚）", candidates=list(pool), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=pool, meta=dict(pc.meta))
        return True
    if len(pool) == 1:
        me.deck.append(pool[0])
    after = pc.meta.get('after_action')
    engine._finish_effect_choice(pc)
    if isinstance(after, dict) and after.get('kind') == 'S008_EXEC':
        c_uid = after.get('card_uid')
        use_spell = bool(after.get('use_spell', False))
        card = after.get('card')
        if card is not None and (c_uid is None or card.uid == c_uid):
            _execute_free_card_safe(engine, me, card, from_zone='DECK', cast_spell_side=use_spell, restore_zone='DECK_BOTTOM')
    return True
register_choice_handler('W06_DECK_BOTTOM_ORDER', _deck_bottom_order_choice)

def _ex_life_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    t_owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    target = t_owner.find_stack(pc.meta.get('stack_id'))
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        sh_idx = next((i for i, sc in enumerate(t_owner.shields) if sc.uid == chosen.uid), None)
        if sh_idx is not None:
            ex_card = engine._pop_shield_card(t_owner, sh_idx, to_hand=False, allow_st=False, by_replacement=True)
            if ex_card is not None:
                ex_card.tapped = False
                t_owner.graveyard.append(ex_card)
                engine._on_cards_put_to_grave(t_owner, [ex_card])
            if target is not None:
                extra_uids: list[int] | None = getattr(target, '_w06_extra_ex_life_uids', None)
                if extra_uids and chosen.uid in extra_uids:
                    extra_uids.remove(chosen.uid)
                target.ex_life_shield_uid = extra_uids[0] if extra_uids else None
                engine.state.event_log.append(f"  -> エクストラEXライフ置換: 《{target.top_card.name}》は場にとどまる（{pc.meta.get('reason', '')}）")
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W06_S007_EX_LIFE_PICK', _ex_life_pick_choice)

def _try_ex_life_leave_replace(engine: 'BattleEngine', target_owner: 'PlayerZoneState', target: ElementStack, reason: str) -> bool:
    extra_uids: list[int] | None = getattr(target, '_w06_extra_ex_life_uids', None)
    if extra_uids:
        for uid in list(extra_uids):
            idx = next((i for i, sc in enumerate(target_owner.shields) if sc.uid == uid), None)
            if idx is not None:
                ex_card = engine._pop_shield_card(target_owner, idx, to_hand=False, allow_st=False, by_replacement=True)
                if ex_card is not None:
                    ex_card.tapped = False
                    target_owner.graveyard.append(ex_card)
                extra_uids.remove(uid)
                target.ex_life_shield_uid = extra_uids[0] if extra_uids else None
                engine.state.event_log.append(f'  -> エクストラEXライフ置換: 《{target.top_card.name}》は場にとどまる（{reason}）')
                return True
    if target.ex_life_shield_uid is not None:
        ex_idx = next((i for i, sc in enumerate(target_owner.shields) if sc.uid == target.ex_life_shield_uid), None)
        if ex_idx is not None:
            ex_card = engine._pop_shield_card(target_owner, ex_idx, to_hand=False, allow_st=False, by_replacement=True)
            if ex_card is not None:
                ex_card.tapped = False
                target_owner.graveyard.append(ex_card)
            setattr(target, '_w06_ex_life_uid', target.ex_life_shield_uid)
            target.ex_life_shield_uid = None
            engine.state.event_log.append(f'  -> EXライフ置換: 《{target.top_card.name}》は場にとどまる（{reason}）')
            return True
    return False

def _move_stack_to_zone(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, dest: str, reason: str, *, is_targeted: bool=True, force_tapped_mana: bool=False) -> bool:
    if target not in target_owner.battle_zone:
        return False
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target, by_opponent=actor.player_id != target_owner.player_id):
        engine.state.event_log.append(f'  -> 離れない耐性: 《{target.top_card.name}》（{reason}無効）')
        return False
    _prev_lctx = getattr(engine.state, '_active_leave_ctx', None)
    _lkind = {'HAND': 'BOUNCE', 'MANA': 'MANA', 'DECK_BOTTOM': 'DECK_BOTTOM', 'SHIELD': 'SHIELD'}.get(dest, 'LEAVE')
    setattr(engine.state, '_active_leave_ctx', {'kind': _lkind, 'to_top': False})
    try:
        for ev_nm in ('ON_LEAVE_REPLACE', 'ON_LEAVE'):
            for h_st, fn in engine._iter_plugin_replacement_hooks(target_owner, ev_nm):
                if fn(engine, target_owner, target, h_st):
                    return False
    finally:
        setattr(engine.state, '_active_leave_ctx', _prev_lctx)
    if _try_ex_life_leave_replace(engine, target_owner, target, reason):
        return False
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in moved:
            c.tapped = False
            if dest == 'HAND':
                target_owner.hand.append(c)
            elif dest == 'MANA':
                engine._put_to_mana(target_owner, c, force_tapped=force_tapped_mana)
            elif dest == 'DECK_BOTTOM':
                target_owner.deck.append(c)
            elif dest == 'SHIELD':
                target_owner.shields.append(c)
            else:
                target_owner.graveyard.append(c)
        if dest == 'GRAVE_NON_DESTROY' and moved:
            engine._on_cards_put_to_grave(target_owner, moved)
        engine.state.event_log.append(f'  -> G-NEO耐性: 《{target.top_card.name}》は場にとどまる（{reason}）')
        return False
    has_on_leave = engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE') or get_trigger_handler(target.top_card.card_id, 'ON_LEAVE') is not None
    target_owner.battle_zone.remove(target)
    target_owner.cannot_leave_until.pop(target.instance_id, None)
    all_cards = target.all_cards()
    for c in all_cards:
        c.tapped = False
        if dest == 'HAND':
            target_owner.hand.append(c)
        elif dest == 'MANA':
            engine._put_to_mana(target_owner, c, force_tapped=force_tapped_mana)
        elif dest == 'DECK_BOTTOM':
            target_owner.deck.append(c)
        elif dest == 'SHIELD':
            target_owner.shields.append(c)
        elif dest == 'GRAVE_NON_DESTROY':
            target_owner.graveyard.append(c)
    if dest == 'GRAVE_NON_DESTROY' and all_cards:
        engine._on_cards_put_to_grave(target_owner, all_cards)
    engine.state.event_log.append(f'  -> {dest}へ移動: 《{target.top_card.name}》（{reason}）')
    if has_on_leave:
        engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=None, payload={'dest': dest, 'reason': reason})
    for pl_oth in engine.state.players:
        for oth_st in list(pl_oth.battle_zone):
            if oth_st.is_sealed or oth_st is target:
                continue
            if engine._stack_has_dsl_trigger(pl_oth, oth_st, 'ON_OTHER_LEAVE') or get_trigger_handler(oth_st.top_card.card_id, 'ON_OTHER_LEAVE') is not None:
                engine._enqueue_trigger(owner_id=pl_oth.player_id, trigger_type='ON_OTHER_LEAVE', source_card=oth_st.top_card, source_stack_id=oth_st.instance_id, payload={'left_stack_id': target.instance_id, 'dest': dest, 'reason': reason})
    return True

def _make_dispector_sasageru_hook(amount: int, *, require_oni_time: bool=False):

    def _hook(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
        if h_stack is None or player.player_id != h_owner.player_id:
            return (cost, req_civs)
        if card.card_def.card_type != CardType.CREATURE or not _is_race(card.card_def, 'ディスペクター'):
            return (cost, req_civs)
        if getattr(card, '_skip_sasageru_destroy', False) or 'SASAGERU' in (getattr(card, '_decline_opt_cost_ids', set()) or set()):
            return (cost, req_civs)
        if require_oni_time:
            opp = _opp(engine, h_owner)
            if len(h_owner.shields) + len(opp.shields) > 6:
                return (cost, req_civs)
        min_floor = max(1, bin(int(req_civs)).count('1'))
        return (max(min_floor, cost - amount), req_civs)
    return _hook

def _make_sasageru_consume_handler(*, require_oni_time: bool=False):

    def _on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if source_stack is None or source_stack not in owner.battle_zone:
            return True
        if require_oni_time:
            opp = _opp(engine, owner)
            if len(owner.shields) + len(opp.shields) > 6:
                return True
        played_sid = ctx.get('played_stack_id')
        played_st = owner.find_stack(played_sid) if played_sid is not None else None
        if played_st is None or played_st is source_stack:
            return True
        if ctx.get('is_summon') is False or ctx.get('paid_mana') is False:
            return True
        if getattr(played_st, '_skip_sasageru_destroy', False) or 'SASAGERU' in (getattr(played_st, '_decline_opt_cost_ids', set()) or set()):
            return True
        if played_st.top_card.card_def.card_type == CardType.CREATURE and _is_race(played_st.top_card.card_def, 'ディスペクター'):
            engine._destroy_stack(owner, source_stack)
        return True
    return _on_ally_play

def _make_escape_hook(card_id: str, card_name: str):

    def _hook(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
        if stack is not h_stack or not owner.shields:
            return False
        if getattr(stack, '_w06_escape_declining', False):
            setattr(stack, '_w06_escape_declining', False)
            return False
        if engine.state.phase != 'EFFECT_CHOICE':
            _open_choice(engine, owner.player_id, f'W06_ESCAPE_{card_id}', 'CARD', card_name, 'エスケープ：破壊のかわりに手札に加える自分のシールドを1つ選ぶ（スキップで破壊）', candidates=list(owner.shields), allow_pass=True, pass_label='破壊を受け入れる', meta={'stack_id': stack.instance_id})
            return True
        sh = engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False, by_replacement=True)
        if sh is not None:
            engine.state.event_log.append(f'  -> エスケープ: 《{card_name}》は破壊のかわりにシールドを1つ手札へ')
            return True
        return False

    def _choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
        sid = pc.meta.get('stack_id')
        st = me.find_stack(sid) if sid is not None else None
        if _is_pass(act):
            if st is not None:
                setattr(st, '_w06_escape_declining', True)
                engine._destroy_stack(me, st)
                setattr(st, '_w06_escape_declining', False)
            engine._finish_effect_choice(pc)
            return True
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == chosen.uid), None)
            if sh_idx is not None:
                engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False, by_replacement=True)
                engine.state.event_log.append(f'  -> エスケープ: 《{card_name}》は破壊のかわりにシールドを1つ手札へ')
        engine._finish_effect_choice(pc)
        return True
    register_choice_handler(f'W06_ESCAPE_{card_id}', _choice)
    return _hook

def _run_mekraid(engine: 'BattleEngine', owner: 'PlayerZoneState', source_name: str, max_cost: int, race_tokens: tuple[str, ...], ctx: dict[str, Any], effect_id: str, *, source_stack: ElementStack | None=None, once_per_turn_key: str | None=None) -> bool:
    looked: list[CardInstance] = []
    for _ in range(3):
        if owner.deck:
            looked.append(owner.deck.pop(0))
    if not looked:
        return True
    cands: list[CardInstance] = []
    spell_flags: list[bool] = []
    labels: list[str] = []
    for c in looked:
        cd = c.card_def
        if not any((_is_race(cd, tok) for tok in race_tokens)):
            continue
        if cd.cost <= max_cost:
            cands.append(c)
            spell_flags.append(False)
            labels.append(f'{c.name} (コスト{cd.cost})')
        if cd.spell_side_text and cd.spell_side_cost is not None and (cd.spell_side_cost <= max_cost):
            cands.append(c)
            spell_flags.append(True)
            labels.append(f'[呪文面] {c.name} (コスト{cd.spell_side_cost})')
    if not cands:
        owner.deck.extend(looked)
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, effect_id, 'CARD', source_name, f'メクレイド{max_cost}：コストを支払わずに実行するカードを1枚選ぶ（スキップ可）', candidates=cands, candidate_labels=labels, allow_pass=True, ctx=ctx, pool=looked, meta={'max_cost': max_cost, 'spell_flags': spell_flags, 'once_per_turn_key': once_per_turn_key, 'source_stack_id': source_stack.instance_id if source_stack is not None else None})
    if once_per_turn_key is not None:
        mark_once_per_turn(engine, source_stack, owner.player_id, once_per_turn_key)
    best_i = max(range(len(cands)), key=lambda i: cands[i].card_def.spell_side_cost or 0 if spell_flags[i] else cands[i].card_def.cost)
    chosen, use_spell = (cands[best_i], spell_flags[best_i])
    rem = [c for c in looked if c.uid != chosen.uid]
    owner.deck.extend(rem)
    _execute_free_card_safe(engine, owner, chosen, from_zone='DECK', cast_spell_side=use_spell, restore_zone='DECK_BOTTOM')
    return True

def _register_mekraid_choice(effect_id: str) -> None:

    def _handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
        pool = list(pc.pool)
        if _is_pass(act):
            me.deck.extend(pool)
            engine._finish_effect_choice(pc)
            return True
        idx = int(act.get('index', 0))
        spell_flags = pc.meta.get('spell_flags', [])
        if 0 <= idx < len(pc.candidates):
            opt_key = pc.meta.get('once_per_turn_key')
            if opt_key:
                sid = pc.meta.get('source_stack_id')
                st = me.find_stack(sid) if sid is not None else None
                mark_once_per_turn(engine, st, me.player_id, opt_key)
            chosen = pc.candidates[idx]
            use_spell = bool(spell_flags[idx]) if idx < len(spell_flags) else False
            rem = [c for c in pool if c.uid != chosen.uid]
            me.deck.extend(rem)
            _execute_free_card_safe(engine, me, chosen, from_zone='DECK', cast_spell_side=use_spell, restore_zone='DECK_BOTTOM')
        else:
            me.deck.extend(pool)
        engine._finish_effect_choice(pc)
        return True
    register_choice_handler(effect_id, _handler)

def _execute_copied_cip(engine: 'BattleEngine', owner: 'PlayerZoneState', target_cd: CardDef, ctx: dict[str, Any], *, source_stack: ElementStack | None=None) -> bool:
    dummy_ci = CardInstance(uid=-abs(target_cd.numeric_id or 999999), card_def=target_cd)
    return execute_triggered_effects(engine, owner.player_id, target_cd, trigger='ON_PLAY', source_card=dummy_ci, source_stack=source_stack, allow_interactive=bool(ctx.get('allow_interactive', False)), return_phase=ctx.get('return_phase'), return_decision_player=ctx.get('return_decision_player'))

def _set_cant_attack_and_block(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack) -> None:
    until = owner.turn_count + 1
    store = getattr(engine.state, '_w06_cant_atk_blk', None)
    if store is None:
        store = {}
        setattr(engine.state, '_w06_cant_atk_blk', store)
    store[target.instance_id] = (owner.player_id, until)
    until_gt = engine.state.global_turn + 2
    target.cannot_attack_until_global_turn = max(target.cannot_attack_until_global_turn, until_gt)
    target.cannot_block_until_global_turn = max(getattr(target, 'cannot_block_until_global_turn', -1), until_gt)

def _check_cant_atk_blk(engine: 'BattleEngine', target: ElementStack) -> bool:
    store = getattr(engine.state, '_w06_cant_atk_blk', None)
    if not store or target.instance_id not in store:
        return False
    lock_pid, until_turn = store[target.instance_id]
    if engine.state.players[lock_pid].turn_count < until_turn:
        return True
    del store[target.instance_id]
    return False
register_spec_override('dm26rp3_s007', lambda cd, sp: patch_spec(sp, ex_life=True, blocker=True, breakers=3, grant_shield_st=False, actions=()), workstream=WS)

def _s007_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    uids: list[int] = []
    if source_stack.ex_life_shield_uid is not None:
        uids.append(source_stack.ex_life_shield_uid)
    needed = max(0, 2 - len(uids))
    if needed > 0:
        added = _add_shield_from_deck(engine, owner, needed, face_up=False)
        for c in added:
            uids.append(c.uid)
    setattr(source_stack, '_w06_extra_ex_life_uids', uids)
    if uids and source_stack.ex_life_shield_uid is None:
        source_stack.ex_life_shield_uid = uids[0]
    return True

def _s007_on_destroy_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack:
        return False
    return _try_ex_life_leave_replace(engine, owner, stack, '破壊')

def _s007_on_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    all_cands: list[CardInstance] = []
    labels: list[str] = []
    owners_map: list[tuple[int, int]] = []
    for idx, sc in enumerate(opp.shields):
        all_cands.append(sc)
        labels.append(f'相手のシールド#{idx + 1}')
        owners_map.append((opp.player_id, sc.uid))
    for idx, sc in enumerate(owner.shields):
        all_cands.append(sc)
        labels.append(f'自分のシールド#{idx + 1}')
        owners_map.append((owner.player_id, sc.uid))
    if not all_cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_S007_TAP_BREAK', 'CARD', '「正義と正義と正義と正義」', 'ブレイクするシールドを1つ選ぶ（自分・相手問わず、スキップ可）', candidates=all_cands, candidate_labels=labels, allow_pass=True, ctx=ctx, meta={'owners_map': owners_map, 'source_stack_id': source_stack.instance_id if source_stack else None})
    if opp.shields:
        engine._execute_break_shields_by_uids(owner, opp, [opp.shields[0].uid], attacker=source_stack)
    return True

def _s007_tap_break_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        omap = pc.meta.get('owners_map', [])
        if 0 <= idx < len(omap):
            t_pid, sh_uid = omap[idx]
            target_pl = engine.state.players[t_pid]
            src_st = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
            engine.state.return_phase = pc.return_phase
            opened = engine._execute_break_shields_by_uids(me, target_pl, [sh_uid], reason='「正義と正義と正義と正義」タップ時', attacker=src_st)
            if opened:
                return True
    engine._finish_effect_choice(pc)
    return True

def _s007_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.tapped = False
    if owner.deck:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W06_S007_EOT_DRAW', 'MODE', '「正義と正義と正義と正義」', 'カードを1枚引きますか？', candidate_labels=['カードを1枚引く', '引かない'], allow_pass=False, ctx=ctx)
        engine._draw(owner, 1)
    return True

def _s007_eot_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s007', 'ON_PLAY', _s007_on_play, workstream=WS)

def _s007_on_leave_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack:
        return False
    return _try_ex_life_leave_replace(engine, owner, stack, '離脱')

def _s007_cond_st(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, holder_owner: 'PlayerZoneState', holder_stack: ElementStack | None) -> bool:
    if owner.player_id != holder_owner.player_id:
        return False
    for s in owner.battle_zone:
        if s.is_sealed:
            continue
        if s.ex_life_shield_uid == card.uid:
            return True
        if card.uid in (getattr(s, '_w06_extra_ex_life_uids', None) or ()):
            return True
    return False
register_replacement_hook('dm26rp3_s007', 'ON_DESTROY', _s007_on_destroy_replace, workstream=WS)
register_replacement_hook('dm26rp3_s007', 'ON_LEAVE', _s007_on_leave_replace, workstream=WS)
register_static_hook('dm26rp3_s007', 'CONDITIONAL_SHIELD_TRIGGER', _s007_cond_st, workstream=WS)
register_trigger_handler('dm26rp3_s007', 'ON_TAP', _s007_on_tap, workstream=WS)
register_trigger_handler('dm26rp3_s007', 'ON_TURN_END', _s007_on_turn_end, workstream=WS)
register_choice_handler('W06_S007_TAP_BREAK', _s007_tap_break_choice)
register_choice_handler('W06_S007_EOT_DRAW', _s007_eot_draw_choice)
register_spec_override('dm26rp3_s008', lambda cd, sp: patch_spec(sp, ex_life=True, blocker=True, mach_fighter=True, breakers=2, win_all_battles=True, actions=()), workstream=WS)

def _s008_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    _det_rng(engine).shuffle(owner.deck)
    elem_count = sum((1 for s in owner.battle_zone if not s.is_sealed))
    if elem_count <= 0:
        return True
    looked = [owner.deck.pop(0) for _ in range(min(elem_count, len(owner.deck)))]
    if not looked:
        return True
    cands: list[CardInstance] = []
    spell_flags: list[bool] = []
    labels: list[str] = []
    for c in looked:
        cands.append(c)
        spell_flags.append(False)
        labels.append(f'{c.name} (コスト{c.card_def.cost})')
        if c.card_def.spell_side_text and c.card_def.spell_side_cost is not None:
            cands.append(c)
            spell_flags.append(True)
            labels.append(f'[呪文面] {c.name} (コスト{c.card_def.spell_side_cost})')
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_S008_EOT_EXEC', 'CARD', 'キング∞エンペラー', f'山札の上{len(looked)}枚からコストを支払わずに実行するカードを1枚選ぶ（スキップ可）', candidates=cands, candidate_labels=labels, allow_pass=True, ctx=ctx, pool=looked, meta={'spell_flags': spell_flags})
    chosen = max(looked, key=lambda c: c.card_def.cost)
    rem = [c for c in looked if c.uid != chosen.uid]
    owner.deck.extend(rem)
    _execute_free_card_safe(engine, owner, chosen, from_zone='DECK', restore_zone='DECK_BOTTOM')
    return True

def _s008_eot_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    base_ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    if _is_pass(act):
        if len(pool) >= 2 and _open_deck_bottom_order_choice(engine, me, pool, 'キング∞エンペラー', base_ctx):
            return True
        me.deck.extend(pool)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    spell_flags = pc.meta.get('spell_flags', [])
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        use_spell = bool(spell_flags[idx]) if idx < len(spell_flags) else False
        rem = [c for c in pool if c.uid != chosen.uid]
        if len(rem) >= 2 and _open_deck_bottom_order_choice(engine, me, rem, 'キング∞エンペラー', base_ctx, after_action={'kind': 'S008_EXEC', 'card': chosen, 'card_uid': chosen.uid, 'use_spell': use_spell}):
            return True
        me.deck.extend(rem)
        engine._finish_effect_choice(pc)
        _execute_free_card_safe(engine, me, chosen, from_zone='DECK', cast_spell_side=use_spell, restore_zone='DECK_BOTTOM')
        return True
    me.deck.extend(pool)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s008', 'ON_TURN_END', _s008_on_turn_end, workstream=WS)
register_choice_handler('W06_S008_EOT_EXEC', _s008_eot_choice)
register_spec_override('dm26rp3_s009', lambda cd, sp: patch_spec(sp, sympathy_target='自分のクリーチャー', ex_life=True, speed_attacker=True, breakers=2, guardman=False, super_guardman=True, actions=()), workstream=WS)

def _s009_open_play(engine: 'BattleEngine', owner: 'PlayerZoneState', atk_cost: int, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < atk_cost]
    if not cands:
        return False
    return _open_choice(engine, owner.player_id, 'W06_S009_PLAY', 'CARD', '爆龍羅王 ゴリナボルト', f'コスト{atk_cost - 1}以下のクリーチャーを1体、手札から出す（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx)

def _s009_shared_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, ctx: dict[str, Any], *, is_self: bool) -> bool:
    if is_self and source_stack is not None and mark_once_per_turn(engine, source_stack, owner.player_id, 'gorinabolt_first_atk'):
        source_stack.tapped = False
    atk_cost = ctx.get('attacker_cost')
    if atk_cost is None:
        atk_id = ctx.get('attacker_id')
        atk_st = owner.find_stack(atk_id) if atk_id is not None else source_stack
        atk_cost = atk_st.top_card.card_def.cost if atk_st is not None else 8
    atk_cost = int(atk_cost)
    if ctx.get('allow_interactive'):
        if len(owner.deck) >= 1:
            return _open_choice(engine, owner.player_id, 'W06_S009_DRAW', 'MODE', '爆龍羅王 ゴリナボルト', 'カードを1枚引きますか？（その後、攻撃中より低コストのクリーチャーを手札から出せる）', candidate_labels=['1枚引く', '引かない'], allow_pass=True, ctx=ctx, meta={'atk_cost': atk_cost})
        _s009_open_play(engine, owner, atk_cost, ctx)
        return True
    if owner.deck:
        engine._draw(owner, 1)
    cands = [c for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < atk_cost]
    if cands:
        chosen = max(cands, key=lambda c: c.card_def.cost)
        owner.hand.remove(chosen)
        _deploy_from_zone(engine, owner, chosen, from_zone='HAND', restore_zone='HAND')
    return True

def _s009_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _s009_shared_attack(engine, owner, source_stack, ctx, is_self=True)

def _s009_on_ally_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _s009_shared_attack(engine, owner, source_stack, ctx, is_self=False)

def _s009_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act) and int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    atk_cost = int(pc.meta.get('atk_cost', 8))
    if _s009_open_play(engine, me, atk_cost, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
        return True
    engine._finish_effect_choice(pc)
    return True

def _s009_play_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.hand:
                me.hand.remove(chosen)
                _deploy_from_zone(engine, me, chosen, from_zone='HAND', restore_zone='HAND')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s009', 'ON_ATTACK', _s009_on_attack, workstream=WS)
register_trigger_handler('dm26rp3_s009', 'ON_ALLY_ATTACK', _s009_on_ally_attack, workstream=WS)
register_choice_handler('W06_S009_DRAW', _s009_draw_choice)
register_choice_handler('W06_S009_PLAY', _s009_play_choice)
register_spec_override('dm26rp3_s010', lambda cd, sp: patch_spec(sp, guard_strike=True, ex_life=True, speed_attacker=True, world_breaker=True, breakers=5, opp_no_creature_on_attack=True, opp_cant_attack_player=True, actions=()), workstream=WS)

def _s010_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.entered_global_turn != engine.state.global_turn:
        return True
    opp = _opp(engine, owner)
    discarded = list(opp.hand)
    for c in discarded:
        _discard_card(engine, opp, c, by_opp_of=owner)
    return True

def _s010_can_play_creature(engine: 'BattleEngine', player: 'PlayerZoneState', h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if player.player_id == h_owner.player_id:
        return None
    if engine.state.turn_player == h_owner.player_id and engine.state.pending_attacker_id == h_stack.instance_id:
        return False
    return None

def _s010_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if player.player_id == h_owner.player_id:
        return None
    has_tapped_cr = any((_is_creature_stack(engine, h_owner, s) and s.tapped for s in h_owner.battle_zone))
    sp = get_compiled_spec(target.top_card.card_def)
    can_hit_untapped = sp.mach_fighter and target.entered_global_turn == engine.state.global_turn
    if not has_tapped_cr and (not can_hit_untapped):
        return False
    return None
register_trigger_handler('dm26rp3_s010', 'ON_ATTACK', _s010_on_attack, workstream=WS)
register_static_hook('dm26rp3_s010', 'CAN_PLAY_CREATURE', _s010_can_play_creature, workstream=WS)
register_static_hook('dm26rp3_s010', 'CAN_ATTACK', _s010_can_attack, workstream=WS)
register_spec_override('dm26rp3_005', lambda cd, sp: patch_spec(sp, ex_life=True, blocker=True, breakers=2, kizuna=True, actions=()), workstream=WS)

def _ririoku_p_ability(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    cands: list[CardInstance] = []
    for c in owner.hand:
        ok, _ = _is_spell_or_twinpact_spell(c.card_def, max_cost=6)
        if ok:
            cands.append(c)
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_005_CAST6', 'CARD', '蒸光逆夢 リリオクパング', 'コスト6以下の呪文を1枚、手札から無料で唱える（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx)
    chosen = max(cands, key=lambda c: c.card_def.spell_side_cost if c.card_def.card_type == CardType.CREATURE else c.card_def.cost)
    owner.hand.remove(chosen)
    _execute_free_card_safe(engine, owner, chosen, from_zone='HAND', cast_spell_side=chosen.card_def.card_type == CardType.CREATURE, restore_zone='HAND')
    return True

def _005_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    kizuna_stacks = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and get_compiled_spec(s.top_card.card_def).kizuna]
    if ctx.get('allow_interactive') and len(kizuna_stacks) >= 2:
        return _open_choice(engine, owner.player_id, 'W06_005_KIZUNA_PICK', 'STACK', '蒸光逆夢 リリオクパング', 'キズナ：[P]能力を使う自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in kizuna_stacks], target_instance_ids=[s.instance_id for s in kizuna_stacks], allow_pass=False, ctx=ctx)
    return _ririoku_p_ability(engine, owner, ctx)

def _005_kizuna_p_handler(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _ririoku_p_ability(engine, owner, ctx)

def _005_kizuna_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    chosen_stack: ElementStack | None = None
    chosen_card: CardInstance | None = None
    if 0 <= idx < len(pc.target_instance_ids):
        chosen_stack = me.find_stack(pc.target_instance_ids[idx])
    if chosen_stack is not None:
        chosen_card = chosen_stack.top_card
    elif 0 <= idx < len(pc.candidates):
        chosen_card = pc.candidates[idx]
    engine._finish_effect_choice(pc)
    next_ctx = {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}
    if chosen_card is not None:
        cid = chosen_card.card_def.card_id
        if cid == 'dm26rp3_005':
            _ririoku_p_ability(engine, me, next_ctx)
            return True
        kizuna_p_fn = get_trigger_handler(cid, 'KIZUNA_P')
        if kizuna_p_fn is not None:
            kizuna_p_fn(engine, me, chosen_card, chosen_stack, next_ctx)
            return True
        spec = get_compiled_spec(chosen_card.card_def)
        if any((a.trigger == 'KIZUNA_P' for a in spec.actions)):
            execute_triggered_effects(engine, me.player_id, chosen_card.card_def, trigger='KIZUNA_P', source_card=chosen_card, source_stack=chosen_stack, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            return True
        if get_trigger_handler(cid, 'ON_PLAY') is not None or any((a.trigger == 'ON_PLAY' for a in spec.actions)):
            execute_triggered_effects(engine, me.player_id, chosen_card.card_def, trigger='ON_PLAY', source_card=chosen_card, source_stack=chosen_stack, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            return True
    return True

def _005_cast6_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.hand:
                me.hand.remove(chosen)
                _execute_free_card_safe(engine, me, chosen, from_zone='HAND', cast_spell_side=chosen.card_def.card_type == CardType.CREATURE, restore_zone='HAND')
    engine._finish_effect_choice(pc)
    return True

def _005_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_005_BOUNCE', 'STACK', '蒸光逆夢 リリオクパング', '手札に戻す相手のクリーチャーを1体選ぶ（スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx)
    _move_stack_to_zone(engine, owner, opp, targets[0], 'HAND', 'リリオクパング攻撃時')
    return True

def _005_bounce_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            t = opp.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                _move_stack_to_zone(engine, me, opp, t, 'HAND', 'リリオクパング攻撃時')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_005', 'ON_PLAY', _005_on_play, workstream=WS)
register_trigger_handler('dm26rp3_005', 'KIZUNA_P', _005_kizuna_p_handler, workstream=WS)
register_trigger_handler('dm26rp3_005', 'ON_ATTACK', _005_on_attack, workstream=WS)
register_choice_handler('W06_005_CAST6', _005_cast6_choice)
register_choice_handler('W06_005_KIZUNA_PICK', _005_kizuna_pick_choice)
register_choice_handler('W06_005_BOUNCE', _005_bounce_choice)
register_spec_override('dm26rp3_006', lambda cd, sp: patch_spec(sp, ex_life=True, mach_fighter=True, breakers=3, sympathy_double=False, sympathy_target='', actions=()), workstream=WS)

def _006_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if player.player_id != h_owner.player_id:
        return (cost, req_civs)
    if h_stack is None and card.card_def.card_id != 'dm26rp3_006':
        return (cost, req_civs)
    if h_stack is not None and (card.card_def.card_type != CardType.CREATURE or card in player.graveyard or card in player.mana_zone):
        return (cost, req_civs)
    fu_count = sum((1 for sc in player.shields if sc.uid in player.face_up_shield_uids))
    if fu_count <= 0:
        return (cost, req_civs)
    min_floor = max(2, bin(int(req_civs)).count('1'))
    return (max(min_floor, cost - 2 * fu_count), req_civs)

def _006_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    revealed = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    if not revealed:
        return True
    if len(revealed) == 1:
        engine._add_shield_card(owner, revealed[0], face_up=True, from_zone='DECK')
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_006_SHIELD_MANA', 'CARD', '煌風逆夢 サヴェスヴァーク', '表向きでシールド化するカードを1枚選ぶ（もう1枚はマナゾーンへ）', candidates=revealed, allow_pass=False, ctx=ctx, pool=revealed)
    sh_c, mn_c = (revealed[0], revealed[1])
    engine._add_shield_card(owner, sh_c, face_up=True, from_zone='DECK')
    engine._put_to_mana(owner, mn_c, force_tapped=False)
    return True

def _006_shield_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    pool = list(pc.pool)
    if 0 <= idx < len(pool):
        sh_c = pool[idx]
        engine._add_shield_card(me, sh_c, face_up=True, from_zone='DECK')
        for c in pool:
            if c.uid != sh_c.uid:
                engine._put_to_mana(me, c, force_tapped=False)
    engine._finish_effect_choice(pc)
    return True

def _006_opt_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True

def _006_on_shield_add(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('face_up', True):
        return True
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_006_OPT_DRAW', 'MODE', '煌風逆夢 サヴェスヴァーク', '表向きでシールドが置かれたため、カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    return True
register_static_hook('dm26rp3_006', 'COST_MOD', _006_cost_mod, workstream=WS)
register_trigger_handler('dm26rp3_006', 'ON_ATTACK', _006_on_attack, workstream=WS)
register_trigger_handler('dm26rp3_006', 'ON_SHIELD_ADD', _006_on_shield_add, workstream=WS)
register_choice_handler('W06_006_SHIELD_MANA', _006_shield_mana_choice)
register_choice_handler('W06_006_OPT_DRAW', _006_opt_draw_choice)
register_spec_override('dm26rp3_007', lambda cd, sp: patch_spec(sp, ex_life=True, breakers=2, must_be_chosen=True, actions=()), workstream=WS)

def _007_draw_and_bottom(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_PLAY':
        if source_stack is not None and source_stack.ex_life_shield_uid is not None:
            setattr(source_stack, '_w06_ex_life_uid', source_stack.ex_life_shield_uid)
    if ctx.get('trigger') == 'ON_SHIELD_LEAVE':
        if source_stack is not None:
            source_stack.used_shield_leave_turn = -1
        sh_uid = ctx.get('shield_uid')
        if sh_uid is not None:
            expected_uid = None
            if source_stack is not None:
                expected_uid = getattr(source_stack, '_w06_ex_life_uid', None) or source_stack.ex_life_shield_uid
            if expected_uid is None or sh_uid != expected_uid:
                return True
            if source_stack is not None:
                setattr(source_stack, '_w06_ex_life_uid', None)
    engine._draw(owner, 1)
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_007_BOTTOM', 'STACK', '歓扉逆夢 バイギャラドスツ', '持ち主の山札の下に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    _move_stack_to_zone(engine, owner, opp, targets[0], 'DECK_BOTTOM', 'バイギャラドスツ')
    return True

def _007_bottom_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _move_stack_to_zone(engine, me, opp, t, 'DECK_BOTTOM', 'バイギャラドスツ')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_007', 'ON_PLAY', _007_draw_and_bottom, workstream=WS)

def _snapshot_ex_life_uid(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is h_stack and stack.ex_life_shield_uid is not None:
        setattr(stack, '_w06_ex_life_uid', stack.ex_life_shield_uid)
    return False
register_replacement_hook('dm26rp3_007', 'ON_DESTROY', _snapshot_ex_life_uid, workstream=WS)
register_trigger_handler('dm26rp3_007', 'ON_SHIELD_LEAVE', _007_draw_and_bottom, workstream=WS)
register_choice_handler('W06_007_BOTTOM', _007_bottom_choice)
register_spec_override('dm26rp3_008', lambda cd, sp: patch_spec(sp, ex_life=True, bad_cost_minus=2, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _008_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        if source_stack.ex_life_shield_uid is not None:
            setattr(source_stack, '_w06_ex_life_uid', source_stack.ex_life_shield_uid)
        if ctx.get('used_bad', False):
            setattr(source_stack, '_w06_bad_destroy_turn', engine.state.global_turn)
    return True

def _008_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and getattr(source_stack, '_w06_bad_destroy_turn', -1) == engine.state.global_turn:
        engine._destroy_stack(owner, source_stack)
    return True

def _008_on_shield_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.used_shield_leave_turn = -1
    if source_stack is None:
        return True
    sh_uid = ctx.get('shield_uid')
    if sh_uid is not None:
        expected_uid = getattr(source_stack, '_w06_ex_life_uid', None) or source_stack.ex_life_shield_uid
        if expected_uid is None or sh_uid != expected_uid:
            return True
        setattr(source_stack, '_w06_ex_life_uid', None)
    if not source_stack.tapped:
        return True
    if getattr(engine.state, 'is_extra_turn', False):
        return True
    owner.extra_turns_queued += 1
    extra = getattr(engine.state, 'extra_turns_queue', None)
    if isinstance(extra, list):
        extra.append(owner.player_id)
    else:
        setattr(engine.state, 'extra_turns_queue', [owner.player_id])
    setattr(engine.state, 'pending_extra_turn_player', owner.player_id)
    engine.state.event_log.append(f'  -> 追加ターン獲得: 《勝次逆夢 スコラッシュ“覇嵐”》({owner.name})')
    return True
register_trigger_handler('dm26rp3_008', 'ON_PLAY', _008_on_play, workstream=WS)
register_trigger_handler('dm26rp3_008', 'ON_TURN_END', _008_on_turn_end, workstream=WS)
register_replacement_hook('dm26rp3_008', 'ON_DESTROY', _snapshot_ex_life_uid, workstream=WS)
register_trigger_handler('dm26rp3_008', 'ON_SHIELD_LEAVE', _008_on_shield_leave, workstream=WS)
register_spec_override('dm26rp3_009', lambda cd, sp: patch_spec(sp, ex_life=True, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _009_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_009_SHIELD_BOT', 'CARD', '羅明逆夢 アシュノムカメイ', '山札の下に置く自分のシールドを1つ選ぶ（そうしたら2枚引く・スキップ可）', candidates=list(owner.shields), allow_pass=True, ctx=ctx)
    sh = engine._pop_shield_card(owner, 0, to_hand=False, allow_st=False)
    if sh is not None:
        owner.deck.append(sh)
        engine._draw(owner, 2)
    return True

def _009_shield_bot_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == chosen.uid), None)
            if sh_idx is not None:
                sh = engine._pop_shield_card(me, sh_idx, to_hand=False, allow_st=False)
                if sh is not None:
                    me.deck.append(sh)
                    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True

def _009_record_ally_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    rec: dict[tuple[int, int], set[int]] = getattr(engine.state, '_w06_destroyed_own_elem_uids', None)
    if rec is None:
        rec = {}
        setattr(engine.state, '_w06_destroyed_own_elem_uids', rec)
    rec.setdefault((engine.state.global_turn, owner.player_id), set()).add(stack.top_card.uid)
    return False

def _009_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    rec: dict[Any, set[int]] = getattr(engine.state, '_w06_destroyed_own_elem_uids', {})
    uids = set(rec.get((engine.state.global_turn, owner.player_id), set())) | set(rec.get(engine.state.global_turn, set()))
    revivable = [c for c in list(owner.graveyard) if c.uid in uids and _is_element_card(c.card_def)]
    if not revivable:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_009_EOT_REVIVE', 'MODE', '羅明逆夢 アシュノムカメイ', f'このターン破壊された自分のエレメント{len(revivable)}つをすべて墓地から出しますか？', candidate_labels=['すべて出す', '出さない'], allow_pass=False, ctx=ctx, meta={'uids': [c.uid for c in revivable]})
    for c in revivable:
        if c in owner.graveyard:
            owner.graveyard.remove(c)
            _deploy_from_zone(engine, owner, c, from_zone='GRAVE')
    return True

def _009_eot_revive_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        uids = set(pc.meta.get('uids', []))
        for c in list(me.graveyard):
            if c.uid in uids:
                me.graveyard.remove(c)
                _deploy_from_zone(engine, me, c, from_zone='GRAVE')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_009', 'ON_PLAY', _009_on_play, workstream=WS)
register_replacement_hook('dm26rp3_009', 'ON_DESTROY', _009_record_ally_destroy, workstream=WS)
register_trigger_handler('dm26rp3_009', 'ON_TURN_END', _009_on_turn_end, workstream=WS)
register_choice_handler('W06_009_SHIELD_BOT', _009_shield_bot_choice)
register_choice_handler('W06_009_EOT_REVIVE', _009_eot_revive_choice)
register_spec_override('dm26rp3_010', lambda cd, sp: patch_spec(sp, ex_life=True, speed_attacker=True, breakers=3, guardman=False, super_guardman=True, actions=()), workstream=WS)

def _010_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_010_MANA_COPY', 'STACK', '鉄禍逆夢 アイングダン・オウマ武斗ン', 'マナゾーンに送る相手のクリーチャーを1体選ぶ（その後CIP能力を1つ使用可・スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx)
    target = targets[0]
    under_cards = list(target.under_cards)
    if _move_stack_to_zone(engine, owner, opp, target, 'MANA', 'アイングダン・オウマ武斗ン'):
        entries = _010_collect_cip_entries(target.top_card, under_cards)
        if entries:
            _010_execute_single_cip_entry(engine, owner, entries[0], ctx, source_stack=source_stack)
    return True

def _010_collect_cip_entries(top_card: CardInstance, under_cards: list[CardInstance] | None=None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for card in [top_card] + list(under_cards or []):
        cd = card.card_def
        if get_trigger_handler(cd.card_id, 'ON_PLAY') is not None:
            entries.append({'kind': 'PLUGIN', 'card': card, 'label': f'《{cd.name}》の出た時能力'})
            continue
        spec = get_compiled_spec(cd)
        expected_mode_trig = spec.mode_trigger or ('SPELL_RESOLVE' if cd.card_type == CardType.SPELL else 'ON_PLAY')
        if expected_mode_trig == 'ON_PLAY' and spec.mode_count > 0 and spec.modes:
            entries.append({'kind': 'MODE', 'card': card, 'label': f'《{cd.name}》のモード選択能力'})
        dsl_on_play = [a for a in spec.actions if a.trigger == 'ON_PLAY' and (not a.is_final_revolution) and (not a.is_ddd_only)]
        if dsl_on_play:
            groups: list[list[EffectAction]] = []
            for act_spec in dsl_on_play:
                if groups and (act_spec.require_prev_success or act_spec.require_prev_fail):
                    groups[-1].append(act_spec)
                else:
                    groups.append([act_spec])
            for grp in groups:
                ops_desc = ' → '.join((a.op for a in grp))
                entries.append({'kind': 'DSL_GROUP', 'card': card, 'actions': grp, 'label': f'《{cd.name}》の出た時能力（{ops_desc}）'})
    return entries

def _010_execute_single_cip_entry(engine: 'BattleEngine', owner: 'PlayerZoneState', entry: dict[str, Any], ctx: dict[str, Any], *, source_stack: ElementStack | None=None) -> bool:
    card: CardInstance = entry['card']
    cd = card.card_def
    kind = entry.get('kind')
    if kind == 'DSL_GROUP':
        dummy_ci = CardInstance(uid=-abs(cd.numeric_id or 999999), card_def=cd)
        return _execute_action_list(engine, owner, cd.name, list(entry.get('actions', [])), source_stack, source_card=dummy_ci, allow_interactive=bool(ctx.get('allow_interactive', False)), return_phase=ctx.get('return_phase') or engine.state.phase, return_decision_player=ctx.get('return_decision_player'))
    return _execute_copied_cip(engine, owner, cd, ctx, source_stack=source_stack)

def _010_mana_copy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            t = opp.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                t_cd = t.top_card.card_def
                under_cards = list(t.under_cards)
                if _move_stack_to_zone(engine, me, opp, t, 'MANA', 'アイングダン・オウマ武斗ン'):
                    entries = _010_collect_cip_entries(t.top_card, under_cards)
                    if entries:
                        _open_choice(engine, me.player_id, 'W06_010_CIP_USE', 'MODE', '鉄禍逆夢 アイングダン・オウマ武斗ン', f'《{t_cd.name}》の「出た時」の能力を1つ使いますか？（任意）', candidate_labels=[f'《{t_cd.name}》の出た時能力を使う', '使わない'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=[t.top_card], meta={'cip_entries': entries})
                        return True
    engine._finish_effect_choice(pc)
    return True

def _010_cip_use_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    t_card = pc.pool[0] if pc.pool else None
    entries: list[dict[str, Any]] = list(pc.meta.get('cip_entries') or [])
    if not entries and t_card is not None:
        entries = _010_collect_cip_entries(t_card)
    if int(act.get('index', 1)) == 0 and entries:
        if len(entries) >= 2:
            _open_choice(engine, me.player_id, 'W06_010_CIP_PICK', 'MODE', '鉄禍逆夢 アイングダン・オウマ武斗ン', '使用する「出た時」の能力を1つ選ぶ', candidate_labels=[e['label'] for e in entries], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'cip_entries': entries})
            return True
        engine._finish_effect_choice(pc)
        _010_execute_single_cip_entry(engine, me, entries[0], {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    engine._finish_effect_choice(pc)
    return True

def _010_cip_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    entries: list[dict[str, Any]] = list(pc.meta.get('cip_entries') or [])
    idx = int(act.get('index', 0))
    engine._finish_effect_choice(pc)
    if 0 <= idx < len(entries):
        _010_execute_single_cip_entry(engine, me, entries[idx], {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True

def _010_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_010_EOT_LOCK', 'CARD', '鉄禍逆夢 アイングダン・オウマ武斗ン', '捨てる手札を1枚選ぶ（次のターン相手はカード1枚まで・スキップ可）', candidates=list(owner.hand), allow_pass=True, ctx=ctx)
    _discard_card(engine, owner, owner.hand[0])
    opp = _opp(engine, owner)
    setattr(opp, '_w06_max_1_card_global_turn', engine.state.global_turn + 1)
    return True

def _010_eot_lock_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if _discard_card(engine, me, chosen):
                setattr(opp, '_w06_max_1_card_global_turn', engine.state.global_turn + 1)
    engine._finish_effect_choice(pc)
    return True

def _010_can_play_limit(engine: 'BattleEngine', player: 'PlayerZoneState', h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if player.player_id == h_owner.player_id:
        return None
    if getattr(player, '_w06_max_1_card_global_turn', -1) == engine.state.global_turn:
        if player.creatures_played_this_turn + player.spells_cast_this_turn >= 1:
            return False
    return None
register_trigger_handler('dm26rp3_010', 'ON_PLAY', _010_on_play, workstream=WS)
register_trigger_handler('dm26rp3_010', 'ON_TURN_END', _010_on_turn_end, workstream=WS)
register_static_hook('dm26rp3_010', 'CAN_PLAY_CREATURE', _010_can_play_limit, workstream=WS)
register_static_hook('dm26rp3_010', 'CAN_CAST_SPELL', _010_can_play_limit, workstream=WS)
register_choice_handler('W06_010_MANA_COPY', _010_mana_copy_choice)
register_choice_handler('W06_010_CIP_USE', _010_cip_use_choice)
register_choice_handler('W06_010_CIP_PICK', _010_cip_pick_choice)
register_choice_handler('W06_010_EOT_LOCK', _010_eot_lock_choice)
register_spec_override('dm26rp3_022', lambda cd, sp: patch_spec(sp, galaxhield_cost=2, galaxhield_civs=Civ.LIGHT | Civ.WATER, sasageru=0, actions=()), workstream=WS)

def _022_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None:
        return True
    sh_idx = next((i for i, sc in enumerate(owner.shields) if sc.uid == source_card.uid and sc.uid in owner.face_up_shield_uids), None)
    if sh_idx is not None:
        sc = engine._pop_shield_card(owner, sh_idx, to_hand=False, allow_st=False)
        if sc is not None:
            engine._enter_battle_zone(owner, sc, tapped=False, from_zone='SHIELD', paid_mana=True)
    return True

def _022_freeze_opp(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_SHIELD_ADD' and (not ctx.get('face_up', True)):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_022_FREEZE', 'STACK', '輝晶 エヴァ-3', 'タップして次の自ターン初めまでフリーズする相手クリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    t = targets[0]
    engine._set_stack_tapped(opp, t, True)
    t.cannot_untap_until_global_turn = max(t.cannot_untap_until_global_turn, engine.state.global_turn + 2)
    return True

def _022_freeze_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._set_stack_tapped(opp, t, True)
            t.cannot_untap_until_global_turn = max(t.cannot_untap_until_global_turn, engine.state.global_turn + 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_022', 'ON_TURN_START', _022_turn_start, workstream=WS)
register_trigger_handler('dm26rp3_022', 'ON_PLAY', _022_freeze_opp, workstream=WS)
register_trigger_handler('dm26rp3_022', 'ON_SHIELD_ADD', _022_freeze_opp, workstream=WS)
register_static_hook('dm26rp3_022', 'COST_MOD', _make_dispector_sasageru_hook(3), workstream=WS)
register_trigger_handler('dm26rp3_022', 'ON_ALLY_PLAY', _make_sasageru_consume_handler(), workstream=WS)
register_choice_handler('W06_022_FREEZE', _022_freeze_choice)
register_spec_override('dm26rp3_023', lambda cd, sp: patch_spec(sp, ex_life=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _023_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_023_ADD_SHIELD', 'MODE', '冥運逆夢 ハミデスナスカ', '山札の上から1枚をシールド化しますか？', candidate_labels=['シールド化する', 'しない'], allow_pass=False, ctx=ctx)
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True

def _023_add_shield_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        _add_shield_from_deck(engine, me, 1, face_up=False)
    engine._finish_effect_choice(pc)
    return True

def _023_oshioki_moon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.used_shield_leave_turn = -1
    opp = _opp(engine, owner)
    untapped = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and (not s.tapped)]
    if not untapped:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, opp.player_id, 'W06_023_OSHIOKI', 'STACK', '冥運逆夢 ハミデスナスカ', 'オシオキムーン：破壊する自身のアンタップしているクリーチャーを1体選ぶ', candidates=[t.top_card for t in untapped], target_instance_ids=[t.instance_id for t in untapped], allow_pass=False, ctx=ctx)
    engine._destroy_stack(opp, untapped[0])
    return True

def _023_oshioki_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._destroy_stack(me, t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_023', 'ON_ATTACK', _023_on_attack, workstream=WS)
register_trigger_handler('dm26rp3_023', 'ON_SHIELD_LEAVE', _023_oshioki_moon, workstream=WS)
register_choice_handler('W06_023_ADD_SHIELD', _023_add_shield_choice)
register_choice_handler('W06_023_OSHIOKI', _023_oshioki_choice)
register_spec_override('dm26rp3_024', lambda cd, sp: patch_spec(sp, ex_life=True, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _024_majik_bomber(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    top_card = owner.deck[0] if owner.deck else None
    cands: list[CardInstance] = []
    sources: list[str] = []
    labels: list[str] = []
    if top_card is not None and top_card.card_def.card_type == CardType.CREATURE and (top_card.card_def.cost <= 6):
        cands.append(top_card)
        sources.append('DECK')
        labels.append(f'[山札上] {top_card.name} (コスト{top_card.card_def.cost})')
    for c in owner.hand:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 6:
            cands.append(c)
            sources.append('HAND')
            labels.append(f'[手札] {c.name} (コスト{c.card_def.cost})')
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_024_MB6', 'CARD', '雷星逆夢 ヴァリ-我-ラウザス', 'マジボンバー6：コスト6以下のクリーチャーを手札または山札の上から出す（スキップ可）', candidates=cands, candidate_labels=labels, allow_pass=True, ctx=ctx, meta={'sources': sources})
    chosen, src = (cands[0], sources[0])
    if src == 'DECK' and owner.deck and (owner.deck[0].uid == chosen.uid):
        owner.deck.pop(0)
        _deploy_from_zone(engine, owner, chosen, from_zone='DECK', restore_zone='DECK_TOP')
    elif src == 'HAND' and chosen in owner.hand:
        owner.hand.remove(chosen)
        _deploy_from_zone(engine, owner, chosen, from_zone='HAND')
    return True

def _024_mb6_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        sources = pc.meta.get('sources', [])
        if 0 <= idx < len(pc.candidates) and idx < len(sources):
            chosen, src = (pc.candidates[idx], sources[idx])
            if src == 'DECK' and me.deck and (me.deck[0].uid == chosen.uid):
                me.deck.pop(0)
                _deploy_from_zone(engine, me, chosen, from_zone='DECK', restore_zone='DECK_TOP')
            elif src == 'HAND' and chosen in me.hand:
                me.hand.remove(chosen)
                _deploy_from_zone(engine, me, chosen, from_zone='HAND')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_024', 'ON_ATTACK', _024_majik_bomber, workstream=WS)
register_choice_handler('W06_024_MB6', _024_mb6_choice)
register_spec_override('dm26rp3_025', lambda cd, sp: patch_spec(sp, mugen_climb=2, unblockable=True, sasageru=0, actions=()), workstream=WS)

def _025_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    opp_crs = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
    if not opp_crs:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, opp.player_id, 'W06_025_OPP_SAC', 'STACK', '魔具 ヴァイポイズ-4', '破壊する自身のクリーチャーを1体選ぶ', candidates=[t.top_card for t in opp_crs], target_instance_ids=[t.instance_id for t in opp_crs], allow_pass=False, ctx=ctx)
    engine._destroy_stack(opp, opp_crs[0])
    return True

def _025_opp_sac_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._destroy_stack(me, t)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp3_025', 'COST_MOD', _make_dispector_sasageru_hook(4), workstream=WS)
register_trigger_handler('dm26rp3_025', 'ON_ALLY_PLAY', _make_sasageru_consume_handler(), workstream=WS)
register_trigger_handler('dm26rp3_025', 'ON_PLAY', _025_on_play, workstream=WS)
register_choice_handler('W06_025_OPP_SAC', _025_opp_sac_choice)
register_spec_override('dm26rp3_026', lambda cd, sp: patch_spec(sp, ex_life=True, mach_fighter=True, breakers=2, fushigiverse_cost=9, fushigiverse_civs=Civ.DARKNESS | Civ.NATURE, actions=()), workstream=WS)

def _026_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if _is_race(c.card_def, 'ディスタス') and _is_element_card(c.card_def)]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_026_REVIVE_DISTAS', 'CARD', '昆怪逆夢 アンダステリオン', '墓地から出すディスタスを1つ選ぶ（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx)
    chosen = max(cands, key=lambda c: c.card_def.cost)
    owner.graveyard.remove(chosen)
    _deploy_from_zone(engine, owner, chosen, from_zone='GRAVE')
    return True

def _026_revive_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
                _deploy_from_zone(engine, me, chosen, from_zone='GRAVE')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_026', 'ON_ATTACK', _026_on_attack, workstream=WS)
register_choice_handler('W06_026_REVIVE_DISTAS', _026_revive_choice)
register_spec_override('dm26rp3_027', lambda cd, sp: patch_spec(sp, kirifudash_cost=4, kirifudash_civs=Civ.FIRE | Civ.NATURE, ex_life=True, speed_attacker=True, mach_fighter=True, breakers=2, actions=()), workstream=WS)

def _027_kirifudash_trigger(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.hand:
        return True
    if not getattr(owner, 'broke_shield_this_attack', False):
        return True
    if not engine._can_pay_mana(owner, 4, Civ.FIRE | Civ.NATURE):
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_027_KD', 'MODE', '罰空逆夢 ブラゴチャーンド', 'キリフダッシュ[火/自然(4)]で召喚しますか？', candidate_labels=['キリフダッシュで召喚する', 'しない'], allow_pass=False, ctx=ctx, meta={'card_uid': source_card.uid})
    if engine._auto_pay_mana(owner, 4, Civ.FIRE | Civ.NATURE):
        owner.hand.remove(source_card)
        engine._enter_battle_zone(owner, source_card, tapped=False, from_zone='HAND', paid_mana=True)
    return True

def _027_kd_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        uid = pc.meta.get('card_uid')
        c = next((x for x in me.hand if x.uid == uid), None)
        if c is not None and engine._auto_pay_mana(me, 4, Civ.FIRE | Civ.NATURE):
            me.hand.remove(c)
            engine._enter_battle_zone(me, c, tapped=False, from_zone='HAND', paid_mana=True)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_027', 'ON_ATTACK_END', _027_kirifudash_trigger, workstream=WS)
register_choice_handler('W06_027_KD', _027_kd_choice)
register_spec_override('dm26rp3_048', lambda cd, sp: patch_spec(sp, ex_life=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _048_abarechain(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(owner, 'attacks_declared_this_turn', 1) > 1:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'w06_abarechain_first_atk'):
        return True
    if ctx.get('allow_interactive'):
        if owner.deck:
            return _open_choice(engine, owner.player_id, 'W06_048_OPT_RAMP', 'MODE', '凄虫逆夢 ボイノ・ブサント', 'アバレチェーン：山札の上から2枚をマナゾーンに置きますか？', candidate_labels=['2枚マナに置く', '置かない'], allow_pass=False, ctx=ctx)
        if owner.mana_zone:
            return _open_choice(engine, owner.player_id, 'W06_048_MANA_RET', 'CARD', '凄虫逆夢 ボイノ・ブサント', 'マナゾーンから手札に戻すカードを1枚選ぶ（スキップ可）', candidates=list(owner.mana_zone), allow_pass=True, ctx=ctx)
        return True
    for _ in range(2):
        if owner.deck:
            engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=False)
    if not owner.mana_zone:
        return True
    ret = owner.mana_zone.pop()
    ret.tapped = False
    owner.hand.append(ret)
    return True

def _048_opt_ramp_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        for _ in range(2):
            if me.deck:
                engine._put_to_mana(me, me.deck.pop(0), force_tapped=False)
    if me.mana_zone:
        _open_choice(engine, me.player_id, 'W06_048_MANA_RET', 'CARD', '凄虫逆夢 ボイノ・ブサント', 'マナゾーンから手札に戻すカードを1枚選ぶ（スキップ可）', candidates=list(me.mana_zone), allow_pass=True, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    engine._finish_effect_choice(pc)
    return True

def _048_mana_ret_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.mana_zone:
                me.mana_zone.remove(chosen)
                chosen.tapped = False
                me.hand.append(chosen)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_048', 'ON_ATTACK', _048_abarechain, workstream=WS)
register_trigger_handler('dm26rp3_048', 'ON_ALLY_ATTACK', _048_abarechain, workstream=WS)
register_choice_handler('W06_048_OPT_RAMP', _048_opt_ramp_choice)
register_choice_handler('W06_048_MANA_RET', _048_mana_ret_choice)
register_spec_override('dm26rp3_049', lambda cd, sp: patch_spec(sp, vividraw_cost=2, vividraw_civs=Civ.WATER | Civ.FIRE, sasageru=0, actions=()), workstream=WS)

def _049_vividraw_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None and card.card_def.card_id == 'dm26rp3_049':
        if getattr(card, '_w06_vividraw_turn', -1) == engine.state.global_turn:
            return (min(cost, 2), Civ.WATER | Civ.FIRE)
    return (cost, req_civs)

def _049_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 4)
    if not owner.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_049_TOP2', 'CARD', '翔天 スケプ-3', '山札の上に置く手札を1枚選ぶ（残り2枚）', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'remaining': min(2, len(owner.hand))})
    for _ in range(min(2, len(owner.hand))):
        c = owner.hand.pop()
        owner.deck.insert(0, c)
    return True

def _049_top2_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in me.hand:
            me.hand.remove(chosen)
            me.deck.insert(0, chosen)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.hand:
        _open_choice(engine, me.player_id, 'W06_049_TOP2', 'CARD', '翔天 スケプ-3', f'山札の上に置く手札をもう1枚選ぶ（残り{rem}枚）', candidates=list(me.hand), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem})
        return True
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp3_049', 'COST_MOD', _049_vividraw_cost, workstream=WS)
register_static_hook('dm26rp3_049', 'COST_MOD', _make_dispector_sasageru_hook(3), workstream=WS)
register_trigger_handler('dm26rp3_049', 'ON_ALLY_PLAY', _make_sasageru_consume_handler(), workstream=WS)
register_trigger_handler('dm26rp3_049', 'ON_PLAY', _049_on_play, workstream=WS)
register_choice_handler('W06_049_TOP2', _049_top2_choice)
register_spec_override('dm26rp3_050', lambda cd, sp: patch_spec(sp, buzzrender_cost=2, sasageru=0, actions=()), workstream=WS)

def _050_run_one_o(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining: int, ctx: dict[str, Any]) -> bool:
    if remaining <= 0 or not owner.deck:
        return True
    top = owner.deck.pop(0)
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_050_BUZZ', 'MODE', '妖精 キユリ-2', f'山札の上《{top.name}》を手札に加えるかタップしてマナに置く（残り{remaining}回）', candidate_labels=[f'手札に加える: {top.name}', f'タップしてマナに置く: {top.name}'], allow_pass=False, ctx=ctx, pool=[top], meta={'remaining': remaining})
    engine._put_to_mana(owner, top, force_tapped=True)
    return _050_run_one_o(engine, owner, remaining - 1, ctx)

def _050_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    times = 1 + int(ctx.get('buzzrender_count', 0))
    return _050_run_one_o(engine, owner, times, ctx)

def _050_buzz_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    top = pc.pool[0] if pc.pool else None
    if top is not None:
        if int(act.get('index', 0)) == 0:
            top.tapped = False
            me.hand.append(top)
        else:
            engine._put_to_mana(me, top, force_tapped=True)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.deck:
        _050_run_one_o(engine, me, rem, {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_050', 'ON_PLAY', _050_on_play, workstream=WS)
register_static_hook('dm26rp3_050', 'COST_MOD', _make_dispector_sasageru_hook(2), workstream=WS)
register_trigger_handler('dm26rp3_050', 'ON_ALLY_PLAY', _make_sasageru_consume_handler(), workstream=WS)
register_choice_handler('W06_050_BUZZ', _050_buzz_choice)
register_spec_override('dm26rp3_051', lambda cd, sp: patch_spec(sp, slayer=True, sasageru=0, actions=()), workstream=WS)

def _051_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_051_SH_HAND', 'CARD', '邪鬼 コオニ-4', '手札に加える自分のシールドを1つ選ぶ（S・トリガー不可）', candidates=list(owner.shields), allow_pass=False, ctx=ctx)
    engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
    return True

def _051_sh_hand_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == chosen.uid), None)
        if sh_idx is not None:
            engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_051', 'ON_TURN_END', _051_on_turn_end, workstream=WS)
register_static_hook('dm26rp3_051', 'COST_MOD', _make_dispector_sasageru_hook(4, require_oni_time=True), workstream=WS)
register_trigger_handler('dm26rp3_051', 'ON_ALLY_PLAY', _make_sasageru_consume_handler(require_oni_time=True), workstream=WS)
register_choice_handler('W06_051_SH_HAND', _051_sh_hand_choice)
register_spec_override('dm26rp3_052', lambda cd, sp: patch_spec(sp, j_change=4, j_climb=0, actions=()), workstream=WS)

def _052_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_052_GRV_MANA', 'CARD', 'ヒミッツキッチ・グローブ', '墓地からマナゾーンに置くクリーチャーを1体選ぶ（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx)
    chosen = cands[-1]
    owner.graveyard.remove(chosen)
    engine._put_to_mana(owner, chosen, force_tapped=False)
    return True

def _052_grv_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
                engine._put_to_mana(me, chosen, force_tapped=False)
    engine._finish_effect_choice(pc)
    return True

def _052_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    cands: list[CardInstance] = []
    zones: list[str] = []
    labels: list[str] = []
    for c in owner.mana_zone:
        if c.card_def.card_type == CardType.CREATURE and _is_race(c.card_def, 'ジョーカーズ') and (c.card_def.cost <= 4):
            cands.append(c)
            zones.append('MANA')
            labels.append(f'[Jチェンジ4/マナ] {c.name} (コスト{c.card_def.cost})')
    for c in owner.graveyard:
        if c.card_def.card_type == CardType.CREATURE and _is_race(c.card_def, 'ジョーカーズ') and (c.card_def.cost <= 6):
            cands.append(c)
            zones.append('GRAVE')
            labels.append(f'[Jクライム6/墓地] {c.name} (コスト{c.card_def.cost})')
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_052_J_SWAP', 'CARD', 'ヒミッツキッチ・グローブ', 'Jチェンジ4またはJクライム6で入れ替えるジョーカーズ・クリーチャーを選ぶ（スキップ可）', candidates=cands, candidate_labels=labels, allow_pass=True, ctx=ctx, meta={'zones': zones, 'source_stack_id': source_stack.instance_id})
    best_i = max(range(len(cands)), key=lambda i: cands[i].card_def.cost)
    _052_do_swap(engine, owner, source_stack, cands[best_i], zones[best_i])
    return True

def _052_do_swap(engine: 'BattleEngine', owner: 'PlayerZoneState', src: ElementStack, chosen: CardInstance, zone: str) -> None:
    if src not in owner.battle_zone:
        return
    if not engine._can_player_play_creature(owner):
        return
    can_swap, block_reason = engine._can_execute_swap(owner, src, chosen, from_zone=zone, leave_dest=zone, is_summon=False, paid_mana=False)
    if not can_swap:
        engine.state.event_log.append(f'[{owner.name}] J入れ替え不発(CR 701.26b): 《{chosen.name}》（{block_reason}により入れ替え失敗）')
        return
    was_tapped = src.tapped
    if zone == 'MANA' and chosen in owner.mana_zone:
        owner.mana_zone.remove(chosen)
        if not _move_stack_to_zone(engine, owner, owner, src, 'MANA', 'Jチェンジ4', is_targeted=False):
            owner.mana_zone.append(chosen)
            return
        new_st = engine._enter_battle_zone(owner, chosen, tapped=was_tapped, from_zone='MANA', paid_mana=False)
        if new_st is None:
            owner.mana_zone.append(chosen)
        elif engine.state.pending_attacker_id == src.instance_id:
            engine.state.pending_attacker_id = new_st.instance_id
    elif zone == 'GRAVE' and chosen in owner.graveyard:
        owner.graveyard.remove(chosen)
        if not _move_stack_to_zone(engine, owner, owner, src, 'GRAVE_NON_DESTROY', 'Jクライム6', is_targeted=False):
            owner.graveyard.append(chosen)
            return
        new_st = engine._enter_battle_zone(owner, chosen, tapped=was_tapped, from_zone='GRAVE', paid_mana=False)
        if new_st is None:
            owner.graveyard.append(chosen)
        elif engine.state.pending_attacker_id == src.instance_id:
            engine.state.pending_attacker_id = new_st.instance_id

def _052_j_swap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        zones = pc.meta.get('zones', [])
        src = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
        if src is not None and 0 <= idx < len(pc.candidates) and (idx < len(zones)):
            _052_do_swap(engine, me, src, pc.candidates[idx], zones[idx])
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_052', 'ON_PLAY', _052_on_play, workstream=WS)
register_trigger_handler('dm26rp3_052', 'ON_ATTACK', _052_on_attack, workstream=WS)
register_choice_handler('W06_052_GRV_MANA', _052_grv_mana_choice)
register_choice_handler('W06_052_J_SWAP', _052_j_swap_choice)
register_spec_override('dm26rp3_077', lambda cd, sp: patch_spec(sp, actions=(), modes=(), mode_count=0), workstream=WS)

def _077_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    other_jokers = [s for s in owner.battle_zone if not s.is_sealed and (source_stack is None or s.instance_id != source_stack.instance_id) and _is_race(s.top_card.card_def, 'ジョーカーズ') and ('Jビッグ1' not in (s.top_card.card_def.text or '')) and ('Jビッグ１' not in (s.top_card.card_def.text or ''))]
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_077_MODE', 'MODE', '光る！流れる!!ベンザマン!!!', 'モードを1つ選ぶ', candidate_labels=['カードを1枚引く', 'Jビッグ1する（他のジョーカーズの出た時能力を1つ使う）'], allow_pass=False, ctx=ctx, meta={'other_joker_ids': [s.instance_id for s in other_jokers]})
    if other_jokers:
        _execute_copied_cip(engine, owner, other_jokers[0].top_card.card_def, ctx, source_stack=source_stack)
    else:
        engine._draw(owner, 1)
    return True

def _077_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        engine._draw(me, 1)
        engine._finish_effect_choice(pc)
        return True
    ids = pc.meta.get('other_joker_ids', [])
    cands = [s for s in me.battle_zone if s.instance_id in ids and (not s.is_sealed)]
    if not cands:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W06_077_JBIG_TARGET', 'STACK', '光る！流れる!!ベンザマン!!!', 'Jビッグ1：出た時能力を使う他の自分のジョーカーズを1つ選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True

def _077_jbig_target_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        s = me.find_stack(pc.target_instance_ids[idx])
        if s is not None:
            t_cd = s.top_card.card_def
            engine._finish_effect_choice(pc)
            _execute_copied_cip(engine, me, t_cd, {'allow_interactive': True})
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_077', 'ON_PLAY', _077_on_play, workstream=WS)
register_choice_handler('W06_077_MODE', _077_mode_choice)
register_choice_handler('W06_077_JBIG_TARGET', _077_jbig_target_choice)
register_spec_override('dm26rp3_dm001', lambda cd, sp: patch_spec(sp, kirifudash_cost=5, kirifudash_civs=Civ.WATER | Civ.DARKNESS | Civ.FIRE, ex_life=True, blocker=True, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _dm001_finish_simultaneous_grave(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', sh_uid: int | None, cr_iid: int | None) -> None:
    hand_card = _det_rng(engine).choice(opp.hand) if opp.hand else None
    if sh_uid is not None:
        sh_idx = next((i for i, sc in enumerate(opp.shields) if sc.uid == sh_uid), None)
        if sh_idx is not None:
            sc = engine._pop_shield_card(opp, sh_idx, to_hand=False, allow_st=False)
            if sc is not None:
                sc.tapped = False
                opp.graveyard.append(sc)
                engine._on_cards_put_to_grave(opp, [sc])
    if cr_iid is not None:
        cr = opp.find_stack(cr_iid)
        if cr is not None:
            _move_stack_to_zone(engine, owner, opp, cr, 'GRAVE_NON_DESTROY', 'モウジャキンガCIP')
    if hand_card is not None and hand_card in opp.hand:
        _discard_card(engine, opp, hand_card, by_opp_of=owner)

def _dm001_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if ctx.get('allow_interactive'):
        if opp.shields:
            return _open_choice(engine, owner.player_id, 'W06_DM001_SH', 'CARD', '勝敵逆夢王 モウジャキンガ', '墓地に置く相手のシールドを1つ選ぶ', candidates=list(opp.shields), allow_pass=False, ctx=ctx)
        if targets:
            return _open_choice(engine, owner.player_id, 'W06_DM001_CR', 'STACK', '勝敵逆夢王 モウジャキンガ', '墓地に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'sh_uid': None})
    sh_uid = opp.shields[0].uid if opp.shields else None
    cr_iid = targets[0].instance_id if targets else None
    _dm001_finish_simultaneous_grave(engine, owner, opp, sh_uid, cr_iid)
    return True

def _dm001_sh_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    sh_uid = pc.candidates[idx].uid if 0 <= idx < len(pc.candidates) else None
    targets = _targetable_opp_creatures(engine, opp)
    if targets:
        _open_choice(engine, me.player_id, 'W06_DM001_CR', 'STACK', '勝敵逆夢王 モウジャキンガ', '墓地に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'sh_uid': sh_uid})
        return True
    _dm001_finish_simultaneous_grave(engine, me, opp, sh_uid, None)
    engine._finish_effect_choice(pc)
    return True

def _dm001_cr_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    cr_iid = pc.target_instance_ids[idx] if 0 <= idx < len(pc.target_instance_ids) else None
    _dm001_finish_simultaneous_grave(engine, me, opp, pc.meta.get('sh_uid'), cr_iid)
    engine._finish_effect_choice(pc)
    return True

def _dm001_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if not owner.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_DM001_DISCARD', 'CARD', '勝敵逆夢王 モウジャキンガ', '捨てる手札を1枚選ぶ（多色カードならアンタップ）', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
    mc = next((c for c in owner.hand if _is_multicolor(c.card_def)), owner.hand[0])
    was_mc = _is_multicolor(mc.card_def)
    _discard_card(engine, owner, mc)
    if was_mc and source_stack is not None:
        source_stack.tapped = False
    return True

def _dm001_discard_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        was_mc = _is_multicolor(chosen.card_def)
        if _discard_card(engine, me, chosen) and was_mc:
            st = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
            if st is not None:
                st.tapped = False
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_dm001', 'ON_PLAY', _dm001_on_play, workstream=WS)
register_trigger_handler('dm26rp3_dm001', 'ON_ATTACK_END', _dm001_on_attack_end, workstream=WS)
register_choice_handler('W06_DM001_SH', _dm001_sh_choice)
register_choice_handler('W06_DM001_CR', _dm001_cr_choice)
register_choice_handler('W06_DM001_DISCARD', _dm001_discard_choice)
register_spec_override('dm26rp2_or001', lambda cd, sp: patch_spec(sp, breakers=3, actions=()), workstream=WS)

def _dormageddon_w_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.hand:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W06_DORMA_DISCARD', 'CARD', '燃える禁断 ドルマゲドンW', '捨てる手札を1枚選ぶ（その後2枚引き、自身に封印を4つ付ける）', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
        _discard_card(engine, owner, owner.hand[0])
    engine._draw(owner, 2)
    if source_stack is not None and source_stack in owner.battle_zone:
        engine._add_seals(owner, source_stack, 4)
    return True

def _dormageddon_w_discard_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx])
    engine._draw(me, 2)
    st = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
    if st is not None and st in me.battle_zone:
        engine._add_seals(me, st, 4)
    engine._finish_effect_choice(pc)
    return True

def _dormageddon_w_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_DORMA_SEAL', 'STACK', '燃える禁断 ドルマゲドンW', '封印を1つ付ける相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    engine._add_seals(opp, targets[0], 1)
    return True

def _dormageddon_w_seal_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._add_seals(opp, t, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_or001', 'ON_PLAY', _dormageddon_w_on_play, workstream=WS)
register_trigger_handler('dm26rp2_or001', 'ON_ATTACK', _dormageddon_w_on_attack, workstream=WS)
register_choice_handler('W06_DORMA_DISCARD', _dormageddon_w_discard_choice)
register_choice_handler('W06_DORMA_SEAL', _dormageddon_w_seal_choice)
register_spec_override('dm26rp2_s008', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.LIGHT | Civ.NATURE, rev_change_min_power=12000, mach_fighter=True, guardman=False, super_guardman=True, breakers=4, final_revolution=True, actions=()), workstream=WS)

def _pucho_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_final_revolution'):
        return True
    if engine.state.final_revolution_used_this_turn or owner.final_rev_used_turn == engine.state.global_turn:
        return True
    engine.state.final_revolution_used_this_turn = True
    owner.final_rev_used_turn = engine.state.global_turn
    self_pow = engine._stack_effective_power(owner, source_stack) if source_stack is not None else 22500
    opp = _opp(engine, owner)
    victims = [s for s in list(opp.battle_zone) if _is_creature_stack(engine, opp, s) and engine._stack_effective_power(opp, s) < self_pow]
    for v in victims:
        _move_stack_to_zone(engine, owner, opp, v, 'MANA', 'プチョヘンザ斧ファイナル革命', is_targeted=False)
    return True

def _pucho_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    looked = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    if not looked:
        return True
    elems = [c for c in looked if _is_element_card(c.card_def)]
    if ctx.get('allow_interactive'):
        if elems:
            return _open_choice(engine, owner.player_id, 'W06_PUCHO_ELEM', 'CARD', '百族の団長 プチョヘンザ斧', '山札の上3枚から出すエレメントを最大1つ選ぶ（スキップ可）', candidates=elems, allow_pass=True, ctx=ctx, pool=looked)
        return _open_choice(engine, owner.player_id, 'W06_PUCHO_SH', 'CARD', '百族の団長 プチョヘンザ斧', '裏向きでシールド化するカードを1枚選ぶ（残りはマナゾーンへ）', candidates=looked, allow_pass=False, ctx=ctx, pool=looked)
    rem = list(looked)
    if elems:
        chosen_e = max(elems, key=lambda c: c.card_def.cost)
        if _deploy_from_zone(engine, owner, chosen_e, from_zone='DECK', restore_zone='') is not None:
            rem = [c for c in rem if c.uid != chosen_e.uid]
    if rem:
        sh_c = rem.pop(0)
        sh_c.tapped = False
        owner.shields.append(sh_c)
    for c in rem:
        engine._put_to_mana(owner, c, force_tapped=False)
    return True

def _pucho_elem_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = list(pc.pool)
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if _deploy_from_zone(engine, me, chosen, from_zone='DECK', restore_zone='') is not None:
                rem = [c for c in rem if c.uid != chosen.uid]
    if len(rem) >= 2:
        _open_choice(engine, me.player_id, 'W06_PUCHO_SH', 'CARD', '百族の団長 プチョヘンザ斧', '裏向きでシールド化するカードを1枚選ぶ（残りはマナゾーンへ）', candidates=rem, allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=rem)
        return True
    if len(rem) == 1:
        sh_c = rem[0]
        sh_c.tapped = False
        me.shields.append(sh_c)
    engine._finish_effect_choice(pc)
    return True

def _pucho_sh_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    rem = list(pc.pool)
    idx = int(act.get('index', 0))
    if 0 <= idx < len(rem):
        sh_c = rem.pop(idx)
        sh_c.tapped = False
        me.shields.append(sh_c)
    for c in rem:
        engine._put_to_mana(me, c, force_tapped=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_s008', 'ON_PLAY', _pucho_on_play, workstream=WS)
register_trigger_handler('dm26rp2_s008', 'ON_ATTACK_END', _pucho_on_attack_end, workstream=WS)
register_choice_handler('W06_PUCHO_ELEM', _pucho_elem_choice)
register_choice_handler('W06_PUCHO_SH', _pucho_sh_choice)
register_spec_override('dm26rp2_s009', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.WATER | Civ.DARKNESS, rev_change_min_power=8000, just_diver=True, breakers=3, final_revolution=True, actions=()), workstream=WS)

def _ooparts_apply_number(engine: 'BattleEngine', owner: 'PlayerZoneState', num: int) -> None:
    opp = _opp(engine, owner)
    for s in list(opp.battle_zone):
        if not s.is_sealed and s.top_card.card_def.cost == num:
            engine._destroy_stack(opp, s)
    locks: dict[int, list[tuple[int, int]]] = getattr(engine.state, '_w06_ooparts_cost_locks', None)
    if locks is None:
        locks = {}
        setattr(engine.state, '_w06_ooparts_cost_locks', locks)
    locks.setdefault(opp.player_id, []).append((num, owner.turn_count + 1))
    engine.state.event_log.append(f'  -> オーパーツ銃ファイナル革命: コスト{num}の相手エレメント全破壊＆実行ロック')

def _ooparts_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('allow_final_revolution'):
        return True
    if engine.state.final_revolution_used_this_turn or owner.final_rev_used_turn == engine.state.global_turn:
        return True
    engine.state.final_revolution_used_this_turn = True
    owner.final_rev_used_turn = engine.state.global_turn
    opp = _opp(engine, owner)
    opp_costs = sorted({s.top_card.card_def.cost for s in opp.battle_zone if not s.is_sealed})
    nums = sorted(set(range(1, 13)) | set(opp_costs))
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_OOPARTS_NUM', 'MODE', '完璧団長 オーパーツ銃', 'ファイナル革命：破壊＆実行禁止にするコスト（数字）を1つ選ぶ', candidate_labels=[f'コスト {n}' for n in nums], allow_pass=False, ctx=ctx, meta={'nums': nums})
    best_num = max(opp_costs) if opp_costs else 4
    _ooparts_apply_number(engine, owner, best_num)
    return True

def _ooparts_num_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    nums = pc.meta.get('nums', [4])
    idx = int(act.get('index', 0))
    chosen_num = nums[idx] if 0 <= idx < len(nums) else nums[0]
    _ooparts_apply_number(engine, me, chosen_num)
    engine._finish_effect_choice(pc)
    return True

def _ooparts_opp_grave_draw(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    grave_owner_id = ctx.get('grave_owner_id')
    if grave_owner_id is None or grave_owner_id != opp.player_id:
        return True
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_OOPARTS_DRAW', 'MODE', '完璧団長 オーパーツ銃', '相手の墓地にカードが置かれたため、カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    return True

def _ooparts_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True

def _ooparts_cost_lock_check(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    locks: dict[int, list[tuple[int, int]]] = getattr(engine.state, '_w06_ooparts_cost_locks', {})
    active = locks.get(player.player_id, [])
    for locked_num, until_turn in active:
        if h_owner.turn_count < until_turn and (card.card_def.cost == locked_num or (card.card_def.spell_side_cost is not None and card.card_def.spell_side_cost == locked_num)):
            return (999, req_civs)
    return (cost, req_civs)
register_trigger_handler('dm26rp2_s009', 'ON_PLAY', _ooparts_on_play, workstream=WS)
register_trigger_handler('dm26rp2_s009', 'ON_GRAVE_PUT', _ooparts_opp_grave_draw, workstream=WS)
register_trigger_handler('dm26rp2_s009', 'ON_OPP_GRAVE_PUT', _ooparts_opp_grave_draw, workstream=WS)
register_static_hook('dm26rp2_s009', 'COST_MOD', _ooparts_cost_lock_check, workstream=WS)
register_choice_handler('W06_OOPARTS_NUM', _ooparts_num_choice)
register_choice_handler('W06_OOPARTS_DRAW', _ooparts_draw_choice)
register_spec_override('dm26rp2_s010', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.DARKNESS | Civ.FIRE, rev_change_min_power=8000, speed_attacker=True, breakers=3, actions=()), workstream=WS)

def _scar_command_sa(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if player.player_id != h_owner.player_id or not _is_race(target.top_card.card_def, 'コマンド'):
        return None
    if _is_externally_attack_locked(engine, target) or get_compiled_spec(target.top_card.card_def).cant_attack:
        return None
    return True

def _scar_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W06_SCAR_MILL', 'MODE', '傷だらけの革命 スカーレッドゾーン', '山札の上から3枚を墓地に置きますか？', candidate_labels=['3枚墓地に置く', '置かない'], allow_pass=False, ctx=ctx)
    _mill_cards(engine, owner, 3)
    return True

def _scar_mill_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        _mill_cards(engine, me, 3)
    engine._finish_effect_choice(pc)
    return True

def _scar_on_grave_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    grave_owner_id = ctx.get('grave_owner_id')
    if grave_owner_id is not None and grave_owner_id != owner.player_id:
        return True
    card_uids = ctx.get('card_uids')
    if card_uids is None and 'card_uid' in ctx:
        card_uids = [ctx['card_uid']]
    if not card_uids:
        return True
    if not engine._can_player_play_creature(owner):
        return True
    uid_set = set(card_uids)
    cands = [c for c in owner.graveyard if c.uid in uid_set and c.card_def.card_type == CardType.CREATURE and (c.card_def.cost <= 5) and (len(owner.battle_zone) < MAX_BZ_SLOTS or bool(engine._find_neo_evo_targets(owner, c.card_def)))]
    if not cands:
        return True
    if _has_used_once_per_turn(engine, source_stack, owner.player_id, 'scar_grave_revive'):
        return True
    if ctx.get('allow_interactive', True):
        return _open_choice(engine, owner.player_id, 'W06_SCAR_REVIVE', 'CARD', '傷だらけの革命 スカーレッドゾーン', '墓地に置かれたコスト5以下のクリーチャーを出す（ターン1回・スキップ可）', candidates=cands, allow_pass=True, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack is not None else None})
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'scar_grave_revive'):
        return True
    chosen = cands[-1]
    owner.graveyard.remove(chosen)
    _deploy_from_zone(engine, owner, chosen, from_zone='GRAVE', restore_zone='GRAVE')
    return True

def _scar_revive_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                sid = pc.meta.get('source_stack_id')
                st = me.find_stack(sid) if sid is not None else None
                mark_once_per_turn(engine, st, me.player_id, 'scar_grave_revive')
                me.graveyard.remove(chosen)
                _deploy_from_zone(engine, me, chosen, from_zone='GRAVE', restore_zone='GRAVE')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp2_s010', 'CAN_ATTACK', _scar_command_sa, workstream=WS)
register_trigger_handler('dm26rp2_s010', 'ON_PLAY', _scar_on_play, workstream=WS)
register_trigger_handler('dm26rp2_s010', 'ON_GRAVE_PUT', _scar_on_grave_put, workstream=WS)
register_choice_handler('W06_SCAR_MILL', _scar_mill_choice)
register_choice_handler('W06_SCAR_REVIVE', _scar_revive_choice)
register_spec_override('dm26rp2_s011', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.FIRE | Civ.NATURE, rev_change_min_power=8000, speed_attacker=True, breakers=3, win_all_battles=True, battle_power_bonus=999999999, actions=()), workstream=WS)

def _katsumugen_opp_free_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    if ctx.get('paid_mana', False):
        return True
    opp = _opp(engine, owner)
    entered_iid = ctx.get('entered_stack_id')
    target = opp.find_stack(entered_iid) if entered_iid is not None else None
    if target is None:
        cands = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn]
        target = cands[-1] if cands else None
    if target is None or not _is_creature_stack(engine, opp, target):
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_KATSU_BATTLE', 'MODE', 'V頂神話 カツムゲン', f'コストを支払わずに出た《{target.top_card.name}》とバトルさせますか？', candidate_labels=['バトルさせる', 'しない'], allow_pass=False, ctx=ctx, meta={'source_stack_id': source_stack.instance_id, 'target_id': target.instance_id})
    engine._resolve_creature_battle(owner, source_stack, opp, target)
    return True

def _katsumugen_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        src = me.find_stack(pc.meta.get('source_stack_id'))
        tgt = opp.find_stack(pc.meta.get('target_id'))
        if src is not None and tgt is not None:
            engine._resolve_creature_battle(me, src, opp, tgt)
    engine._finish_effect_choice(pc)
    return True

def _katsumugen_on_battle_win(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_KATSU_WIN', 'CARD', 'V頂神話 カツムゲン', '捨てる手札を1枚選ぶ（2枚引き、パワー6000以上のクリーチャーならアンタップ・スキップ可）', candidates=list(owner.hand), allow_pass=True, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
    best = next((c for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.power >= 6000), owner.hand[0])
    is_big = best.card_def.card_type == CardType.CREATURE and best.card_def.power >= 6000
    if _discard_card(engine, owner, best):
        engine._draw(owner, 2)
        if is_big and source_stack is not None:
            source_stack.tapped = False
    return True

def _katsumugen_win_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            is_big = chosen.card_def.card_type == CardType.CREATURE and chosen.card_def.power >= 6000
            if _discard_card(engine, me, chosen):
                engine._draw(me, 2)
                if is_big:
                    st = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
                    if st is not None:
                        st.tapped = False
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_s011', 'ON_OPP_FREE_PLAY', _katsumugen_opp_free_play, workstream=WS)
register_trigger_handler('dm26rp2_s011', 'ON_BATTLE_WIN', _katsumugen_on_battle_win, workstream=WS)
register_choice_handler('W06_KATSU_BATTLE', _katsumugen_battle_choice)
register_choice_handler('W06_KATSU_WIN', _katsumugen_win_choice)
register_spec_override('dm26rp2_022', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.LIGHT | Civ.WATER, rev_change_min_power=4000, blocker=True, breakers=2, actions=()), workstream=WS)

def _mike_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive') and owner.deck:
        return _open_choice(engine, owner.player_id, 'W06_MIKE_SHIELD', 'MODE', '熱血美刃 ミケランジェロ', '山札の上から1枚を表向きでシールド化しますか？', candidate_labels=['表向きでシールド化する', 'しない'], allow_pass=False, ctx=ctx)
    if owner.deck:
        _add_shield_from_deck(engine, owner, 1, face_up=True)
    fu_count = sum((1 for sc in owner.shields if sc.uid in owner.face_up_shield_uids))
    if fu_count > 0:
        engine._draw(owner, min(fu_count, len(owner.deck)))
    return True

def _mike_shield_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        _add_shield_from_deck(engine, me, 1, face_up=True)
    fu_count = sum((1 for sc in me.shields if sc.uid in me.face_up_shield_uids))
    if fu_count > 0 and me.deck:
        max_draw = min(fu_count, len(me.deck))
        _open_choice(engine, me.player_id, 'W06_MIKE_DRAW', 'MODE', '熱血美刃 ミケランジェロ', f'表向きシールド{fu_count}枚につき1枚までドローできます。何枚引きますか？', candidate_labels=[f'{n}枚引く' for n in range(max_draw, -1, -1)], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'counts': list(range(max_draw, -1, -1))})
        return True
    engine._finish_effect_choice(pc)
    return True

def _mike_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    counts = pc.meta.get('counts', [0])
    idx = int(act.get('index', 0))
    n = counts[idx] if 0 <= idx < len(counts) else 0
    if n > 0:
        engine._draw(me, n)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_022', 'ON_PLAY', _mike_on_play, workstream=WS)
register_choice_handler('W06_MIKE_SHIELD', _mike_shield_choice)
register_choice_handler('W06_MIKE_DRAW', _mike_draw_choice)
register_spec_override('dm26rp2_023', lambda cd, sp: patch_spec(sp, guard_strike=True, has_rev_change=True, rev_change_civs=Civ.LIGHT | Civ.NATURE, rev_change_min_power=4000, breakers=2, cost_reduction_amount=2, cost_reduction_target='クリーチャー', escape=False, actions=()), workstream=WS)
register_replacement_hook('dm26rp2_023', 'ON_DESTROY', _make_escape_hook('dm26rp2_023', '漢の2号 ボスカツ逆'), workstream=WS)
register_spec_override('dm26rp2_024', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.WATER | Civ.DARKNESS, rev_change_min_power=4000, breakers=2, opp_deck_lock=True, actions=()), workstream=WS)

def _robin_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if opp.hand:
        chosen = _det_rng(engine).choice(opp.hand)
        _discard_card(engine, opp, chosen, by_opp_of=owner)
    return True

def _robin_deck_to_non_hand_replace(engine: 'BattleEngine', opp: 'PlayerZoneState', card: CardInstance, dest_zone: str, h_stack: ElementStack) -> bool:
    if dest_zone in ('HAND', 'DECK', 'DECK_BOTTOM'):
        return False
    if card in opp.deck:
        opp.deck.remove(card)
    card.tapped = False
    opp.deck.append(card)
    engine.state.event_log.append(f'  -> ロビンフッド置換: 《{card.name}》は{dest_zone}のかわりに山札の下へ')
    return True
register_trigger_handler('dm26rp2_024', 'ON_PLAY', _robin_on_play, workstream=WS)
register_replacement_hook('dm26rp2_024', 'ON_OPP_DECK_TO_NON_HAND', _robin_deck_to_non_hand_replace, workstream=WS)
register_spec_override('dm26rp2_026', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.FIRE | Civ.NATURE, rev_change_min_power=4000, speed_attacker=True, breakers=2, actions=()), workstream=WS)

def _katsuking_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp, blocker_only=True)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_KK_MANA', 'STACK', 'V闘将軍 カツキング', 'マナゾーンに置く相手の「ブロッカー」持ちクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    _move_stack_to_zone(engine, owner, opp, targets[0], 'MANA', 'カツキングCIP')
    return True

def _katsuking_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _move_stack_to_zone(engine, me, opp, t, 'MANA', 'カツキングCIP')
    engine._finish_effect_choice(pc)
    return True

def _katsuking_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    revealed = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    if not revealed:
        return True
    crs = [c for c in revealed if c.card_def.card_type == CardType.CREATURE]
    if not crs:
        if ctx.get('allow_interactive') and len(revealed) >= 2:
            return _open_deck_bottom_order_choice(engine, owner, revealed, 'V闘将軍 カツキング', ctx)
        owner.deck.extend(revealed)
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_KK_TOP3', 'CARD', 'V闘将軍 カツキング', '手札に加えるクリーチャーを1体選ぶ（残りは好きな順序で山札の下・スキップ可）', candidates=crs, allow_pass=True, ctx=ctx, pool=revealed)
    chosen = max(crs, key=lambda c: c.card_def.cost)
    owner.hand.append(chosen)
    owner.deck.extend([c for c in revealed if c.uid != chosen.uid])
    return True

def _katsuking_top3_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            me.hand.append(chosen)
            pool = [c for c in pool if c.uid != chosen.uid]
    if len(pool) >= 2 and _open_deck_bottom_order_choice(engine, me, pool, 'V闘将軍 カツキング', {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
        return True
    me.deck.extend(pool)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_026', 'ON_PLAY', _katsuking_on_play, workstream=WS)
register_trigger_handler('dm26rp2_026', 'ON_ATTACK_END', _katsuking_on_attack_end, workstream=WS)
register_choice_handler('W06_KK_MANA', _katsuking_mana_choice)
register_choice_handler('W06_KK_TOP3', _katsuking_top3_choice)
register_spec_override('dm26rp2_027', lambda cd, sp: patch_spec(sp, guardman=False, super_guardman=True, speed_attacker=True, powered_breaker=True, actions=()), workstream=WS)

def _has_guardman(stack: ElementStack) -> bool:
    sp = get_compiled_spec(stack.top_card.card_def)
    return bool(sp.guardman or sp.super_guardman)

def _global_stage_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if player.player_id != h_owner.player_id or not _has_guardman(target):
        return None
    if _is_externally_attack_locked(engine, target):
        return None
    return True

def _global_stage_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int | None:
    if owner.player_id == h_owner.player_id and _has_guardman(target):
        eff_p = engine._stack_effective_power(owner, target)
        pb = 1 + max(0, eff_p // 6000)
        return max(base, pb)
    return None
register_static_hook('dm26rp2_027', 'CAN_ATTACK', _global_stage_can_attack, workstream=WS)
register_static_hook('dm26rp2_027', 'BREAKERS_MOD', _global_stage_breakers, workstream=WS)
register_spec_override('dm26rp2_048', lambda cd, sp: patch_spec(sp, just_diver=True, actions=()), workstream=WS)

def _nike_freeze(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_NIKE_FREEZE', 'STACK', '熱血刃 ニケ', 'タップして次の自ターン初めまでフリーズする相手クリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    t = targets[0]
    engine._set_stack_tapped(opp, t, True)
    t.cannot_untap_until_global_turn = max(t.cannot_untap_until_global_turn, engine.state.global_turn + 2)
    return True

def _nike_freeze_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._set_stack_tapped(opp, t, True)
            t.cannot_untap_until_global_turn = max(t.cannot_untap_until_global_turn, engine.state.global_turn + 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_048', 'ON_PLAY', _nike_freeze, workstream=WS)
register_trigger_handler('dm26rp2_048', 'ON_LEAVE', _nike_freeze, workstream=WS)
register_choice_handler('W06_NIKE_FREEZE', _nike_freeze_choice)
register_spec_override('dm26rp2_050', lambda cd, sp: patch_spec(sp, blocker=True, powered_breaker=True, actions=()), workstream=WS)

def _robby_other_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_OTHER_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    if source_stack is not None and source_stack in owner.battle_zone:
        source_stack.power_mod_turn += 2000
    return True
register_trigger_handler('dm26rp2_050', 'ON_OTHER_LEAVE', _robby_other_leave, workstream=WS)
register_trigger_handler('dm26rp2_050', 'ON_ALLY_DESTROY', _robby_other_leave, workstream=WS)
register_trigger_handler('dm26rp2_050', 'ON_OPP_DESTROY', _robby_other_leave, workstream=WS)
register_spec_override('dm26rp2_051', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _voltron_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_VOLTRON_SEAL', 'STACK', 'D2-W革命のボルトロン', '封印を1つ付ける自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
    target = source_stack if source_stack in cands else cands[0]
    engine._add_seals(owner, target, 1)
    return True

def _voltron_seal_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._add_seals(me, t, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_051', 'ON_TURN_END', _voltron_on_turn_end, workstream=WS)
register_choice_handler('W06_VOLTRON_SEAL', _voltron_seal_choice)
register_spec_override('dm26rp2_dm001', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.LIGHT | Civ.NATURE, rev_change_min_power=8000, blocker=True, mach_fighter=True, breakers=3, final_revolution=False, extreme_final_revolution=True, actions=()), workstream=WS)

def _dogiragon_gyaku_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.extreme_final_rev_used or owner.final_rev_used_turn >= 0:
        return True
    owner.extreme_final_rev_used = True
    until_turn = owner.turn_count + 1
    setattr(owner, '_w06_dogiragon_cant_lose_until', until_turn)
    setattr(owner, '_w06_dogiragon_leave_immune_until', until_turn)
    engine.state.event_log.append(f'  -> 極限ファイナル革命: 《烈しき切札 ドギラゴン逆》次の自ターン初めまで敗北不可＆自軍クリーチャー離れない')
    return True

def _dogiragon_on_lose(engine: 'BattleEngine', loser: 'PlayerZoneState', h_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    until_turn = getattr(loser, '_w06_dogiragon_cant_lose_until', -1)
    if loser.turn_count < until_turn:
        engine.state.event_log.append(f'  -> 極限ファイナル革命: {loser.name}はゲームに負けない')
        return True
    return False

def _dogiragon_open_deploy_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining_slots: int, remaining_cost: int, ctx: dict[str, Any]) -> bool:
    if remaining_slots <= 0 or remaining_cost <= 0:
        return False
    cands: list[CardInstance] = []
    zones: list[str] = []
    labels: list[str] = []
    for c in owner.hand:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= remaining_cost:
            cands.append(c)
            zones.append('HAND')
            labels.append(f'[手札] {c.name} (コスト{c.card_def.cost})')
    for c in owner.mana_zone:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= remaining_cost:
            cands.append(c)
            zones.append('MANA')
            labels.append(f'[マナ] {c.name} (コスト{c.card_def.cost})')
    if not cands:
        return False
    return _open_choice(engine, owner.player_id, 'W06_DOGI_EOT_DEPLOY', 'CARD', '烈しき切札 ドギラゴン逆', f'手札またはマナから出すクリーチャーを選ぶ（残り{remaining_slots}体・残コスト{remaining_cost}・終了可）', candidates=cands, candidate_labels=labels, allow_pass=True, pass_label='展開を終了する', ctx=ctx, meta={'zones': zones, 'remaining_slots': remaining_slots, 'remaining_cost': remaining_cost})

def _dogiragon_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive'):
        if owner.deck:
            return _open_choice(engine, owner.player_id, 'W06_DOGI_OPT_RAMP', 'MODE', '烈しき切札 ドギラゴン逆', '山札の上から2枚をマナゾーンに置きますか？', candidate_labels=['2枚マナに置く', '置かない'], allow_pass=False, ctx=ctx)
        _dogiragon_open_deploy_pick(engine, owner, 2, 7, ctx)
        return True
    for _ in range(2):
        if owner.deck:
            engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=False)
    rem_cost = 7
    for _ in range(2):
        pool = [(c, 'HAND') for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= rem_cost] + [(c, 'MANA') for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= rem_cost]
        if not pool:
            break
        chosen, zone = max(pool, key=lambda x: x[0].card_def.cost)
        rem_cost -= chosen.card_def.cost
        if zone == 'HAND' and chosen in owner.hand:
            owner.hand.remove(chosen)
        elif zone == 'MANA' and chosen in owner.mana_zone:
            owner.mana_zone.remove(chosen)
        _deploy_from_zone(engine, owner, chosen, from_zone=zone)
    return True

def _dogiragon_deploy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    zones = pc.meta.get('zones', [])
    rem_slots = int(pc.meta.get('remaining_slots', 1))
    rem_cost = int(pc.meta.get('remaining_cost', 7))
    if 0 <= idx < len(pc.candidates) and idx < len(zones):
        chosen, zone = (pc.candidates[idx], zones[idx])
        if zone == 'HAND' and chosen in me.hand:
            me.hand.remove(chosen)
            rem_cost -= chosen.card_def.cost
            rem_slots -= 1
            _deploy_from_zone(engine, me, chosen, from_zone='HAND')
        elif zone == 'MANA' and chosen in me.mana_zone:
            me.mana_zone.remove(chosen)
            rem_cost -= chosen.card_def.cost
            rem_slots -= 1
            _deploy_from_zone(engine, me, chosen, from_zone='MANA')
    if rem_slots > 0 and rem_cost > 0:
        if _dogiragon_open_deploy_pick(engine, me, rem_slots, rem_cost, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_dm001', 'ON_PLAY', _dogiragon_gyaku_on_play, workstream=WS)
register_trigger_handler('dm26rp2_dm001', 'ON_TURN_END', _dogiragon_on_turn_end, workstream=WS)
register_replacement_hook('dm26rp2_dm001', 'ON_LOSE', _dogiragon_on_lose, workstream=WS)

def _dogiragon_opt_ramp_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        for _ in range(2):
            if me.deck:
                engine._put_to_mana(me, me.deck.pop(0), force_tapped=False)
    if _dogiragon_open_deploy_pick(engine, me, 2, 7, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
        return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W06_DOGI_OPT_RAMP', _dogiragon_opt_ramp_choice)
register_choice_handler('W06_DOGI_EOT_DEPLOY', _dogiragon_deploy_choice)
register_spec_override('dm26rp1_s011', lambda cd, sp: patch_spec(sp, blocker=True, speed_attacker=True, breakers=2, discard_replacement_play=True, actions=()), workstream=WS)

def _nibaiken_madness(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance) -> bool:
    if engine.state.turn_player == player.player_id:
        return False
    if card not in player.hand or not engine._can_player_play_creature(player):
        return False
    declined: set[int] = getattr(engine.state, '_w06_nibaiken_declined_uids', set())
    if card.uid in declined:
        return False
    if engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
        _open_choice(engine, player.player_id, 'W06_NIBAIKEN_MADNESS', 'MODE', '斬隠将撃龍ニバイケン', 'マッドネス置換：手札から捨てられるかわりに《斬隠将撃龍ニバイケン》をバトルゾーンに出しますか？', candidates=[card], candidate_labels=['墓地に置くかわりに出す', '墓地に置く'], allow_pass=True, pass_label='墓地に置く', meta={'owner_id': player.player_id, 'card_uid': card.uid})
        return True
    player.hand.remove(card)
    st = _deploy_from_zone(engine, player, card, from_zone='HAND', restore_zone='HAND')
    if st is None:
        return False
    engine.state.event_log.append('  -> マッドネス置換: 《斬隠将撃龍ニバイケン》を墓地のかわりにバトルゾーンへ')
    return True

def _nibaiken_madness_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[int(pc.meta.get('owner_id', me.player_id))]
    card_uid = pc.meta.get('card_uid')
    card = next((c for c in owner.hand if c.uid == card_uid), None)
    use_madness = not _is_pass(act) and int(act.get('index', 1)) == 0
    if card is not None:
        if use_madness and engine._can_player_play_creature(owner):
            owner.hand.remove(card)
            st = _deploy_from_zone(engine, owner, card, from_zone='HAND', restore_zone='HAND')
            if st is not None:
                engine.state.event_log.append('  -> マッドネス置換: 《斬隠将撃龍ニバイケン》を墓地のかわりにバトルゾーンへ')
        else:
            declined = getattr(engine.state, '_w06_nibaiken_declined_uids', None)
            if declined is None:
                declined = set()
                setattr(engine.state, '_w06_nibaiken_declined_uids', declined)
            declined.add(card.uid)
            try:
                _discard_card(engine, owner, card)
            finally:
                declined.discard(card.uid)
    engine._finish_effect_choice(pc)
    return True
_MADNESS_HANDLERS.setdefault('dm26rp1_s011', []).append(_nibaiken_madness)

def _nibaiken_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets or source_stack is None:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_NIBAIKEN_BATTLE', 'STACK', '斬隠将撃龍ニバイケン', 'バトルさせる相手のクリーチャーを1体選ぶ（スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    engine._resolve_creature_battle(owner, source_stack, opp, targets[0])
    return True

def _nibaiken_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        src = me.find_stack(pc.meta.get('source_stack_id'))
        if src is not None and 0 <= idx < len(pc.target_instance_ids):
            tgt = opp.find_stack(pc.target_instance_ids[idx])
            if tgt is not None:
                engine._resolve_creature_battle(me, src, opp, tgt)
    engine._finish_effect_choice(pc)
    return True

def _nibaiken_on_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_NIBAIKEN_OPT_DRAW', 'MODE', '斬隠将撃龍ニバイケン', 'カードを2枚引きますか？（そうしたら手札を1枚捨てる）', candidate_labels=['2枚引いて1枚捨てる', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 2)
    if owner.hand:
        _discard_card(engine, owner, owner.hand[0])
    return True

def _nibaiken_opt_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 2)
        if me.hand:
            _open_choice(engine, me.player_id, 'W06_NIBAIKEN_DISC', 'CARD', '斬隠将撃龍ニバイケン', '捨てる手札を1枚選ぶ', candidates=list(me.hand), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
            return True
    engine._finish_effect_choice(pc)
    return True

def _nibaiken_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx])
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm26rp1_s011', 'ON_DISCARD', _nibaiken_madness, workstream=WS)
register_trigger_handler('dm26rp1_s011', 'ON_PLAY', _nibaiken_on_play, workstream=WS)
register_trigger_handler('dm26rp1_s011', 'ON_TAP', _nibaiken_on_tap, workstream=WS)
register_choice_handler('W06_NIBAIKEN_BATTLE', _nibaiken_battle_choice)
register_choice_handler('W06_NIBAIKEN_OPT_DRAW', _nibaiken_opt_draw_choice)
register_choice_handler('W06_NIBAIKEN_DISC', _nibaiken_disc_choice)
register_choice_handler('W06_NIBAIKEN_MADNESS', _nibaiken_madness_choice)
register_spec_override('dm26rp1_007', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _romanov4_open_cast(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    cands: list[CardInstance] = []
    use_spell_flags: list[bool] = []
    for c in owner.graveyard:
        ok, is_tp_spell = _is_non_creature_playable(c.card_def, max_cost=4)
        if ok:
            cands.append(c)
            use_spell_flags.append(is_tp_spell)
    if not cands:
        return False
    return _open_choice(engine, owner.player_id, 'W06_ROMANOV4_CAST', 'CARD', '邪眼鎧悪ロマノフⅣ世', '墓地からコストを支払わずに実行するコスト4以下の非クリーチャーを1枚選ぶ（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx, meta={'use_spell_flags': use_spell_flags})

def _romanov4_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive') and owner.deck:
        max_m = min(3, len(owner.deck))
        labels = ['0枚（置かない）'] + [f'{k}枚墓地に置く' for k in range(1, max_m + 1)]
        return _open_choice(engine, owner.player_id, 'W06_ROMANOV4_MILL', 'MODE', '邪眼鎧悪ロマノフⅣ世', f'山札の上から墓地に置く枚数を選ぶ（0〜{max_m}枚）', candidate_labels=labels, allow_pass=False, ctx=ctx)
    if not ctx.get('allow_interactive'):
        _mill_cards(engine, owner, min(3, len(owner.deck)))
    cands: list[CardInstance] = []
    use_spell_flags: list[bool] = []
    for c in owner.graveyard:
        ok, is_tp_spell = _is_non_creature_playable(c.card_def, max_cost=4)
        if ok:
            cands.append(c)
            use_spell_flags.append(is_tp_spell)
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        _romanov4_open_cast(engine, owner, ctx)
        return True
    chosen, is_tp_spell = (cands[-1], use_spell_flags[-1])
    owner.graveyard.remove(chosen)
    is_spell = is_tp_spell or chosen.card_def.card_type == CardType.SPELL
    ok = _execute_free_card_safe(engine, owner, chosen, from_zone='GRAVE', cast_spell_side=is_tp_spell, spell_to_deck_bottom=is_spell, restore_zone='GRAVE', allow_interactive=False)
    if ok and is_spell and (chosen in owner.graveyard):
        owner.graveyard.remove(chosen)
        owner.deck.append(chosen)
    return True

def _romanov4_mill_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    n = max(0, min(3, int(act.get('index', 0)), len(me.deck)))
    if n > 0:
        _mill_cards(engine, me, n)
    if _romanov4_open_cast(engine, me, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
        return True
    engine._finish_effect_choice(pc)
    return True

def _romanov4_cast_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    flags = pc.meta.get('use_spell_flags', [])
    if 0 <= idx < len(pc.candidates) and idx < len(flags):
        chosen, is_tp_spell = (pc.candidates[idx], flags[idx])
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            is_spell = is_tp_spell or chosen.card_def.card_type == CardType.SPELL
            engine._finish_effect_choice(pc)
            ok = _execute_free_card_safe(engine, me, chosen, from_zone='GRAVE', cast_spell_side=is_tp_spell, spell_to_deck_bottom=is_spell, restore_zone='GRAVE', allow_interactive=True)
            if ok and is_spell and (chosen in me.graveyard):
                me.graveyard.remove(chosen)
                me.deck.append(chosen)
            return True
    engine._finish_effect_choice(pc)
    return True

def _romanov4_on_shield_add(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not ctx.get('face_up', True):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_ROMANOV4_DEST', 'STACK', '邪眼鎧悪ロマノフⅣ世', '破壊する相手のクリーチャーを1体選ぶ（スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx)
    engine._destroy_stack(opp, targets[0])
    return True

def _romanov4_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            t = opp.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                engine._destroy_stack(opp, t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_007', 'ON_PLAY', _romanov4_on_play, workstream=WS)
register_trigger_handler('dm26rp1_007', 'ON_SHIELD_ADD', _romanov4_on_shield_add, workstream=WS)
register_choice_handler('W06_ROMANOV4_MILL', _romanov4_mill_choice)
register_choice_handler('W06_ROMANOV4_CAST', _romanov4_cast_choice)
register_choice_handler('W06_ROMANOV4_DEST', _romanov4_dest_choice)
register_spec_override('dm25rp4_s08', lambda cd, sp: patch_spec(sp, conditional_shield_trigger=True, speed_attacker=True, breakers=2, lose_replacement=True, actions=()), workstream=WS)

def _baksuzaku_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and (source_stack is None or s.instance_id != source_stack.instance_id) and s.tapped]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_BAKSU_UNTAP', 'STACK', '永炎の竜凰 ボルシャック・バクスザク', 'アンタップする自分の他のクリーチャーを1体選ぶ（スキップ可）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, ctx=ctx)
    cands[0].tapped = False
    return True

def _baksuzaku_untap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            t = me.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                t.tapped = False
    engine._finish_effect_choice(pc)
    return True

def _baksuzaku_on_lose(engine: 'BattleEngine', loser: 'PlayerZoneState', h_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    if getattr(loser, '_w06_baksu_cant_lose_turn', -1) == engine.state.global_turn:
        return True
    if h_stack in loser.battle_zone:
        loser.battle_zone.remove(h_stack)
        for c in h_stack.all_cards():
            engine._put_to_mana(loser, c, force_tapped=False)
        setattr(loser, '_w06_baksu_cant_lose_turn', engine.state.global_turn)
        engine.state.event_log.append(f'  -> バクスザク敗北置換: 《永炎の竜凰 ボルシャック・バクスザク》をマナへ＆このターン敗北しない')
        return True
    return False

def _baksuzaku_on_leave_to_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    dest = ctx.get('dest')
    if dest == 'MANA' or (dest is None and ctx.get('trigger') == 'ON_MANA_PUT'):
        setattr(owner, '_w06_baksu_cant_lose_turn', engine.state.global_turn)
    return True
register_trigger_handler('dm25rp4_s08', 'ON_ATTACK', _baksuzaku_on_attack, workstream=WS)
register_replacement_hook('dm25rp4_s08', 'ON_LOSE', _baksuzaku_on_lose, workstream=WS)
register_trigger_handler('dm25rp4_s08', 'ON_LEAVE', _baksuzaku_on_leave_to_mana, workstream=WS)
register_trigger_handler('dm25rp4_s08', 'ON_MANA_PUT', _baksuzaku_on_leave_to_mana, workstream=WS)
register_choice_handler('W06_BAKSU_UNTAP', _baksuzaku_untap_choice)
register_spec_override('dm25rp3_007', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)

def _shinkaku_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands: list[tuple[int, ElementStack]] = []
    for s in _targetable_opp_creatures(engine, opp):
        cands.append((opp.player_id, s))
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s):
            cands.append((owner.player_id, s))
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_SHINKAKU_DEST', 'STACK', '～神核の六起源～', '破壊するクリーチャーを1体選ぶ（自分・相手問わず、スキップ可）', candidates=[s.top_card for _, s in cands], target_instance_ids=[s.instance_id for _, s in cands], candidate_labels=[f"[{('相手' if pid == opp.player_id else '自分')}] {s.top_card.name}" for pid, s in cands], allow_pass=True, ctx=ctx, meta={'owners': [pid for pid, _ in cands]})
    pid, tgt = cands[0]
    engine._destroy_stack(engine.state.players[pid], tgt)
    return True

def _shinkaku_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        owners = pc.meta.get('owners', [])
        if 0 <= idx < len(pc.target_instance_ids) and idx < len(owners):
            pl = engine.state.players[owners[idx]]
            t = pl.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                engine._destroy_stack(pl, t)
    engine._finish_effect_choice(pc)
    return True

def _shinkaku_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_SHINKAKU_COPY', 'STACK', '～神核の六起源～', '出た時能力をコピーして使う相手のクリーチャーを1体選ぶ（スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx)
    _execute_copied_cip(engine, owner, targets[0].top_card.card_def, ctx, source_stack=source_stack)
    return True

def _shinkaku_copy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.target_instance_ids):
            t = opp.find_stack(pc.target_instance_ids[idx])
            if t is not None:
                t_cd = t.top_card.card_def
                engine._finish_effect_choice(pc)
                _execute_copied_cip(engine, me, t_cd, {'allow_interactive': True})
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_007', 'ON_PLAY', _shinkaku_on_play, workstream=WS)
register_trigger_handler('dm25rp3_007', 'ON_LEAVE', _shinkaku_on_leave, workstream=WS)
register_choice_handler('W06_SHINKAKU_DEST', _shinkaku_dest_choice)
register_choice_handler('W06_SHINKAKU_COPY', _shinkaku_copy_choice)
register_spec_override('dm25rp3_023', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _golded_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands: list[CardInstance] = []
    zones: list[str] = []
    tp_flags: list[bool] = []
    labels: list[str] = []
    for zname, zone_list in (('HAND', owner.hand), ('GRAVE', owner.graveyard)):
        for c in zone_list:
            ok, is_tp = _is_spell_or_twinpact_spell(c.card_def, max_cost=4)
            if ok:
                cands.append(c)
                zones.append(zname)
                tp_flags.append(is_tp)
                labels.append(f"[{('手札' if zname == 'HAND' else '墓地')}] {c.name}")
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_GOLDED_CAST', 'CARD', 'golDe’d’Ramar', '手札または墓地から無料で唱えるコスト4以下の呪文を1枚選ぶ（唱えた後マナへ・スキップ可）', candidates=cands, candidate_labels=labels, allow_pass=True, ctx=ctx, meta={'zones': zones, 'tp_flags': tp_flags})
    chosen, zname, is_tp = (cands[0], zones[0], tp_flags[0])
    (owner.hand if zname == 'HAND' else owner.graveyard).remove(chosen)
    ok = _execute_free_card_safe(engine, owner, chosen, from_zone=zname, cast_spell_side=is_tp, restore_zone=zname, allow_interactive=False)
    if ok and chosen in owner.graveyard:
        owner.graveyard.remove(chosen)
        engine._put_to_mana(owner, chosen, force_tapped=False)
    return True

def _golded_cast_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        zones = pc.meta.get('zones', [])
        tp_flags = pc.meta.get('tp_flags', [])
        if 0 <= idx < len(pc.candidates) and idx < len(zones):
            chosen, zname, is_tp = (pc.candidates[idx], zones[idx], tp_flags[idx])
            zlist = me.hand if zname == 'HAND' else me.graveyard
            if chosen in zlist:
                zlist.remove(chosen)
                ok = _execute_free_card_safe(engine, me, chosen, from_zone=zname, cast_spell_side=is_tp, restore_zone=zname, allow_interactive=False)
                if ok and chosen in me.graveyard:
                    me.graveyard.remove(chosen)
                    engine._put_to_mana(me, chosen, force_tapped=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_023', 'ON_PLAY', _golded_on_play, workstream=WS)
register_choice_handler('W06_GOLDED_CAST', _golded_cast_choice)
register_spec_override('dm25rp3_025', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)

def _gigajig_destroy_replace(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack or len(owner.graveyard) < 3:
        return False
    if getattr(stack, '_w06_gigajig_declining', False):
        setattr(stack, '_w06_gigajig_declining', False)
        return False
    if engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
        _open_choice(engine, owner.player_id, 'W06_GIGAJIG_REPL', 'CARD', 'ギガジグアプ', 'ギガジグアプ置換：破壊のかわりに山札の下に置く墓地のカードを選ぶ（1/3枚目・スキップで破壊）', candidates=list(owner.graveyard), allow_pass=True, pass_label='破壊を受け入れる', meta={'stack_id': stack.instance_id, 'picked_uids': [], 'remaining': 3})
        return True
    moved = [owner.graveyard.pop() for _ in range(3)]
    for c in moved:
        c.tapped = False
    owner.deck.extend(moved)
    engine.state.event_log.append('  -> ギガジグアプ置換: 墓地3枚を山札の下に置き破壊を回避')
    _gigajig_on_grave_leave(engine, owner, stack.top_card, stack, {'allow_interactive': False})
    return True

def _gigajig_repl_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    sid = pc.meta.get('stack_id')
    st = me.find_stack(sid) if sid is not None else None
    if _is_pass(act):
        if st is not None:
            setattr(st, '_w06_gigajig_declining', True)
            engine._destroy_stack(me, st)
            setattr(st, '_w06_gigajig_declining', False)
        engine._finish_effect_choice(pc)
        return True
    picked_uids: list[int] = list(pc.meta.get('picked_uids', []))
    rem = int(pc.meta.get('remaining', 3))
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        picked_uids.append(pc.candidates[idx].uid)
        rem -= 1
    if rem > 0:
        avail = [c for c in me.graveyard if c.uid not in picked_uids]
        if len(avail) >= rem:
            _open_choice(engine, me.player_id, 'W06_GIGAJIG_REPL', 'CARD', 'ギガジグアプ', f'ギガジグアプ置換：山札の下に置く墓地のカードを選ぶ（{4 - rem}/3枚目）', candidates=avail, allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'stack_id': sid, 'picked_uids': picked_uids, 'remaining': rem})
            return True
    moved: list[CardInstance] = []
    for uid in picked_uids:
        c = next((x for x in me.graveyard if x.uid == uid), None)
        if c is not None:
            me.graveyard.remove(c)
            c.tapped = False
            me.deck.append(c)
            moved.append(c)
    if moved:
        engine.state.event_log.append(f'  -> ギガジグアプ置換: 墓地{len(moved)}枚を山札の下に置き破壊を回避')
        if st is not None:
            _gigajig_on_grave_leave(engine, me, st.top_card, st, {'allow_interactive': True, 'grave_owner_id': me.player_id, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
            if engine.state.pending_choice is not None and engine.state.pending_choice.effect_id == 'W06_GIGAJIG_LOCK':
                return True
    engine._finish_effect_choice(pc)
    return True

def _gigajig_on_grave_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    grave_owner_id = ctx.get('grave_owner_id')
    if grave_owner_id is not None and grave_owner_id != owner.player_id:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'gigajig_grave_leave'):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_GIGAJIG_LOCK', 'STACK', 'ギガジグアプ', '次の自ターン初めまで攻撃もブロックもできなくする相手クリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    _set_cant_attack_and_block(engine, owner, targets[0])
    return True

def _gigajig_lock_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _set_cant_attack_and_block(engine, me, t)
    engine._finish_effect_choice(pc)
    return True

def _w06_cant_atk_blk_hook(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if _check_cant_atk_blk(engine, target):
        return False
    return None
register_replacement_hook('dm25rp3_025', 'ON_DESTROY', _gigajig_destroy_replace, workstream=WS)
register_trigger_handler('dm25rp3_025', 'ON_GRAVE_LEAVE', _gigajig_on_grave_leave, workstream=WS)
register_static_hook('dm25rp3_025', 'CAN_ATTACK', _w06_cant_atk_blk_hook, workstream=WS)
register_static_hook('dm25rp3_025', 'CAN_BLOCK', _w06_cant_atk_blk_hook, workstream=WS)
register_choice_handler('W06_GIGAJIG_LOCK', _gigajig_lock_choice)
register_choice_handler('W06_GIGAJIG_REPL', _gigajig_repl_choice)
register_spec_override('dm25rp2_048', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _dmc_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    return True

def _dmc_on_shield_add(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_id == 'dm25rp2_048']
    if source_card is not None and source_card in owner.graveyard:
        target = source_card
    elif cands:
        target = cands[0]
    else:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_DMC_REVIVE', 'MODE', 'DARK MEMORY CONTAINER', '墓地から《DARK MEMORY CONTAINER》をアンタップで出しますか？', candidate_labels=['出す', '出さない'], allow_pass=False, ctx=ctx, meta={'card_uid': target.uid})
    owner.graveyard.remove(target)
    _deploy_from_zone(engine, owner, target, from_zone='GRAVE', tapped=False)
    return True

def _dmc_revive_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        uid = pc.meta.get('card_uid')
        c = next((x for x in me.graveyard if x.uid == uid), None)
        if c is not None:
            me.graveyard.remove(c)
            _deploy_from_zone(engine, me, c, from_zone='GRAVE', tapped=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_048', 'ON_PLAY', _dmc_on_play, workstream=WS)
register_trigger_handler('dm25rp2_048', 'ON_SHIELD_ADD', _dmc_on_shield_add, workstream=WS)
register_choice_handler('W06_DMC_REVIVE', _dmc_revive_choice)
register_spec_override('dm25rp1_023', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _tasogare_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_elements(engine, opp)
    if targets and ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_TASOGARE_BOUNCE', 'STACK', '～不死の黄昏司祭～', '持ち主の手札に戻す相手のエレメントを1つ選ぶ（その後相手の手札を1枚見ないで捨てさせる）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    if targets:
        _move_stack_to_zone(engine, owner, opp, targets[0], 'HAND', '不死の黄昏司祭')
    if opp.hand:
        _discard_card(engine, opp, _det_rng(engine).choice(opp.hand), by_opp_of=owner)
    return True

def _tasogare_bounce_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _move_stack_to_zone(engine, me, opp, t, 'HAND', '不死の黄昏司祭')
    if opp.hand:
        _discard_card(engine, opp, _det_rng(engine).choice(opp.hand), by_opp_of=me)
    engine._finish_effect_choice(pc)
    return True

def _tasogare_on_opp_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_TASOGARE_FREEZE', 'STACK', '～不死の黄昏司祭～', 'タップして次の相手ターン初めにアンタップさせないクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    t = targets[0]
    engine._set_stack_tapped(opp, t, True)
    t.skip_next_untap_step = True
    return True

def _tasogare_freeze_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._set_stack_tapped(opp, t, True)
            t.skip_next_untap_step = True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_023', 'ON_PLAY', _tasogare_on_play, workstream=WS)
register_trigger_handler('dm25rp1_023', 'ON_OPP_DISCARD', _tasogare_on_opp_discard, workstream=WS)
register_choice_handler('W06_TASOGARE_BOUNCE', _tasogare_bounce_choice)
register_choice_handler('W06_TASOGARE_FREEZE', _tasogare_freeze_choice)
register_spec_override('dm25rp1_025', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _doragoon_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(2):
        if owner.deck:
            engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=True)
    if not owner.mana_zone:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_DORAGOON_TOP', 'CARD', '201式-銅鑼GOON', 'マナゾーンから山札の上に置くカードを1枚選ぶ', candidates=list(owner.mana_zone), allow_pass=False, ctx=ctx)
    c = owner.mana_zone.pop()
    c.tapped = False
    owner.deck.insert(0, c)
    return True

def _doragoon_top_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in me.mana_zone:
            me.mana_zone.remove(chosen)
            chosen.tapped = False
            me.deck.insert(0, chosen)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_025', 'ON_PLAY', _doragoon_on_play, workstream=WS)
register_choice_handler('W06_DORAGOON_TOP', _doragoon_top_choice)
register_spec_override('dm25rp1_026', lambda cd, sp: patch_spec(sp, just_diver=True, actions=()), workstream=WS)

def _shawa_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if ctx.get('allow_interactive'):
        if owner.hand:
            return _open_choice(engine, owner.player_id, 'W06_SHAWA_SELF_DISC', 'CARD', 'シャワ＝アガール', '捨てる自分の手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
        if opp.hand:
            return _open_choice(engine, opp.player_id, 'W06_SHAWA_OPP_DISC', 'CARD', 'シャワ＝アガール', '捨てる自身の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
    if owner.hand:
        _discard_card(engine, owner, owner.hand[0])
    if opp.hand:
        _discard_card(engine, opp, opp.hand[0], by_opp_of=owner)
    engine._draw(owner, 2)
    return True

def _shawa_self_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx])
    if opp.hand:
        _open_choice(engine, opp.player_id, 'W06_SHAWA_OPP_DISC', 'CARD', 'シャワ＝アガール', '捨てる自身の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'owner_id': pc.meta.get('owner_id', me.player_id)})
        return True
    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True

def _shawa_opp_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta.get('owner_id', opp.player_id)]
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx], by_opp_of=actor)
    engine._draw(actor, 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_026', 'ON_PLAY', _shawa_on_play, workstream=WS)
register_choice_handler('W06_SHAWA_SELF_DISC', _shawa_self_disc_choice)
register_choice_handler('W06_SHAWA_OPP_DISC', _shawa_opp_disc_choice)
register_spec_override('dm25rp1_048', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)

def _ouke_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_OUKE_MINUS', 'STACK', '～王家の御曹司～', 'パワーを-4000する相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    targets[0].power_mod_turn -= 4000
    _sba_zero_power(engine, opp)
    return True

def _ouke_minus_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            t.power_mod_turn -= 4000
            _sba_zero_power(engine, opp)
    engine._finish_effect_choice(pc)
    return True

def _ouke_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_OUKE_OPT_DRAW', 'MODE', '～王家の御曹司～', '離れた時効果：カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    return True

def _ouke_opt_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_048', 'ON_PLAY', _ouke_on_play, workstream=WS)
register_trigger_handler('dm25rp1_048', 'ON_LEAVE', _ouke_on_leave, workstream=WS)
register_choice_handler('W06_OUKE_MINUS', _ouke_minus_choice)
register_choice_handler('W06_OUKE_OPT_DRAW', _ouke_opt_draw_choice)
register_spec_override('dm25rp1_049', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)

def _hanaguruma_destroy_to_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack:
        return False
    if stack in owner.battle_zone:
        owner.battle_zone.remove(stack)
        for c in stack.all_cards():
            engine._put_to_mana(owner, c, force_tapped=False)
        engine.state.event_log.append('  -> 貪欲妖精ハナグルマ置換: 破壊のかわりにマナゾーンへ')
        return True
    return False

def _hanaguruma_on_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_HANA_LOCK', 'STACK', '貪欲妖精ハナグルマ', '次の自ターン初めまで攻撃もブロックもできなくする相手クリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    _set_cant_attack_and_block(engine, owner, targets[0])
    return True

def _hanaguruma_lock_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _set_cant_attack_and_block(engine, me, t)
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp1_049', 'ON_DESTROY', _hanaguruma_destroy_to_mana, workstream=WS)
register_trigger_handler('dm25rp1_049', 'ON_TAP', _hanaguruma_on_tap, workstream=WS)
register_static_hook('dm25rp1_049', 'CAN_ATTACK', _w06_cant_atk_blk_hook, workstream=WS)
register_static_hook('dm25rp1_049', 'CAN_BLOCK', _w06_cant_atk_blk_hook, workstream=WS)
register_choice_handler('W06_HANA_LOCK', _hanaguruma_lock_choice)
register_spec_override('dm25rp1_051', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, slayer=True, actions=()), workstream=WS)

def _shuffle_grave_to_bottom(engine: 'BattleEngine', target_pl: 'PlayerZoneState') -> None:
    if not target_pl.graveyard:
        return
    cards = list(target_pl.graveyard)
    target_pl.graveyard.clear()
    _det_rng(engine).shuffle(cards)
    for c in cards:
        c.tapped = False
    target_pl.deck.extend(cards)
    engine.state.event_log.append(f'  -> バース＝ターブ: {target_pl.name}の墓地{len(cards)}枚をシャッフルして山札の下へ')

def _bastaab_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_BASTAAB_PL', 'MODE', 'バース＝ターブ', '墓地をシャッフルして山札の下に置くプレイヤーを選ぶ（スキップ可）', candidate_labels=[f'相手（墓地{len(opp.graveyard)}枚）', f'自分（墓地{len(owner.graveyard)}枚）'], allow_pass=True, ctx=ctx)
    if opp.graveyard:
        _shuffle_grave_to_bottom(engine, opp)
    return True

def _bastaab_pl_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        _shuffle_grave_to_bottom(engine, opp if idx == 0 else me)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_051', 'ON_PLAY', _bastaab_on_play, workstream=WS)
register_choice_handler('W06_BASTAAB_PL', _bastaab_pl_choice)
register_spec_override('dm25rp1_052', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _bhd_open_pick(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', selected_ids: list[int], remaining_cost: int, ctx: dict[str, Any]) -> bool:
    cands = [s for s in _targetable_opp_elements(engine, opp, max_cost=remaining_cost) if s.instance_id not in selected_ids]
    if not cands:
        if selected_ids:
            return _open_choice(engine, owner.player_id, 'W06_BHD_MODE', 'MODE', '魔誕の死神ベル・ヘル・デ・スカル', f'選んだ{len(selected_ids)}つの相手エレメントをすべてマナゾーンに置くか破壊する', candidate_labels=['すべて持ち主のマナゾーンに置く', 'すべて破壊する'], allow_pass=False, ctx=ctx, meta={'selected_ids': selected_ids})
        return False
    return _open_choice(engine, owner.player_id, 'W06_BHD_PICK', 'STACK', '魔誕の死神ベル・ヘル・デ・スカル', f'相手のエレメントをコスト合計6以下になるように選ぶ（残コスト{remaining_cost}・選択済み{len(selected_ids)}）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=True, pass_label='選択を確定する', ctx=ctx, meta={'selected_ids': selected_ids, 'remaining_cost': remaining_cost})

def _bhd_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _targetable_opp_elements(engine, opp, max_cost=6)
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        _bhd_open_pick(engine, owner, opp, [], 6, ctx)
        return True
    rem = 6
    chosen: list[ElementStack] = []
    for s in sorted(cands, key=lambda x: x.top_card.card_def.cost, reverse=True):
        if s.top_card.card_def.cost <= rem:
            chosen.append(s)
            rem -= s.top_card.card_def.cost
    for s in chosen:
        engine._destroy_stack(opp, s)
    return True

def _bhd_pick_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    selected_ids = list(pc.meta.get('selected_ids', []))
    rem = int(pc.meta.get('remaining_cost', 6))
    if _is_pass(act):
        if selected_ids:
            _open_choice(engine, me.player_id, 'W06_BHD_MODE', 'MODE', '魔誕の死神ベル・ヘル・デ・スカル', f'選んだ{len(selected_ids)}つの相手エレメントをすべてマナゾーンに置くか破壊する', candidate_labels=['すべて持ち主のマナゾーンに置く', 'すべて破壊する'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'selected_ids': selected_ids})
            return True
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        t = opp.find_stack(tid)
        if t is not None and t.top_card.card_def.cost <= rem:
            selected_ids.append(tid)
            rem -= t.top_card.card_def.cost
    if _bhd_open_pick(engine, me, opp, selected_ids, rem, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}):
        return True
    engine._finish_effect_choice(pc)
    return True

def _bhd_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    selected_ids = pc.meta.get('selected_ids', [])
    to_mana = int(act.get('index', 0)) == 0
    for tid in selected_ids:
        t = opp.find_stack(tid)
        if t is not None:
            if to_mana:
                _move_stack_to_zone(engine, me, opp, t, 'MANA', 'ベル・ヘル・デ・スカル')
            else:
                engine._destroy_stack(opp, t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_052', 'ON_PLAY', _bhd_on_play, workstream=WS)
register_choice_handler('W06_BHD_PICK', _bhd_pick_choice)
register_choice_handler('W06_BHD_MODE', _bhd_mode_choice)
register_spec_override('promoy24_113', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _jashin_promo_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if len(owner.graveyard) < 4:
        return True
    jashins = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and 'ジャシン' in c.name]
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_JASHIN_PAY', 'MODE', '愛の終淵 ジャシン帝', '墓地から4枚を山札の下に置き、名前に《ジャシン》とあるクリーチャーを墓地から出しますか？', candidate_labels=['4枚山札の下に置いて実行する', 'しない'], allow_pass=False, ctx=ctx)
    if not jashins:
        return True
    keep = jashins[-1]
    others = [c for c in owner.graveyard if c.uid != keep.uid]
    if len(others) < 4:
        return True
    for c in others[:4]:
        owner.graveyard.remove(c)
        owner.deck.append(c)
    if keep in owner.graveyard:
        owner.graveyard.remove(keep)
        st = _deploy_from_zone(engine, owner, keep, from_zone='GRAVE')
        if st is not None:
            owner.sa_granted_ids.add(st.instance_id)
            owner.return_to_deck_bottom_eot_ids.append(st.instance_id)
    return True

def _jashin_pay_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) != 0 or len(me.graveyard) < 4:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W06_JASHIN_PICK4', 'CARD', '愛の終淵 ジャシン帝', '山札の下に置く墓地のカードを1枚選ぶ（先に選んだカードほど上側・残り4枚）', candidates=list(me.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': 4})
    return True

def _jashin_pick4_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            me.deck.append(chosen)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.graveyard:
        _open_choice(engine, me.player_id, 'W06_JASHIN_PICK4', 'CARD', '愛の終淵 ジャシン帝', f'山札の下に置く墓地のカードを1枚選ぶ（残り{rem}枚）', candidates=list(me.graveyard), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem})
        return True
    rem_j = [c for c in me.graveyard if c.card_def.card_type == CardType.CREATURE and 'ジャシン' in c.name]
    if not rem_j:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W06_JASHIN_REVIVE', 'CARD', '愛の終淵 ジャシン帝', '墓地から出す名前に《ジャシン》とあるクリーチャーを1体選ぶ', candidates=rem_j, allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True

def _jashin_revive_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            st = _deploy_from_zone(engine, me, chosen, from_zone='GRAVE')
            if st is not None:
                me.sa_granted_ids.add(st.instance_id)
                me.return_to_deck_bottom_eot_ids.append(st.instance_id)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_113', 'ON_PLAY', _jashin_promo_on_play, workstream=WS)
register_choice_handler('W06_JASHIN_PAY', _jashin_pay_choice)
register_choice_handler('W06_JASHIN_PICK4', _jashin_pick4_choice)
register_choice_handler('W06_JASHIN_REVIVE', _jashin_revive_choice)
register_spec_override('dm26rp4_s007', lambda cd, sp: patch_spec(sp, ninja_change_cost=5, breakers=2, actions=()), workstream=WS)
_register_mekraid_choice('W06_MANTRA_MEK5')

def _mantra_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 2)
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp, untapped_only=True)
    if not targets:
        return True
    delta = 1000 * len(owner.graveyard)
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_MANTRA_MINUS', 'STACK', '深淵隠密 ニンジャ＝マントラ', f'パワーを-{delta}する相手のアンタップしているクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx, meta={'delta': delta})
    targets[0].power_mod_turn -= delta
    _sba_zero_power(engine, opp)
    return True

def _mantra_minus_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    delta = int(pc.meta.get('delta', 1000 * len(me.graveyard)))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            t.power_mod_turn -= delta
            _sba_zero_power(engine, opp)
    engine._finish_effect_choice(pc)
    return True

def _mantra_on_shield_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.used_shield_leave_turn = -1
    if _has_used_once_per_turn(engine, source_stack, owner.player_id, 'mantra_mek5'):
        return True
    return _run_mekraid(engine, owner, '深淵隠密 ニンジャ＝マントラ', 5, ('メカ', 'アビス'), ctx, 'W06_MANTRA_MEK5', source_stack=source_stack, once_per_turn_key='mantra_mek5')
register_trigger_handler('dm26rp4_s007', 'ON_PLAY', _mantra_on_play, workstream=WS)
register_trigger_handler('dm26rp4_s007', 'ON_SHIELD_LEAVE', _mantra_on_shield_leave, workstream=WS)
register_choice_handler('W06_MANTRA_MINUS', _mantra_minus_choice)
register_spec_override('dm26rp4_s009', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, cost_minus_per_creature=0, actions=()), workstream=WS)

def _garawald_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None and card.card_def.card_id == 'dm26rp4_s009':
        total_crs = sum((1 for pl in engine.state.players for s in pl.battle_zone if _is_creature_stack(engine, pl, s)))
        return (max(2, cost - total_crs), req_civs)
    return (cost, req_civs)

def _garawald_other_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_OTHER_LEAVE' and ctx.get('reason') == 'DESTROY':
        return True
    if engine.state.turn_player != owner.player_id:
        return True
    if source_stack is not None and source_stack in owner.battle_zone:
        source_stack.tapped = False
    opp = _opp(engine, owner)
    if opp.hand:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, opp.player_id, 'W06_GARA_OPP_DISC', 'CARD', '深淵鎧竜 ワイルド＝ガラワルド', '捨てる自身の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
        _discard_card(engine, opp, opp.hand[0], by_opp_of=owner)
    if owner.deck:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W06_GARA_OPT_DRAW', 'MODE', '深淵鎧竜 ワイルド＝ガラワルド', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)
        engine._draw(owner, 1)
    return True

def _garawald_opp_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta.get('owner_id', opp.player_id)]
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx], by_opp_of=actor)
    if actor.deck:
        _open_choice(engine, actor.player_id, 'W06_GARA_OPT_DRAW', 'MODE', '深淵鎧竜 ワイルド＝ガラワルド', 'カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    engine._finish_effect_choice(pc)
    return True

def _garawald_opt_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True

def _garawald_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or _has_used_once_per_turn(engine, source_stack, owner.player_id, 'garawald_atk_battle'):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_GARA_BATTLE', 'STACK', '深淵鎧竜 ワイルド＝ガラワルド', 'バトルさせる相手のクリーチャーを1体選ぶ（スキップ可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, ctx=ctx, meta={'source_stack_id': source_stack.instance_id})
    mark_once_per_turn(engine, source_stack, owner.player_id, 'garawald_atk_battle')
    engine._resolve_creature_battle(owner, source_stack, opp, targets[0])
    return True

def _garawald_battle_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        src = me.find_stack(pc.meta.get('source_stack_id'))
        if src is not None and 0 <= idx < len(pc.target_instance_ids):
            tgt = opp.find_stack(pc.target_instance_ids[idx])
            if tgt is not None:
                mark_once_per_turn(engine, src, me.player_id, 'garawald_atk_battle')
                engine._resolve_creature_battle(me, src, opp, tgt)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp4_s009', 'COST_MOD', _garawald_cost_mod, workstream=WS)
register_trigger_handler('dm26rp4_s009', 'ON_OTHER_LEAVE', _garawald_other_leave, workstream=WS)
register_trigger_handler('dm26rp4_s009', 'ON_ALLY_DESTROY', _garawald_other_leave, workstream=WS)
register_trigger_handler('dm26rp4_s009', 'ON_OPP_DESTROY', _garawald_other_leave, workstream=WS)
register_trigger_handler('dm26rp4_s009', 'ON_ATTACK', _garawald_on_attack, workstream=WS)
register_choice_handler('W06_GARA_OPP_DISC', _garawald_opp_disc_choice)
register_choice_handler('W06_GARA_OPT_DRAW', _garawald_opt_draw_choice)
register_choice_handler('W06_GARA_BATTLE', _garawald_battle_choice)
register_spec_override('dm26rp4_s010', lambda cd, sp: patch_spec(sp, sympathy_grave_and_mana=True, world_breaker=True, breakers=5, opp_deck_lock=False, actions=()), workstream=WS)

def _daidara_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_DAIDARA_MINUS', 'STACK', '深淵番龍 ダイダラ＝メイカー', 'パワーを-25000する相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    targets[0].power_mod_turn -= 25000
    _sba_zero_power(engine, opp)
    return True

def _daidara_minus_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            t.power_mod_turn -= 25000
            _sba_zero_power(engine, opp)
    engine._finish_effect_choice(pc)
    return True

def _daidara_open_deploy(engine: 'BattleEngine', owner: 'PlayerZoneState', remaining_slots: int, remaining_cost: int, ctx: dict[str, Any], *, picked_bz_ids: list[int] | None=None) -> bool:
    if remaining_slots <= 0 or remaining_cost <= 0:
        return False
    picked_set = set(picked_bz_ids or [])
    cands: list[CardInstance] = []
    labels: list[str] = []
    sources: list[tuple[str, int]] = []
    for c in owner.graveyard:
        if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= remaining_cost:
            cands.append(c)
            labels.append(f'[墓地] {c.name}（コスト{c.card_def.cost}）')
            sources.append(('GRAVE', c.uid))
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s) and s.instance_id not in picked_set and (s.top_card.card_def.cost <= remaining_cost):
            cands.append(s.top_card)
            labels.append(f'[バトルゾーン] {s.top_card.name}（コスト{s.top_card.card_def.cost}）')
            sources.append(('BZ', s.instance_id))
    if not cands:
        return False
    return _open_choice(engine, owner.player_id, 'W06_DAIDARA_DEPLOY', 'CARD', '深淵番龍 ダイダラ＝メイカー', f'墓地またはバトルゾーンから出すクリーチャーを選ぶ（残り{remaining_slots}体・残コスト{remaining_cost}・終了可）', candidates=cands, candidate_labels=labels, allow_pass=True, pass_label='展開を終了する', ctx=ctx, meta={'remaining_slots': remaining_slots, 'remaining_cost': remaining_cost, 'sources': sources, 'picked_bz_ids': list(picked_set)})

def _daidara_attack_or_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive'):
        _daidara_open_deploy(engine, owner, 3, 20, ctx)
        return True
    rem_cost = 20
    for _ in range(3):
        cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= rem_cost]
        if not cands:
            break
        chosen = max(cands, key=lambda c: c.card_def.cost)
        owner.graveyard.remove(chosen)
        rem_cost -= chosen.card_def.cost
        _deploy_from_zone(engine, owner, chosen, from_zone='GRAVE')
    return True

def _daidara_deploy_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    rem_slots = int(pc.meta.get('remaining_slots', 1))
    rem_cost = int(pc.meta.get('remaining_cost', 20))
    sources = pc.meta.get('sources', [])
    picked_bz_ids = list(pc.meta.get('picked_bz_ids', []))
    if 0 <= idx < len(pc.candidates) and idx < len(sources):
        src_zone, src_id = sources[idx]
        chosen = pc.candidates[idx]
        if src_zone == 'GRAVE' and chosen in me.graveyard and (chosen.card_def.cost <= rem_cost):
            me.graveyard.remove(chosen)
            rem_cost -= chosen.card_def.cost
            rem_slots -= 1
            _deploy_from_zone(engine, me, chosen, from_zone='GRAVE')
        elif src_zone == 'BZ':
            st = me.find_stack(src_id)
            if st is not None and st.top_card.card_def.cost <= rem_cost:
                rem_cost -= st.top_card.card_def.cost
                rem_slots -= 1
                picked_bz_ids.append(src_id)
                engine.state.event_log.append(f'  -> ダイダラ＝メイカー: バトルゾーンの《{st.top_card.name}》を選択')
    if rem_slots > 0 and rem_cost > 0:
        if _daidara_open_deploy(engine, me, rem_slots, rem_cost, {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, picked_bz_ids=picked_bz_ids):
            return True
    engine._finish_effect_choice(pc)
    return True

def _daidara_opp_grave_mana_lock(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None or player.player_id == h_owner.player_id:
        return (cost, req_civs)
    if card in player.graveyard or card in player.mana_zone:
        return (999, req_civs)
    return (cost, req_civs)
register_trigger_handler('dm26rp4_s010', 'ON_PLAY', _daidara_on_play, workstream=WS)
register_trigger_handler('dm26rp4_s010', 'ON_ATTACK', _daidara_attack_or_destroy, workstream=WS)
register_trigger_handler('dm26rp4_s010', 'ON_DESTROY', _daidara_attack_or_destroy, workstream=WS)
register_static_hook('dm26rp4_s010', 'COST_MOD', _daidara_opp_grave_mana_lock, workstream=WS)
register_choice_handler('W06_DAIDARA_MINUS', _daidara_minus_choice)
register_choice_handler('W06_DAIDARA_DEPLOY', _daidara_deploy_choice)
register_spec_override('dm26rp4_007', lambda cd, sp: patch_spec(sp, breakers=2, cc_on_shield_leave_break_opp=False, escape=False, actions=(), modes=(), mode_count=0), workstream=WS)

def _yonk_mode(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_YONK_MODE', 'MODE', '邪輪 ヨンク＝ドメチアーレ', 'モードを1つ選ぶ', candidate_labels=['自分の山札の上から1枚をシールド化する', '相手のクリーチャーを1体選びシールド化する'], allow_pass=False, ctx=ctx)
    if targets:
        _move_stack_to_zone(engine, owner, opp, targets[0], 'SHIELD', 'ヨンク＝ドメチアーレ')
    else:
        _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True

def _yonk_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        _add_shield_from_deck(engine, me, 1, face_up=False)
        engine._finish_effect_choice(pc)
        return True
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        engine._finish_effect_choice(pc)
        return True
    _open_choice(engine, me.player_id, 'W06_YONK_SHIELDIZE', 'STACK', '邪輪 ヨンク＝ドメチアーレ', 'シールド化する相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    return True

def _yonk_shieldize_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _move_stack_to_zone(engine, me, opp, t, 'SHIELD', 'ヨンク＝ドメチアーレ')
    engine._finish_effect_choice(pc)
    return True

def _yonk_cc3_shield_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.used_shield_leave_turn = -1
    if owner.civil_count(Civ.DARKNESS) < 3:
        return True
    opp = _opp(engine, owner)
    if not opp.shields:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_YONK_CC_BREAK', 'CARD', '邪輪 ヨンク＝ドメチアーレ', 'シビルカウント3：ブレイクする相手のシールドを1つ選ぶ（スキップ可）', candidates=list(opp.shields), allow_pass=True, ctx=ctx, meta={'source_stack_id': source_stack.instance_id if source_stack else None})
    engine._execute_break_shields_by_uids(owner, opp, [opp.shields[0].uid], attacker=source_stack)
    return True

def _yonk_cc_break_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            src = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
            engine._execute_break_shields_by_uids(me, opp, [pc.candidates[idx].uid], attacker=src)
    if engine.state.pending_choice is pc:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_007', 'ON_PLAY', _yonk_mode, workstream=WS)
register_trigger_handler('dm26rp4_007', 'ON_ATTACK', _yonk_mode, workstream=WS)
register_trigger_handler('dm26rp4_007', 'ON_SHIELD_LEAVE', _yonk_cc3_shield_leave, workstream=WS)
register_replacement_hook('dm26rp4_007', 'ON_DESTROY', _make_escape_hook('dm26rp4_007', '邪輪 ヨンク＝ドメチアーレ'), workstream=WS)
register_choice_handler('W06_YONK_MODE', _yonk_mode_choice)
register_choice_handler('W06_YONK_SHIELDIZE', _yonk_shieldize_choice)
register_choice_handler('W06_YONK_CC_BREAK', _yonk_cc_break_choice)
register_spec_override('dm26rp4_009', lambda cd, sp: patch_spec(sp, guard_strike=True, breakers=2, cc_on_draw_opp_discard=False, actions=()), workstream=WS)

def _kotodama_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_KOTO_EOT', 'MODE', '邪句 コトダマ＝バンデ', 'カードを2枚引きますか？（そうしたら手札を1枚捨てる）', candidate_labels=['2枚引いて1枚捨てる', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 2)
    if owner.hand:
        _discard_card(engine, owner, owner.hand[0])
    return True

def _kotodama_eot_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        engine._draw(me, 2)
        if me.hand:
            _open_choice(engine, me.player_id, 'W06_KOTO_DISC', 'CARD', '邪句 コトダマ＝バンデ', '捨てる自分の手札を1枚選ぶ', candidates=list(me.hand), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
            return True
    engine._finish_effect_choice(pc)
    return True

def _kotodama_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx])
    engine._finish_effect_choice(pc)
    return True

def _kotodama_on_draw(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.civil_count(Civ.DARKNESS) < 3:
        return True
    opp = _opp(engine, owner)
    if not opp.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, opp.player_id, 'W06_KOTO_OPP_DISC', 'CARD', '邪句 コトダマ＝バンデ', 'シビルカウント3：捨てる自身の手札を1枚選ぶ', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
    _discard_card(engine, opp, opp.hand[0], by_opp_of=owner)
    return True

def _kotodama_opp_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta.get('owner_id', opp.player_id)]
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx], by_opp_of=actor)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_009', 'ON_TURN_END', _kotodama_on_turn_end, workstream=WS)
register_trigger_handler('dm26rp4_009', 'ON_DRAW', _kotodama_on_draw, workstream=WS)
register_choice_handler('W06_KOTO_EOT', _kotodama_eot_choice)
register_choice_handler('W06_KOTO_DISC', _kotodama_disc_choice)
register_choice_handler('W06_KOTO_OPP_DISC', _kotodama_opp_disc_choice)
register_spec_override('dm26rp4_020', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _enyasu_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None and card.card_def.card_id == 'dm26rp4_020':
        if engine._can_pay_mana(player, 4, Civ.LIGHT) and (4 < cost or not engine._can_pay_mana(player, cost, req_civs)):
            return (4, Civ.LIGHT)
    return (cost, req_civs)

def _enyasu_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    used_alt = bool(ctx.get('used_alt_cost'))
    if not used_alt or not owner.shields:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_ENYASU_SH', 'CARD', '邪天 エンヤス＝ゴルギーニ', '手札に加える自分のシールドを1つ選ぶ（S・トリガー不可）', candidates=list(owner.shields), allow_pass=False, ctx=ctx)
    engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
    return True

def _enyasu_sh_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == pc.candidates[idx].uid), None)
        if sh_idx is not None:
            engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
    engine._finish_effect_choice(pc)
    return True

def _enyasu_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.shield_left_global_turn != engine.state.global_turn:
        return True
    if source_stack is not None and source_stack in owner.battle_zone:
        source_stack.tapped = False
        setattr(source_stack, '_w06_indestructible_until_turn', owner.turn_count + 1)
        engine.state.event_log.append('  -> 邪天 エンヤス＝ゴルギーニ: アンタップ＆次の自ターン初めまで破壊されない')
    return True

def _enyasu_indestructible(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack:
        return False
    until = getattr(stack, '_w06_indestructible_until_turn', -1)
    if owner.turn_count < until:
        engine.state.event_log.append('  -> 邪天 エンヤス＝ゴルギーニ: 破壊されない耐性')
        return True
    return False
register_static_hook('dm26rp4_020', 'COST_MOD', _enyasu_cost_mod, workstream=WS)
register_trigger_handler('dm26rp4_020', 'ON_PLAY', _enyasu_on_play, workstream=WS)
register_trigger_handler('dm26rp4_020', 'ON_TURN_END', _enyasu_on_turn_end, workstream=WS)
register_replacement_hook('dm26rp4_020', 'ON_DESTROY', _enyasu_indestructible, workstream=WS)
register_choice_handler('W06_ENYASU_SH', _enyasu_sh_choice)
register_spec_override('dm26rp4_021', lambda cd, sp: patch_spec(sp, shield_trigger_plus=True, st_plus_actions=(EffectAction(trigger='ON_PLAY', op='TAP_OPP', target_all=True),), actions=()), workstream=WS)

def _shikigami_refresh_grave_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if mark_once_per_turn(engine, source_stack, owner.player_id, 'shikigami_grave_summon_refresh'):
        for c in owner.graveyard:
            if c.card_def.card_type == CardType.CREATURE:
                owner.temp_summonable_uids.add(c.uid)
    return True

def _shikigami_st_plus(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    for s in opp.battle_zone:
        if _is_creature_stack(engine, opp, s):
            engine._set_stack_tapped(opp, s, True)
    return True

def _shikigami_consume_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    played_sid = ctx.get('played_stack_id')
    played_st = owner.find_stack(played_sid) if played_sid is not None else None
    if played_st is not None and getattr(played_st, '_w06_from_zone', None) == 'GRAVE':
        for c in owner.graveyard:
            owner.temp_summonable_uids.discard(c.uid)
    return True

def _shikigami_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not any((s.top_card.card_def.card_id == 'dm26rp4_021' for s in owner.battle_zone)):
        for c in owner.graveyard:
            owner.temp_summonable_uids.discard(c.uid)
    return True
register_trigger_handler('dm26rp4_021', 'ON_PLAY', _shikigami_refresh_grave_summon, workstream=WS)
register_trigger_handler('dm26rp4_021', 'ON_TURN_START', _shikigami_refresh_grave_summon, workstream=WS)
register_trigger_handler('dm26rp4_021', 'ON_ALLY_PLAY', _shikigami_consume_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp4_021', 'ON_LEAVE', _shikigami_on_leave, workstream=WS)
register_trigger_handler('dm26rp4_021', 'ST_PLUS_RESOLVE', _shikigami_st_plus, workstream=WS)
register_spec_override('dm26rp4_022', lambda cd, sp: patch_spec(sp, shield_trigger_plus=True, blocker=True, st_plus_actions=(EffectAction(trigger='ON_PLAY', op='DISCARD_OPP', count=2, opp_chooses=True),), actions=()), workstream=WS)

def _brush_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    return True

def _brush_st_plus(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not opp.hand:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, opp.player_id, 'W06_BRUSH_OPP_DISC', 'CARD', '邪旋 ブラシ＝イッピツ', 'S・トリガー・プラス：捨てる自身の手札を1枚選ぶ（残り2枚）', candidates=list(opp.hand), allow_pass=False, ctx=ctx, meta={'remaining': min(2, len(opp.hand)), 'owner_id': owner.player_id})
    for _ in range(min(2, len(opp.hand))):
        _discard_card(engine, opp, opp.hand[0], by_opp_of=owner)
    return True

def _brush_opp_disc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[pc.meta.get('owner_id', opp.player_id)]
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, me, pc.candidates[idx], by_opp_of=actor)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.hand:
        _open_choice(engine, me.player_id, 'W06_BRUSH_OPP_DISC', 'CARD', '邪旋 ブラシ＝イッピツ', f'S・トリガー・プラス：捨てる自身の手札をもう1枚選ぶ（残り{rem}枚）', candidates=list(me.hand), allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem, 'owner_id': actor.player_id})
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_022', 'ON_PLAY', _brush_on_play, workstream=WS)
register_trigger_handler('dm26rp4_022', 'ST_PLUS_RESOLVE', _brush_st_plus, workstream=WS)
register_choice_handler('W06_BRUSH_OPP_DISC', _brush_opp_disc_choice)
register_spec_override('dm26rp4_023', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _naguriai_on_mill(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    milled_uids = ctx.get('milled_uids')
    if milled_uids is None and 'card_uid' in ctx:
        milled_uids = [ctx['card_uid']]
    if milled_uids is not None:
        cands = [c for c in owner.graveyard if c.uid in milled_uids]
    else:
        cands = owner.graveyard[-1:] if owner.graveyard else []
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_NAGU_RECOVER', 'CARD', '邪粋 ナグリアイ＝バイブス', '山札から墓地に置かれた中から手札に戻すカードを1枚選ぶ（スキップ可）', candidates=cands, allow_pass=True, ctx=ctx)
    chosen = cands[-1]
    owner.graveyard.remove(chosen)
    chosen.tapped = False
    owner.hand.append(chosen)
    return True

def _naguriai_recover_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
                chosen.tapped = False
                me.hand.append(chosen)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_023', 'ON_MILL', _naguriai_on_mill, workstream=WS)
register_choice_handler('W06_NAGU_RECOVER', _naguriai_recover_choice)
register_spec_override('dm26rp4_024', lambda cd, sp: patch_spec(sp, blocker=True, speed_attacker=True, actions=()), workstream=WS)
_register_mekraid_choice('W06_BARA_MEK8')

def _bara_all_battle_cands(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', exclude: tuple[int, int] | None=None) -> list[tuple[int, ElementStack]]:
    out: list[tuple[int, ElementStack]] = []
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s) and exclude != (owner.player_id, s.instance_id):
            out.append((owner.player_id, s))
    for s in _targetable_opp_creatures(engine, opp):
        if exclude != (opp.player_id, s.instance_id):
            out.append((opp.player_id, s))
    return out

def _bara_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands = _bara_all_battle_cands(engine, owner, opp)
    if len(cands) < 2:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_BARA_B1', 'STACK', '邪竜 バラ＝ボルシャック', 'バトルさせる1体目のクリーチャーを選ぶ（スキップ可）', candidates=[s.top_card for _, s in cands], target_instance_ids=[s.instance_id for _, s in cands], candidate_labels=[f"[{('自分' if pid == owner.player_id else '相手')}] {s.top_card.name}" for pid, s in cands], allow_pass=True, ctx=ctx, meta={'owners': [pid for pid, _ in cands]})
    own_crs = [s for pid, s in cands if pid == owner.player_id]
    opp_crs = [s for pid, s in cands if pid == opp.player_id]
    if own_crs and opp_crs:
        a = max(own_crs, key=lambda s: engine._stack_effective_power(owner, s))
        b = min(opp_crs, key=lambda s: engine._stack_effective_power(opp, s))
        engine._resolve_creature_battle(owner, a, opp, b)
    return True

def _bara_b1_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    owners = pc.meta.get('owners', [])
    if 0 <= idx < len(pc.target_instance_ids) and idx < len(owners):
        p1, id1 = (owners[idx], pc.target_instance_ids[idx])
        cands2 = _bara_all_battle_cands(engine, me, opp, exclude=(p1, id1))
        if cands2:
            _open_choice(engine, me.player_id, 'W06_BARA_B2', 'STACK', '邪竜 バラ＝ボルシャック', 'バトルさせる2体目のクリーチャーを選ぶ', candidates=[s.top_card for _, s in cands2], target_instance_ids=[s.instance_id for _, s in cands2], candidate_labels=[f"[{('自分' if pid == me.player_id else '相手')}] {s.top_card.name}" for pid, s in cands2], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'p1': p1, 'id1': id1, 'owners': [pid for pid, _ in cands2]})
            return True
    engine._finish_effect_choice(pc)
    return True

def _bara_b2_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    owners = pc.meta.get('owners', [])
    p1, id1 = (pc.meta.get('p1'), pc.meta.get('id1'))
    if p1 is not None and id1 is not None and (0 <= idx < len(pc.target_instance_ids)) and (idx < len(owners)):
        p2, id2 = (owners[idx], pc.target_instance_ids[idx])
        pl1, pl2 = (engine.state.players[p1], engine.state.players[p2])
        s1, s2 = (pl1.find_stack(id1), pl2.find_stack(id2))
        if s1 is not None and s2 is not None:
            engine._resolve_creature_battle(pl1, s1, pl2, s2)
    engine._finish_effect_choice(pc)
    return True

def _bara_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.elements_destroyed_this_turn < 2:
        return True
    return _run_mekraid(engine, owner, '邪竜 バラ＝ボルシャック', 8, ('アーマード', 'アビス'), ctx, 'W06_BARA_MEK8')
register_trigger_handler('dm26rp4_024', 'ON_PLAY', _bara_on_play, workstream=WS)
register_trigger_handler('dm26rp4_024', 'ON_TURN_END', _bara_on_turn_end, workstream=WS)
register_choice_handler('W06_BARA_B1', _bara_b1_choice)
register_choice_handler('W06_BARA_B2', _bara_b2_choice)
register_spec_override('dm26rp4_025', lambda cd, sp: patch_spec(sp, shield_trigger_plus=True, opp_must_attack=False, st_plus_actions=(), actions=()), workstream=WS)

def _flame_grace_st_plus(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    setattr(engine.state, '_w06_flame_grace_p_turn', engine.state.global_turn)
    setattr(engine.state, '_w06_flame_grace_p_owner', owner.player_id)
    engine.state.event_log.append('  -> 邪竜 フレイム＝グレイス(P-): このターン相手強制攻撃＆攻撃時アンタップ自壊')
    return True

def _flame_grace_on_opp_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if getattr(engine.state, '_w06_flame_grace_p_turn', -1) != engine.state.global_turn:
        return True
    if getattr(engine.state, '_w06_flame_grace_p_owner', -1) != owner.player_id:
        return True
    opp = _opp(engine, owner)
    untapped = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and (not s.tapped)]
    if not untapped:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, opp.player_id, 'W06_FG_OPP_SAC', 'STACK', '邪竜 フレイム＝グレイス', '攻撃時遅延誘発：破壊する自身のアンタップしているクリーチャーを1体選ぶ', candidates=[t.top_card for t in untapped], target_instance_ids=[t.instance_id for t in untapped], allow_pass=False, ctx=ctx)
    engine._destroy_stack(opp, untapped[0])
    return True

def _flame_grace_opp_sac_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._destroy_stack(me, t)
    engine._finish_effect_choice(pc)
    return True

def _flame_grace_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_FG_GRANT_SA', 'STACK', '邪竜 フレイム＝グレイス', 'SAと最初の攻撃終了時アンタップを与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
    t = cands[0]
    owner.sa_granted_ids.add(t.instance_id)
    t.attack_end_untap_global_turn = engine.state.global_turn
    return True

def _flame_grace_grant_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            me.sa_granted_ids.add(t.instance_id)
            t.attack_end_untap_global_turn = engine.state.global_turn
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_025', 'ST_PLUS_RESOLVE', _flame_grace_st_plus, workstream=WS)
register_trigger_handler('dm26rp4_025', 'ON_OPP_ATTACK', _flame_grace_on_opp_attack, workstream=WS)
register_trigger_handler('dm26rp4_025', 'ON_ATTACK', _flame_grace_on_attack, workstream=WS)
register_choice_handler('W06_FG_OPP_SAC', _flame_grace_opp_sac_choice)
register_choice_handler('W06_FG_GRANT_SA', _flame_grace_grant_choice)
register_spec_override('dm26rp4_026', lambda cd, sp: patch_spec(sp, shield_trigger_plus=True, opp_max_breakers=1, st_plus_actions=(EffectAction(trigger='ON_PLAY', op='CANT_ATTACK_OPP_TURN', count=3, up_to=True),), actions=()), workstream=WS)

def _sukuna_breakers_mod(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int | None:
    if owner.player_id != h_owner.player_id and base > 1:
        return 1
    return None

def _sukuna_st_plus(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_SUKUNA_LOCK', 'STACK', '邪打 スクナ＝クラブ', 'このターン自分を攻撃できなくする相手クリーチャーを選ぶ（残り3体・終了可）', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=True, pass_label='選択を終了する', ctx=ctx, meta={'remaining': 3, 'picked': []})
    for t in targets[:3]:
        t.cannot_attack_until_global_turn = max(t.cannot_attack_until_global_turn, engine.state.global_turn)
    return True

def _sukuna_lock_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if _is_pass(act):
        engine._finish_effect_choice(pc)
        return True
    idx = int(act.get('index', 0))
    picked = list(pc.meta.get('picked', []))
    rem = int(pc.meta.get('remaining', 1))
    if 0 <= idx < len(pc.target_instance_ids):
        tid = pc.target_instance_ids[idx]
        t = opp.find_stack(tid)
        if t is not None:
            t.cannot_attack_until_global_turn = max(t.cannot_attack_until_global_turn, engine.state.global_turn)
            picked.append(tid)
            rem -= 1
    if rem > 0:
        next_t = [t for t in _targetable_opp_creatures(engine, opp) if t.instance_id not in picked]
        if next_t:
            _open_choice(engine, me.player_id, 'W06_SUKUNA_LOCK', 'STACK', '邪打 スクナ＝クラブ', f'このターン自分を攻撃できなくする相手クリーチャーを選ぶ（残り{rem}体・終了可）', candidates=[t.top_card for t in next_t], target_instance_ids=[t.instance_id for t in next_t], allow_pass=True, pass_label='選択を終了する', ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem, 'picked': picked})
            return True
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp4_026', 'BREAKERS_MOD', _sukuna_breakers_mod, workstream=WS)
register_trigger_handler('dm26rp4_026', 'ST_PLUS_RESOLVE', _sukuna_st_plus, workstream=WS)
register_choice_handler('W06_SUKUNA_LOCK', _sukuna_lock_choice)
register_spec_override('dm26rp4_027', lambda cd, sp: patch_spec(sp, opp_mana_enters_tapped=True, opp_enters_tapped=False, opp_creature_enters_tapped=False, actions=()), workstream=WS)

def _namahage_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    tapped = [c for c in owner.mana_zone if c.tapped]
    if not tapped:
        return True
    if ctx.get('allow_interactive') and len(tapped) > 3:
        return _open_choice(engine, owner.player_id, 'W06_NAMA_UNTAP', 'CARD', '邪廻 ナマハゲ＝スラム', 'アンタップする自分のマナを1枚選ぶ（残り3枚）', candidates=tapped, allow_pass=False, ctx=ctx, meta={'remaining': 3})
    for c in tapped[:3]:
        c.tapped = False
    return True

def _namahage_untap_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        pc.candidates[idx].tapped = False
    rem = int(pc.meta.get('remaining', 1)) - 1
    tapped = [c for c in me.mana_zone if c.tapped]
    if rem > 0 and tapped:
        _open_choice(engine, me.player_id, 'W06_NAMA_UNTAP', 'CARD', '邪廻 ナマハゲ＝スラム', f'アンタップする自分のマナを1枚選ぶ（残り{rem}枚）', candidates=tapped, allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem})
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_027', 'ON_PLAY', _namahage_on_play, workstream=WS)
register_choice_handler('W06_NAMA_UNTAP', _namahage_untap_choice)
register_spec_override('dm26rp4_045', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _pikador_resolve_shield(engine: 'BattleEngine', owner: 'PlayerZoneState', sh_idx: int, ctx: dict[str, Any]) -> bool:
    sh = owner.shields[sh_idx]
    if sh.card_def.card_type == CardType.CREATURE and sh.card_def.cost <= 3:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W06_PIKA_PLAY', 'MODE', 'マタン＝ピカドール&ガ：ナテハ', f'見たシールド《{sh.name}》(コスト{sh.card_def.cost})を出しますか？（出さなければ手札へ・ST不可）', candidate_labels=[f'バトルゾーンに出す: {sh.name}', f'手札に加える（ST不可）: {sh.name}'], allow_pass=False, ctx=ctx, meta={'sh_uid': sh.uid})
        popped = engine._pop_shield_card(owner, sh_idx, to_hand=False, allow_st=False)
        if popped is not None:
            _deploy_from_zone(engine, owner, popped, from_zone='SHIELD', restore_zone='HAND')
        return True
    engine._pop_shield_card(owner, sh_idx, to_hand=True, allow_st=False)
    return True

def _pikador_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_PIKA_SHIELD', 'CARD', 'マタン＝ピカドール&ガ：ナテハ', '見る自分のシールドを1つ選ぶ', candidates=list(owner.shields), allow_pass=False, ctx=ctx)
    return _pikador_resolve_shield(engine, owner, 0, ctx)

def _pikador_shield_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == pc.candidates[idx].uid), None)
        if sh_idx is not None:
            opened = _pikador_resolve_shield(engine, me, sh_idx, {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
            if opened and engine.state.pending_choice is not None and (engine.state.pending_choice.effect_id == 'W06_PIKA_PLAY'):
                return True
    engine._finish_effect_choice(pc)
    return True

def _pikador_play_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    sh_uid = pc.meta.get('sh_uid')
    sh_idx = next((i for i, sc in enumerate(me.shields) if sc.uid == sh_uid), None)
    if sh_idx is not None:
        if int(act.get('index', 0)) == 0:
            popped = engine._pop_shield_card(me, sh_idx, to_hand=False, allow_st=False)
            if popped is not None:
                _deploy_from_zone(engine, me, popped, from_zone='SHIELD', restore_zone='HAND')
        else:
            engine._pop_shield_card(me, sh_idx, to_hand=True, allow_st=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_045', 'ON_PLAY', _pikador_on_play, workstream=WS)
register_choice_handler('W06_PIKA_SHIELD', _pikador_shield_choice)
register_choice_handler('W06_PIKA_PLAY', _pikador_play_choice)
register_spec_override('dm26rp4_046', lambda cd, sp: patch_spec(sp, once_per_turn_shield_to_grave_cost_minus=2, actions=()), workstream=WS)

def _gamma_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None or player.player_id != h_owner.player_id:
        return (cost, req_civs)
    if card.card_def.card_type != CardType.CREATURE or not player.shields:
        return (cost, req_civs)
    if player.gamma_discount_used_turn == engine.state.global_turn:
        return (cost, req_civs)
    if getattr(player, '_w06_gamma_opt_in_turn', -1) == engine.state.global_turn:
        min_floor = max(1, bin(int(req_civs)).count('1'))
        return (max(min_floor, cost - 2), req_civs)
    return (cost, req_civs)
register_static_hook('dm26rp4_046', 'COST_MOD', _gamma_cost_mod, workstream=WS)
register_spec_override('dm26rp4_047', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _senritsu_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: Any, cost: int, req_civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ]:
    if h_stack is None and card.card_def.card_id == 'dm26rp4_047':
        declined = getattr(engine, '_decline_opt_cost_ids', None) or ()
        if 'dm26rp4_047' in declined or 'SENRITSU_ALT' in declined:
            if getattr(card, '_w06_senritsu_alt_ready_turn', -1) == engine.state.global_turn:
                setattr(card, '_w06_senritsu_alt_ready_turn', -1)
            return (cost, req_civs)
        spells = [c for c in player.graveyard if _is_spell_or_twinpact_spell(c.card_def)[0]]
        if len(spells) >= 6:
            setattr(card, '_w06_senritsu_alt_ready_turn', engine.state.global_turn)
            return (0, Civ.NONE)
    return (cost, req_civs)

def _senritsu_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('is_free_play') or ctx.get('paid_mana') is False:
        return True
    declined = getattr(engine, '_decline_opt_cost_ids', None) or ()
    if 'dm26rp4_047' in declined or 'SENRITSU_ALT' in declined:
        return True
    if source_card is not None and getattr(source_card, '_w06_senritsu_alt_ready_turn', -1) == engine.state.global_turn:
        spells = [c for c in owner.graveyard if _is_spell_or_twinpact_spell(c.card_def)[0]]
        if len(spells) >= 6:
            setattr(source_card, '_w06_senritsu_alt_ready_turn', -1)
            if ctx.get('allow_interactive'):
                return _open_choice(engine, owner.player_id, 'W06_SENRITSU_PICK6', 'CARD', '邪楽 センリツ＝チューネ', '山札の下に置く墓地の呪文を1枚選ぶ（先に選んだカードほど上側・残り6枚）', candidates=spells, allow_pass=False, ctx=ctx, meta={'remaining': 6})
            for c in spells[:6]:
                owner.graveyard.remove(c)
                owner.deck.append(c)
    return True

def _senritsu_pick6_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        chosen = pc.candidates[idx]
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            me.deck.append(chosen)
    rem = int(pc.meta.get('remaining', 1)) - 1
    spells = [c for c in me.graveyard if _is_spell_or_twinpact_spell(c.card_def)[0]]
    if rem > 0 and spells:
        _open_choice(engine, me.player_id, 'W06_SENRITSU_PICK6', 'CARD', '邪楽 センリツ＝チューネ', f'山札の下に置く墓地の呪文を1枚選ぶ（残り{rem}枚）', candidates=spells, allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'remaining': rem})
        return True
    engine._finish_effect_choice(pc)
    return True

def _senritsu_on_cast_spell(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    caster_id = ctx.get('caster_id')
    if caster_id is not None and caster_id != owner.player_id:
        return True
    if not owner.deck:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_SENRITSU_DRAW', 'MODE', '邪楽 センリツ＝チューネ', '呪文を唱えたため、カードを1枚引きますか？', candidate_labels=['1枚引く', '引かない'], allow_pass=False, ctx=ctx)
    engine._draw(owner, 1)
    return True

def _senritsu_draw_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0 and me.deck:
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp4_047', 'COST_MOD', _senritsu_cost_mod, workstream=WS)
register_trigger_handler('dm26rp4_047', 'ON_PLAY', _senritsu_on_play, workstream=WS)
register_trigger_handler('dm26rp4_047', 'ON_CAST_SPELL', _senritsu_on_cast_spell, workstream=WS)
register_choice_handler('W06_SENRITSU_PICK6', _senritsu_pick6_choice)
register_choice_handler('W06_SENRITSU_DRAW', _senritsu_draw_choice)
register_spec_override('dm26rp4_048', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _ranran_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if opp.hand and ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_RANRAN_PEEP', 'CARD', 'マタン＝ランラン&ガ：ナテハ', '相手の手札を見て捨てさせるカードを1枚選ぶ（その後各プレイヤー1枚ドロー）', candidates=list(opp.hand), allow_pass=False, ctx=ctx)
    if opp.hand:
        target = max(opp.hand, key=lambda c: c.card_def.cost)
        _discard_card(engine, opp, target, by_opp_of=owner)
    engine._draw(owner, 1)
    engine._draw(opp, 1)
    return True

def _ranran_peep_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, opp, pc.candidates[idx], by_opp_of=me)
    engine._draw(me, 1)
    engine._draw(opp, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_048', 'ON_PLAY', _ranran_on_play, workstream=WS)
register_choice_handler('W06_RANRAN_PEEP', _ranran_peep_choice)
register_spec_override('dm26rp4_049', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _roast_on_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    cands: list[tuple[int, ElementStack]] = []
    for s in owner.battle_zone:
        if not s.is_sealed and (source_stack is None or s.instance_id != source_stack.instance_id):
            cands.append((owner.player_id, s))
    for s in _targetable_opp_elements(engine, opp):
        cands.append((opp.player_id, s))
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_ROAST_DEST', 'STACK', '邪竜 ロースト＝フォース', '破壊する他のエレメントを1つ選ぶ（自分のエレメントを破壊したらアンタップ）', candidates=[s.top_card for _, s in cands], target_instance_ids=[s.instance_id for _, s in cands], candidate_labels=[f"[{('自分' if pid == owner.player_id else '相手')}] {s.top_card.name}" for pid, s in cands], allow_pass=False, ctx=ctx, meta={'owners': [pid for pid, _ in cands], 'source_stack_id': source_stack.instance_id if source_stack else None})
    pid, tgt = cands[-1]
    pl = engine.state.players[pid]
    before_in_bz = tgt in pl.battle_zone
    engine._destroy_stack(pl, tgt)
    if pid == owner.player_id and before_in_bz and (tgt not in pl.battle_zone) and (source_stack is not None):
        source_stack.tapped = False
    return True

def _roast_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    owners = pc.meta.get('owners', [])
    if 0 <= idx < len(pc.target_instance_ids) and idx < len(owners):
        pid = owners[idx]
        pl = engine.state.players[pid]
        t = pl.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._destroy_stack(pl, t)
            if pid == me.player_id and t not in pl.battle_zone:
                src = me.find_stack(pc.meta.get('source_stack_id')) if pc.meta.get('source_stack_id') else None
                if src is not None:
                    src.tapped = False
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_049', 'ON_ATTACK', _roast_on_attack, workstream=WS)
register_choice_handler('W06_ROAST_DEST', _roast_dest_choice)
register_spec_override('dm26rp4_050', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=3, cant_attack=False, cant_attack_players=False, actions=()), workstream=WS)

def _marupia_can_attack(engine: 'BattleEngine', player: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if target is h_stack and engine.state.elements_destroyed_this_turn <= 0:
        return False
    return None
register_static_hook('dm26rp4_050', 'CAN_ATTACK', _marupia_can_attack, workstream=WS)
register_spec_override('dm26rp4_051', lambda cd, sp: patch_spec(sp, night_rush_cost=3, night_rush_civs=Civ.DARKNESS | Civ.NATURE, breakers=3, actions=()), workstream=WS)

def _gokusotsu_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    from_zone = ctx.get('from_zone') or (getattr(source_stack, '_w06_from_zone', None) if source_stack is not None else None)
    if from_zone != 'GRAVE':
        return True
    cands = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not cands:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_GOKU_MANA', 'STACK', '邪柔 ゴクソツ＝トモエ', 'マナゾーンに置く自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], allow_pass=False, ctx=ctx)
    others = [s for s in cands if source_stack is None or s.instance_id != source_stack.instance_id]
    target = min(others, key=lambda s: s.top_card.card_def.cost) if others else cands[0]
    _move_stack_to_zone(engine, owner, owner, target, 'MANA', 'ゴクソツ＝トモエ墓地出しデメリット', is_targeted=False)
    return True

def _gokusotsu_mana_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = me.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            _move_stack_to_zone(engine, me, me, t, 'MANA', 'ゴクソツ＝トモエ墓地出しデメリット', is_targeted=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_051', 'ON_PLAY', _gokusotsu_on_play, workstream=WS)
register_choice_handler('W06_GOKU_MANA', _gokusotsu_mana_choice)
register_spec_override('dm26rp4_052', lambda cd, sp: patch_spec(sp, mana_charge_from_grave=True, actions=()), workstream=WS)

def _suisen_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 1)
    return True

def _suisen_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.phase != 'MANA_CHARGE' or engine.state.turn_player != owner.player_id:
        return True
    if not owner.graveyard or not mark_once_per_turn(engine, source_stack, owner.player_id, 'suisen_mc'):
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_SUISEN_MC', 'CARD', 'マタン＝スイセン&ガ：ナテハ', '墓地からマナチャージするカードを1枚選ぶ（手札からチャージする場合はスキップ）', candidates=list(owner.graveyard), allow_pass=True, pass_label='手札からチャージする（スキップ）', ctx=ctx)
    return True

def _suisen_mc_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if not _is_pass(act):
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            chosen = pc.candidates[idx]
            if chosen in me.graveyard:
                me.graveyard.remove(chosen)
                engine._put_to_mana(me, chosen, force_tapped=False)
                if pc.return_phase == 'MANA_CHARGE':
                    pc.return_phase = 'MAIN'
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_052', 'ON_PLAY', _suisen_on_play, workstream=WS)
register_trigger_handler('dm26rp4_052', 'ON_DRAW', _suisen_turn_start, workstream=WS)
register_choice_handler('W06_SUISEN_MC', _suisen_mc_choice)
register_spec_override('dm26rp4_072', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _madison_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None:
        return True
    q: list[tuple[int, int, int]] = getattr(engine.state, '_w06_madison_eot_revives', None)
    if q is None:
        q = []
        setattr(engine.state, '_w06_madison_eot_revives', q)
    q.append((engine.state.global_turn, owner.player_id, source_card.uid))
    engine.state.event_log.append(f'  -> 邪句 マジソン＝コレクター: ターン終了時の墓地蘇生を予約')
    return True

def _madison_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    q: list[tuple[int, int, int]] = getattr(engine.state, '_w06_madison_eot_revives', [])
    remaining: list[tuple[int, int, int]] = []
    for gturn, pid, uid in q:
        if gturn == engine.state.global_turn and pid == owner.player_id:
            c = next((x for x in owner.graveyard if x.uid == uid), None)
            if c is not None:
                owner.graveyard.remove(c)
                _deploy_from_zone(engine, owner, c, from_zone='GRAVE', tapped=False)
        else:
            remaining.append((gturn, pid, uid))
    setattr(engine.state, '_w06_madison_eot_revives', remaining)
    return True
register_trigger_handler('dm26rp4_072', 'ON_DESTROY', _madison_on_destroy, workstream=WS)
register_trigger_handler('dm26rp4_072', 'ON_TURN_END', _madison_on_turn_end, workstream=WS)
register_trigger_handler('dm26rp4_072', 'ON_OPP_TURN_END', _madison_on_turn_end, workstream=WS)
register_spec_override('dm26rp4_074', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _atsuatsu_after_mill(engine: 'BattleEngine', owner: 'PlayerZoneState', ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    max_cost = len(owner.graveyard)
    targets = _targetable_opp_elements(engine, opp, max_cost=max_cost)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
        return _open_choice(engine, owner.player_id, 'W06_ATSU_DEST', 'STACK', '邪翔 アツアツ＝アーム', f'コスト{max_cost}以下の相手のエレメントを1つ選び破壊する', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
    best = max(targets, key=lambda s: s.top_card.card_def.cost)
    engine._destroy_stack(opp, best)
    return True

def _atsuatsu_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('allow_interactive') and owner.deck:
        return _open_choice(engine, owner.player_id, 'W06_ATSU_MILL', 'MODE', '邪翔 アツアツ＝アーム', '山札の上から2枚を墓地に置きますか？', candidate_labels=['2枚墓地に置く', '置かない'], allow_pass=False, ctx=ctx)
    _mill_cards(engine, owner, 2)
    return _atsuatsu_after_mill(engine, owner, ctx)

def _atsuatsu_mill_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act.get('index', 0)) == 0:
        _mill_cards(engine, me, 2)
    opened = _atsuatsu_after_mill(engine, me, {'allow_interactive': True, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
    if opened and engine.state.pending_choice is not None and (engine.state.pending_choice.effect_id == 'W06_ATSU_DEST'):
        return True
    engine._finish_effect_choice(pc)
    return True

def _atsuatsu_dest_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if 0 <= idx < len(pc.target_instance_ids):
        t = opp.find_stack(pc.target_instance_ids[idx])
        if t is not None:
            engine._destroy_stack(opp, t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_074', 'ON_PLAY', _atsuatsu_on_play, workstream=WS)
register_choice_handler('W06_ATSU_MILL', _atsuatsu_mill_choice)
register_choice_handler('W06_ATSU_DEST', _atsuatsu_dest_choice)
register_spec_override('dm26rp4_076', lambda cd, sp: patch_spec(sp, slayer=True, actions=()), workstream=WS)

def _hitodama_destroy_to_mana(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, h_stack: ElementStack) -> bool:
    if stack is not h_stack:
        return False
    if stack in owner.battle_zone:
        owner.battle_zone.remove(stack)
        for c in stack.all_cards():
            engine._put_to_mana(owner, c, force_tapped=False)
        engine.state.event_log.append('  -> 邪球 ヒトダマ＝コゾウ置換: 破壊のかわりにマナゾーンへ')
        return True
    return False
register_replacement_hook('dm26rp4_076', 'ON_DESTROY', _hitodama_destroy_to_mana, workstream=WS)
