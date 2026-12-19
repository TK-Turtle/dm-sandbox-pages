from __future__ import annotations
import random
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice
from src.battle.cards.registry import dispatch_trigger_handler, get_trigger_handler, mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import _execute_free_card, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack, civ_count
from src.engine.state import MAX_BZ_SLOTS
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W08_creatures_darkness'
_ELEMENT_TYPES = (CardType.CREATURE, CardType.TAMASEED, CardType.CROSS_GEAR, CardType.FIELD)

def _opp(engine: 'BattleEngine', owner: 'PlayerZoneState') -> 'PlayerZoneState':
    return engine.state.players[1 - owner.player_id]

def _det_rng(engine: 'BattleEngine') -> random.Random:
    rng = getattr(engine, '_w08_rng', None)
    if rng is None:
        rng = random.Random(int(getattr(engine.state, 'seed', 0)) ^ 22280)
        setattr(engine, '_w08_rng', rng)
    return rng

def _is_creature_stack(engine: 'BattleEngine', owner: 'PlayerZoneState', s: ElementStack) -> bool:
    return not s.is_sealed and engine._is_stack_creature(owner, s)

def _is_race(cd: CardDef, token: str) -> bool:
    return any((token in r for r in cd.races))

def _is_abyss(cd: CardDef) -> bool:
    return _is_race(cd, 'アビス')

def _is_jokers(cd: CardDef) -> bool:
    return _is_race(cd, 'ジョーカーズ')

def _is_element_card(cd: CardDef) -> bool:
    return cd.card_type in _ELEMENT_TYPES

def _is_neo_or_evo_stack(s: ElementStack) -> bool:
    cd = s.top_card.card_def
    if s.is_evolution or cd.is_neo_creature():
        return True
    sp = get_compiled_spec(cd)
    return bool(sp.neo_evolution or sp.g_neo or sp.star_evolution or sp.s_max_evolution)

def _mana_armed(owner: 'PlayerZoneState', civ: Civ, threshold: int) -> bool:
    cnt = sum((1 for mc in owner.mana_zone if mc.uid not in owner.face_down_mana_uids and bool(mc.card_def.civs & civ)))
    return cnt >= threshold

def _targetable_opp_creatures(engine: 'BattleEngine', opp: 'PlayerZoneState', *, untapped_only: bool=False, max_cost: int | None=None, less_than_cost: int | None=None) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if not _is_creature_stack(engine, opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if untapped_only and s.tapped:
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if less_than_cost is not None and s.top_card.card_def.cost >= less_than_cost:
            continue
        out.append(s)
    return out

def _open_choice(engine: 'BattleEngine', decision_player_id: int, effect_id: str, choice_kind: str, source_card_name: str, prompt: str, *, candidates: list[CardInstance] | None=None, target_instance_ids: list[int | None] | None=None, candidate_labels: list[str] | None=None, allow_pass: bool=False, pass_label: str='選ばない（スキップ）', ctx: dict[str, Any] | None=None, pool: list[CardInstance] | None=None, meta: dict[str, Any] | None=None) -> bool:
    st = engine.state
    c = ctx or {}
    ret_phase = c.get('return_phase')
    if not ret_phase or ret_phase in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
        if st.pending_choice is not None and st.pending_choice.return_phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            ret_phase = st.pending_choice.return_phase
        elif getattr(st, 'return_phase', None) and st.return_phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            ret_phase = st.return_phase
        elif st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
            ret_phase = st.phase
        else:
            ret_phase = 'MAIN'
    ret_dp = c.get('return_decision_player')
    if ret_dp is None:
        if st.pending_choice is not None and st.pending_choice.return_decision_player is not None:
            ret_dp = st.pending_choice.return_decision_player
        else:
            ret_dp = st.decision_player
    cand_list = list(candidates or [])
    labels_list = list(candidate_labels or [])
    if not cand_list and labels_list:
        cand_list = [CardInstance(uid=-(idx + 1), card_def=CardDef(card_id=f'w08_mode_opt_{idx}', numeric_id=idx + 1, name=lbl, cost=0, civs=Civ.NONE, card_type=CardType.SPELL)) for idx, lbl in enumerate(labels_list)]
    engine._open_effect_choice(PendingChoice(effect_id=effect_id, choice_kind=choice_kind, owner_id=decision_player_id, source_card_name=source_card_name, prompt=prompt, candidates=cand_list, target_instance_ids=list(target_instance_ids or []), candidate_labels=labels_list, allow_pass=allow_pass, pass_label=pass_label, return_phase=ret_phase, return_decision_player=ret_dp, pool=list(pool or []), meta=dict(meta or {})))
    return True

def _enqueue_self_discarded_card_triggers(engine: 'BattleEngine', player: 'PlayerZoneState', cards: list[CardInstance]) -> None:
    for c in cards:
        if get_trigger_handler(c.card_id, 'ON_SELF_DISCARD') is not None:
            engine._enqueue_trigger(owner_id=player.player_id, trigger_type='ON_SELF_DISCARD', source_card=c, source_stack_id=None, payload={'card_uids': [c.uid], 'discarded_card': c, 'discarded_owner_id': player.player_id})

def _discard_card(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, *, by_opp_of: 'PlayerZoneState | None'=None) -> bool:
    if card not in player.hand:
        return False
    player.hand.remove(card)
    card.tapped = False
    player.graveyard.append(card)
    engine._on_cards_put_to_grave(player, [card])
    if by_opp_of is not None:
        engine._on_opp_cards_discarded(by_opp_of, player, [card])
        for s in list(by_opp_of.battle_zone):
            if s.is_sealed or not s.is_creature:
                continue
            if s.top_card.card_id == 'dm26rp4_s004' and card.card_def.card_type != CardType.SPELL:
                engine._enqueue_trigger(owner_id=by_opp_of.player_id, trigger_type='ON_OPP_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload={'discarded_uid': card.uid})
    else:
        engine._on_self_cards_discarded(player, [card])
    _enqueue_self_discarded_card_triggers(engine, player, [card])
    return True

def _random_discard(engine: 'BattleEngine', target_player: 'PlayerZoneState', count: int, *, by_opp_of: 'PlayerZoneState | None'=None) -> list[CardInstance]:
    discarded: list[CardInstance] = []
    rng = _det_rng(engine)
    for _ in range(max(0, count)):
        if not target_player.hand:
            break
        idx = rng.randrange(len(target_player.hand))
        card = target_player.hand[idx]
        if _discard_card(engine, target_player, card, by_opp_of=by_opp_of):
            discarded.append(card)
    return discarded

def _notify_milled_cards(engine: 'BattleEngine', player: 'PlayerZoneState', cards: list[CardInstance]) -> None:
    for c in cards:
        engine._on_card_milled(player, c)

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
        _notify_milled_cards(engine, player, milled)
    return milled

def _set_power_to_zero_this_turn(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, reason: str='') -> None:
    setattr(stack, 'power_set_zero_until_turn', engine.state.global_turn)
    cur_pw = engine._stack_effective_power(owner, stack)
    if cur_pw > 0:
        stack.power_mod_turn -= cur_pw
    elif cur_pw < 0:
        stack.power_mod_turn += -cur_pw
    if reason:
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》のパワーを0にする')
    engine._check_state_based_actions()

def _apply_power_minus(engine: 'BattleEngine', owner: 'PlayerZoneState', stack: ElementStack, amount: int, reason: str='') -> None:
    stack.power_mod_turn -= amount
    if reason:
        engine.state.event_log.append(f'  -> {reason}: 《{stack.top_card.name}》のパワーを-{amount}')
    engine._check_state_based_actions()

def _remove_from_grave(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance) -> bool:
    if card not in owner.graveyard:
        return False
    owner.graveyard.remove(card)
    engine._on_cards_left_grave(owner, [card])
    return True

def _put_from_grave_to_bz(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, *, tapped: bool=False, sealed: bool=False, attack_player_this_turn: bool=False, deck_bottom_at_eot: bool=False) -> ElementStack | None:
    if card not in owner.graveyard or len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return None
    _remove_from_grave(engine, owner, card)
    stk = engine._enter_battle_zone(owner, card, tapped=tapped, from_zone='GRAVE', paid_mana=False)
    if stk.instance_id <= 0 or stk not in owner.battle_zone:
        return None
    setattr(stk, 'entered_from_zone', 'GRAVE')
    if sealed and owner.deck:
        seal_c = owner.deck.pop(0)
        seal_c.tapped = False
        stk.seals.append(seal_c)
        engine.state.event_log.append(f'  -> 封印: 《{card.name}》に封印を1つ付けて出した')
        return stk
    if attack_player_this_turn:
        setattr(stk, 'can_attack_player_only_turn', owner.turn_count)
        setattr(stk, 'player_only_attack_turn', owner.turn_count)
    if deck_bottom_at_eot:
        owner.return_to_deck_bottom_eot_ids.append(stk.instance_id)
    engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=stk.top_card, source_stack_id=stk.instance_id)
    return stk

def _find_stack(player: 'PlayerZoneState', inst_id: int | None) -> ElementStack | None:
    if inst_id is None:
        return None
    return next((s for s in player.battle_zone if s.instance_id == inst_id), None)

def _open_j_climb_choice(engine: 'BattleEngine', owner: 'PlayerZoneState', source_stack: ElementStack | None, max_cost: int, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and _is_jokers(c.card_def) and (c.card_def.cost <= max_cost)]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_J_CLIMB_SWAP', 'CARD', source_stack.top_card.name, f'Jクライム{max_cost}: 墓地のコスト{max_cost}以下のジョーカーズ・クリーチャーと入れ替えてもよい', candidates=cands, candidate_labels=[f'[入れ替え] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='入れ替えない', ctx=ctx, meta={'owner_id': owner.player_id, 'source_stack_id': source_stack.instance_id, 'max_cost': max_cost})

def _on_j_climb_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    src_stack = _find_stack(owner, pc.meta.get('source_stack_id'))
    if src_stack is None or idx < 0 or idx >= len(pc.candidates):
        engine._finish_effect_choice(pc)
        return True
    gcard = pc.candidates[idx]
    if gcard not in owner.graveyard:
        engine._finish_effect_choice(pc)
        return True
    can_swap, block_reason = engine._can_execute_swap(owner, src_stack, gcard, from_zone='GRAVE', leave_dest='GRAVE', is_summon=False, paid_mana=False)
    if not can_swap:
        engine.state.event_log.append(f'  -> Jクライム不発(CR 701.26b): 《{gcard.name}》（{block_reason}により入れ替え失敗）')
        engine._finish_effect_choice(pc)
        return True
    was_tapped = src_stack.tapped
    was_hyper = src_stack.is_hyper_active(owner.turn_count, engine.state.global_turn)
    has_on_leave = engine._stack_has_dsl_trigger(owner, src_stack, 'ON_LEAVE')
    old_id = src_stack.instance_id
    src_cards = src_stack.all_cards()
    owner.battle_zone.remove(src_stack)
    owner.cannot_leave_until.pop(old_id, None)
    for c in src_cards:
        c.tapped = False
        owner.graveyard.append(c)
    engine._on_cards_put_to_grave(owner, src_cards)
    if has_on_leave:
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=src_stack.top_card, source_stack_id=None, payload={'was_hyper': was_hyper})
    _remove_from_grave(engine, owner, gcard)
    new_stk = engine._enter_battle_zone(owner, gcard, tapped=was_tapped, from_zone='GRAVE', paid_mana=False)
    if new_stk.instance_id > 0 and new_stk in owner.battle_zone:
        setattr(new_stk, 'entered_from_zone', 'GRAVE')
        if engine.state.pending_attacker_id == old_id:
            engine.state.pending_attacker_id = new_stk.instance_id
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=new_stk.top_card, source_stack_id=new_stk.instance_id)
        engine.state.event_log.append(f'  -> Jクライム: 《{src_stack.top_card.name}》と墓地の《{gcard.name}》を入れ替えた')
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W08_J_CLIMB_SWAP', _on_j_climb_choice)

def _start_apnap_discard(engine: 'BattleEngine', source_name: str, ctx: dict[str, Any]) -> bool:
    ap_id = engine.state.turn_player
    nap_id = 1 - ap_id
    ap = engine.state.players[ap_id]
    nap = engine.state.players[nap_id]
    if ap.hand:
        return _open_choice(engine, ap_id, 'W08_APNAP_DISCARD', 'CARD', source_name, f'{source_name}: 手札を1枚選び、捨てる', candidates=list(ap.hand), candidate_labels=[f'[捨てる] {c.name}' for c in ap.hand], allow_pass=False, ctx=ctx, meta={'step': 1, 'ap_id': ap_id, 'nap_id': nap_id, 'source_name': source_name})
    if nap.hand:
        return _open_choice(engine, nap_id, 'W08_APNAP_DISCARD', 'CARD', source_name, f'{source_name}: 手札を1枚選び、捨てる', candidates=list(nap.hand), candidate_labels=[f'[捨てる] {c.name}' for c in nap.hand], allow_pass=False, ctx=ctx, meta={'step': 2, 'ap_id': ap_id, 'nap_id': nap_id, 'source_name': source_name})
    return True

