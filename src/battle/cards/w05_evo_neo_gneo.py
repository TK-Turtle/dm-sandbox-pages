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
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD, CardType.CASTLE)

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
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'mode_opt_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    st.pending_choice = PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=list(candidate_labels or []), allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {}))
    st.phase = 'EFFECT_CHOICE'
    st.decision_player = decision_player_id
    return True

def _discard_card(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, *, by_opp_of: 'PlayerZoneState | None'=None) -> bool:
    if card not in player.hand:
        return False
    player.hand.remove(card)
    card.tapped = False
    player.graveyard.append(card)
    engine._on_cards_put_to_grave(player, [card])
    if by_opp_of is not None:
        engine._on_opp_cards_discarded(by_opp_of, player, [card])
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

def _put_stack_to_deck_top(engine: 'BattleEngine', actor: 'PlayerZoneState', target_owner: 'PlayerZoneState', target: ElementStack, reason: str, *, is_targeted: bool=True) -> None:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> 離れない耐性: {target.top_card.name}（{reason}無効）')
        return
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in reversed(moved):
            c.tapped = False
            target_owner.deck.insert(0, c)
        engine.state.event_log.append(f'  -> G-NEO耐性: {target.top_card.name} は場にとどまり下のカード{len(moved)}枚が山札の上へ（{reason}）')
        if moved and (not target.is_sealed) and engine._stack_has_dsl_trigger(target_owner, target, 'ON_UNDER_LEAVE'):
            engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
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

def _meteorburn_pay(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack | None, count: int=1) -> list[CardInstance]:
    if stack is None or len(stack.under_cards) < count:
        return []
    moved: list[CardInstance] = []
    for _ in range(count):
        c = stack.under_cards.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        moved.append(c)
    if moved:
        engine._on_cards_put_to_grave(owner, moved)
        if not stack.is_sealed and engine._stack_has_dsl_trigger(owner, stack, 'ON_UNDER_LEAVE'):
            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_UNDER_LEAVE', source_card=stack.top_card, source_stack_id=stack.instance_id, payload={'moved_uids': [c.uid for c in moved]})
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

def _newest_opp_creature(engine: 'BattleEngine', opp: 'PlayerZoneState') -> ElementStack | None:
    cands = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.entered_global_turn == engine.state.global_turn]
    if cands:
        return cands[-1]
    all_c = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
    return all_c[-1] if all_c else None

def _deploy_from_zone(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, from_zone: str='HAND', tapped: bool=False) -> ElementStack | None:
    if card.card_def.card_type == CardType.CREATURE and (not engine._can_player_play_creature(owner)):
        return None
    return engine._enter_battle_zone(owner, card, tapped=tapped, from_zone=from_zone, paid_mana=False)
register_spec_override('dm26rp3_s001', lambda cd, sp: patch_spec(sp, star_evolution=False, s_max_evolution=True, lose_replacement=True, world_breaker=True, breakers=5, actions=()), workstream=WS)

def _s001_on_lose(engine: 'BattleEngine', loser: 'PlayerZoneState', h_stack: ElementStack, by_creature_attack: bool=False) -> bool:
    if h_stack in loser.battle_zone:
        engine._destroy_stack(loser, h_stack)
        engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 《{h_stack.top_card.name}》を破壊して敗北を回避')
        return True
    same_in_hand = [c for c in loser.hand if c.card_def.card_id == 'dm26rp3_s001' or c.name == 'SUPREME-GUN・ザ・ジョニー']
    if same_in_hand:
        _discard_card(engine, loser, same_in_hand[0])
        engine.state.event_log.append(f'  -> S-MAX進化敗北置換(CR 815): 手札から《{same_in_hand[0].name}》を捨てて敗北を回避')
        return True
    return False

def _s001_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W05_S001_BOTTOM', 'STACK', 'SUPREME-GUN・ザ・ジョニー', '山札の下に置く相手のクリーチャーを1体選ぶ', candidates=[t.top_card for t in targets], target_instance_ids=[t.instance_id for t in targets], allow_pass=False, ctx=ctx)
        engine._remove_specific_opp_element(owner, opp, targets[0], 'deck_bottom', 'SUPREME-GUN・ザ・ジョニー')
    if owner.deck:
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
        engine._draw(me, 1)
    engine._finish_effect_choice(pc)
    return True

def _s001_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.entered_global_turn == engine.state.global_turn:
        opp = _opp(engine, owner)
        targets = _targetable_opp_creatures(engine, owner, opp)
        if targets:
            engine._notify_creature_targeted_by_opp(opp, targets[0])
            engine._destroy_stack(opp, targets[0])
    return True

def _s001_on_attack_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    while owner.shields:
        engine._pop_shield_card(owner, 0, to_hand=True, allow_st=True)
    return True
register_replacement_hook('dm26rp3_s001', 'ON_LOSE', _s001_on_lose, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_PLAY', _s001_on_play, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_BREAK', _s001_on_break, workstream=WS)
register_trigger_handler('dm26rp3_s001', 'ON_ATTACK_END', _s001_on_attack_end, workstream=WS)
register_choice_handler('W05_S001_BOTTOM', _s001_bottom_choice)
register_spec_override('dm26rp3_s002', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, breakers=2, j_big=1, mode_count=0, modes=(), actions=()), workstream=WS)

def _s002_j_big_1(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None) -> bool:
    others = [s for s in owner.battle_zone if s is not source_stack and (not s.is_sealed) and _is_jokers(s.top_card.card_def) and (s.top_card.card_id != 'dm26rp3_s002') and engine._stack_has_dsl_trigger(owner, s, 'ON_PLAY')]
    if not others:
        return False
    chosen = others[0]
    execute_triggered_effects(engine, owner.player_id, chosen.top_card.card_def, 'ON_PLAY', source_stack=chosen, source_card=chosen.top_card, allow_interactive=False)
    return True

def _s002_trigger(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    hand_jokers = [c for c in owner.hand if _is_jokers(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 5)]
    jbig_cands = [s for s in owner.battle_zone if s is not source_stack and (not s.is_sealed) and _is_jokers(s.top_card.card_def) and (s.top_card.card_id != 'dm26rp3_s002') and engine._stack_has_dsl_trigger(owner, s, 'ON_PLAY')]
    if ctx.get('allow_interactive'):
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
    if idx == 0:
        hand_jokers = [c for c in me.hand if _is_jokers(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 5)]
        if hand_jokers:
            pick = max(hand_jokers, key=lambda c: c.card_def.cost)
            me.hand.remove(pick)
            _deploy_from_zone(engine, me, pick, from_zone='HAND_FREE')
    else:
        _s002_j_big_1(engine, me, src)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s002', 'ON_PLAY', _s002_trigger, workstream=WS)
register_trigger_handler('dm26rp3_s002', 'ON_ATTACK', _s002_trigger, workstream=WS)
register_choice_handler('W05_S002_MODE', _s002_mode_choice)
register_spec_override('dm26rp2_s004', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _s004_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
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
register_trigger_handler('dm26rp2_s004', 'ON_DESTROY', _s004_on_leave, workstream=WS)

def _make_rev0_handler(civ: Civ):

    def _rev0(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if owner.shields or not owner.deck or source_card is None or (source_card not in owner.hand):
            return True
        top = owner.deck[0]
        cd = top.card_def
        if cd.card_type == CardType.CREATURE and bool(cd.civs & civ) and (not cd.is_pure_evolution()):
            owner.deck.pop(0)
            base_stack = engine._enter_battle_zone(owner, top, from_zone='DECK', paid_mana=False)
            if base_stack in owner.battle_zone and source_card in owner.hand:
                owner.hand.remove(source_card)
                engine._enter_battle_zone(owner, source_card, evo_target=base_stack, from_zone='HAND_FREE', paid_mana=False)
        return True
    return _rev0
register_spec_override('dm26rp2_s006', lambda cd, sp: patch_spec(sp, breakers=2, rev_zero_trigger=True, actions=()), workstream=WS)

def _dm26rp2_s006_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        engine._remove_specific_opp_element(owner, opp, targets[0], 'mana', '永遠の絆')
    return True
register_trigger_handler('dm26rp2_s006', 'ON_PLAY', _dm26rp2_s006_trig, workstream=WS)
register_trigger_handler('dm26rp2_s006', 'ON_ATTACK', _dm26rp2_s006_trig, workstream=WS)
register_trigger_handler('dm26rp2_s006', 'REV_ZERO_TRIGGER', _make_rev0_handler(Civ.NATURE), workstream=WS)
register_spec_override('dm26rp2_001', lambda cd, sp: patch_spec(sp, guard_strike=True, blocker=True, breakers=3, soul_shift=True, actions=()), workstream=WS)

def _q9_soul_shift_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if card.card_id == 'dm26rp2_001' and evo_target is not None:
        return max(1, cost - evo_target.top_card.card_def.cost)
    return cost

def _q9_lki_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack:
        _record_lki(engine, target)
    return False

def _q9_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        had_c9 = any((u.card_def.card_type == CardType.CREATURE and u.card_def.cost == 9 for u in source_stack.under_cards))
    else:
        had_c9 = bool(_get_lki(engine, source_card).get('had_cost9_creature_under', False))
    if not had_c9 or not owner.deck:
        return True
    looked = [owner.deck.pop(0) for _ in range(min(9, len(owner.deck)))]
    cands = [c for c in looked if c.card_def.card_type == CardType.CREATURE and c.card_def.cost == 9 and bool(c.card_def.civs & Civ.LIGHT)]
    if cands:
        pick = cands[0]
        looked.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='DECK')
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
    if ctx.get('allow_interactive'):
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
    if targets:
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
    cands = [c for c in owner.hand if _is_element_card(c.card_def) and c.card_def.cost <= hand_limit]
    if cands:
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.hand.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='HAND_FREE')
    return True
register_trigger_handler('dm26rp1_s003', 'ON_PLAY', _kiriko_on_play, workstream=WS)
register_spec_override('dm26rp1_048', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _starman_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if owner.hand:
        if ctx.get('allow_interactive'):
            return _open_choice(engine, owner.player_id, 'W05_STARMAN_SHIELD', 'CARD', '英王のM スターマン', 'シールド化する手札を1枚選んでもよい', candidates=list(owner.hand), allow_pass=True, ctx=ctx)
        _shieldize_hand_card(owner, owner.hand[-1], face_up=False)
    return True

def _starman_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act.get('index', 0))
        if 0 <= idx < len(pc.candidates):
            _shieldize_hand_card(me, pc.candidates[idx], face_up=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_048', 'ON_ATTACK', _starman_trig, workstream=WS)
register_trigger_handler('dm26rp1_048', 'ON_LEAVE', _starman_trig, workstream=WS)
register_trigger_handler('dm26rp1_048', 'ON_DESTROY', _starman_trig, workstream=WS)
register_choice_handler('W05_STARMAN_SHIELD', _starman_choice)
register_spec_override('dm26rp1_049', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _pegasus_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    top = owner.deck.pop(0)
    if top.card_def.card_type == CardType.CREATURE and top.card_def.cost <= 3 and engine._can_player_play_creature(owner):
        _deploy_from_zone(engine, owner, top, from_zone='DECK')
    else:
        top.tapped = False
        owner.deck.append(top)
    return True
register_trigger_handler('dm26rp1_049', 'ON_ATTACK', _pegasus_trig, workstream=WS)
register_trigger_handler('dm26rp1_049', 'ON_LEAVE', _pegasus_trig, workstream=WS)
register_trigger_handler('dm26rp1_049', 'ON_DESTROY', _pegasus_trig, workstream=WS)
register_spec_override('dm26rp1_050', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _naga_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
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
register_trigger_handler('dm26rp1_050', 'ON_DESTROY', _naga_trig, workstream=WS)
register_choice_handler('W05_NAGA_TARGET', _naga_target_choice)
register_choice_handler('W05_NAGA_DEST', _naga_dest_choice)
register_spec_override('dm26rp1_051', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _death_phoenix_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if owner.hand:
        _discard_card(engine, owner, owner.hand[-1])
    if opp.hand:
        _discard_card(engine, opp, opp.hand[-1], by_opp_of=owner)
    engine._draw(owner, 1)
    return True
register_trigger_handler('dm26rp1_051', 'ON_ATTACK', _death_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_051', 'ON_LEAVE', _death_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_051', 'ON_DESTROY', _death_phoenix_trig, workstream=WS)
register_spec_override('dm26rp1_052', lambda cd, sp: patch_spec(sp, breakers=3, actions=()), workstream=WS)

def _soul_phoenix_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_creatures = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    opp_creatures = _targetable_opp_creatures(engine, owner, opp)
    if my_creatures and opp_creatures:
        fighter = max(my_creatures, key=lambda s: engine._stack_effective_power(owner, s))
        victim = min(opp_creatures, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, fighter, opp, victim)
    return True
register_trigger_handler('dm26rp1_052', 'ON_ATTACK', _soul_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_052', 'ON_LEAVE', _soul_phoenix_trig, workstream=WS)
register_trigger_handler('dm26rp1_052', 'ON_DESTROY', _soul_phoenix_trig, workstream=WS)
register_spec_override('dm25rp4_or1', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _abyss_love_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        t = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, t)
        if t in opp.battle_zone:
            opp.battle_zone.remove(t)
            opp.cannot_leave_until.pop(t.instance_id, None)
            for c in t.all_cards():
                c.tapped = False
                opp.abyss_zone.append(c)
            engine.state.event_log.append(f'  -> 深淵送り: 《{t.top_card.name}》を深淵ゾーンへ')
    return True

def _abyss_love_repl_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack) -> bool:
    if target is h_stack and len(owner.deck) >= 5:
        _mill_cards(engine, owner, 5)
        engine.state.event_log.append('  -> アビスラブ=ジャシン帝置換: 山札上5枚を墓地に置き場にとどまる')
        return True
    return False
register_trigger_handler('dm25rp4_or1', 'ON_ATTACK', _abyss_love_attack, workstream=WS)
register_replacement_hook('dm25rp4_or1', 'ON_DESTROY', _abyss_love_repl_destroy, workstream=WS)
register_spec_override('dm25rp4_s02', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, breakers=3, unblockable=True, actions=()), workstream=WS)

def _daigagan_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    st = engine.state
    total_left = st.players[0].shields_broken_this_turn + st.players[1].shields_broken_this_turn
    shield_left_this_turn = st.shield_left_global_turn == st.global_turn or total_left >= 1
    if not shield_left_this_turn:
        return True
    engine._draw(owner, 1)
    if total_left >= 3:
        for _ in range(3):
            cands = [c for c in owner.hand if c.card_def.cost <= 6]
            if not cands:
                break
            pick = max(cands, key=lambda c: c.card_def.cost)
            owner.hand.remove(pick)
            _execute_free_card(engine, owner, pick, from_zone='HAND_FREE')
    return True
register_trigger_handler('dm25rp4_s02', 'ON_TURN_END', _daigagan_eot, workstream=WS)
register_trigger_handler('dm25rp4_s02', 'ON_OPP_TURN_END', _daigagan_eot, workstream=WS)
register_spec_override('dm25rp4_s06', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, grant_shield_st=True, actions=()), workstream=WS)

def _kakusei_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    if owner.shields:
        sh = engine._pop_shield_card(owner, len(owner.shields) - 1, to_hand=True, allow_st=True)
        if sh is not None and sh in owner.hand:
            cd = sh.card_def
            is_grant_st = cd.card_type == CardType.SPELL and cd.cost <= 9 or (cd.spell_side_text and cd.spell_side_cost is not None and (cd.spell_side_cost <= 9)) or (_is_knight(cd) and cd.cost <= 9)
            if is_grant_st and (not get_compiled_spec(cd).shield_trigger):
                owner.hand.remove(sh)
                use_spell = cd.card_type == CardType.CREATURE and (not (_is_knight(cd) and cd.cost <= 9))
                _execute_free_card(engine, owner, sh, from_zone='SHIELD', cast_spell_side=use_spell)
    return True
register_trigger_handler('dm25rp4_s06', 'ON_PLAY', _kakusei_trig, workstream=WS)
register_trigger_handler('dm25rp4_s06', 'ON_ATTACK', _kakusei_trig, workstream=WS)
register_spec_override('dm25rp4_s10', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, powered_breaker=True, power_bonus_per_under_card=2000, actions=()), workstream=WS)

def _elvlid_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = len(source_stack.under_cards) if source_stack is not None else 0
    if n <= 0 or not owner.deck:
        return True
    revealed = [owner.deck.pop(0) for _ in range(min(n, len(owner.deck)))]
    to_grave: list[CardInstance] = []
    for c in revealed:
        if _is_demon_command(c.card_def) and _is_element_card(c.card_def) and (c.card_def.cost <= 8):
            _deploy_from_zone(engine, owner, c, from_zone='DECK')
        else:
            c.tapped = False
            owner.graveyard.append(c)
            to_grave.append(c)
    if to_grave:
        engine._on_cards_put_to_grave(owner, to_grave)
    return True
register_trigger_handler('dm25rp4_s10', 'ON_ATTACK', _elvlid_attack, workstream=WS)
register_spec_override('dm25rp4_017', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _dokuras_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        _mill_cards(engine, owner, 3)
    return True

def _dokuras_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    cands = [c for c in owner.graveyard if c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
    if cands:
        pick = cands[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        source_stack.under_cards.append(pick)
    return True
register_trigger_handler('dm25rp4_017', 'ON_PLAY', _dokuras_play, workstream=WS)
register_trigger_handler('dm25rp4_017', 'ON_ATTACK', _dokuras_attack, workstream=WS)
register_spec_override('dm25rp4_022', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, power_mod_dynamic='', actions=()), workstream=WS)

def _zinrai_battle_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is not h_stack:
        return 0
    st = engine.state
    in_battle = st.pending_attacker_id == h_stack.instance_id or st.pending_attack_target_id == h_stack.instance_id or getattr(st, '_w05_in_battle_ids', set()).__contains__(h_stack.instance_id)
    return 2000 * h_stack.total_cards if in_battle else 0

def _zinrai_evo_battle(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    trig = ctx.get('trigger', 'ON_PLAY')
    if trig == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        setattr(engine.state, '_w05_in_battle_ids', {source_stack.instance_id, victim.instance_id})
        try:
            engine._resolve_creature_battle(owner, source_stack, opp, victim)
        finally:
            setattr(engine.state, '_w05_in_battle_ids', set())
    return True
register_static_hook('dm25rp4_022', 'POWER_MOD', _zinrai_battle_power, workstream=WS)
register_trigger_handler('dm25rp4_022', 'ON_PLAY', _zinrai_evo_battle, workstream=WS)
register_trigger_handler('dm25rp4_022', 'ON_EVOLVE', _zinrai_evo_battle, workstream=WS)
register_spec_override('dm25rp4_029', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, g_zero_cond='NON_CREATURE_2'), workstream=WS)

def _nibo_gzero_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if card.card_id == 'dm25rp4_029':
        non_creatures = player.spells_cast_this_turn + int(getattr(player, 'non_creatures_played_this_turn', 0))
        if non_creatures >= 2:
            return (0, Civ.NONE)
    return cost
register_static_hook('dm25rp4_029', 'COST_MOD', _nibo_gzero_cost, workstream=WS)
register_spec_override('dm25rp4_033', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, actions=()), workstream=WS)

def _aqua_knight_under_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    moved_uids = ctx.get('moved_uids') or []
    if moved_uids:
        for uid in moved_uids:
            found = next((c for c in owner.graveyard if c.uid == uid), None)
            if found is not None:
                owner.graveyard.remove(found)
                found.tapped = False
                owner.hand.append(found)
    elif owner.graveyard:
        c = owner.graveyard.pop()
        c.tapped = False
        owner.hand.append(c)
    return True
register_trigger_handler('dm25rp4_033', 'ON_UNDER_LEAVE', _aqua_knight_under_leave, workstream=WS)
register_spec_override('dm25rp4_034', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _madan_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = source_stack.total_cards if source_stack is not None else 1
    opp = _opp(engine, owner)
    for _ in range(n):
        targets = _targetable_opp_creatures(engine, owner, opp)
        if not targets:
            break
        engine._remove_specific_opp_element(owner, opp, targets[0], 'hand', '～魔弾の発射、準備よし～')
    return True
register_trigger_handler('dm25rp4_034', 'ON_PLAY', _madan_on_play, workstream=WS)
register_spec_override('dm25rp4_037', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _shinbary_evo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    opp_creatures = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s)]
    if opp_creatures:
        victim = min(opp_creatures, key=lambda s: engine._stack_effective_power(opp, s))
        engine._destroy_stack(opp, victim)
    return True
register_trigger_handler('dm25rp4_037', 'ON_PLAY', _shinbary_evo_trig, workstream=WS)
register_trigger_handler('dm25rp4_037', 'ON_EVOLVE', _shinbary_evo_trig, workstream=WS)
register_spec_override('dm25rp4_038', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _zojosso_untap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.is_evolution:
        return True
    if owner.hand:
        _discard_card(engine, owner, owner.hand[-1])
    return True
register_trigger_handler('dm25rp4_038', 'ON_UNTAP', _zojosso_untap, workstream=WS)
register_spec_override('dm25rp4_041', lambda cd, sp: patch_spec(sp, neo_evolution=True, speed_attacker=True, actions=()), workstream=WS)

def _dimensionake_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    cards = list(owner.hand)
    discarded = 0
    for c in cards:
        if _discard_card(engine, owner, c):
            discarded += 1
    if discarded > 0:
        engine._draw(owner, discarded + 1)
    return True
register_trigger_handler('dm25rp4_041', 'ON_PLAY', _dimensionake_on_play, workstream=WS)
register_spec_override('dm25rp4_045', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, evolve_any_civ=True), workstream=WS)
register_card_meta('dm25rp4_045', WS, 'G-NEO進化 + 自軍クリーチャー全文明進化元化')
register_spec_override('dm25rp4_049', lambda cd, sp: patch_spec(sp, neo_evolution=True, alt_summon_cost=2, actions=()), workstream=WS)

def _make_alt_cost_2_hook(card_id: str, required_civs: Civ):

    def _hook(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
        if card.card_id == card_id and player.mana_civs() & required_civs == required_civs:
            return (min(cost, 2), Civ.NONE)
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
        pick = cands[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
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
        _deploy_from_zone(engine, owner, source_card, from_zone='GRAVE', tapped=False)
    return True
register_replacement_hook('dm25rp4_064', 'ON_DESTROY', _gallop_lki_destroy, workstream=WS)
register_trigger_handler('dm25rp4_064', 'ON_DESTROY', _gallop_on_destroy, workstream=WS)
register_spec_override('dm25rp4_074', lambda cd, sp: patch_spec(sp, neo_evolution=True, mach_fighter=True, actions=()), workstream=WS)

def _kirin28_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    return 4000 if target is h_stack and h_stack.is_evolution else 0

def _kirin28_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack and h_stack.is_evolution:
        eff_pw = engine._stack_effective_power(owner, target)
        return max(base, 1 + max(0, eff_pw) // 6000)
    return base
register_static_hook('dm25rp4_074', 'POWER_MOD', _kirin28_power, workstream=WS)
register_static_hook('dm25rp4_074', 'BREAKERS_MOD', _kirin28_breakers, workstream=WS)
register_spec_override('dm25rp3_or1', lambda cd, sp: patch_spec(sp, neo_evolution=True, world_breaker=False, breakers=1, actions=()), workstream=WS)

def _arc_leave_immune(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    return target is h_stack and len(h_stack.under_cards) <= 6

def _arc_breakers(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, base: int, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack and h_stack.extra_breakers_until_turn == engine.state.global_turn:
        return max(base, h_stack.extra_breakers_value)
    return base

def _arc_tuck_top(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and owner.deck:
        c = owner.deck.pop(0)
        c.tapped = False
        source_stack.under_cards.append(c)
    return True

def _arc_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or len(source_stack.under_cards) < 7:
        return True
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
register_static_hook('dm25rp3_or1', 'BREAKERS_MOD', _arc_breakers, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_TURN_START', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_SELF_DISCARD', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_OPP_DISCARD', _arc_tuck_top, workstream=WS)
register_trigger_handler('dm25rp3_or1', 'ON_ATTACK', _arc_attack, workstream=WS)
register_spec_override('dm25rp3_s07', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, powered_breaker=True, unblockable=False, actions=()), workstream=WS)

def _drache_bande_buff(owner: 'PlayerZoneState', stack: ElementStack | None) -> None:
    if stack is not None:
        stack.power_mod_turn += 3000
        stack.granted_unblockable_until_turn = owner.turn_count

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
        zone, pick, use_sp = max(pool, key=lambda t: (t[1].card_def.spell_side_cost if t[2] else t[1].card_def.cost) or 0)
        if zone == 'HAND' and pick in owner.hand:
            owner.hand.remove(pick)
        elif zone == 'MANA' and pick in owner.mana_zone:
            owner.mana_zone.remove(pick)
            owner.face_down_mana_uids.discard(pick.uid)
        _execute_free_card(engine, owner, pick, from_zone=zone, cast_spell_side=use_sp)
        _drache_bande_buff(owner, source_stack)
    return True

def _drache_bande_on_non_creature(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _drache_bande_buff(owner, source_stack)
    return True
register_trigger_handler('dm25rp3_s07', 'ON_ATTACK', _drache_bande_attack, workstream=WS)
register_trigger_handler('dm25rp3_s07', 'ON_CAST_SPELL', _drache_bande_on_non_creature, workstream=WS)
register_spec_override('dm25rp3_004', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, draw_replacement='', actions=()), workstream=WS)

def _jazzy_geist_on_grave_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    setattr(engine.state, '_w05_grave_put_turn', engine.state.global_turn)
    return True

def _jazzy_geist_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    active = engine.state.players[engine.state.turn_player]
    grave_put_this_turn = getattr(engine.state, '_w05_grave_put_turn', -1) == engine.state.global_turn or engine.state.elements_destroyed_this_turn > 0 or bool(ctx.get('grave_put_this_turn'))
    if grave_put_this_turn and active.graveyard:
        engine._draw(owner, 1)
    return True

def _jazzy_geist_draw_repl(engine: 'BattleEngine', player: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    if len(player.deck) <= 3 and player.graveyard:
        pick = player.graveyard.pop()
        pick.tapped = False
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
        pick = owner.graveyard.pop()
        pick.tapped = False
        owner.hand.append(pick)
    return True

def _xenarch_grave_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'xenarch_grave_leave'):
        return True
    opp = _opp(engine, owner)
    opp_elements = [s for s in opp.battle_zone if not s.is_sealed]
    destroyed = False
    if opp_elements:
        target = opp_elements[0]
        before = len(opp.battle_zone)
        engine._destroy_stack(opp, target)
        destroyed = len(opp.battle_zone) < before
    if not destroyed and opp.shields:
        engine._pop_shield_card(opp, 0, to_hand=True, allow_st=True)
    return True
register_trigger_handler('dm25rp3_009', 'ON_PLAY', _xenarch_play, workstream=WS)
register_trigger_handler('dm25rp3_009', 'ON_GRAVE_LEAVE', _xenarch_grave_leave, workstream=WS)
register_spec_override('dm25rp3_022', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _jigoku_knight_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    before = len(owner.hand)
    engine._draw(owner, 3)
    if len(owner.hand) > before:
        for _ in range(min(2, len(owner.hand))):
            _discard_card(engine, owner, owner.hand[-1])
        _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp3_022', 'ON_PLAY', _jigoku_knight_play, workstream=WS)
register_spec_override('dm25rp2_s05', lambda cd, sp: patch_spec(sp, neo_evolution=True, mach_fighter=True, breakers=3, leave_replacement_dest='', actions=()), workstream=WS)

def _ryoma_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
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
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        for c in target.all_cards():
            engine._put_to_mana(owner, c)
        engine.state.event_log.append('  -> RYOMA-死合乱闘103置換: 墓地のかわりにマナゾーンへ')
        return True
    return False

def _ryoma_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if len(owner.mana_zone) >= 8 and source_card is not None and (source_card in owner.mana_zone):
        owner.mana_zone.remove(source_card)
        owner.face_down_mana_uids.discard(source_card.uid)
        _deploy_from_zone(engine, owner, source_card, from_zone='MANA')
    return True
register_trigger_handler('dm25rp2_s05', 'ON_PLAY', _ryoma_play, workstream=WS)
register_replacement_hook('dm25rp2_s05', 'ON_DESTROY', _ryoma_repl_destroy, workstream=WS)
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

def _perfe910_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    c = owner.deck.pop(0)
    engine._put_to_mana(owner, c)
    mana_creatures = [m for m in owner.mana_zone if m.card_def.card_type == CardType.CREATURE]
    if mana_creatures:
        pick = mana_creatures[-1]
        owner.mana_zone.remove(pick)
        owner.face_down_mana_uids.discard(pick.uid)
        pick.tapped = False
        if source_stack is not None and source_stack.total_cards < 3:
            source_stack.under_cards.append(pick)
        else:
            owner.hand.append(pick)
    return True
register_static_hook('dm25rp2_s08', 'LEAVE_IMMUNE', _perfe910_leave_immune, workstream=WS)
register_trigger_handler('dm25rp2_s08', 'ON_ATTACK', _perfe910_attack, workstream=WS)
register_spec_override('dm25rp2_s09', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, slayer=True, actions=()), workstream=WS)

def _katayoku_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        _mill_cards(engine, owner, 2)
    if source_stack is not None:
        grave_creatures = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
        if grave_creatures:
            pick = grave_creatures[-1]
            owner.graveyard.remove(pick)
            pick.tapped = False
            source_stack.under_cards.append(pick)
    return True
register_trigger_handler('dm25rp2_s09', 'ON_PLAY', _katayoku_play, workstream=WS)
register_spec_override('dm25rp2_s11', lambda cd, sp: patch_spec(sp, guard_strike=True, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _lucifer_tuck(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    if owner.mana_zone:
        mc = owner.mana_zone.pop()
        owner.face_down_mana_uids.discard(mc.uid)
        mc.tapped = False
        source_stack.under_cards.append(mc)
    if owner.graveyard:
        gc = owner.graveyard.pop()
        gc.tapped = False
        source_stack.under_cards.append(gc)
    return True

def _lucifer_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    moved = _meteorburn_pay(engine, owner, source_stack, count=3)
    if len(moved) == 3:
        setattr(owner, '_w05_lucifer_destroy_until_turn', owner.turn_count + 1)
    return True

def _lucifer_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    until = int(getattr(owner, '_w05_lucifer_destroy_until_turn', -1))
    if owner.turn_count < until:
        opp = _opp(engine, owner)
        newest = _newest_opp_creature(engine, opp)
        if newest is not None:
            engine._destroy_stack(opp, newest)
    return True
register_trigger_handler('dm25rp2_s11', 'ON_PLAY', _lucifer_tuck, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_TURN_START', _lucifer_tuck, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_ATTACK', _lucifer_attack, workstream=WS)
register_trigger_handler('dm25rp2_s11', 'ON_OPP_PLAY', _lucifer_opp_play, workstream=WS)
register_spec_override('dm25rp2_001', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, breakers=3, escape=True, actions=()), workstream=WS)

def _celeb_tap_opp(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    untapped = [s for s in _targetable_opp_creatures(engine, owner, opp) if not s.tapped]
    if untapped:
        engine._notify_creature_targeted_by_opp(opp, untapped[0])
        engine._set_stack_tapped(opp, untapped[0], True)
    return True

def _celeb_opp_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if mark_once_per_turn(engine, source_stack, owner.player_id, 'celeb_opp_tap'):
        _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp2_001', 'ON_PLAY', _celeb_tap_opp, workstream=WS)
register_trigger_handler('dm25rp2_001', 'ON_TAP', _celeb_tap_opp, workstream=WS)
register_trigger_handler('dm25rp2_001', 'ON_OPP_TAP', _celeb_opp_tap, workstream=WS)
register_spec_override('dm25rp2_002', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, actions=()), workstream=WS)

def _frozen_time_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _skip_rest_of_turn(engine)
    return True
register_trigger_handler('dm25rp2_002', 'ON_OPP_NON_SUMMON_PLAY', _frozen_time_non_summon, workstream=WS)
register_spec_override('dm25rp2_015', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _konpeki_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if _was_evolution(engine, source_stack, source_card):
        engine._draw(owner, 1)
        if owner.hand:
            _shieldize_hand_card(owner, owner.hand[-1], face_up=False)
        if owner.shields:
            engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
    return True
register_trigger_handler('dm25rp2_015', 'ON_PLAY', _konpeki_play, workstream=WS)
register_spec_override('dm25rp2_016', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _teresia_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not opp.hand:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        for c in list(opp.hand):
            _discard_card(engine, opp, c, by_opp_of=owner)
    return True

def _teresia_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if len(opp.hand) == 0 and source_card is not None and (source_card in owner.graveyard):
        owner.graveyard.remove(source_card)
        _deploy_from_zone(engine, owner, source_card, from_zone='GRAVE', tapped=False)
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

def _byaha_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets and source_stack in owner.battle_zone:
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, source_stack, opp, victim)
    if engine.state.turn_player != owner.player_id and (not source_stack.is_evolution) and (source_stack in owner.battle_zone):
        engine._destroy_stack(owner, source_stack)
    return True
register_trigger_handler('dm25rp2_018', 'ON_PLAY', _byaha_play, workstream=WS)
register_spec_override('dm25rp2_019', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _tokutsu_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if card.card_id == 'dm25rp2_019':
        other_hand = sum((1 for c in player.hand if c.uid != card.uid))
        return cost + other_hand
    return cost

def _tokutsu_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        engine._draw(owner, 1)
    return True
register_static_hook('dm25rp2_019', 'COST_MOD', _tokutsu_cost, workstream=WS)
register_trigger_handler('dm25rp2_019', 'ON_BREAK', _tokutsu_break, workstream=WS)
register_spec_override('dm25rp2_021', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _baruga_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(2):
        if not owner.deck:
            break
        engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=True)
    return True

def _baruga_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    mana_count = len(owner.mana_zone)
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost < mana_count]
    if not cands:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.mana_zone.remove(pick)
        owner.face_down_mana_uids.discard(pick.uid)
        _deploy_from_zone(engine, owner, pick, from_zone='MANA')
    return True
register_trigger_handler('dm25rp2_021', 'ON_PLAY', _baruga_play, workstream=WS)
register_trigger_handler('dm25rp2_021', 'ON_ATTACK', _baruga_attack, workstream=WS)
register_spec_override('dm25rp2_023', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _mujun_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _newest_opp_creature(engine, opp)
    if newest is not None:
        newest.cannot_attack_until_global_turn = max(newest.cannot_attack_until_global_turn, engine.state.global_turn)
    return True

def _mujun_targeted(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        t = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        t.power_mod_turn -= 3000
        _sba_zero_power(engine, opp)
    return True
register_trigger_handler('dm25rp2_023', 'ON_OPP_PLAY', _mujun_opp_play, workstream=WS)
register_trigger_handler('dm25rp2_023', 'ON_TARGETED', _mujun_targeted, workstream=WS)
register_spec_override('dm25rp2_025', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _benk1000_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    looked = [owner.deck.pop(0) for _ in range(min(3, len(owner.deck)))]
    if len(looked) >= 1:
        c0 = looked[0]
        c0.tapped = False
        owner.shields.append(c0)
    if len(looked) >= 2:
        engine._put_to_mana(owner, looked[1])
    if len(looked) >= 3 and source_stack is not None:
        c2 = looked[2]
        c2.tapped = False
        source_stack.under_cards.append(c2)
    return True
register_trigger_handler('dm25rp2_025', 'ON_PLAY', _benk1000_play, workstream=WS)
register_spec_override('dm25rp2_026', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, mode_count=0, modes=(), actions=()), workstream=WS)

def _danma_mode1(engine: 'BattleEngine', owner: 'PlayerZoneState') -> None:
    engine._draw(owner, 3)
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])

def _danma_mode2(engine: 'BattleEngine', owner: 'PlayerZoneState') -> None:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        minus = 1000 * len(owner.graveyard)
        t = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, t)
        t.power_mod_turn -= minus
        _sba_zero_power(engine, opp)

def _danma_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    is_evo = _was_evolution(engine, source_stack, source_card)
    if ctx.get('allow_interactive'):
        labels = ['3枚引き、手札を2枚捨てる', '相手1体のパワーを自分の墓地1枚につき-1000']
        if is_evo:
            labels.append('両方選ぶ（3引き2捨て → 墓地枚数×-1000）')
        return _open_choice(engine, owner.player_id, 'W05_DANMA_MODE', 'MODE', 'ダンマ＝ダンマダン', 'モードを選ぶ', candidate_labels=labels, allow_pass=False, ctx=ctx)
    if is_evo:
        _danma_mode1(engine, owner)
        _danma_mode2(engine, owner)
    else:
        opp = _opp(engine, owner)
        if _targetable_opp_creatures(engine, owner, opp) and owner.graveyard:
            _danma_mode2(engine, owner)
        else:
            _danma_mode1(engine, owner)
    return True

def _danma_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        _danma_mode1(engine, me)
    elif idx == 1:
        _danma_mode2(engine, me)
    else:
        _danma_mode1(engine, me)
        _danma_mode2(engine, me)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_026', 'ON_PLAY', _danma_play, workstream=WS)
register_choice_handler('W05_DANMA_MODE', _danma_mode_choice)
register_spec_override('dm25rp2_027', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _beruheru_baran_ally_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    grave_creatures = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if grave_creatures:
        pick = grave_creatures[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        source_stack.under_cards.append(pick)
    return True

def _beruheru_baran_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets or source_stack is None:
        return True
    if _meteorburn_pay(engine, owner, source_stack, count=1):
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, source_stack, opp, victim)
    return True
register_trigger_handler('dm25rp2_027', 'ON_ALLY_DESTROY', _beruheru_baran_ally_destroy, workstream=WS)
register_trigger_handler('dm25rp2_027', 'ON_ATTACK', _beruheru_baran_attack, workstream=WS)
register_spec_override('dm25rp2_034', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, cant_attack=True, cant_attack_players=True, power_mod_dynamic=''), workstream=WS)

def _fusa_block_power(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> int:
    if target is h_stack and h_stack.is_evolution:
        st = engine.state
        if st.pending_attack_target_id == h_stack.instance_id or getattr(st, '_w05_blocking_id', None) == h_stack.instance_id:
            return 10000
    return 0

def _fusa_on_block(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.is_evolution:
        setattr(engine.state, '_w05_blocking_id', source_stack.instance_id)
    return True
register_static_hook('dm25rp2_034', 'POWER_MOD', _fusa_block_power, workstream=WS)
register_trigger_handler('dm25rp2_034', 'ON_BLOCK', _fusa_on_block, workstream=WS)
register_spec_override('dm25rp2_037', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, blocker=True, actions=()), workstream=WS)

def _wish_recover_creature(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if cands:
        pick = cands[-1]
        owner.graveyard.remove(pick)
        pick.tapped = False
        owner.hand.append(pick)
    return True
register_trigger_handler('dm25rp2_037', 'ON_ATTACK', _wish_recover_creature, workstream=WS)
register_trigger_handler('dm25rp2_037', 'ON_BLOCK', _wish_recover_creature, workstream=WS)
register_spec_override('dm25rp2_038', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _uppus_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    return True
register_trigger_handler('dm25rp2_038', 'ON_PLAY', _uppus_play, workstream=WS)
register_trigger_handler('dm25rp2_038', 'ON_ATTACK', _wish_recover_creature, workstream=WS)
register_spec_override('dm25rp2_040', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _deathlios_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.hand:
        if _discard_card(engine, owner, owner.hand[-1]):
            engine._draw(owner, 2)
    return True
register_trigger_handler('dm25rp2_040', 'ON_ATTACK', _deathlios_attack, workstream=WS)
register_spec_override('dm25rp2_041', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _jackson_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if card.card_id == 'dm25rp2_041':
        opp = engine.state.players[1 - player.player_id]
        opp_cnt = sum((1 for s in opp.battle_zone if _is_creature_stack(engine, opp, s)))
        return max(1, cost - opp_cnt)
    return cost

def _jackson_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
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
    return max(base, 3) if target is h_stack and h_stack.total_cards >= 3 else base

def _bucket_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and (not source_stack.tapped):
        if ctx.get('allow_interactive'):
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
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if not targets:
        return True
    if ctx.get('allow_interactive'):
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

def _geruere_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])
    _mill_cards(engine, owner, 2)
    return True
register_trigger_handler('dm25rp2_051', 'ON_PLAY', _geruere_play, workstream=WS)
register_spec_override('dm25rp2_052', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _bone_amigo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.graveyard:
        pick = owner.graveyard.pop()
        engine._put_to_mana(owner, pick, force_tapped=True)
    return True
register_trigger_handler('dm25rp2_052', 'ON_PLAY', _bone_amigo_trig, workstream=WS)
register_trigger_handler('dm25rp2_052', 'ON_ALLY_DESTROY', _bone_amigo_trig, workstream=WS)
register_trigger_handler('dm25rp2_052', 'ON_DESTROY', _bone_amigo_trig, workstream=WS)
register_spec_override('dm25rp2_053', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _rakuenju_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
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
        if ctx.get('allow_interactive'):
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

def _awaki_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    if owner.deck:
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp2_058', 'ON_PLAY', _awaki_trig, workstream=WS)
register_trigger_handler('dm25rp2_058', 'ON_EVOLVE', _awaki_trig, workstream=WS)
register_spec_override('dm25rp2_063', lambda cd, sp: patch_spec(sp, neo_evolution=True, cant_attack=True, cant_attack_players=True, actions=()), workstream=WS)

def _euroseek_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    if owner.deck:
        _mill_cards(engine, owner, 2)
    return True
register_trigger_handler('dm25rp2_063', 'ON_PLAY', _euroseek_trig, workstream=WS)
register_trigger_handler('dm25rp2_063', 'ON_EVOLVE', _euroseek_trig, workstream=WS)
register_spec_override('dm25rp2_068', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_zero_cond='FIRE_CREATURES_2'), workstream=WS)

def _yaminostrike_gzero(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if card.card_id == 'dm25rp2_068':
        fire_cnt = sum((1 for s in player.battle_zone if _is_creature_stack(engine, player, s) and bool(s.top_card.card_def.civs & Civ.FIRE)))
        if fire_cnt >= 2:
            return (0, Civ.NONE)
    return cost
register_static_hook('dm25rp2_068', 'COST_MOD', _yaminostrike_gzero, workstream=WS)
register_spec_override('dm25rp2_069', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _deathproof_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    blockers = _targetable_opp_creatures(engine, owner, opp, blocker_only=True)
    if blockers:
        engine._notify_creature_targeted_by_opp(opp, blockers[0])
        engine._destroy_stack(opp, blockers[0])
    return True
register_trigger_handler('dm25rp2_069', 'ON_PLAY', _deathproof_trig, workstream=WS)
register_trigger_handler('dm25rp2_069', 'ON_EVOLVE', _deathproof_trig, workstream=WS)
register_spec_override('dm25rp2_073', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, can_attack_untapped=False, actions=()), workstream=WS)

def _bazaga42_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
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

def _shiko_jashin_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    for _ in range(min(2, len(owner.hand))):
        _discard_card(engine, owner, owner.hand[-1])
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and _is_abyss(c.card_def) and (c.card_def.cost <= 4)]
    if cands:
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.graveyard.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='GRAVE')
    return True

def _shiko_jashin_tap(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack.tapped:
        if mark_once_per_turn(engine, source_stack, owner.player_id, 'shiko_jashin_untap'):
            engine._set_stack_tapped(owner, source_stack, False)
    return True
register_trigger_handler('dm25rp1_or1', 'ON_PLAY', _shiko_jashin_play, workstream=WS)
register_trigger_handler('dm25rp1_or1', 'ON_TAP', _shiko_jashin_tap, workstream=WS)
register_spec_override('dm25rp1_s03', lambda cd, sp: patch_spec(sp, neo_evolution=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _mardan_dairou_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if _was_evolution(engine, source_stack, source_card):
        for s in list(opp.battle_zone):
            if _is_creature_stack(engine, opp, s) and (not s.is_evolution):
                engine._remove_specific_opp_element(owner, opp, s, 'deck_bottom', '大崩壊炉 マーダン=ダイロウ', is_targeted=False)
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s) and (not s.is_evolution):
            engine._destroy_stack(opp, s)
    return True
register_trigger_handler('dm25rp1_s03', 'ON_PLAY', _mardan_dairou_play, workstream=WS)
register_spec_override('dm25rp1_s10', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, unblockable=False, actions=()), workstream=WS)

def _jazzy_blood_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        _mill_cards(engine, owner, 3)
    grave_creatures = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not grave_creatures:
        return True
    pick = max(grave_creatures, key=lambda c: c.card_def.cost)
    owner.graveyard.remove(pick)
    pick.tapped = False
    owner.hand.append(pick)
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp, max_cost=pick.card_def.cost)
    if targets:
        victim = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._destroy_stack(opp, victim)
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
    for _ in range(min(abyss_cnt, len(opp.hand))):
        _discard_card(engine, opp, opp.hand[-1], by_opp_of=owner)
    return True

def _fountain_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5]
    if cands:
        pick = max(cands, key=lambda c: c.card_def.cost)
        owner.graveyard.remove(pick)
        _deploy_from_zone(engine, owner, pick, from_zone='GRAVE')
    return True
register_trigger_handler('dm25rp1_005', 'ON_ATTACK', _fountain_attack, workstream=WS)
register_trigger_handler('dm25rp1_005', 'ON_DESTROY', _fountain_destroy, workstream=WS)
register_spec_override('dm25rp1_007', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, breakers=2, actions=()), workstream=WS)

def _flarespawn_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    discarded_cost: int | None = None
    if owner.hand:
        pick = max(owner.hand, key=lambda c: c.card_def.cost)
        discarded_cost = pick.card_def.cost
        _discard_card(engine, owner, pick)
    revealed = [owner.deck.pop(0) for _ in range(min(2, len(owner.deck)))]
    if not revealed:
        return True
    all_creatures = all((c.card_def.card_type == CardType.CREATURE for c in revealed))
    total_cost = sum((c.card_def.cost for c in revealed))
    if discarded_cost is not None and all_creatures and (total_cost <= discarded_cost):
        for c in revealed:
            _deploy_from_zone(engine, owner, c, from_zone='DECK')
    else:
        for c in revealed:
            c.tapped = False
            owner.hand.append(c)
    return True
register_trigger_handler('dm25rp1_007', 'ON_PLAY', _flarespawn_play, workstream=WS)
register_spec_override('dm25rp1_009', lambda cd, sp: patch_spec(sp, neo_evolution=True, neo_cost_minus=2, mach_fighter=True, breakers=2, battle_redirect_self=True), workstream=WS)

def _kenji999_cost(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if card.card_id == 'dm25rp1_009' and evo_target is not None:
        return max(1, cost - 2)
    return cost
register_static_hook('dm25rp1_009', 'COST_MOD', _kenji999_cost, workstream=WS)
register_spec_override('dm25rp1_012', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, breakers=2, actions=()), workstream=WS)

def _doran_jr_eot(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for s in owner.battle_zone:
        if _is_creature_stack(engine, owner, s) and s.is_evolution and s.tapped:
            engine._set_stack_tapped(owner, s, False)
    return True

def _doran_jr_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _newest_opp_creature(engine, opp)
    if newest is not None:
        engine._remove_specific_opp_element(owner, opp, newest, 'deck_bottom', 'ドラン・ゴルギーニ Jr.', is_targeted=False)
    return True
register_trigger_handler('dm25rp1_012', 'ON_TURN_END', _doran_jr_eot, workstream=WS)
register_trigger_handler('dm25rp1_012', 'ON_OPP_TURN_END', _doran_jr_eot, workstream=WS)
register_trigger_handler('dm25rp1_012', 'ON_OPP_NON_SUMMON_PLAY', _doran_jr_non_summon, workstream=WS)
register_spec_override('dm25rp1_014', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, actions=()), workstream=WS)

def _jodohodai_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    for _ in range(2):
        targets = _targetable_opp_creatures(engine, owner, opp)
        if not targets:
            break
        engine._remove_specific_opp_element(owner, opp, targets[0], 'hand', '～蒸動砲台～')
    return True

def _jodohodai_opp_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp1_014', 'ON_PLAY', _jodohodai_play, workstream=WS)
register_trigger_handler('dm25rp1_014', 'ON_OPP_PLAY', _jodohodai_opp_play, workstream=WS)
register_spec_override('dm25rp1_016', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, breakers=2, opp_enters_tapped=False, opp_smaller_creature_enters_tapped=True, actions=()), workstream=WS)

def _totlot_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    my_pw = engine._stack_effective_power(owner, source_stack) if source_stack is not None else source_card.card_def.power if source_card else 7000
    targets = _targetable_opp_creatures(engine, owner, opp, less_than_power=my_pw)
    if targets:
        victim = max(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._destroy_stack(opp, victim)
    return True
register_trigger_handler('dm25rp1_016', 'ON_PLAY', _totlot_play, workstream=WS)
register_spec_override('dm25rp1_019', lambda cd, sp: patch_spec(sp, guard_strike=True, neo_evolution=True, g_neo=True, actions=()), workstream=WS)

def _skultet_non_summon(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    newest = _newest_opp_creature(engine, opp)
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
    if ctx.get('allow_interactive'):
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

def _meihaiku_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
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

def _shoei_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    _add_shield_from_deck(engine, owner, 1, face_up=False)
    return True
register_trigger_handler('dm25rp1_029', 'ON_PLAY', _shoei_trig, workstream=WS)
register_trigger_handler('dm25rp1_029', 'ON_EVOLVE', _shoei_trig, workstream=WS)
register_spec_override('dm25rp1_032', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _fumaninpo_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, owner, opp)
    if targets:
        engine._remove_specific_opp_element(owner, opp, targets[0], 'hand', '～封魔忍法伝～')
    return True
register_trigger_handler('dm25rp1_032', 'ON_PLAY', _fumaninpo_trig, workstream=WS)
register_trigger_handler('dm25rp1_032', 'ON_EVOLVE', _fumaninpo_trig, workstream=WS)
register_spec_override('dm25rp1_036', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _richiemore_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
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
    if blockers:
        engine._notify_creature_targeted_by_opp(opp, blockers[0])
        engine._destroy_stack(opp, blockers[0])
    return True
register_trigger_handler('dm25rp1_040', 'ON_PLAY', _jumazole_play, workstream=WS)
register_spec_override('dm25rp1_043', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _battan_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    if owner.deck:
        engine._put_to_mana(owner, owner.deck.pop(0))
    return True
register_trigger_handler('dm25rp1_043', 'ON_PLAY', _battan_trig, workstream=WS)
register_trigger_handler('dm25rp1_043', 'ON_EVOLVE', _battan_trig, workstream=WS)
register_spec_override('dm25rp1_068', lambda cd, sp: patch_spec(sp, shield_trigger=True, neo_evolution=True, actions=()), workstream=WS)

def _kokko_sou_trig(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger', 'ON_PLAY') == 'ON_PLAY' and (not _was_evolution(engine, source_stack, source_card)):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_elements(engine, opp, max_cost=3)
    if targets:
        engine._notify_creature_targeted_by_opp(opp, targets[0])
        engine._destroy_stack(opp, targets[0])
    return True
register_trigger_handler('dm25rp1_068', 'ON_PLAY', _kokko_sou_trig, workstream=WS)
register_trigger_handler('dm25rp1_068', 'ON_EVOLVE', _kokko_sou_trig, workstream=WS)
register_spec_override('dm25rp1_069', lambda cd, sp: patch_spec(sp, neo_evolution=True, actions=()), workstream=WS)

def _doublesword_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    dragons = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and _is_dragon(s.top_card.card_def)]
    opp_cands = _targetable_opp_creatures(engine, owner, opp)
    if dragons and opp_cands:
        fighter = max(dragons, key=lambda s: engine._stack_effective_power(owner, s))
        victim = min(opp_cands, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, fighter, opp, victim)
    return True
register_trigger_handler('dm25rp1_069', 'ON_PLAY', _doublesword_play, workstream=WS)
register_spec_override('dm25rp1_074', lambda cd, sp: patch_spec(sp, neo_evolution=True, breakers=2, actions=()), workstream=WS)

def _sandar33_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    if engine.state.pending_attack_target_id is not None:
        return True
    if engine._stack_effective_power(owner, source_stack) >= 6000 and owner.deck:
        engine._draw(owner, 1)
    return True
register_trigger_handler('dm25rp1_074', 'ON_ATTACK', _sandar33_attack, workstream=WS)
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
    if targets:
        victim = min(targets, key=lambda s: engine._stack_effective_power(opp, s))
        engine._notify_creature_targeted_by_opp(opp, victim)
        engine._resolve_creature_battle(owner, source_stack, opp, victim)
    return True

def _bolshack_dm1_battle_win(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    my_pw = engine._stack_effective_power(owner, source_stack) if source_stack is not None else 6000
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and bool(c.card_def.civs & Civ.FIRE) and (c.card_def.power <= my_pw)]
    if cands:
        pick = max(cands, key=lambda c: c.card_def.power)
        owner.mana_zone.remove(pick)
        owner.face_down_mana_uids.discard(pick.uid)
        _deploy_from_zone(engine, owner, pick, from_zone='MANA')
    return True
register_static_hook('dm25rp1_dm1', 'POWER_MOD', _bolshack_dm1_power, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_PLAY', _bolshack_dm1_battle, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_ATTACK', _bolshack_dm1_battle, workstream=WS)
register_trigger_handler('dm25rp1_dm1', 'ON_BATTLE_WIN', _bolshack_dm1_battle_win, workstream=WS)
register_spec_override('promoy24_001', lambda cd, sp: patch_spec(sp, neo_evolution=True, g_neo=True, blocker=True, mode_count=0, modes=(), actions=()), workstream=WS)

def _great_jashin_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if ctx.get('allow_interactive'):
        labels = ['カードを2枚引く', '相手のシールドを1つブレイクする', '自分のシールドを1つブレイクする']
        return _open_choice(engine, owner.player_id, 'W05_GREAT_JASHIN_MODE', 'MODE', '淵魂 グレート＝ジャシン帝', 'モードを1つ選ぶ', candidate_labels=labels, allow_pass=False, ctx=ctx)
    if opp.shields:
        engine._pop_shield_card(opp, 0, to_hand=True, allow_st=True)
    else:
        engine._draw(owner, 2)
    return True

def _great_jashin_mode_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act.get('index', 0))
    if idx == 0:
        engine._draw(me, 2)
    elif idx == 1:
        if opp.shields:
            engine._pop_shield_card(opp, 0, to_hand=True, allow_st=True)
    elif me.shields:
        engine._pop_shield_card(me, 0, to_hand=True, allow_st=True)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_001', 'ON_PLAY', _great_jashin_play, workstream=WS)
register_choice_handler('W05_GREAT_JASHIN_MODE', _great_jashin_mode_choice)