def _on_apnap_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    ap = engine.state.players[pc.meta['ap_id']]
    nap = engine.state.players[pc.meta['nap_id']]
    if pc.meta.get('step') == 1:
        ap_chosen_uid = pc.candidates[idx].uid if 0 <= idx < len(pc.candidates) else None
        if nap.hand:
            _open_choice(engine, nap.player_id, 'W08_APNAP_DISCARD', 'CARD', pc.meta['source_name'], f"{pc.meta['source_name']}: 手札を1枚選び、捨てる", candidates=list(nap.hand), candidate_labels=[f'[捨てる] {c.name}' for c in nap.hand], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'step': 2, 'ap_id': ap.player_id, 'nap_id': nap.player_id, 'source_name': pc.meta['source_name'], 'ap_chosen_uid': ap_chosen_uid})
            return True
        if ap_chosen_uid is not None:
            ap_card = next((c for c in ap.hand if c.uid == ap_chosen_uid), None)
            if ap_card is not None:
                _discard_card(engine, ap, ap_card, by_opp_of=nap)
        engine._finish_effect_choice(pc)
        return True
    ap_card = next((c for c in ap.hand if c.uid == pc.meta.get('ap_chosen_uid')), None)
    nap_card = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
    if nap_card is not None and nap_card not in nap.hand:
        nap_card = None
    if ap_card is not None:
        ap.hand.remove(ap_card)
        ap_card.tapped = False
        ap.graveyard.append(ap_card)
    if nap_card is not None:
        nap.hand.remove(nap_card)
        nap_card.tapped = False
        nap.graveyard.append(nap_card)
    if ap_card is not None:
        engine._on_cards_put_to_grave(ap, [ap_card])
        engine._on_opp_cards_discarded(nap, ap, [ap_card])
        for s in list(nap.battle_zone):
            if not s.is_sealed and s.is_creature and (s.top_card.card_id == 'dm26rp4_s004'):
                engine._enqueue_trigger(owner_id=nap.player_id, trigger_type='ON_OPP_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload={'discarded_uid': ap_card.uid})
        _enqueue_self_discarded_card_triggers(engine, ap, [ap_card])
    if nap_card is not None:
        engine._on_cards_put_to_grave(nap, [nap_card])
        engine._on_opp_cards_discarded(ap, nap, [nap_card])
        for s in list(ap.battle_zone):
            if not s.is_sealed and s.is_creature and (s.top_card.card_id == 'dm26rp4_s004'):
                engine._enqueue_trigger(owner_id=ap.player_id, trigger_type='ON_OPP_DISCARD', source_card=s.top_card, source_stack_id=s.instance_id, payload={'discarded_uid': nap_card.uid})
        _enqueue_self_discarded_card_triggers(engine, nap, [nap_card])
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W08_APNAP_DISCARD', _on_apnap_discard)
register_spec_override('dm26rp3_or001', lambda cd, sp: patch_spec(sp, slayer=True, world_breaker=True, conditional_leave_immunity=False, actions=()), workstream=WS)

def _sigma_zero_power_immune(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool:
    if target is not h_stack:
        return False
    return engine._stack_effective_power(owner, target) <= 0
register_static_hook('dm26rp3_or001', 'ZERO_POWER_IMMUNE', _sigma_zero_power_immune, workstream=WS)
register_static_hook('dm26rp3_or001', 'LEAVE_IMMUNE', _sigma_zero_power_immune, workstream=WS)

def _sigma_on_play_or_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_SIGMA_SET_ZERO', 'STACK', '∑龍', '相手のクリーチャーを1体選ぶ（このターン、パワーを0にする）', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[パワー0] {s.top_card.name}（パワー{engine._stack_effective_power(opp, s)}）' for s in targets], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id})

def _on_sigma_set_zero(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    target_opp = engine.state.players[pc.meta['opp_id']]
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
        if tgt is not None:
            _set_power_to_zero_this_turn(engine, target_opp, tgt, '∑龍')
    engine._finish_effect_choice(pc)
    return True

def _sigma_on_opp_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    opp_atks = getattr(opp, 'attacks_declared_this_turn', None)
    if opp_atks is not None and int(opp_atks) > 1:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'sigma_opp_first_atk'):
        return True
    att_id = ctx.get('attacker_id')
    if att_id is None:
        att_id = engine.state.pending_attacker_id
    att = _find_stack(opp, att_id)
    if att is None:
        tapped = [s for s in opp.battle_zone if _is_creature_stack(engine, opp, s) and s.tapped]
        att = tapped[-1] if tapped else None
    if att is not None:
        _set_power_to_zero_this_turn(engine, opp, att, '∑龍(相手初攻撃)')
    return True
register_trigger_handler('dm26rp3_or001', 'ON_PLAY', _sigma_on_play_or_attack, workstream=WS)
register_trigger_handler('dm26rp3_or001', 'ON_ATTACK', _sigma_on_play_or_attack, workstream=WS)
register_trigger_handler('dm26rp3_or001', 'ON_OPP_ATTACK', _sigma_on_opp_attack, workstream=WS)
register_choice_handler('W08_SIGMA_SET_ZERO', _on_sigma_set_zero)
register_spec_override('dm26rp3_s004', lambda cd, sp: patch_spec(sp, slayer=True, j_climb=0, actions=()), workstream=WS)

def _aishase_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    _random_discard(engine, opp, 1, by_opp_of=owner)
    if not owner.hand:
        return True
    return _open_choice(engine, owner.player_id, 'W08_AISHASE_DISCARD_SELF', 'CARD', 'アイシャセー神', '自分の手札を1枚捨ててもよい（そうしたら相手クリーチャー1体をパワー-4000）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=True, pass_label='捨てない', ctx=ctx, meta={'owner_id': owner.player_id, 'opp_id': opp.player_id})

def _on_aishase_discard_self(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    discarded = False
    if 0 <= idx < len(pc.candidates):
        discarded = _discard_card(engine, owner, pc.candidates[idx])
    if discarded:
        targets = _targetable_opp_creatures(engine, target_opp)
        if targets:
            _open_choice(engine, owner.player_id, 'W08_POWER_MINUS_4000', 'STACK', 'アイシャセー神', 'パワーを-4000する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[-4000] {s.top_card.name}' for s in targets], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'opp_id': target_opp.player_id, 'amount': 4000, 'reason': 'アイシャセー神'})
            return True
    engine._finish_effect_choice(pc)
    return True

def _on_power_minus_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        target_opp = engine.state.players[pc.meta['opp_id']]
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
            if tgt is not None:
                _apply_power_minus(engine, target_opp, tgt, int(pc.meta.get('amount', 4000)), pc.meta.get('reason', ''))
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s004', 'ON_PLAY', _aishase_on_play, workstream=WS)
register_trigger_handler('dm26rp3_s004', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 8, ctx), workstream=WS)
register_choice_handler('W08_AISHASE_DISCARD_SELF', _on_aishase_discard_self)
register_choice_handler('W08_POWER_MINUS_4000', _on_power_minus_choice)
register_spec_override('dm26rp3_002', lambda cd, sp: patch_spec(sp, slayer=True, breakers=2, summon_from_grave=True, actions=()), workstream=WS)

def _zadan_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_def.card_id == 'dm26rp3_002':
        if len(player.graveyard) >= 7:
            return max(1, cost - 7)
        if card in player.graveyard:
            return 99
    return cost
register_static_hook('dm26rp3_002', 'COST_MOD', _zadan_cost_mod, workstream=WS)

def _zadan_on_play_or_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    gcount = len(owner.graveyard)
    cands: list[CardInstance] = []
    labels: list[str] = []
    modes: list[str] = []
    for c in owner.graveyard:
        cd = c.card_def
        if cd.card_type == CardType.SPELL:
            if bool(cd.civs & Civ.DARKNESS) and cd.cost <= gcount:
                cands.append(c)
                labels.append(f'[呪文実行] {c.name}（コスト{cd.cost}）')
                modes.append('SPELL')
            continue
        if bool(cd.civs & Civ.DARKNESS) and cd.cost <= gcount:
            if not cd.is_pure_evolution() or bool(engine._find_neo_evo_targets(owner, cd)):
                cands.append(c)
                labels.append(f'[実行] {c.name}（コスト{cd.cost}）')
                modes.append('MAIN')
        if cd.spell_side_cost is not None and cd.spell_side_cost <= gcount:
            spell_civs = getattr(cd, 'spell_side_civs', None)
            if spell_civs is None:
                spell_civs = cd.civs
            if bool(spell_civs & Civ.DARKNESS):
                sp_name = getattr(cd, 'spell_side_name', None) or f'{c.name}(呪文面)'
                cands.append(c)
                labels.append(f'[呪文面実行] {sp_name}（コスト{cd.spell_side_cost}）')
                modes.append('SPELL_SIDE')
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_ZADAN_EXEC_GRAVE', 'CARD', '七王を統べる者 魔王ザダン', f'墓地からコスト{gcount}以下の闇のカードを1枚、コストを支払わずに実行してもよい', candidates=cands, candidate_labels=labels, allow_pass=True, pass_label='実行しない', ctx=ctx, meta={'owner_id': owner.player_id, 'exec_modes': modes})

def _on_zadan_exec_grave(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    modes = pc.meta.get('exec_modes') or []
    mode = modes[idx] if 0 <= idx < len(modes) else None
    if 0 <= idx < len(pc.candidates):
        card = pc.candidates[idx]
        if card in owner.graveyard:
            _remove_from_grave(engine, owner, card)
            is_spell_mode = mode in ('SPELL', 'SPELL_SIDE') or (mode is None and card.card_def.card_type == CardType.SPELL)
            sp = get_compiled_spec(card.card_def)
            prev_force_sst = getattr(engine.state, 'force_sst_bonus', False)
            if sp.super_shield_trigger:
                setattr(engine.state, 'force_sst_bonus', True)
            try:
                if is_spell_mode:
                    owner.spells_cast_this_turn += 1
                    engine.state.resolving_zone.append(card)
                    spell_cid = f'{card.card_id}__spell_side' if mode == 'SPELL_SIDE' and get_trigger_handler(f'{card.card_id}__spell_side', 'SPELL_RESOLVE') is not None else card.card_id
                    spell_ctx = {'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player, 'force_sst_bonus': bool(sp.super_shield_trigger), 'is_sst_active': bool(sp.super_shield_trigger), 'is_st_plus': bool(sp.super_shield_trigger)}
                    handled = False
                    if get_trigger_handler(spell_cid, 'SPELL_RESOLVE') is not None:
                        handled = dispatch_trigger_handler(engine, owner.player_id, card.card_def, 'SPELL_RESOLVE', None, card, ctx=spell_ctx)
                    if not handled:
                        engine._apply_simple_card_effect(owner, card, None)
                        if sp.super_shield_trigger and sp.st_plus_actions:
                            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ST_PLUS_RESOLVE', source_card=card, source_stack_id=None)
                    if card in engine.state.resolving_zone:
                        engine.state.resolving_zone.remove(card)
                    if card in owner.graveyard:
                        owner.graveyard.remove(card)
                    card.tapped = False
                    owner.deck.append(card)
                    engine.state.event_log.append(f'  -> 魔王ザダン: 呪文《{card.name}》を唱え、山札の下に置いた')
                else:
                    _execute_free_card(engine, owner, card, from_zone='GRAVE', spell_to_deck_bottom=True)
            finally:
                setattr(engine.state, 'force_sst_bonus', prev_force_sst)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_002', 'ON_PLAY', _zadan_on_play_or_attack, workstream=WS)
register_trigger_handler('dm26rp3_002', 'ON_ATTACK', _zadan_on_play_or_attack, workstream=WS)
register_choice_handler('W08_ZADAN_EXEC_GRAVE', _on_zadan_exec_grave)
register_spec_override('dm26rp3_037', lambda cd, sp: patch_spec(sp, j_climb=0, actions=()), workstream=WS)

def _work_knight_open_recover(engine: 'BattleEngine', owner: 'PlayerZoneState', ret_phase: str, ret_dp: int) -> bool:
    cands = [c for c in owner.graveyard if _is_jokers(c.card_def)]
    if not cands:
        return False
    _open_choice(engine, owner.player_id, 'W08_RECOVER_GRAVE_TO_HAND', 'CARD', 'ワーク騎士', 'ジョーカーズ・カードを1枚、自分の墓地から手札に戻してもよい', candidates=cands, candidate_labels=[f'[回収] {c.name}' for c in cands], allow_pass=True, pass_label='戻さない', ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'owner_id': owner.player_id})
    return True

def _work_knight_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        return _open_choice(engine, owner.player_id, 'W08_WORK_KNIGHT_MILL', 'MODE', 'ワーク騎士', '自分の山札の上から4枚を墓地に置いてもよい', candidate_labels=['山札の上から4枚を墓地に置く', '墓地に置かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
    _work_knight_open_recover(engine, owner, ctx.get('return_phase') or engine.state.phase, ctx.get('return_decision_player', owner.player_id))
    return True

def _on_work_knight_mill(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if int(act['index']) == 0:
        _mill_cards(engine, owner, 4)
    if _work_knight_open_recover(engine, owner, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _on_recover_grave_to_hand(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        owner = engine.state.players[pc.meta['owner_id']]
        if 0 <= idx < len(pc.candidates):
            c = pc.candidates[idx]
            if _remove_from_grave(engine, owner, c):
                c.tapped = False
                owner.hand.append(c)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_037', 'ON_PLAY', _work_knight_on_play, workstream=WS)
register_trigger_handler('dm26rp3_037', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 6, ctx), workstream=WS)
register_choice_handler('W08_WORK_KNIGHT_MILL', _on_work_knight_mill)
register_choice_handler('W08_RECOVER_GRAVE_TO_HAND', _on_recover_grave_to_hand)
register_spec_override('dm26rp3_038', lambda cd, sp: patch_spec(sp, summon_from_grave=True, j_climb=0, actions=()), workstream=WS)

def _madogiwa_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not opp.hand:
        return True
    return _open_choice(engine, opp.player_id, 'W08_OPP_SELF_DISCARD', 'CARD', '×マドギワ親父', '自身の手札を1枚選び、捨てる', candidates=list(opp.hand), candidate_labels=[f'[捨てる] {c.name}' for c in opp.hand], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id, 'actor_id': owner.player_id, 'remaining': 1})

def _on_opp_self_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    target_opp = engine.state.players[pc.meta['opp_id']]
    actor = engine.state.players[pc.meta['actor_id']]
    if 0 <= idx < len(pc.candidates):
        _discard_card(engine, target_opp, pc.candidates[idx], by_opp_of=actor)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and target_opp.hand:
        _open_choice(engine, target_opp.player_id, 'W08_OPP_SELF_DISCARD', 'CARD', pc.source_card_name, f'自身の手札をあと{rem}枚選び、捨てる', candidates=list(target_opp.hand), candidate_labels=[f'[捨てる] {c.name}' for c in target_opp.hand], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'opp_id': target_opp.player_id, 'actor_id': actor.player_id, 'remaining': rem})
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_038', 'ON_PLAY', _madogiwa_on_play, workstream=WS)
register_trigger_handler('dm26rp3_038', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 4, ctx), workstream=WS)
register_choice_handler('W08_OPP_SELF_DISCARD', _on_opp_self_discard)
register_spec_override('dm26rp3_039', lambda cd, sp: patch_spec(sp, sasageru=0, actions=()), workstream=WS)

def _hemogro_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None or h_stack is evo or player.player_id != h_owner.player_id:
        return cost
    if h_stack.is_sealed or h_stack not in player.battle_zone:
        return cost
    decline_ids = getattr(engine, '_decline_opt_cost_ids', None)
    if decline_ids and ('dm26rp3_039' in decline_ids or h_stack.instance_id in decline_ids or h_stack.top_card.uid in decline_ids):
        return cost
    active_sas = getattr(engine, '_active_sasageru_uids', None)
    if active_sas is not None and (h_stack.top_card.uid not in active_sas and h_stack.instance_id not in active_sas):
        return cost
    if card.card_def.card_type == CardType.CREATURE and _is_race(card.card_def, 'ディスペクター'):
        return max(1, cost - 2)
    return cost
register_static_hook('dm26rp3_039', 'COST_MOD', _hemogro_cost_mod, workstream=WS)

def _hemogro_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone or source_stack.is_sealed:
        return True
    entered = ctx.get('entered_stack') or _find_stack(owner, ctx.get('entered_stack_id') or ctx.get('played_stack_id'))
    if entered is None or entered is source_stack:
        return True
    if not _is_race(entered.top_card.card_def, 'ディスペクター'):
        return True
    if ctx.get('was_summoned') is False or getattr(entered, 'was_summoned', None) is False or ctx.get('paid_mana') is False:
        return True
    if getattr(entered, '_skip_sasageru_destroy', False) or ctx.get('skip_sasageru'):
        return True
    decline_ids = getattr(engine, '_decline_opt_cost_ids', None)
    if decline_ids and ('dm26rp3_039' in decline_ids or source_stack.instance_id in decline_ids or source_stack.top_card.uid in decline_ids):
        return True
    active_sas = getattr(engine, '_active_sasageru_uids', None)
    if active_sas is not None:
        if source_stack.top_card.uid not in active_sas and source_stack.instance_id not in active_sas:
            return True
        engine._destroy_stack(owner, source_stack)
        return True
    fz = ctx.get('from_zone') or getattr(entered, 'entered_from_zone', None)
    if ctx.get('sasageru_used') or getattr(entered, '_sasageru_used', False) or fz == 'HAND':
        engine._destroy_stack(owner, source_stack)
        return True
    untapped_mana = [m for m in owner.mana_zone if not m.tapped]
    if len(untapped_mana) >= 2:
        return _open_choice(engine, owner.player_id, 'W08_HEMOGRO_SASAGERU_SAC', 'MODE', '闇影 ヘモグロ-2', f'ササゲール2: 《{source_stack.top_card.name}》を破壊してコスト-2しますか？（しない場合は追加2マナ支払い）', candidate_labels=[f'[ササゲール2使用] 《{source_stack.top_card.name}》を破壊する'], allow_pass=True, pass_label='使わない（通常コストとして2マナ支払う）', ctx=ctx, meta={'owner_id': owner.player_id, 'stack_id': source_stack.instance_id, 'tap_mana_on_pass': True})
    engine._destroy_stack(owner, source_stack)
    return True

def _on_hemogro_sasageru_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS' or int(act.get('index', 0)) != 0:
        if pc.meta.get('tap_mana_on_pass'):
            tapped = 0
            for m in owner.mana_zone:
                if not m.tapped:
                    m.tapped = True
                    tapped += 1
                    if tapped >= 2:
                        break
        engine.state.event_log.append('  -> 闇影 ヘモグロ-2: ササゲール2を使わず通常コストで召喚')
    else:
        stk = _find_stack(owner, pc.meta['stack_id'])
        if stk is not None and stk in owner.battle_zone:
            engine._destroy_stack(owner, stk)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True

def _hemogro_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id or source_card is None:
        return True
    delayed = getattr(engine.state, '_w08_hemogro_eot', None)
    if delayed is None:
        delayed = {}
        setattr(engine.state, '_w08_hemogro_eot', delayed)
    delayed[source_card.uid] = (owner.player_id, engine.state.global_turn)
    return True

def _hemogro_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    delayed = getattr(engine.state, '_w08_hemogro_eot', None)
    if not delayed:
        return True
    gt = engine.state.global_turn
    target_uids = [source_card.uid] if source_card is not None and source_card.uid in delayed else list(delayed.keys())
    for uid in target_uids:
        rec = delayed.get(uid)
        if rec and rec[0] == owner.player_id and (rec[1] == gt):
            delayed.pop(uid, None)
            card = next((c for c in owner.graveyard if c.uid == uid), None)
            if card is not None:
                _put_from_grave_to_bz(engine, owner, card, tapped=False)
    return True
register_trigger_handler('dm26rp3_039', 'ON_ALLY_PLAY', _hemogro_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp3_039', 'ON_DESTROY', _hemogro_on_destroy, workstream=WS)
register_trigger_handler('dm26rp3_039', 'ON_TURN_END', _hemogro_on_turn_end, workstream=WS)
register_choice_handler('W08_HEMOGRO_SASAGERU_SAC', _on_hemogro_sasageru_sac)
register_spec_override('dm26rp3_062', lambda cd, sp: patch_spec(sp, shield_trigger=True, j_climb=0, actions=()), workstream=WS)

def _bainarabeta_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_DECK_BOTTOM_OPP', 'STACK', 'バイナラベーター', '持ち主の山札の下に置く相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[山札下] {s.top_card.name}' for s in targets], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'opp_id': opp.player_id})

def _on_deck_bottom_opp(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
        if tgt is not None:
            engine._remove_specific_opp_element(owner, target_opp, tgt, 'deck_bottom', 'バイナラベーター')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_062', 'ON_PLAY', _bainarabeta_on_play, workstream=WS)
register_trigger_handler('dm26rp3_062', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 4, ctx), workstream=WS)
register_choice_handler('W08_DECK_BOTTOM_OPP', _on_deck_bottom_opp)
register_spec_override('dm26rp3_063', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)
register_trigger_handler('dm26rp3_063', 'ON_PLAY', lambda e, o, sc, ss, ctx: _start_apnap_discard(e, '龍装医 スティーツ', ctx), workstream=WS)
register_spec_override('dm26rp3_064', lambda cd, sp: patch_spec(sp, j_climb=0, actions=()), workstream=WS)

def _tsukin_on_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_POWER_MINUS_4000', 'STACK', 'ツーキンカイソッQ', 'パワーを-4000する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[-4000] {s.top_card.name}' for s in targets], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id, 'amount': 4000, 'reason': 'ツーキンカイソッQ'})
register_trigger_handler('dm26rp3_064', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 6, ctx), workstream=WS)
register_trigger_handler('dm26rp3_064', 'ON_LEAVE', lambda e, o, sc, ss, ctx: True if ctx.get('reason') == 'DESTROY' else _tsukin_on_leave(e, o, sc, ss, ctx), workstream=WS)
register_trigger_handler('dm26rp3_064', 'ON_DESTROY', _tsukin_on_leave, workstream=WS)
register_spec_override('dm26rp3_065', lambda cd, sp: patch_spec(sp, j_climb=0, actions=()), workstream=WS)

def _tsumitaten_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 2)
    return True
register_trigger_handler('dm26rp3_065', 'ON_PLAY', _tsumitaten_on_play, workstream=WS)
register_trigger_handler('dm26rp3_065', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 4, ctx), workstream=WS)
register_spec_override('dm26rp2_006', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _memotta_open_revive(engine: 'BattleEngine', owner: 'PlayerZoneState', rem_cost: int, rem_count: int, ret_phase: str, ret_dp: int) -> bool:
    if rem_count <= 0 or len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return False
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and (not c.card_def.is_pure_evolution()) and (c.card_def.cost <= rem_cost)]
    if not cands:
        return False
    _open_choice(engine, owner.player_id, 'W08_MEMOTTA_SEAL_REVIVE', 'CARD', '不明な不透明 メモッタ', f'墓地から進化ではないクリーチャーを封印付きで出す（残り{rem_count}体・合計コスト残り{rem_cost}）', candidates=cands, candidate_labels=[f'[封印付蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='これ以上出さない', ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'owner_id': owner.player_id, 'rem_cost': rem_cost, 'rem_count': rem_count})
    return True
_NON_SUMMON_ZONES = frozenset({'GRAVE', 'DECK', 'HAND_FREE', 'SHIELD_FREE', 'EFFECT', 'MANA_FREE'})

def _memotta_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('was_summoned') is False or getattr(source_stack, 'was_summoned', None) is False:
        return True
    fz = ctx.get('from_zone') or (getattr(source_stack, 'entered_from_zone', None) if source_stack is not None else None)
    if fz in _NON_SUMMON_ZONES:
        return True
    _mill_cards(engine, owner, 3)
    _memotta_open_revive(engine, owner, rem_cost=5, rem_count=2, ret_phase=ctx.get('return_phase') or engine.state.phase, ret_dp=ctx.get('return_decision_player', owner.player_id))
    return True

def _on_memotta_seal_revive(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    rem_cost = int(pc.meta['rem_cost'])
    rem_count = int(pc.meta['rem_count'])
    if 0 <= idx < len(pc.candidates):
        c = pc.candidates[idx]
        if c in owner.graveyard and c.card_def.cost <= rem_cost:
            _put_from_grave_to_bz(engine, owner, c, sealed=True)
            rem_cost -= c.card_def.cost
            rem_count -= 1
    if _memotta_open_revive(engine, owner, rem_cost=rem_cost, rem_count=rem_count, ret_phase=pc.return_phase, ret_dp=pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_006', 'ON_PLAY', _memotta_on_play, workstream=WS)
register_choice_handler('W08_MEMOTTA_SEAL_REVIVE', _on_memotta_seal_revive)
register_spec_override('dm26rp2_016', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _kachisugiru_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    if not opp.hand:
        return True
    if len(opp.hand) <= 3:
        for c in list(opp.hand):
            _discard_card(engine, opp, c, by_opp_of=owner)
        return True
    return _open_choice(engine, opp.player_id, 'W08_OPP_SELF_DISCARD', 'CARD', '熱血の名 カチスギル・スキル', '自身の手札を3枚選び、捨てる（1枚目）', candidates=list(opp.hand), candidate_labels=[f'[捨てる] {c.name}' for c in opp.hand], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id, 'actor_id': owner.player_id, 'remaining': 3})

def _kachisugiru_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard:
        return True
    return _open_choice(engine, owner.player_id, 'W08_KACHISUGIRU_PGJ', 'MODE', '熱血の名 カチスギル・スキル', 'パワー・ガチンコ・ジャッジしてもよい（勝ったら墓地からタップして出す）', candidate_labels=['パワー・ガチンコ・ジャッジを行う', '行わない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'card_uid': source_card.uid})

def _on_kachisugiru_pgj(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = _opp(engine, owner)
    if int(act['index']) == 0:
        my_revealed = bool(owner.deck)
        opp_revealed = bool(target_opp.deck)
        my_pw = 0
        opp_pw = 0
        if my_revealed:
            mc = owner.deck.pop(0)
            my_pw = int(mc.card_def.power or 0) if mc.card_def.card_type == CardType.CREATURE else 0
            owner.deck.append(mc)
        if opp_revealed:
            oc = target_opp.deck.pop(0)
            opp_pw = int(oc.card_def.power or 0) if oc.card_def.card_type == CardType.CREATURE else 0
            target_opp.deck.append(oc)
        won = my_revealed and (not opp_revealed or my_pw >= opp_pw)
        if won:
            src_c = next((c for c in owner.graveyard if c.uid == pc.meta['card_uid']), None)
            if src_c is not None:
                _put_from_grave_to_bz(engine, owner, src_c, tapped=True)
                engine.state.event_log.append(f'  -> パワー・ガチンコ・ジャッジ勝利({my_pw} vs {opp_pw}): 《{src_c.name}》をタップして墓地から出した')
        else:
            engine.state.event_log.append(f'  -> パワー・ガチンコ・ジャッジ敗北({my_pw} vs {opp_pw})')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_016', 'ON_PLAY', _kachisugiru_on_play, workstream=WS)
register_trigger_handler('dm26rp2_016', 'ON_DESTROY', _kachisugiru_on_destroy, workstream=WS)
register_choice_handler('W08_KACHISUGIRU_PGJ', _on_kachisugiru_pgj)
register_spec_override('dm26rp2_036', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _avatar_love_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_def.card_id == 'dm26rp2_036':
        if any((_is_creature_stack(engine, player, s) and s is not evo for s in player.battle_zone)):
            return max(1, cost - 4)
    return cost

def _avatar_love_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    fz = ctx.get('from_zone') or (getattr(source_stack, 'entered_from_zone', None) if source_stack is not None else None)
    if fz in _NON_SUMMON_ZONES or ctx.get('was_summoned') is False:
        return True
    others = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s)]
    if not others:
        return True
    base_cost = source_card.card_def.cost if source_card is not None else 7
    extra_cost = min(4, max(0, base_cost - 1))
    untapped_cnt = sum((1 for m in owner.mana_zone if not m.tapped))
    can_pay_normal = untapped_cnt >= extra_cost
    return _open_choice(engine, owner.player_id, 'W08_AVATAR_LOVE_SAC', 'STACK', '熱血の星夜 アバター・イン・ザ・ラブ', '召喚コスト-4軽減の代償として破壊する自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], candidate_labels=[f'[破壊] {s.top_card.name}' for s in others], allow_pass=can_pay_normal, pass_label=f'破壊しない（通常コストで召喚・残り{extra_cost}マナをタップ）', ctx=ctx, meta={'owner_id': owner.player_id, 'extra_cost': extra_cost})

def _on_avatar_love_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        extra = int(pc.meta.get('extra_cost', 4))
        tapped_n = 0
        for m in owner.mana_zone:
            if not m.tapped and tapped_n < extra:
                m.tapped = True
                tapped_n += 1
        engine.state.event_log.append(f'  -> 熱血の星夜 アバター・イン・ザ・ラブ: 通常コストで召喚（+{tapped_n}マナタップ）')
    else:
        idx = int(act['index'])
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack(owner, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._destroy_stack(owner, tgt)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp2_036', 'COST_MOD', _avatar_love_cost_mod, workstream=WS)
register_trigger_handler('dm26rp2_036', 'ON_PLAY', _avatar_love_on_play, workstream=WS)
register_choice_handler('W08_AVATAR_LOVE_SAC', _on_avatar_love_sac)
register_spec_override('dm26rp2_037', lambda cd, sp: patch_spec(sp, shield_trigger=True, breakers=1, mana_arms_threshold=0, actions=()), workstream=WS)
register_static_hook('dm26rp2_037', 'POWER_MOD', lambda e, owner, target, h_owner, h_stack: 4000 if target is h_stack and _mana_armed(owner, Civ.DARKNESS, 3) else 0, workstream=WS)
register_static_hook('dm26rp2_037', 'BREAKERS_MOD', lambda e, owner, target, base, h_owner, h_stack: (max(base, 2) if _mana_armed(owner, Civ.DARKNESS, 3) else 1 if base in (0, 2) else base) if target is h_stack else base, workstream=WS)

def _akatokuro_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp, untapped_only=True)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', '凶英雄 アカトクロ', '破壊する相手のアンタップしているクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}' for s in targets], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id})

def _on_destroy_opp_stack(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        target_opp = engine.state.players[pc.meta['opp_id']]
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._destroy_stack(target_opp, tgt)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_037', 'ON_PLAY', _akatokuro_on_play, workstream=WS)
register_choice_handler('W08_DESTROY_OPP_STACK', _on_destroy_opp_stack)
register_spec_override('dm26rp2_038', lambda cd, sp: patch_spec(sp, guard_strike=True, space_charge_civs=Civ.NATURE, actions=()), workstream=WS)

def _paras_on_mana_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if ctx.get('mana_owner_id') is not None and int(ctx['mana_owner_id']) != owner.player_id:
        return True
    mana_card = ctx.get('mana_card')
    if mana_card is None and ctx.get('card_uid') is not None:
        uid = ctx['card_uid']
        mana_card = next((c for c in owner.mana_zone if c.uid == uid), None)
    if mana_card is None or not bool(mana_card.card_def.civs & Civ.NATURE):
        return True
    gt = engine.state.global_turn
    if source_stack is not None and source_stack.used_once_per_turn.get('paras_sc_nature') == gt:
        return True
    if source_stack is None and owner.used_once_per_turn.get('paras_sc_nature') == gt:
        return True
    return _open_choice(engine, owner.player_id, 'W08_PARAS_SHIELD_TO_MANA', 'CARD', '鎧亜寄生パラス・マジシャン', 'スペース・チャージ(自然): 自分のシールドを1つマナゾーンに置いてもよい', candidates=list(owner.shields), candidate_labels=[f'[マナへ] シールド{i + 1}' for i in range(len(owner.shields))], allow_pass=True, pass_label='置かない', ctx=ctx, meta={'owner_id': owner.player_id, 'source_stack_id': source_stack.instance_id if source_stack is not None else None})

def _on_paras_shield_to_mana(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        owner = engine.state.players[pc.meta['owner_id']]
        if 0 <= idx < len(pc.candidates):
            sh = pc.candidates[idx]
            if sh in owner.shields:
                src_stk = _find_stack(owner, pc.meta.get('source_stack_id'))
                mark_once_per_turn(engine, src_stk, owner.player_id, 'paras_sc_nature')
                sh_idx = owner.shields.index(sh)
                popped = engine._pop_shield_card(owner, sh_idx, to_hand=False, allow_st=False)
                if popped is not None:
                    engine._put_to_mana(owner, popped)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_038', 'ON_MANA_PUT', _paras_on_mana_put, workstream=WS)
register_choice_handler('W08_PARAS_SHIELD_TO_MANA', _on_paras_shield_to_mana)
register_spec_override('dm26rp2_063', lambda cd, sp: patch_spec(sp, has_rev_change=True, rev_change_civs=Civ.DARKNESS, slayer=True, actions=()), workstream=WS)

def _blackout_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_RECOVER_GRAVE_TO_HAND', 'CARD', 'ZEROの革命 ブラックアウト', 'クリーチャーを1体、自分の墓地から手札に戻す', candidates=cands, candidate_labels=[f'[回収] {c.name}' for c in cands], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
register_trigger_handler('dm26rp2_063', 'ON_PLAY', _blackout_on_play, workstream=WS)
register_spec_override('dm26rp2_064', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _doruta_on_seal_removed(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any], *, from_grave_put: bool=False) -> bool:
    if ctx.get('grave_owner_id') is not None and int(ctx['grave_owner_id']) != owner.player_id:
        return True
    seal_uid = ctx.get('removed_card_uid') or ctx.get('seal_card_uid')
    if seal_uid is None:
        uids = ctx.get('card_uids') or []
        seal_uid = uids[0] if uids else ctx.get('card_uid')
    if seal_uid is None:
        return True
    src_id = source_stack.instance_id if source_stack is not None else source_card.uid if source_card is not None else 0
    seen: set[tuple[int, int]] = getattr(engine.state, '_w08_doruta_seen_seals', set())
    if not hasattr(engine.state, '_w08_doruta_seen_seals'):
        setattr(engine.state, '_w08_doruta_seen_seals', seen)
    key = (src_id, int(seal_uid))
    if from_grave_put:
        if key in seen:
            seen.discard(key)
            return True
    else:
        seen.add(key)
    seal_card = next((c for c in owner.graveyard if c.uid == seal_uid), None)
    if seal_card is None:
        return True
    return _open_choice(engine, owner.player_id, 'W08_RECOVER_GRAVE_TO_HAND', 'CARD', '革命α ドルーター', f'墓地に置かれた封印《{seal_card.name}》を手札に戻してもよい', candidates=[seal_card], candidate_labels=[f'[手札に戻す] {seal_card.name}'], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'owner_id': owner.player_id})
register_trigger_handler('dm26rp2_064', 'ON_SEAL_REMOVED', _doruta_on_seal_removed, workstream=WS)
register_trigger_handler('dm26rp2_064', 'ON_GRAVE_PUT', lambda e, o, sc, ss, ctx: _doruta_on_seal_removed(e, o, sc, ss, ctx, from_grave_put=True) if ctx.get('from_seal') else True, workstream=WS)
register_spec_override('dm26rp2_065', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _funk_on_turn_end(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack in owner.battle_zone and source_stack.tapped:
        engine._destroy_stack(owner, source_stack)
    return True
register_trigger_handler('dm26rp2_065', 'ON_TURN_END', _funk_on_turn_end, workstream=WS)
register_trigger_handler('dm26rp2_065', 'ON_OPP_TURN_END', _funk_on_turn_end, workstream=WS)
register_spec_override('dm26rp2_066', lambda cd, sp: patch_spec(sp, shield_go=True, actions=()), workstream=WS)

def _kaleil_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    return _open_choice(engine, owner.player_id, 'W08_KALEIL_PICK_SHIELD', 'CARD', '禁術のラクシャ カレイル', '手札に加える自分のシールドを1つ選ぶ（S・トリガー不可）', candidates=list(owner.shields), candidate_labels=[f'[回収] シールド{i + 1}（表向き: 《{sh.name}》）' if sh.uid in owner.face_up_shield_uids else f'[回収] シールド{i + 1}（裏向き）' for i, sh in enumerate(owner.shields)], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})

def _on_kaleil_pick_shield(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    if 0 <= idx < len(pc.candidates):
        sh = pc.candidates[idx]
        if sh in owner.shields:
            was_face_up = sh.uid in owner.face_up_shield_uids
            sh_idx = owner.shields.index(sh)
            popped = engine._pop_shield_card(owner, sh_idx, to_hand=False, allow_st=False)
            if popped is not None:
                popped.tapped = False
                if was_face_up and (get_compiled_spec(popped.card_def).shield_go or popped.card_id == 'dm26rp2_066' or popped.card_def.card_type == CardType.CASTLE):
                    owner.graveyard.append(popped)
                    engine._on_cards_put_to_grave(owner, [popped])
                else:
                    owner.hand.append(popped)
    engine._finish_effect_choice(pc)
    return True

def _kaleil_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is not None and _remove_from_grave(engine, owner, source_card):
        source_card.tapped = False
        owner.shields.append(source_card)
        owner.face_up_shield_uids.add(source_card.uid)
    return True

def _kaleil_shield_leave_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', card: CardInstance, h_stack: ElementStack | None) -> bool:
    if card.card_def.card_id == 'dm26rp2_066' and card.uid in owner.face_up_shield_uids:
        if card in owner.shields:
            owner.shields.remove(card)
        owner.face_up_shield_uids.discard(card.uid)
        card.tapped = False
        owner.graveyard.append(card)
        engine._on_cards_put_to_grave(owner, [card])
        engine.state.event_log.append(f'  -> 禁術のラクシャ カレイル置換: 表向きの《{card.name}》は手札のかわりに墓地に置かれた')
        return True
    return False
register_trigger_handler('dm26rp2_066', 'ON_PLAY', _kaleil_on_play, workstream=WS)
register_trigger_handler('dm26rp2_066', 'ON_DESTROY', _kaleil_on_destroy, workstream=WS)
register_replacement_hook('dm26rp2_066', 'ON_SHIELD_LEAVE', _kaleil_shield_leave_repl, workstream=WS)
register_choice_handler('W08_KALEIL_PICK_SHIELD', _on_kaleil_pick_shield)
register_spec_override('dm26rp1_s005', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, summon_from_grave=True, actions=()), workstream=WS)

def _braize_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> tuple[int, Civ] | int:
    if h_stack is None and card.card_def.card_id == 'dm26rp1_s005' and (card in player.graveyard):
        has_ally = any((_is_creature_stack(engine, player, s) and s is not evo for s in player.battle_zone))
        if len(player.shields) >= 2 and has_ally:
            return (3, Civ.DARKNESS)
        return (99, Civ.DARKNESS)
    return cost
register_static_hook('dm26rp1_s005', 'COST_MOD', _braize_cost_mod, workstream=WS)

def _braize_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    fz = ctx.get('from_zone') or (getattr(source_stack, 'entered_from_zone', None) if source_stack is not None else None)
    already_sac = bool(ctx.get('braize_sac_done')) or (source_stack is not None and bool(getattr(source_stack, '_braize_sac_done', False) or getattr(source_card, '_braize_sac_done', False)))
    if fz in ('GRAVE', 'GRAVE_SUMMON') and (not already_sac) and (ctx.get('was_summoned') is not False) and (ctx.get('paid_mana') is not False):
        others = [s for s in owner.battle_zone if s is not source_stack and _is_creature_stack(engine, owner, s)]
        if others:
            if source_stack is not None:
                setattr(source_stack, '_braize_sac_done', True)
            return _open_choice(engine, owner.player_id, 'W08_BRAIZE_SAC_ALLY', 'STACK', '冥幽のU ブライゼジェネレイド', '墓地召喚コストとして破壊する自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], candidate_labels=[f'[破壊] {s.top_card.name}' for s in others], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'source_stack_id': source_stack.instance_id if source_stack is not None else None})
    if owner.shields:
        engine._break_shields(owner, owner, 2, '冥幽のU ブライゼジェネレイド', attacker=source_stack, allow_choose=True)
    return True

def _on_braize_sac_ally(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    src_stk = _find_stack(owner, pc.meta.get('source_stack_id'))
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(owner, pc.target_instance_ids[idx])
        if tgt is not None:
            if src_stk is not None:
                skip_cnt = int(getattr(src_stk, '_w08_braize_skip_untap_count', 0))
                setattr(src_stk, '_w08_braize_skip_untap_count', skip_cnt + 1)
            engine._destroy_stack(owner, tgt)
            if src_stk is not None and tgt in owner.battle_zone:
                cur_cnt = int(getattr(src_stk, '_w08_braize_skip_untap_count', 0))
                if cur_cnt > 0:
                    setattr(src_stk, '_w08_braize_skip_untap_count', cur_cnt - 1)
    if engine.state.pending_choice is not None:
        if owner.shields and src_stk is not None and (src_stk in owner.battle_zone):
            engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_PLAY', source_card=src_stk.top_card, source_stack_id=src_stk.instance_id, payload={'from_zone': 'HAND', 'braize_sac_done': True})
        return True
    if owner.shields:
        engine.state.return_phase = pc.return_phase
        engine.state.decision_player = pc.return_decision_player if pc.return_decision_player is not None else engine.state.turn_player
        engine._break_shields(owner, owner, 2, '冥幽のU ブライゼジェネレイド', attacker=src_stk, allow_choose=True)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True

def _braize_on_ally_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and source_stack in owner.battle_zone:
        skip_cnt = int(getattr(source_stack, '_w08_braize_skip_untap_count', 0))
        if skip_cnt > 0:
            setattr(source_stack, '_w08_braize_skip_untap_count', skip_cnt - 1)
            return True
        engine._set_stack_tapped(owner, source_stack, False)
    return True
register_trigger_handler('dm26rp1_s005', 'ON_PLAY', _braize_on_play, workstream=WS)
register_trigger_handler('dm26rp1_s005', 'ON_ALLY_DESTROY', _braize_on_ally_destroy, workstream=WS)
register_choice_handler('W08_BRAIZE_SAC_ALLY', _on_braize_sac_ally)
register_spec_override('dm26rp1_003', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)
register_static_hook('dm26rp1_003', 'GRAVE_SUMMON_GRANT', lambda e, player, h_owner, h_stack: player.player_id == h_owner.player_id and e.state.turn_player == player.player_id and (h_stack is None or h_stack.used_once_per_turn.get('grave_summon_grant') != e.state.global_turn), workstream=WS)

def _benzolus_open_destroy_loop(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', remaining: int, ret_phase: str, ret_dp: int) -> bool:
    if remaining <= 0:
        return False
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return False
    _open_choice(engine, owner.player_id, 'W08_BENZOLUS_DESTROY', 'STACK', '傀儡秘宝ベンゾルス', f'S・トリガー枚数分、相手のクリーチャーを破壊してもよい（残り{remaining}体）', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}' for s in targets], allow_pass=True, pass_label='破壊しない', ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'owner_id': owner.player_id, 'opp_id': opp.player_id, 'remaining': remaining})
    return True

def _benzolus_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    max_n = min(3, len(owner.deck))
    if max_n <= 0:
        return True
    labels = [f'{n}枚墓地に置く' for n in range(max_n + 1)]
    return _open_choice(engine, owner.player_id, 'W08_BENZOLUS_MILL', 'MODE', '傀儡秘宝ベンゾルス', '自分の山札の上から3枚まで墓地に置く（枚数を選択）', candidate_labels=labels, allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})

def _on_benzolus_mill(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    n = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = _opp(engine, owner)
    milled = _mill_cards(engine, owner, n)
    st_count = sum((1 for c in milled if get_compiled_spec(c.card_def).shield_trigger or get_compiled_spec(c.card_def).super_shield_trigger or get_compiled_spec(c.card_def).shield_trigger_plus))
    if _benzolus_open_destroy_loop(engine, owner, target_opp, st_count, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _on_benzolus_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    rem = int(pc.meta['remaining']) - 1
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(pc.target_instance_ids):
            tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
            if tgt is not None:
                engine._destroy_stack(target_opp, tgt)
    if _benzolus_open_destroy_loop(engine, owner, target_opp, rem, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_003', 'ON_PLAY', _benzolus_on_play, workstream=WS)
register_choice_handler('W08_BENZOLUS_MILL', _on_benzolus_mill)
register_choice_handler('W08_BENZOLUS_DESTROY', _on_benzolus_destroy)
register_spec_override('dm26rp1_017', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)

def _inferno_dragoon_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 3)
    return True

def _inferno_dragoon_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard:
        return True
    return _open_choice(engine, owner.player_id, 'W08_INFERNO_DRAGOON_BOTTOM', 'MODE', 'インフェルノ・ドラグーン', 'このクリーチャーを自分の墓地から山札の下に置いてもよい（そうしたらコスト5以下の超化獣クリーチャーを墓地から出す）', candidate_labels=['山札の下に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'card_uid': source_card.uid})

def _on_inferno_dragoon_bottom(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if int(act['index']) == 0:
        src_c = next((c for c in owner.graveyard if c.uid == pc.meta['card_uid']), None)
        if src_c is not None and _remove_from_grave(engine, owner, src_c):
            src_c.tapped = False
            owner.deck.append(src_c)
            cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 5 and (_is_race(c.card_def, '超化獣') or get_compiled_spec(c.card_def).hyper_mode)]
            if cands and len(owner.battle_zone) < MAX_BZ_SLOTS:
                _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', 'インフェルノ・ドラグーン', 'コスト5以下の超化獣クリーチャーを1体、自分の墓地から出す', candidates=cands, candidate_labels=[f'[蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'owner_id': owner.player_id})
                return True
    engine._finish_effect_choice(pc)
    return True

def _on_revive_creature_from_grave(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        owner = engine.state.players[pc.meta['owner_id']]
        if 0 <= idx < len(pc.candidates):
            card = pc.candidates[idx]
            once_key = pc.meta.get('mark_once_key')
            if once_key:
                src_stk = _find_stack(owner, pc.meta.get('source_stack_id'))
                mark_once_per_turn(engine, src_stk, owner.player_id, once_key)
            if pc.meta.get('allow_evo') and (card.card_def.is_pure_evolution() or card.card_def.is_neo_creature()):
                if _remove_from_grave(engine, owner, card):
                    _stk, opened = engine._deploy_creature_with_neo_choice(owner, card, from_zone='GRAVE', paid_mana=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, return_to_deck_bottom_eot=bool(pc.meta.get('deck_bottom_at_eot', False)))
                    if opened:
                        return True
            else:
                _put_from_grave_to_bz(engine, owner, card, attack_player_this_turn=bool(pc.meta.get('attack_player_this_turn', False)), deck_bottom_at_eot=bool(pc.meta.get('deck_bottom_at_eot', False)))
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_017', 'ON_PLAY', _inferno_dragoon_on_play, workstream=WS)
register_trigger_handler('dm26rp1_017', 'ON_DESTROY', _inferno_dragoon_on_destroy, workstream=WS)
register_choice_handler('W08_INFERNO_DRAGOON_BOTTOM', _on_inferno_dragoon_bottom)
register_choice_handler('W08_REVIVE_CREATURE_FROM_GRAVE', _on_revive_creature_from_grave)
register_spec_override('dm26rp1_036', lambda cd, sp: patch_spec(sp, shield_trigger=True, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm26rp1_036', 'ON_DESTROY', lambda e, o, sc, ss, ctx: True, workstream=WS)

def _neo_dvorzak_on_ally_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard or len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return True
    if ctx.get('destroyed_uid') is not None and ctx.get('destroyed_uid') == source_card.uid:
        return True
    destroyed_cost = ctx.get('destroyed_cost')
    if destroyed_cost is None and ctx.get('destroyed_card') is not None:
        destroyed_cost = ctx['destroyed_card'].card_def.cost
    if destroyed_cost is None or int(destroyed_cost) < 5:
        return True
    return _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', '黒神龍ネオ・ドボルザーク', '墓地から《黒神龍ネオ・ドボルザーク》を出してもよい', candidates=[source_card], candidate_labels=[f'[墓地から出す] {source_card.name}'], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'owner_id': owner.player_id})
register_trigger_handler('dm26rp1_036', 'ON_ALLY_DESTROY', _neo_dvorzak_on_ally_destroy, workstream=WS)
register_spec_override('dm26rp1_037', lambda cd, sp: patch_spec(sp, slayer=False, ninja_strike_mana=2, ninja_strike_civ=Civ.DARKNESS, actions=()), workstream=WS)

def _deathproof_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    allies = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not allies:
        return True
    return _open_choice(engine, owner.player_id, 'W08_DEATHPROOF_GRANT_SLAYER', 'STACK', '死神の影遁デスプルーフ', 'このターン「スレイヤー」と破壊時2ドローを与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in allies], target_instance_ids=[s.instance_id for s in allies], candidate_labels=[f'[スレイヤー付与] {s.top_card.name}' for s in allies], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})

def _on_deathproof_grant_slayer(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(owner, pc.target_instance_ids[idx])
        if tgt is not None:
            tgt.granted_slayer_until_turn = engine.state.global_turn
            store = getattr(engine.state, '_w08_deathproof_targets', None)
            if store is None:
                store = {}
                setattr(engine.state, '_w08_deathproof_targets', store)
            store[tgt.top_card.uid] = (owner.player_id, engine.state.global_turn)
    engine._finish_effect_choice(pc)
    return True

def _deathproof_check_delayed_draw(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    store = getattr(engine.state, '_w08_deathproof_targets', None)
    if not store:
        return True
    gt = engine.state.global_turn
    triggered_uids = [uid for uid, (pid, turn) in list(store.items()) if pid == owner.player_id and turn == gt and any((c.uid == uid for c in owner.graveyard))]
    for uid in triggered_uids:
        store.pop(uid, None)
        engine._draw(owner, 2)
    return True
register_static_hook('dm26rp1_037', 'SLAYER', lambda e, owner, target, h_owner, h_stack: getattr(target, 'granted_slayer_until_turn', -1) >= e.state.global_turn, workstream=WS)
register_trigger_handler('dm26rp1_037', 'ON_PLAY', _deathproof_on_play, workstream=WS)
register_trigger_handler('dm26rp1_037', 'ON_ALLY_DESTROY', _deathproof_check_delayed_draw, workstream=WS)
register_trigger_handler('dm26rp1_037', 'ON_DESTROY', _deathproof_check_delayed_draw, workstream=WS)
register_choice_handler('W08_DEATHPROOF_GRANT_SLAYER', _on_deathproof_grant_slayer)
register_spec_override('dm26rp1_064', lambda cd, sp: patch_spec(sp, shield_saber=True, actions=()), workstream=WS)

def _jegal_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost >= 3]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_RECOVER_GRAVE_TO_HAND', 'CARD', '解体人形ジェガル', 'コスト3以上のクリーチャーを1体、自分の墓地から手札に戻してもよい', candidates=cands, candidate_labels=[f'[回収] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'owner_id': owner.player_id})
register_trigger_handler('dm26rp1_064', 'ON_DESTROY', _jegal_on_destroy, workstream=WS)
register_spec_override('dm25rp4_065', lambda cd, sp: patch_spec(sp, saber_target='', actions=()), workstream=WS)

def _saturnjo_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id:
        if bool(card.card_def.civs & (Civ.WATER | Civ.FIRE)):
            return max(1, cost - 1)
    return cost

def _saturnjo_saber_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack | None) -> bool:
    if h_stack is None or target is h_stack or h_stack not in owner.battle_zone:
        return False
    if civ_count(target.top_card.card_def.civs) < 2:
        return False
    declined: set[int] = getattr(engine.state, '_w08_saber_declined_ids', set())
    if target.instance_id in declined:
        return False
    if engine.state.phase == 'GAME_OVER':
        return False
    _open_choice(engine, owner.player_id, 'W08_SATURNJO_SABER_CHOICE', 'MODE', '看護妖精サートゥルジョー', f'セイバー：多色エレメント：《{target.top_card.name}》のかわりに《看護妖精サートゥルジョー》を破壊してもよい', candidate_labels=['かわりに破壊する（セイバー）', '破壊しない'], allow_pass=True, pass_label='破壊しない', meta={'owner_id': owner.player_id, 'target_id': target.instance_id, 'h_stack_id': h_stack.instance_id, 'leave_ctx': _capture_active_leave_ctx(engine)})
    return True

def _on_saturnjo_saber_choice(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    target = _find_stack(owner, pc.meta['target_id'])
    h_stack = _find_stack(owner, pc.meta['h_stack_id'])
    engine._finish_effect_choice(pc)
    use_saber = (act.get('kind') != 'PASS' and act.get('action') != 'PASS') and int(act.get('index', 1)) == 0
    if use_saber and h_stack is not None and (h_stack in owner.battle_zone):
        engine._destroy_stack(owner, h_stack, by_replacement=True)
        if h_stack not in owner.battle_zone:
            engine.state.event_log.append(f"  -> セイバー：多色エレメント(看護妖精サートゥルジョー): 《{(target.top_card.name if target else '')}》のかわりに破壊された")
            return True
    if target is not None and target in owner.battle_zone:
        declined = getattr(engine.state, '_w08_saber_declined_ids', None)
        if declined is None:
            declined = set()
            setattr(engine.state, '_w08_saber_declined_ids', declined)
        declined.add(target.instance_id)
        try:
            _reapply_w08_leave_after_pass(engine, owner, target, pc.meta.get('leave_ctx'))
        finally:
            declined.discard(target.instance_id)
    return True
register_static_hook('dm25rp4_065', 'COST_MOD', _saturnjo_cost_mod, workstream=WS)
register_replacement_hook('dm25rp4_065', 'ON_DESTROY', _saturnjo_saber_repl, workstream=WS)
register_choice_handler('W08_SATURNJO_SABER_CHOICE', _on_saturnjo_saber_choice)
register_spec_override('dm25rp4_066', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _oanateha_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _random_discard(engine, _opp(engine, owner), 1, by_opp_of=owner)
    return True

def _oanateha_on_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(_opp(engine, owner), 1)
    return True
register_trigger_handler('dm25rp4_066', 'ON_PLAY', _oanateha_on_play, workstream=WS)
register_trigger_handler('dm25rp4_066', 'ON_DESTROY', _oanateha_on_destroy, workstream=WS)
register_spec_override('dm25rp3_016', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)
register_static_hook('dm25rp3_016', 'GRAVE_SUMMON_GRANT', lambda e, player, h_owner, h_stack: player.player_id == h_owner.player_id and e.state.turn_player == player.player_id and (h_stack is None or h_stack.used_once_per_turn.get('grave_summon_grant') != e.state.global_turn), workstream=WS)

def _zundo_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    _mill_cards(engine, owner, 2)
    return True

def _zundo_on_grave_leave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('grave_owner_id') is not None and int(ctx['grave_owner_id']) != owner.player_id:
        return True
    if not mark_once_per_turn(engine, source_stack, owner.player_id, 'zundo_grave_leave'):
        return True
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_POWER_MINUS_4000', 'STACK', 'ズン＝ドー', 'パワーを-4000する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[-4000] {s.top_card.name}' for s in targets], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id, 'amount': 4000, 'reason': 'ズン＝ドー'})
register_trigger_handler('dm25rp3_016', 'ON_PLAY', _zundo_on_play, workstream=WS)
register_trigger_handler('dm25rp3_016', 'ON_GRAVE_LEAVE', _zundo_on_grave_leave, workstream=WS)
register_spec_override('dm25rp3_040', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _pitout_on_play_or_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    dests = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and _is_neo_or_evo_stack(s)]
    if not owner.graveyard or not dests:
        return True
    return _open_choice(engine, owner.player_id, 'W08_PITOUT_PICK_GRAVE', 'CARD', 'ZEROの邪道 ピットアウト', 'NEO/進化クリーチャーの下に置く墓地のカードを1枚選ぶ', candidates=list(owner.graveyard), candidate_labels=[f'[下に置く] {c.name}' for c in owner.graveyard], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})

def _on_pitout_pick_grave(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    if 0 <= idx < len(pc.candidates):
        card = pc.candidates[idx]
        dests = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s) and _is_neo_or_evo_stack(s)]
        if card in owner.graveyard and dests:
            _open_choice(engine, owner.player_id, 'W08_PITOUT_PICK_DEST', 'STACK', 'ZEROの邪道 ピットアウト', f'《{card.name}》を下に置く自分のNEOまたは進化クリーチャーを選ぶ', candidates=[s.top_card for s in dests], target_instance_ids=[s.instance_id for s in dests], candidate_labels=[f'[対象] {s.top_card.name}' for s in dests], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'owner_id': owner.player_id, 'card_uid': card.uid})
            return True
    engine._finish_effect_choice(pc)
    return True

def _on_pitout_pick_dest(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    card = next((c for c in owner.graveyard if c.uid == pc.meta['card_uid']), None)
    if card is not None and 0 <= idx < len(pc.target_instance_ids):
        dest = _find_stack(owner, pc.target_instance_ids[idx])
        if dest is not None and _remove_from_grave(engine, owner, card):
            card.tapped = False
            dest.add_under_cards([card])
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_040', 'ON_PLAY', _pitout_on_play_or_attack, workstream=WS)
register_trigger_handler('dm25rp3_040', 'ON_ATTACK', _pitout_on_play_or_attack, workstream=WS)
register_choice_handler('W08_PITOUT_PICK_GRAVE', _on_pitout_pick_grave)
register_choice_handler('W08_PITOUT_PICK_DEST', _on_pitout_pick_dest)
register_spec_override('dm25rp3_063', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _darkmolder_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    allies = [s for s in owner.battle_zone if _is_creature_stack(engine, owner, s)]
    if not allies:
        return True
    return _open_choice(engine, owner.player_id, 'W08_DARKMOLDER_SAC', 'STACK', '魔誕の翼ダークモルダー', '自分のクリーチャーを1体破壊してもよい（そうしたら相手は自身のクリーチャーを1体破壊）', candidates=[s.top_card for s in allies], target_instance_ids=[s.instance_id for s in allies], candidate_labels=[f'[破壊] {s.top_card.name}' for s in allies], allow_pass=True, pass_label='破壊しない', ctx=ctx, meta={'owner_id': owner.player_id, 'opp_id': _opp(engine, owner).player_id})

def _on_darkmolder_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    destroyed = False
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(owner, pc.target_instance_ids[idx])
        if tgt is not None:
            engine._destroy_stack(owner, tgt)
            destroyed = tgt not in owner.battle_zone
    if destroyed:
        opp_creatures = [s for s in target_opp.battle_zone if _is_creature_stack(engine, target_opp, s)]
        if opp_creatures:
            _open_choice(engine, target_opp.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', '魔誕の翼ダークモルダー', '破壊する自身のクリーチャーを1体選ぶ', candidates=[s.top_card for s in opp_creatures], target_instance_ids=[s.instance_id for s in opp_creatures], candidate_labels=[f'[破壊] {s.top_card.name}' for s in opp_creatures], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'opp_id': target_opp.player_id})
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp3_063', 'ON_PLAY', _darkmolder_on_play, workstream=WS)
register_choice_handler('W08_DARKMOLDER_SAC', _on_darkmolder_sac)
register_spec_override('dm25rp2_064', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)
register_trigger_handler('dm25rp2_064', 'ON_PLAY', lambda e, o, sc, ss, ctx: True, workstream=WS)

def _kyoi_no_tate_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    entered: ElementStack | None = ctx.get('entered_stack') or _find_stack(owner, ctx.get('entered_stack_id') or ctx.get('played_stack_id'))
    if source_card is None or source_card not in owner.graveyard or entered is None or (entered not in owner.battle_zone):
        return True
    if not _is_neo_or_evo_stack(entered):
        return True
    return _open_choice(engine, owner.player_id, 'W08_KYOI_TUCK', 'MODE', '～脅威の盾～', f'墓地の《～脅威の盾～》を《{entered.top_card.name}》の下に置いてもよい', candidate_labels=['下に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'card_uid': source_card.uid, 'dest_stack_id': entered.instance_id})

def _on_kyoi_tuck(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act['index']) == 0:
        owner = engine.state.players[pc.meta['owner_id']]
        card = next((c for c in owner.graveyard if c.uid == pc.meta['card_uid']), None)
        dest = _find_stack(owner, pc.meta['dest_stack_id'])
        if card is not None and dest is not None and _remove_from_grave(engine, owner, card):
            card.tapped = False
            dest.add_under_cards([card])
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp2_064', 'ON_ALLY_PLAY', _kyoi_no_tate_on_ally_play, workstream=WS)
register_choice_handler('W08_KYOI_TUCK', _on_kyoi_tuck)
register_spec_override('dm25rp2_065', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _samohars_on_bz_to_grave(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is not None and source_card not in owner.graveyard:
        return True
    _random_discard(engine, _opp(engine, owner), 1, by_opp_of=owner)
    return True

def _samohars_on_grave_put(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not (ctx.get('from_bz') or ctx.get('from_seal') or ctx.get('from_under')):
        return True
    if ctx.get('grave_owner_id') is not None and int(ctx['grave_owner_id']) != owner.player_id:
        return True
    if source_card is None or source_card.uid not in (ctx.get('card_uids') or []):
        return True
    return _samohars_on_bz_to_grave(engine, owner, source_card, source_stack, ctx)
register_trigger_handler('dm25rp2_065', 'ON_GRAVE_PUT', _samohars_on_grave_put, workstream=WS)
register_trigger_handler('dm25rp2_065', 'ON_DESTROY', _samohars_on_bz_to_grave, workstream=WS)
register_trigger_handler('dm25rp2_065', 'ON_LEAVE', lambda e, o, sc, ss, ctx: True if ctx.get('reason') == 'DESTROY' else _samohars_on_bz_to_grave(e, o, sc, ss, ctx), workstream=WS)
register_spec_override('dm25rp1_065', lambda cd, sp: patch_spec(sp, actions=()), workstream=WS)

def _senmen_open_fire(engine: 'BattleEngine', owner: 'PlayerZoneState', ret_phase: str, ret_dp: int) -> bool:
    fire_cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and bool(c.card_def.civs & Civ.FIRE)]
    if not fire_cands:
        return False
    _open_choice(engine, owner.player_id, 'W08_RECOVER_GRAVE_TO_HAND', 'CARD', 'センメン＝メンダーソン', '火のクリーチャーを1体まで、自分の墓地から手札に戻してもよい', candidates=fire_cands, candidate_labels=[f'[火回収] {c.name}' for c in fire_cands], allow_pass=True, pass_label='戻さない', ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'owner_id': owner.player_id})
    return True

def _senmen_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    water_cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and bool(c.card_def.civs & Civ.WATER)]
    if water_cands:
        return _open_choice(engine, owner.player_id, 'W08_SENMEN_WATER', 'CARD', 'センメン＝メンダーソン', '水のクリーチャーを1体まで、自分の墓地から手札に戻してもよい', candidates=water_cands, candidate_labels=[f'[水回収] {c.name}' for c in water_cands], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'owner_id': owner.player_id})
    _senmen_open_fire(engine, owner, ctx.get('return_phase') or engine.state.phase, ctx.get('return_decision_player', owner.player_id))
    return True

def _on_senmen_water(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(pc.candidates):
            c = pc.candidates[idx]
            if _remove_from_grave(engine, owner, c):
                c.tapped = False
                owner.hand.append(c)
    if _senmen_open_fire(engine, owner, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp1_065', 'ON_PLAY', _senmen_on_play, workstream=WS)
register_choice_handler('W08_SENMEN_WATER', _on_senmen_water)
register_spec_override('dm25rp1_066', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _saturn_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is not None and player.player_id == h_owner.player_id:
        if card.card_def.card_type == CardType.CREATURE and bool(card.card_def.civs & (Civ.WATER | Civ.DARKNESS | Civ.FIRE)) and (h_stack.used_once_per_turn.get('saturn_cost_mod') != engine.state.global_turn):
            return max(1, cost - 1)
    return cost

def _saturn_on_ally_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    entered = ctx.get('entered_stack') or _find_stack(owner, ctx.get('entered_stack_id') or ctx.get('played_stack_id'))
    if entered is None or entered is source_stack:
        return True
    if ctx.get('was_summoned') is False or getattr(entered, 'was_summoned', None) is False:
        return True
    if not bool(entered.top_card.card_def.civs & (Civ.WATER | Civ.DARKNESS | Civ.FIRE)):
        return True
    if source_stack is None or source_stack.used_once_per_turn.get('saturn_cost_mod') == engine.state.global_turn:
        return True
    if any((not m.tapped for m in owner.mana_zone)):
        return _open_choice(engine, owner.player_id, 'W08_SATURN_OPT_USE', 'MODE', '奇跡妖精サートゥル', f'《{entered.top_card.name}》の召喚にコスト-1を使用しますか？', candidate_labels=['コスト-1を使う（このターン使用済み）', '使わない（温存して1マナタップ）'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'source_stack_id': source_stack.instance_id})
    mark_once_per_turn(engine, source_stack, owner.player_id, 'saturn_cost_mod')
    return True

def _on_saturn_opt_use(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    src_stk = _find_stack(owner, pc.meta.get('source_stack_id'))
    if int(act['index']) == 0:
        mark_once_per_turn(engine, src_stk, owner.player_id, 'saturn_cost_mod')
    else:
        for m in owner.mana_zone:
            if not m.tapped:
                m.tapped = True
                break
        engine.state.event_log.append('  -> 奇跡妖精サートゥル: コスト-1を温存（1マナタップ）')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp1_066', 'COST_MOD', _saturn_cost_mod, workstream=WS)
register_trigger_handler('dm25rp1_066', 'ON_ALLY_PLAY', _saturn_on_ally_play, workstream=WS)
register_choice_handler('W08_SATURN_OPT_USE', _on_saturn_opt_use)
register_spec_override('spdeck13_010', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _gachack2_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp, untapped_only=True)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_GACHACK2_DESTROY', 'STACK', '機怪人形ガチャック2', '破壊する相手のアンタップしているクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}（コスト{s.top_card.card_def.cost}）' for s in targets], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'opp_id': opp.player_id})

def _on_gachack2_destroy(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    chosen_cost = None
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
        if tgt is not None:
            chosen_cost = tgt.top_card.card_def.cost
            engine._destroy_stack(target_opp, tgt)
    if chosen_cost is not None:
        can_non_evo = len(owner.battle_zone) < MAX_BZ_SLOTS
        cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= chosen_cost and (not c.card_def.is_pure_evolution() and can_non_evo or bool(engine._find_neo_evo_targets(owner, c.card_def)))]
        if cands:
            _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', '機怪人形ガチャック2', f'コスト{chosen_cost}以下のクリーチャーを1体、自分の墓地から出す', candidates=cands, candidate_labels=[f'[蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'owner_id': owner.player_id, 'allow_evo': True})
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('spdeck13_010', 'ON_PLAY', _gachack2_on_play, workstream=WS)
register_choice_handler('W08_GACHACK2_DESTROY', _on_gachack2_destroy)
register_spec_override('promoy24_spd1211', lambda cd, sp: patch_spec(sp, slayer=False, grant_tapped_slayer=True, actions=()), workstream=WS)
register_static_hook('promoy24_spd1211', 'SLAYER', lambda e, owner, target, h_owner, h_stack: owner.player_id == h_owner.player_id and target.tapped and _is_creature_stack(e, owner, target), workstream=WS)

def _opt_draw_1(source_name: str):

    def _handler(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if not owner.deck:
            return True
        return _open_choice(engine, owner.player_id, 'W08_OPT_DRAW_1', 'MODE', source_name, 'カードを1枚引いてもよい', candidate_labels=['カードを1枚引く', '引かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
    return _handler

def _on_opt_draw_1(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act['index']) == 0:
        owner = engine.state.players[pc.meta['owner_id']]
        engine._draw(owner, 1)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_spd1211', 'ON_ALLY_DESTROY', _opt_draw_1('ジョーロー＝スイーロ'), workstream=WS)
register_trigger_handler('promoy24_spd1211', 'ON_DESTROY', _opt_draw_1('ジョーロー＝スイーロ'), workstream=WS)
register_choice_handler('W08_OPT_DRAW_1', _on_opt_draw_1)
register_spec_override('promoy24_spd1209', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _hanma_open_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', opp: 'PlayerZoneState', ret_phase: str, ret_dp: int) -> bool:
    gcount = len(owner.graveyard)
    targets = _targetable_opp_creatures(engine, opp, less_than_cost=gcount)
    if not targets:
        return False
    _open_choice(engine, owner.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', 'ハンマ＝ダンマ', f'コストが{gcount}より小さい相手のクリーチャーを1体選び、破壊する', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}（コスト{s.top_card.card_def.cost}）' for s in targets], allow_pass=False, ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'opp_id': opp.player_id})
    return True

def _hanma_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        return _open_choice(engine, owner.player_id, 'W08_HANMA_MILL', 'MODE', 'ハンマ＝ダンマ', '自分の山札の上から3枚を墓地に置いてもよい', candidate_labels=['山札の上から3枚を墓地に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})
    _hanma_open_destroy(engine, owner, _opp(engine, owner), ctx.get('return_phase') or engine.state.phase, ctx.get('return_decision_player', owner.player_id))
    return True

def _on_hanma_mill(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if int(act['index']) == 0:
        _mill_cards(engine, owner, 3)
    if _hanma_open_destroy(engine, owner, _opp(engine, owner), pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_spd1209', 'ON_PLAY', _hanma_on_play, workstream=WS)
register_choice_handler('W08_HANMA_MILL', _on_hanma_mill)
register_spec_override('promoy25_109', lambda cd, sp: patch_spec(sp, breakers=3, j_climb=0, actions=()), workstream=WS)
register_trigger_handler('promoy25_109', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _open_j_climb_choice(e, o, ss, 8, ctx), workstream=WS)
register_spec_override('promoy24_003', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _korok_open_destroy(engine: 'BattleEngine', owner: 'PlayerZoneState', from_grave: bool, ret_phase: str, ret_dp: int) -> bool:
    if not from_grave:
        return False
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return False
    _open_choice(engine, owner.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', '技悪 コロック＝ギーゼン', '墓地から出たため、相手のクリーチャーを1体選び破壊する', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}' for s in targets], allow_pass=False, ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'opp_id': opp.player_id})
    return True

def _korok_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    from_grave = bool(ctx.get('from_zone') in ('GRAVE', 'GRAVE_SUMMON') or (source_stack is not None and getattr(source_stack, 'entered_from_zone', '') in ('GRAVE', 'GRAVE_SUMMON')))
    dark_cands = [c for c in owner.graveyard if bool(c.card_def.civs & Civ.DARKNESS)]
    if dark_cands:
        return _open_choice(engine, owner.player_id, 'W08_KOROK_RECOVER', 'CARD', '技悪 コロック＝ギーゼン', '闇のカードを1枚、自分の墓地から手札に戻してもよい', candidates=dark_cands, candidate_labels=[f'[闇回収] {c.name}' for c in dark_cands], allow_pass=True, pass_label='戻さない', ctx=ctx, meta={'owner_id': owner.player_id, 'from_grave': from_grave})
    _korok_open_destroy(engine, owner, from_grave, ctx.get('return_phase') or engine.state.phase, ctx.get('return_decision_player', owner.player_id))
    return True

def _on_korok_recover(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(pc.candidates):
            c = pc.candidates[idx]
            if _remove_from_grave(engine, owner, c):
                c.tapped = False
                owner.hand.append(c)
    if _korok_open_destroy(engine, owner, bool(pc.meta.get('from_grave', False)), pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('promoy24_003', 'ON_PLAY', _korok_on_play, workstream=WS)
register_choice_handler('W08_KOROK_RECOVER', _on_korok_recover)
register_spec_override('dm26rp4_dm001', lambda cd, sp: patch_spec(sp, night_rush_cost=4, night_rush_civs=Civ.DARKNESS, blocker=True, breakers=2, battle_send_to_abyss=True, abyss_leave_discard_2=False, on_break_revive_abyss_max_cost=None, actions=()), workstream=WS)

def _abyssgard_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_ABYSSGARD_SEND_ABYSS', 'STACK', 'アビスガルド＝ジャシン帝', '深淵送りにする相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[深淵送り] {s.top_card.name}' for s in targets], allow_pass=False, ctx=ctx, meta={'opp_id': opp.player_id})

def _on_abyssgard_send_abyss(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    target_opp = engine.state.players[pc.meta['opp_id']]
    if 0 <= idx < len(pc.target_instance_ids):
        tgt = _find_stack(target_opp, pc.target_instance_ids[idx])
        if tgt is not None:
            engine._send_to_abyss(target_opp, tgt, 'アビスガルド＝ジャシン帝')
    engine._finish_effect_choice(pc)
    return True

def _abyssgard_on_break(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return True
    cands = [c for c in owner.graveyard if _is_element_card(c.card_def) and _is_abyss(c.card_def) and (c.card_def.cost <= 5) and (not c.card_def.is_pure_evolution() or any((s.can_be_evolved_on(c.card_def, is_creature_override=engine._is_stack_creature(owner, s)) for s in owner.battle_zone if not s.is_sealed)))]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', 'アビスガルド＝ジャシン帝', 'コスト5以下のアビスを1つ、自分の墓地から出してもよい（相手プレイヤー攻撃可・ターン終了時山札下）', candidates=cands, candidate_labels=[f'[蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'owner_id': owner.player_id, 'attack_player_this_turn': True, 'deck_bottom_at_eot': True, 'allow_evo': True})

def _capture_active_leave_ctx(engine: 'BattleEngine') -> dict[str, Any]:
    raw = getattr(engine.state, '_w07_active_leave_ctx', None) or getattr(engine.state, '_active_leave_ctx', None)
    return dict(raw) if isinstance(raw, dict) else {'kind': 'DESTROY'}

def _reapply_w08_leave_after_pass(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, leave_ctx: dict[str, Any] | None) -> None:
    if target not in owner.battle_zone:
        return
    ctx = leave_ctx if isinstance(leave_ctx, dict) else {}
    kind = str(ctx.get('kind', 'DESTROY')).upper()
    if kind in ('BOUNCE', 'HAND'):
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        for c in target.all_cards():
            c.tapped = False
            owner.hand.append(c)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    elif kind == 'MANA':
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
        for c in target.all_cards():
            c.tapped = False
            engine._put_to_mana(owner, c)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    elif kind in ('DECK', 'DECK_BOTTOM', 'DECK_TOP'):
        engine._restore_copied_card(target)
        owner.battle_zone.remove(target)
        owner.cannot_leave_until.pop(target.instance_id, None)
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
        face_up = bool(ctx.get('face_up', False))
        for c in target.all_cards():
            c.tapped = False
            owner.shields.append(c)
            if face_up:
                owner.face_up_shield_uids.add(c.uid)
        engine._enqueue_trigger(owner_id=owner.player_id, trigger_type='ON_LEAVE', source_card=target.top_card, source_stack_id=target.instance_id)
    else:
        engine._destroy_stack(owner, target)

def _abyssgard_leave_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack | None) -> bool:
    if h_stack is None or h_stack not in owner.battle_zone:
        return False
    if not _is_abyss(target.top_card.card_def) or len(owner.hand) < 2:
        return False
    declined: set[int] = getattr(engine.state, '_w08_abyssgard_declined_ids', set())
    if target.instance_id in declined:
        return False
    if engine.state.phase == 'GAME_OVER':
        return False
    _open_choice(engine, owner.player_id, 'W08_ABYSSGARD_LEAVE_REPL', 'CARD', 'アビスガルド＝ジャシン帝', f'《{target.top_card.name}》が離れるかわりに捨てる手札を選ぶ（1枚目／2枚）', candidates=list(owner.hand), candidate_labels=[f'[捨てる 1/2] {c.name}' for c in owner.hand], allow_pass=True, pass_label='捨てない（離れる）', meta={'owner_id': owner.player_id, 'target_id': target.instance_id, 'step': 1, 'leave_ctx': _capture_active_leave_ctx(engine)})
    return True

def _on_abyssgard_leave_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    target = _find_stack(owner, pc.meta['target_id'])
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        if target is not None and target in owner.battle_zone:
            declined = getattr(engine.state, '_w08_abyssgard_declined_ids', None)
            if declined is None:
                declined = set()
                setattr(engine.state, '_w08_abyssgard_declined_ids', declined)
            declined.add(target.instance_id)
            try:
                _reapply_w08_leave_after_pass(engine, owner, target, pc.meta.get('leave_ctx'))
            finally:
                declined.discard(target.instance_id)
        return True
    idx = int(act['index'])
    if pc.meta.get('step') == 1:
        first_uid = pc.candidates[idx].uid if 0 <= idx < len(pc.candidates) else None
        rem_hand = [c for c in owner.hand if c.uid != first_uid]
        if first_uid is not None and rem_hand:
            _open_choice(engine, owner.player_id, 'W08_ABYSSGARD_LEAVE_REPL', 'CARD', 'アビスガルド＝ジャシン帝', f"《{(target.top_card.name if target else '')}》が離れるかわりに捨てる手札を選ぶ（2枚目／2枚）", candidates=rem_hand, candidate_labels=[f'[捨てる 2/2] {c.name}' for c in rem_hand], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'owner_id': owner.player_id, 'target_id': pc.meta['target_id'], 'step': 2, 'first_uid': first_uid, 'leave_ctx': pc.meta.get('leave_ctx')})
            return True
        engine._finish_effect_choice(pc)
        return True
    first_c = next((c for c in owner.hand if c.uid == pc.meta.get('first_uid')), None)
    second_c = pc.candidates[idx] if 0 <= idx < len(pc.candidates) else None
    if first_c is not None:
        _discard_card(engine, owner, first_c)
    if second_c is not None and second_c in owner.hand:
        _discard_card(engine, owner, second_c)
    engine.state.event_log.append(f"  -> アビスガルド＝ジャシン帝置換: 手札を2枚捨て《{(target.top_card.name if target else '')}》は場にとどまる")
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_dm001', 'ON_PLAY', _abyssgard_on_play, workstream=WS)
register_trigger_handler('dm26rp4_dm001', 'ON_BREAK', _abyssgard_on_break, workstream=WS)
register_replacement_hook('dm26rp4_dm001', 'ON_DESTROY', _abyssgard_leave_repl, workstream=WS)
register_replacement_hook('dm26rp4_dm001', 'ON_LEAVE', _abyssgard_leave_repl, workstream=WS)
register_choice_handler('W08_ABYSSGARD_SEND_ABYSS', _on_abyssgard_send_abyss)
register_choice_handler('W08_ABYSSGARD_LEAVE_REPL', _on_abyssgard_leave_repl)
register_spec_override('dm26rp4_s004', lambda cd, sp: patch_spec(sp, guard_strike=True, night_rush_cost=4, night_rush_civs=Civ.DARKNESS, powered_breaker=True, power_bonus_per_empty_hand_player=5000, actions=()), workstream=WS)
register_trigger_handler('dm26rp4_s004', 'ON_PLAY', lambda e, o, sc, ss, ctx: _start_apnap_discard(e, '邪龍 ジャデンカ', ctx), workstream=WS)
register_trigger_handler('dm26rp4_s004', 'ON_ATTACK', lambda e, o, sc, ss, ctx: _start_apnap_discard(e, '邪龍 ジャデンカ', ctx), workstream=WS)
register_trigger_handler('dm26rp4_s004', 'ON_OPP_DESTROY', _opt_draw_1('邪龍 ジャデンカ'), workstream=WS)
register_trigger_handler('dm26rp4_s004', 'ON_OPP_DISCARD', _opt_draw_1('邪龍 ジャデンカ'), workstream=WS)
register_spec_override('dm26rp4_004', lambda cd, sp: patch_spec(sp, blocker=True, breakers=2, actions=()), workstream=WS)

def _abysshel_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    return _open_choice(engine, owner.player_id, 'W08_ABYSSHEL_DISCARD', 'CARD', '深淵女帝 アビスヘル＝ナーヴィ', '自分の手札を1枚捨ててもよい（そうしたら相手のクリーチャーを1体選び、破壊する）', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=True, pass_label='捨てない', ctx=ctx, meta={'owner_id': owner.player_id, 'opp_id': _opp(engine, owner).player_id})

def _on_abysshel_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    target_opp = engine.state.players[pc.meta['opp_id']]
    discarded = False
    if 0 <= idx < len(pc.candidates):
        discarded = _discard_card(engine, owner, pc.candidates[idx])
    if discarded:
        targets = _targetable_opp_creatures(engine, target_opp)
        if targets:
            _open_choice(engine, owner.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', '深淵女帝 アビスヘル＝ナーヴィ', '破壊する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}' for s in targets], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, meta={'opp_id': target_opp.player_id})
            return True
    engine._finish_effect_choice(pc)
    return True

def _abysshel_on_self_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id or len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return True
    if ctx.get('discarded_owner_id') is not None and int(ctx['discarded_owner_id']) != owner.player_id:
        return True
    disc_cards: list[CardInstance] = []
    if ctx.get('discarded_card') is not None:
        disc_cards.append(ctx['discarded_card'])
    elif ctx.get('card_uids'):
        uid_set = set(ctx['card_uids'])
        disc_cards.extend((c for c in owner.graveyard if c.uid in uid_set))
    if not any(('ジャシン' in c.name for c in disc_cards)):
        return True
    cands = [c for c in owner.graveyard if _is_element_card(c.card_def) and _is_abyss(c.card_def) and (c.card_def.cost <= 7) and (not c.card_def.is_pure_evolution() or any((s.can_be_evolved_on(c.card_def, is_creature_override=engine._is_stack_creature(owner, s)) for s in owner.battle_zone if not s.is_sealed)))]
    if not cands:
        return True
    gt = engine.state.global_turn
    if source_stack is not None and source_stack.used_once_per_turn.get('abysshel_jashin_discard') == gt:
        return True
    if source_stack is None and owner.used_once_per_turn.get('abysshel_jashin_discard') == gt:
        return True
    return _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', '深淵女帝 アビスヘル＝ナーヴィ', 'コスト7以下のアビスを1つ、自分の墓地から出してもよい（相手プレイヤー攻撃可・ターン終了時山札下）', candidates=cands, candidate_labels=[f'[蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'owner_id': owner.player_id, 'attack_player_this_turn': True, 'deck_bottom_at_eot': True, 'allow_evo': True, 'mark_once_key': 'abysshel_jashin_discard', 'source_stack_id': source_stack.instance_id if source_stack is not None else None})

def _abysshel_leave_repl(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_stack: ElementStack | None) -> bool:
    if h_stack is None or target is not h_stack:
        return False
    declined: set[int] = getattr(engine.state, '_w08_abysshel_declined_ids', set())
    if target.instance_id in declined:
        return False
    other_abysses = [s for s in list(owner.battle_zone) if s is not h_stack and (not s.is_sealed) and _is_abyss(s.top_card.card_def)]
    if not other_abysses:
        return False
    if engine.state.phase == 'GAME_OVER':
        return False
    _open_choice(engine, owner.player_id, 'W08_ABYSSHEL_LEAVE_REPL', 'STACK', '深淵女帝 アビスヘル＝ナーヴィ', '離れるかわりに破壊する他のアビスを1つ選んでもよい', candidates=[s.top_card for s in other_abysses], target_instance_ids=[s.instance_id for s in other_abysses], candidate_labels=[f'[身代わり破壊] {s.top_card.name}' for s in other_abysses], allow_pass=True, pass_label='破壊しない（離れる）', meta={'owner_id': owner.player_id, 'target_id': target.instance_id, 'leave_ctx': _capture_active_leave_ctx(engine)})
    return True

def _on_abysshel_leave_repl(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    target = _find_stack(owner, pc.meta['target_id'])
    engine._finish_effect_choice(pc)
    if act.get('kind') != 'PASS' and act.get('action') != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(pc.target_instance_ids):
            other = _find_stack(owner, pc.target_instance_ids[idx])
            if other is not None and other in owner.battle_zone:
                engine._destroy_stack(owner, other, by_replacement=True)
                if other not in owner.battle_zone:
                    engine.state.event_log.append(f'  -> 深淵女帝 アビスヘル＝ナーヴィ置換: 他のアビス《{other.top_card.name}》を破壊し場にとどまる')
                    return True
    if target is not None and target in owner.battle_zone:
        declined = getattr(engine.state, '_w08_abysshel_declined_ids', None)
        if declined is None:
            declined = set()
            setattr(engine.state, '_w08_abysshel_declined_ids', declined)
        declined.add(target.instance_id)
        try:
            _reapply_w08_leave_after_pass(engine, owner, target, pc.meta.get('leave_ctx'))
        finally:
            declined.discard(target.instance_id)
    return True
register_trigger_handler('dm26rp4_004', 'ON_PLAY', _abysshel_on_play, workstream=WS)
register_trigger_handler('dm26rp4_004', 'ON_SELF_DISCARD', _abysshel_on_self_discard, workstream=WS)
register_replacement_hook('dm26rp4_004', 'ON_DESTROY', _abysshel_leave_repl, workstream=WS)
register_replacement_hook('dm26rp4_004', 'ON_LEAVE', _abysshel_leave_repl, workstream=WS)
register_choice_handler('W08_ABYSSHEL_DISCARD', _on_abysshel_discard)
register_choice_handler('W08_ABYSSHEL_LEAVE_REPL', _on_abysshel_leave_repl)
register_spec_override('dm26rp4_014', lambda cd, sp: patch_spec(sp, breakers=2, grant_grave_abyss_night_rush_cost=4, grant_grave_abyss_night_rush_civs=Civ.DARKNESS, actions=()), workstream=WS)

def _hanebashi_minus_all(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp(engine, owner)
    for s in list(opp.battle_zone):
        if _is_creature_stack(engine, opp, s):
            s.power_mod_turn -= 2000
    engine._check_state_based_actions()
    return True

def _hanebashi_on_self_discard(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        uids = ctx.get('card_uids') or []
        if source_card is None or source_card.uid not in uids:
            return True
    return _hanebashi_minus_all(engine, owner, source_card, source_stack, ctx)
register_trigger_handler('dm26rp4_014', 'ON_PLAY', _hanebashi_minus_all, workstream=WS)
register_trigger_handler('dm26rp4_014', 'ON_SELF_DISCARD', _hanebashi_on_self_discard, workstream=WS)
register_spec_override('dm26rp4_015', lambda cd, sp: patch_spec(sp, breakers=2, actions=()), workstream=WS)

def _wakyu_on_abyss_enter(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    entered: ElementStack | None = ctx.get('entered_stack') or _find_stack(owner, ctx.get('entered_stack_id') or ctx.get('played_stack_id')) or source_stack
    if entered is not None and (not _is_abyss(entered.top_card.card_def)):
        return True
    ref_cost = int(ctx.get('entered_cost') if ctx.get('entered_cost') is not None else entered.top_card.card_def.cost if entered is not None else source_card.card_def.cost if source_card else 5)
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp, max_cost=ref_cost)
    if not targets:
        return True
    return _open_choice(engine, owner.player_id, 'W08_DESTROY_OPP_STACK', 'STACK', 'ワキュー＝ワーキュ', f'コスト{ref_cost}以下の相手のクリーチャーを1体選び、破壊してもよい', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[破壊] {s.top_card.name}（コスト{s.top_card.card_def.cost}）' for s in targets], allow_pass=True, pass_label='破壊しない', ctx=ctx, meta={'opp_id': opp.player_id})

def _wakyu_on_abyss_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    attacker: ElementStack | None = ctx.get('attacking_stack') or _find_stack(owner, ctx.get('attacker_id')) or source_stack
    if attacker is not None and (not _is_abyss(attacker.top_card.card_def)):
        return True
    if not owner.deck:
        return True
    return _open_choice(engine, owner.player_id, 'W08_OPT_MILL_2', 'MODE', 'ワキュー＝ワーキュ', '自分の山札の上から2枚を墓地に置いてもよい', candidate_labels=['山札の上から2枚を墓地に置く', '置かない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id})

def _on_opt_mill_2(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act['index']) == 0:
        owner = engine.state.players[pc.meta['owner_id']]
        _mill_cards(engine, owner, 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_015', 'ON_PLAY', _wakyu_on_abyss_enter, workstream=WS)
register_trigger_handler('dm26rp4_015', 'ON_ALLY_PLAY', _wakyu_on_abyss_enter, workstream=WS)
register_trigger_handler('dm26rp4_015', 'ON_ATTACK', _wakyu_on_abyss_attack, workstream=WS)
register_trigger_handler('dm26rp4_015', 'ON_ALLY_ATTACK', _wakyu_on_abyss_attack, workstream=WS)
register_choice_handler('W08_OPT_MILL_2', _on_opt_mill_2)
register_spec_override('dm26rp4_016', lambda cd, sp: patch_spec(sp, blocker=True, actions=()), workstream=WS)

def _yagura_cost_mod(engine: 'BattleEngine', player: 'PlayerZoneState', card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: 'PlayerZoneState', h_stack: ElementStack | None) -> int:
    if h_stack is None and card.card_def.card_id == 'dm26rp4_016':
        other_hand = [c for c in player.hand if c.uid != card.uid]
        if other_hand:
            return max(1, cost - 2)
    return cost
register_static_hook('dm26rp4_016', 'COST_MOD', _yagura_cost_mod, workstream=WS)

def _yagura_open_minus_12000(engine: 'BattleEngine', owner: 'PlayerZoneState', ret_phase: str, ret_dp: int) -> bool:
    opp = _opp(engine, owner)
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return False
    _open_choice(engine, owner.player_id, 'W08_POWER_MINUS_4000', 'STACK', 'ヤー＝グラー', 'パワーを-12000する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], candidate_labels=[f'[-12000] {s.top_card.name}' for s in targets], allow_pass=False, ctx={'return_phase': ret_phase, 'return_decision_player': ret_dp}, meta={'opp_id': opp.player_id, 'amount': 12000, 'reason': 'ヤー＝グラー'})
    return True

def _yagura_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    fz = ctx.get('from_zone') or (getattr(source_stack, 'entered_from_zone', None) if source_stack is not None else None)
    if fz not in _NON_SUMMON_ZONES and ctx.get('was_summoned') is not False and owner.hand:
        base_cost = source_card.card_def.cost if source_card is not None else 6
        extra_cost = min(2, max(0, base_cost - 1))
        untapped_cnt = sum((1 for m in owner.mana_zone if not m.tapped))
        can_pay_normal = untapped_cnt >= extra_cost
        return _open_choice(engine, owner.player_id, 'W08_YAGURA_COST_DISCARD', 'CARD', 'ヤー＝グラー', '召喚コスト-2軽減の代償として捨てる自分の手札を1枚選ぶ', candidates=list(owner.hand), candidate_labels=[f'[捨てる] {c.name}' for c in owner.hand], allow_pass=can_pay_normal, pass_label=f'捨てない（通常コストで召喚・残り{extra_cost}マナをタップ）', ctx=ctx, meta={'owner_id': owner.player_id, 'extra_cost': extra_cost})
    _yagura_open_minus_12000(engine, owner, ctx.get('return_phase') or engine.state.phase, ctx.get('return_decision_player', owner.player_id))
    return True

def _on_yagura_cost_discard(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    owner = engine.state.players[pc.meta['owner_id']]
    if act.get('kind') == 'PASS' or act.get('action') == 'PASS':
        extra = int(pc.meta.get('extra_cost', 2))
        tapped_n = 0
        for m in owner.mana_zone:
            if not m.tapped and tapped_n < extra:
                m.tapped = True
                tapped_n += 1
        engine.state.event_log.append(f'  -> ヤー＝グラー: 通常コストで召喚（+{tapped_n}マナタップ）')
    else:
        idx = int(act['index'])
        if 0 <= idx < len(pc.candidates):
            _discard_card(engine, owner, pc.candidates[idx])
    if _yagura_open_minus_12000(engine, owner, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else owner.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_016', 'ON_PLAY', _yagura_on_play, workstream=WS)
register_choice_handler('W08_YAGURA_COST_DISCARD', _on_yagura_cost_discard)
register_spec_override('dm26rp4_034', lambda cd, sp: patch_spec(sp, blocker=True, cc_mill_self_revive=False, civil_count_threshold=2, civil_count_civ=Civ.DARKNESS, actions=()), workstream=WS)

def _coburn_on_mill(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_card is None or source_card not in owner.graveyard or len(owner.battle_zone) >= MAX_BZ_SLOTS:
        return True
    if owner.civil_count(Civ.DARKNESS) < 2:
        return True
    return _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', 'コバーン＝バーンヘイン', 'シビルカウント2: 墓地から《コバーン＝バーンヘイン》を出してもよい', candidates=[source_card], candidate_labels=[f'[墓地から出す] {source_card.name}'], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'owner_id': owner.player_id})
register_trigger_handler('dm26rp4_034', 'ON_MILL', _coburn_on_mill, workstream=WS)
register_spec_override('dm26rp4_035', lambda cd, sp: patch_spec(sp, night_rush_cost=4, night_rush_civs=Civ.DARKNESS, actions=()), workstream=WS)

def _shell_fuitel_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    can_non_evo = len(owner.battle_zone) < MAX_BZ_SLOTS
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 3 and (not c.card_def.is_pure_evolution() and can_non_evo or bool(engine._find_neo_evo_targets(owner, c.card_def)))]
    if not cands:
        return True
    return _open_choice(engine, owner.player_id, 'W08_REVIVE_CREATURE_FROM_GRAVE', 'CARD', 'シェル＝フイテル', 'コスト3以下のクリーチャーを1体、自分の墓地から出してもよい', candidates=cands, candidate_labels=[f'[蘇生] {c.name}（コスト{c.card_def.cost}）' for c in cands], allow_pass=True, pass_label='出さない', ctx=ctx, meta={'owner_id': owner.player_id, 'allow_evo': True})
register_trigger_handler('dm26rp4_035', 'ON_PLAY', _shell_fuitel_on_play, workstream=WS)
register_spec_override('dm26rp4_036', lambda cd, sp: patch_spec(sp, shield_trigger=True, actions=()), workstream=WS)

def _naginata_on_turn_start(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    return _open_choice(engine, owner.player_id, 'W08_NAGINATA_SAC', 'MODE', 'ナギナタ＝ギナタ', 'このクリーチャーを破壊してもよい（そうしたら相手の手札を2枚見ないで選び、捨てさせる）', candidate_labels=['このクリーチャーを破壊する', '破壊しない'], allow_pass=False, ctx=ctx, meta={'owner_id': owner.player_id, 'stack_id': source_stack.instance_id})

def _on_naginata_sac(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    if int(act['index']) == 0:
        owner = engine.state.players[pc.meta['owner_id']]
        stk = _find_stack(owner, pc.meta['stack_id'])
        if stk is not None:
            engine._destroy_stack(owner, stk)
            if stk not in owner.battle_zone:
                _random_discard(engine, _opp(engine, owner), 2, by_opp_of=owner)
    if engine.state.pending_choice is None:
        engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_036', 'ON_TURN_START', _naginata_on_turn_start, workstream=WS)
register_choice_handler('W08_NAGINATA_SAC', _on_naginata_sac)
register_spec_override('dm26rp4_060', lambda cd, sp: patch_spec(sp, night_rush_cost=3, night_rush_civs=Civ.DARKNESS, breakers=2, actions=()), workstream=WS)

def _waya_can_attack(engine: 'BattleEngine', owner: 'PlayerZoneState', target: ElementStack, h_owner: 'PlayerZoneState', h_stack: ElementStack) -> bool | None:
    if target is h_stack and getattr(target, 'can_attack_player_only_turn', -1) == owner.turn_count:
        return True
    return None
register_static_hook('dm26rp4_060', 'CAN_ATTACK', _waya_can_attack, workstream=WS)
register_spec_override('dm26rp4_061', lambda cd, sp: patch_spec(sp, guard_strike=True, actions=()), workstream=WS)

def _hyotan_on_play(engine: 'BattleEngine', owner: 'PlayerZoneState', source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    revealed: list[CardInstance] = []
    for _ in range(3):
        if not owner.deck:
            break
        revealed.append(owner.deck.pop(0))
    if not revealed:
        return True
    abyss_cards = [c for c in revealed if _is_abyss(c.card_def)]
    others = [c for c in revealed if not _is_abyss(c.card_def)]
    if abyss_cards:
        for c in abyss_cards:
            c.tapped = False
            owner.graveyard.append(c)
        engine._on_cards_put_to_grave(owner, abyss_cards)
        _notify_milled_cards(engine, owner, abyss_cards)
    if len(others) <= 1:
        for c in others:
            c.tapped = False
            owner.deck.append(c)
        return True
    return _open_choice(engine, owner.player_id, 'W08_HYOTAN_BOTTOM_ORDER', 'CARD', 'ヒョウタン＝ヒョウサン', '山札の下に置く順序を選ぶ（最初に選んだカードが上側）', candidates=list(others), candidate_labels=[f'[山札下へ] {c.name}' for c in others], allow_pass=False, ctx=ctx, pool=list(others), meta={'owner_id': owner.player_id})

def _on_hyotan_bottom_order(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    owner = engine.state.players[pc.meta['owner_id']]
    remaining = list(pc.pool)
    if 0 <= idx < len(remaining):
        chosen = remaining.pop(idx)
        chosen.tapped = False
        owner.deck.append(chosen)
    if len(remaining) == 1:
        last = remaining[0]
        last.tapped = False
        owner.deck.append(last)
        engine._finish_effect_choice(pc)
        return True
    if len(remaining) > 1:
        _open_choice(engine, owner.player_id, 'W08_HYOTAN_BOTTOM_ORDER', 'CARD', 'ヒョウタン＝ヒョウサン', '次に山札の下に置くカードを選ぶ', candidates=list(remaining), candidate_labels=[f'[山札下へ] {c.name}' for c in remaining], allow_pass=False, ctx={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player}, pool=list(remaining), meta={'owner_id': owner.player_id})
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_061', 'ON_PLAY', _hyotan_on_play, workstream=WS)
register_choice_handler('W08_HYOTAN_BOTTOM_ORDER', _on_hyotan_bottom_order)
register_spec_override('dm26rp4_062', lambda cd, sp: patch_spec(sp, sacrifice_for_abyss_cost_minus=2, actions=()), workstream=WS)
