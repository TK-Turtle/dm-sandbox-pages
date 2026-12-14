from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice, PlayerZoneState
from src.battle.cards.registry import mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_executor import execute_triggered_effects, get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
WS = 'W02_twinpact_and_hyper'
_FIVE_CIVS: tuple[Civ, ...] = (Civ.LIGHT, Civ.WATER, Civ.DARKNESS, Civ.FIRE, Civ.NATURE)

def _is_hyper(engine: 'BattleEngine', owner: PlayerZoneState, stack: ElementStack | None, ctx: dict[str, Any] | None=None) -> bool:
    if ctx and ctx.get('force_hyper'):
        return True
    if stack is None or stack.is_sealed:
        return False
    return stack.is_hyper_active(owner.turn_count, engine.state.global_turn)

def _is_twinpact(card: CardInstance) -> bool:
    cd = card.card_def
    return cd.spell_side_cost is not None or bool(cd.spell_side_text)

def _until_my_next_turn(engine: 'BattleEngine', owner: PlayerZoneState) -> int:
    st = engine.state
    if st.turn_player == owner.player_id:
        return st.global_turn + 1
    return st.global_turn

def _targetable_opp_creatures(engine: 'BattleEngine', opp: PlayerZoneState, *, max_cost: int | None=None, blocker_only: bool=False) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed or not engine._is_stack_creature(opp, s):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if blocker_only and (not engine._stack_has_blocker_for(opp, s)):
            continue
        out.append(s)
    return out

def _targetable_opp_elements(engine: 'BattleEngine', opp: PlayerZoneState, *, max_cost: int | None=None, non_creature_only: bool=False) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if non_creature_only and engine._is_stack_creature(opp, s):
            continue
        out.append(s)
    return out

def _has_hand_discard_immune(player: PlayerZoneState) -> bool:
    return any((not s.is_sealed and get_compiled_spec(s.top_card.card_def).hand_discard_immune for s in player.battle_zone))

def _bounce_stack(engine: 'BattleEngine', owner: PlayerZoneState, stack: ElementStack) -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> 耐性: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    for c in stack.all_cards():
        c.tapped = False
        owner.hand.append(c)
    engine.state.event_log.append(f'  -> バウンス: 《{stack.top_card.name}》を手札に戻した')
    return True

def _send_stack_to_deck(engine: 'BattleEngine', owner: PlayerZoneState, stack: ElementStack, *, top: bool=False) -> bool:
    if stack not in owner.battle_zone:
        return False
    if engine._has_leave_immunity(owner, stack):
        engine.state.event_log.append(f'  -> 耐性: 《{stack.top_card.name}》は場を離れない')
        return False
    owner.battle_zone.remove(stack)
    owner.cannot_leave_until.pop(stack.instance_id, None)
    cards = stack.all_cards()
    for c in cards:
        c.tapped = False
    if top:
        owner.deck = cards + owner.deck
        pos = '山札の上'
    else:
        owner.deck.extend(cards)
        pos = '山札の下'
    engine.state.event_log.append(f'  -> デッキ送り: 《{stack.top_card.name}》を{pos}に置いた')
    return True

def _cast_spell_card_free(engine: 'BattleEngine', caster: PlayerZoneState, card: CardInstance, *, as_spell_side: bool=False) -> None:
    if not engine._can_player_cast_spell(caster):
        engine.state.event_log.append(f'  -> 詠唱制限: 《{card.name}》は唱えられない')
        return
    cd = card.card_def
    if as_spell_side and _is_twinpact(card):
        sp_view = CardDef(card_id=cd.card_id, numeric_id=cd.numeric_id, name=cd.spell_side_name or cd.name, card_type=CardType.SPELL, civs=cd.spell_side_civs if cd.spell_side_cost is not None else cd.civs, cost=cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost, text=cd.spell_side_text or '')
    else:
        sp_view = cd
    caster.spells_cast_this_turn += 1
    engine.state.event_log.append(f'  -> 無料詠唱: 《{sp_view.name}》')
    execute_triggered_effects(engine, caster.player_id, sp_view, 'SPELL_RESOLVE', source_card=card, allow_interactive=False)

def _execute_card_free(engine: 'BattleEngine', owner: PlayerZoneState, card: CardInstance, *, from_zone: str='DECK', max_cost: int | None=None) -> None:
    cd = card.card_def
    if cd.card_type == CardType.SPELL:
        card.tapped = False
        _cast_spell_card_free(engine, owner, card, as_spell_side=False)
        if card not in owner.graveyard and card not in owner.mana_zone and (card not in owner.hand):
            owner.graveyard.append(card)
        return
    if _is_twinpact(card) and max_cost is not None and (cd.cost > max_cost) and ((cd.spell_side_cost or 99) <= max_cost):
        card.tapped = False
        _cast_spell_card_free(engine, owner, card, as_spell_side=True)
        if card not in owner.graveyard and card not in owner.mana_zone and (card not in owner.hand):
            owner.graveyard.append(card)
        return
    engine._enter_battle_zone(owner, card, from_zone=from_zone, paid_mana=False)

def _open_choice(engine: 'BattleEngine', pc: PendingChoice) -> bool:
    engine._open_effect_choice(pc)
    return True

def _ret_phase(engine: 'BattleEngine', ctx: dict[str, Any]) -> str:
    return ctx.get('return_phase') or engine.state.phase

def _ret_dp(engine: 'BattleEngine', ctx: dict[str, Any]) -> int:
    v = ctx.get('return_decision_player')
    return engine.state.decision_player if v is None else int(v)

def _has_race(card_def: CardDef, *keywords: str) -> bool:
    return any((kw in r for r in card_def.races for kw in keywords))
register_spec_override('dm26rp3_s011', lambda cd, sp: patch_spec(sp, breakers=3, rinne_infinity=True), workstream=WS)

def _baragiara_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('from_summon') is False:
        return True
    if ctx.get('from_summon') is None and engine.state.event_log:
        tail = ' '.join(engine.state.event_log[-3:])
        if any((tok in tail for tok in ('コストを支払わず', '無料', '踏み倒し', '墓地から出し', 'マナから出し'))):
            return True
    for mc in owner.mana_zone:
        mc.tapped = False
    engine.state.event_log.append(f'[{owner.name}] 《天地命動 バラギアラ》召喚CIP: マナゾーンをすべてアンタップ')
    return True

def _baragiara_eligible(pool: list[CardInstance], remaining_civs: list[Civ]) -> list[tuple[int, CardInstance, Civ]]:
    out: list[tuple[int, CardInstance, Civ]] = []
    for idx, c in enumerate(pool):
        cd = c.card_def
        eff_cost = min(cd.cost, cd.spell_side_cost) if cd.spell_side_cost is not None else cd.cost
        if eff_cost > 9:
            continue
        card_civs = cd.civs | (cd.spell_side_civs if cd.spell_side_cost is not None else Civ.NONE)
        matching = [cv for cv in remaining_civs if bool(card_civs & cv)]
        if matching:
            out.append((idx, c, matching[0]))
    return out

def _baragiara_rinne_bonus(engine: 'BattleEngine', owner: PlayerZoneState) -> None:
    cnt = sum((1 for s in owner.battle_zone if not s.is_sealed and '天地命動 バラギアラ' in (s.top_card.card_def.name or '')))
    for _ in range(cnt):
        if not owner.deck:
            break
        engine._put_to_mana(owner, owner.deck.pop(0))

def _baragiara_spell_step(engine: 'BattleEngine', owner: PlayerZoneState, pool: list[CardInstance], remaining_civs: list[Civ], ret_phase: str, ret_dp: int, allow_interactive: bool, from_rinne: bool) -> bool:
    elig = _baragiara_eligible(pool, remaining_civs)
    if not elig:
        owner.deck.extend(pool)
        if from_rinne:
            _baragiara_rinne_bonus(engine, owner)
        return True
    if not allow_interactive:
        while elig:
            idx, chosen, used_civ = elig[0]
            pool.pop(idx)
            remaining_civs.remove(used_civ)
            _execute_card_free(engine, owner, chosen, from_zone='DECK', max_cost=9)
            elig = _baragiara_eligible(pool, remaining_civs)
        owner.deck.extend(pool)
        if from_rinne:
            _baragiara_rinne_bonus(engine, owner)
        return True
    cands = [c for _, c, _ in elig]
    labels = [f'[輪廻虹災] {c.name}（コスト{c.card_def.cost}）を無料実行' for c in cands]
    pc = PendingChoice(effect_id='W02_BARAGIARA_SPELL', choice_kind='CARD', owner_id=owner.player_id, source_card_name='輪廻虹災', prompt='コスト9以下の各文明のカードを1枚ずつ実行してもよい（パスで終了）', candidates=cands, candidate_labels=labels, allow_pass=True, pass_label='これ以上実行しない（残りを山札の下へ）', return_phase=ret_phase, return_decision_player=ret_dp, pool=pool, meta={'remaining_civs': [int(cv) for cv in remaining_civs], 'elig_pool_indices': [i for i, _, _ in elig], 'elig_civs': [int(cv) for _, _, cv in elig], 'from_rinne': from_rinne})
    return _open_choice(engine, pc)

def _baragiara_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(5, len(owner.deck))
    pool = [owner.deck.pop(0) for _ in range(n)]
    from_rinne = bool(ctx.get('from_rinne_infinity')) or (source_stack is not None and source_stack in owner.battle_zone)
    return _baragiara_spell_step(engine, owner, pool, list(_FIVE_CIVS), _ret_phase(engine, ctx), _ret_dp(engine, ctx), bool(ctx.get('allow_interactive', True)), from_rinne)

def _baragiara_spell_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    from_rinne = bool(pc.meta.get('from_rinne'))
    if act['kind'] == 'PASS':
        me.deck.extend(pool)
        if from_rinne:
            _baragiara_rinne_bonus(engine, me)
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    pool_idx = int(pc.meta['elig_pool_indices'][idx])
    used_civ = Civ(int(pc.meta['elig_civs'][idx]))
    remaining_civs = [Civ(int(x)) for x in pc.meta['remaining_civs']]
    chosen = pool.pop(pool_idx)
    if used_civ in remaining_civs:
        remaining_civs.remove(used_civ)
    _execute_card_free(engine, me, chosen, from_zone='DECK', max_cost=9)
    next_elig = _baragiara_eligible(pool, remaining_civs)
    if next_elig:
        _baragiara_spell_step(engine, me, pool, remaining_civs, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else me.player_id, True, from_rinne)
        return True
    me.deck.extend(pool)
    if from_rinne:
        _baragiara_rinne_bonus(engine, me)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_s011', 'ON_PLAY', _baragiara_on_play, workstream=WS)
register_trigger_handler('dm26rp3_s011', 'SPELL_RESOLVE', _baragiara_spell, workstream=WS)
register_choice_handler('W02_BARAGIARA_SPELL', _baragiara_spell_choice)
register_spec_override('dm26rp3_004', lambda cd, sp: patch_spec(sp, mach_fighter=True, breakers=3), workstream=WS)

def _minogami_mana_twinpacts(p: PlayerZoneState) -> list[CardInstance]:
    limit = len(p.mana_zone)
    return [c for c in p.mana_zone if _is_twinpact(c) and (c.card_def.spell_side_cost or 99) <= limit]

def _minogami_resolve_chosen(engine: 'BattleEngine', caster: PlayerZoneState, chosen_pairs: list[tuple[int, CardInstance]]) -> None:
    for owner_pid, card in chosen_pairs:
        card_owner = engine.state.players[owner_pid]
        if card in card_owner.mana_zone:
            card_owner.mana_zone.remove(card)
        card.tapped = False
        _cast_spell_card_free(engine, caster, card, as_spell_side=True)
        if card not in card_owner.graveyard:
            card_owner.graveyard.append(card)
    for owner_pid, card in chosen_pairs:
        card_owner = engine.state.players[owner_pid]
        if card in card_owner.graveyard:
            card_owner.graveyard.remove(card)
            engine._enter_battle_zone(card_owner, card, from_zone='GRAVE', paid_mana=False)

def _minogami_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    my_cands = _minogami_mana_twinpacts(owner)
    opp_cands = _minogami_mana_twinpacts(opp)
    if not my_cands and (not opp_cands):
        return True
    if not ctx.get('allow_interactive', True):
        pairs: list[tuple[int, CardInstance]] = []
        if my_cands:
            pairs.append((owner.player_id, my_cands[0]))
        if opp_cands:
            pairs.append((opp.player_id, opp_cands[0]))
        _minogami_resolve_chosen(engine, owner, pairs)
        return True
    ret_p, ret_dp = (_ret_phase(engine, ctx), _ret_dp(engine, ctx))
    if my_cands:
        pc = PendingChoice(effect_id='W02_MINOGAMI_PICK_SELF', choice_kind='CARD', owner_id=owner.player_id, source_card_name='ミノガミ&オウ禍武斗', prompt='自分のマナゾーンからツインパクト呪文を1枚まで選ぶ', candidates=my_cands, candidate_labels=[f'[自マナ] {c.card_def.spell_side_name or c.name}' for c in my_cands], allow_pass=True, return_phase=ret_p, return_decision_player=ret_dp, meta={'opp_cands_uids': [c.uid for c in opp_cands]})
        return _open_choice(engine, pc)
    pc = PendingChoice(effect_id='W02_MINOGAMI_PICK_OPP', choice_kind='CARD', owner_id=owner.player_id, source_card_name='ミノガミ&オウ禍武斗', prompt='相手のマナゾーンからツインパクト呪文を1枚まで選ぶ', candidates=opp_cands, candidate_labels=[f'[相手マナ] {c.card_def.spell_side_name or c.name}' for c in opp_cands], allow_pass=True, return_phase=ret_p, return_decision_player=ret_dp, meta={'self_chosen_uid': None})
    return _open_choice(engine, pc)

def _minogami_pick_self(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    self_chosen = None if act['kind'] == 'PASS' else pc.candidates[int(act['index'])]
    opp_cands = _minogami_mana_twinpacts(opp)
    if opp_cands:
        next_pc = PendingChoice(effect_id='W02_MINOGAMI_PICK_OPP', choice_kind='CARD', owner_id=me.player_id, source_card_name='ミノガミ&オウ禍武斗', prompt='相手のマナゾーンからツインパクト呪文を1枚まで選ぶ', candidates=opp_cands, candidate_labels=[f'[相手マナ] {c.card_def.spell_side_name or c.name}' for c in opp_cands], allow_pass=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'self_chosen_uid': self_chosen.uid if self_chosen else None})
        _open_choice(engine, next_pc)
        return True
    if self_chosen is not None:
        _minogami_resolve_chosen(engine, me, [(me.player_id, self_chosen)])
    engine._finish_effect_choice(pc)
    return True

def _minogami_pick_opp(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pairs: list[tuple[int, CardInstance]] = []
    self_uid = pc.meta.get('self_chosen_uid')
    if self_uid is not None:
        sc = next((c for c in me.mana_zone if c.uid == self_uid), None)
        if sc is not None:
            pairs.append((me.player_id, sc))
    if act['kind'] != 'PASS':
        oc = pc.candidates[int(act['index'])]
        pairs.append((opp.player_id, oc))
    if pairs:
        _minogami_resolve_chosen(engine, me, pairs)
    engine._finish_effect_choice(pc)
    return True

def _t2d_open_next(engine: 'BattleEngine', owner: PlayerZoneState, twinpacts: list[CardInstance], ret_phase: str, ret_dp: int, allow_interactive: bool) -> bool:
    if not twinpacts:
        return True
    if not allow_interactive:
        for c in twinpacts:
            owner.hand.append(c)
        return True
    cur = twinpacts[0]
    rest = twinpacts[1:]
    pc = PendingChoice(effect_id='W02_T2D_DEST', choice_kind='MODE', owner_id=owner.player_id, source_card_name='T.２.D.', prompt=f'《{cur.name}》を手札に加えるかマナゾーンに置くか選ぶ', candidates=[cur, cur], candidate_labels=[f'手札に加える: {cur.name}', f'マナゾーンに置く: {cur.name}'], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, pool=rest, meta={'cur_card': cur})
    return _open_choice(engine, pc)

def _t2d_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(2, len(owner.deck))
    revealed = [owner.deck.pop(0) for _ in range(n)]
    twinpacts = [c for c in revealed if _is_twinpact(c)]
    others = [c for c in revealed if not _is_twinpact(c)]
    owner.deck.extend(others)
    return _t2d_open_next(engine, owner, twinpacts, _ret_phase(engine, ctx), _ret_dp(engine, ctx), bool(ctx.get('allow_interactive', True)))

def _t2d_dest_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    cur: CardInstance = pc.meta['cur_card']
    if int(act['index']) == 0:
        cur.tapped = False
        me.hand.append(cur)
    else:
        engine._put_to_mana(me, cur)
    rest = list(pc.pool)
    if rest:
        _t2d_open_next(engine, me, rest, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else me.player_id, True)
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_004', 'ON_PLAY', _minogami_on_play, workstream=WS)
register_trigger_handler('dm26rp3_004', 'SPELL_RESOLVE', _t2d_spell, workstream=WS)
register_choice_handler('W02_MINOGAMI_PICK_SELF', _minogami_pick_self)
register_choice_handler('W02_MINOGAMI_PICK_OPP', _minogami_pick_opp)
register_choice_handler('W02_T2D_DEST', _t2d_dest_choice)
register_spec_override('dm26rp3_016', lambda cd, sp: patch_spec(sp, guard_strike=True, breakers=2, j_climb=0), workstream=WS)

def _geraccho_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True) or len(targets) == 1:
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='ゲラッチョ重役', prompt='破壊する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _geraccho_on_attack(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 8 and _has_race(c.card_def, 'ジョーカーズ')]
    if not cands:
        return True
    if not ctx.get('allow_interactive', True):
        return True
    pc = PendingChoice(effect_id='W02_JCLIMB_SWAP', choice_kind='CARD', owner_id=owner.player_id, source_card_name='ゲラッチョ重役', prompt='Jクライム8: 墓地のコスト8以下ジョーカーズ・クリーチャーと入れ替えてもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'source_stack_id': source_stack.instance_id})
    return _open_choice(engine, pc)

def _jclimb_swap_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        src = me.find_stack(int(pc.meta['source_stack_id']))
        chosen = pc.candidates[int(act['index'])]
        if src is not None and src in me.battle_zone and (chosen in me.graveyard):
            was_attacker = engine.state.pending_attacker_id == src.instance_id
            me.battle_zone.remove(src)
            me.cannot_leave_until.pop(src.instance_id, None)
            for c in src.all_cards():
                c.tapped = False
                me.graveyard.append(c)
            me.graveyard.remove(chosen)
            new_stack = engine._enter_battle_zone(me, chosen, tapped=True, from_zone='GRAVE', paid_mana=False)
            if was_attacker:
                engine.state.pending_attacker_id = new_stack.instance_id
            engine.state.event_log.append(f'[{me.name}] Jクライム8: 《{src.top_card.name}》と《{chosen.name}》を入れ替えた')
    engine._finish_effect_choice(pc)
    return True

def _geraccho_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(min(3, len(owner.deck))):
        c = owner.deck.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp, max_cost=3)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='「ミーのチョーおすすめゲラ！」', prompt='破壊する相手のコスト3以下のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _destroy_opp_target_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = opp.find_stack(tid) if tid is not None else None
        if target is not None:
            engine._destroy_stack(opp, target)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_016', 'ON_PLAY', _geraccho_on_play, workstream=WS)
register_trigger_handler('dm26rp3_016', 'ON_ATTACK', _geraccho_on_attack, workstream=WS)
register_trigger_handler('dm26rp3_016', 'SPELL_RESOLVE', _geraccho_spell, workstream=WS)
register_choice_handler('W02_GERACCHO_DESTROY', _destroy_opp_target_choice)
register_choice_handler('W02_JCLIMB_SWAP', _jclimb_swap_choice)
register_spec_override('dm26rp3_028', lambda cd, sp: patch_spec(sp, ex_life=True, smash_burst=True), workstream=WS)

def _winnie_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    cands = [c for c in owner.hand if c.card_def.cost <= 2 and c.card_def.card_type in (CardType.CREATURE, CardType.TAMASEED)]
    if not cands:
        return True
    if not ctx.get('allow_interactive', True):
        chosen = cands[0]
        owner.hand.remove(chosen)
        engine._enter_battle_zone(owner, chosen, from_zone='HAND', paid_mana=False)
        return True
    pc = PendingChoice(effect_id='W02_WINNIE_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name='ジョリー・ザ・スパーク', prompt='手札からコスト2以下のクリーチャーまたはタマシードを1つ出してもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _winnie_play_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            engine._enter_battle_zone(me, chosen, from_zone='HAND', paid_mana=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_028', 'SPELL_RESOLVE', _winnie_spell, workstream=WS)
register_choice_handler('W02_WINNIE_PLAY', _winnie_play_choice)
register_spec_override('dm26rp3_032', lambda cd, sp: patch_spec(sp, ex_life=True, smash_burst=True), workstream=WS)

def _neonie_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    until_gt = _until_my_next_turn(engine, owner)
    if not ctx.get('allow_interactive', True):
        targets[0].freeze_until_global_turn = max(targets[0].freeze_until_global_turn, until_gt)
        return True
    pc = PendingChoice(effect_id='W02_FREEZE_NO_TAP', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='ジョリー・ザ・ブレイン', prompt='次の自分のターンのはじめまで攻撃もブロックもできなくする相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'until_gt': until_gt, 'draw_after': 0})
    return _open_choice(engine, pc)

def _freeze_no_tap_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = opp.find_stack(tid) if tid is not None else None
        if target is not None:
            until_gt = int(pc.meta['until_gt'])
            target.freeze_until_global_turn = max(target.freeze_until_global_turn, until_gt)
            engine.state.event_log.append(f'  -> プリン効果: 《{target.top_card.name}》は次の自ターン開始まで攻撃・ブロック不可')
    draw_after = int(pc.meta.get('draw_after', 0))
    if draw_after > 0:
        engine._draw(me, draw_after)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_032', 'SPELL_RESOLVE', _neonie_spell, workstream=WS)
register_choice_handler('W02_FREEZE_NO_TAP', _freeze_no_tap_choice)
register_spec_override('dm26rp3_036', lambda cd, sp: patch_spec(sp, ex_life=True, smash_burst=True), workstream=WS)

def _power_minus_opp_spell(engine: 'BattleEngine', owner: PlayerZoneState, amount: int, source_name: str, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        targets[0].power_mod_turn -= amount
        engine._check_state_based_actions()
        return True
    pc = PendingChoice(effect_id='W02_POWER_MINUS_OPP', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name=source_name, prompt=f'パワーを-{amount}する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'amount': amount})
    return _open_choice(engine, pc)

def _power_minus_opp_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = opp.find_stack(tid) if tid is not None else None
        if target is not None:
            amount = int(pc.meta['amount'])
            target.power_mod_turn -= amount
            engine.state.event_log.append(f'  -> パワー低下: 《{target.top_card.name}》-{amount}')
            engine._check_state_based_actions()
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_036', 'SPELL_RESOLVE', lambda e, o, sc, ss, ctx: _power_minus_opp_spell(e, o, 3000, 'ジョリー・ザ・ハンド', ctx), workstream=WS)
register_choice_handler('W02_POWER_MINUS_OPP', _power_minus_opp_choice)
register_spec_override('dm26rp3_042', lambda cd, sp: patch_spec(sp, ex_life=True, smash_burst=True), workstream=WS)

def _magnie_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_elements(engine, opp, max_cost=3)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='ジョリー・ザ・スクラッパー', prompt='破壊する相手のコスト3以下のエレメントを1つ選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)
register_trigger_handler('dm26rp3_042', 'SPELL_RESOLVE', _magnie_spell, workstream=WS)
register_spec_override('dm26rp3_045', lambda cd, sp: patch_spec(sp, guard_strike=True, mach_fighter=True, breakers=2, j_change=8), workstream=WS)

def _memottarudo_on_attack(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return True
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 8 and _has_race(c.card_def, 'ジョーカーズ')]
    if not cands or not ctx.get('allow_interactive', True):
        return True
    pc = PendingChoice(effect_id='W02_JCHANGE_SWAP', choice_kind='CARD', owner_id=owner.player_id, source_card_name='メモッタルド・デカスギオ', prompt='Jチェンジ8: マナゾーンのコスト8以下ジョーカーズ・クリーチャーと入れ替えてもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'source_stack_id': source_stack.instance_id})
    return _open_choice(engine, pc)

def _jchange_swap_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        src = me.find_stack(int(pc.meta['source_stack_id']))
        chosen = pc.candidates[int(act['index'])]
        if src is not None and src in me.battle_zone and (chosen in me.mana_zone):
            was_attacker = engine.state.pending_attacker_id == src.instance_id
            me.battle_zone.remove(src)
            me.cannot_leave_until.pop(src.instance_id, None)
            for c in src.all_cards():
                engine._put_to_mana(me, c)
            me.mana_zone.remove(chosen)
            new_stack = engine._enter_battle_zone(me, chosen, tapped=True, from_zone='MANA', paid_mana=False)
            if was_attacker:
                engine.state.pending_attacker_id = new_stack.instance_id
            engine.state.event_log.append(f'[{me.name}] Jチェンジ8: 《{src.top_card.name}》と《{chosen.name}》を入れ替えた')
    engine._finish_effect_choice(pc)
    return True

def _memomemo_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    pool = [owner.deck.pop(0) for _ in range(n)]
    cands = [c for c in pool if _has_race(c.card_def, 'ジョーカーズ')]
    if not cands:
        owner.deck.extend(pool)
        return True
    if not ctx.get('allow_interactive', True):
        chosen = cands[0]
        pool.remove(chosen)
        chosen.tapped = False
        owner.hand.append(chosen)
        owner.deck.extend(pool)
        return True
    pc = PendingChoice(effect_id='W02_LOOK_PICK_BOTTOM', choice_kind='CARD', owner_id=owner.player_id, source_card_name='メモメモ・ジョーカーズ', prompt='ジョーカーズ・カードを1枚手札に加えてもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), pool=pool)
    return _open_choice(engine, pc)

def _look_pick_bottom_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in pool:
            pool.remove(chosen)
        chosen.tapped = False
        me.hand.append(chosen)
    me.deck.extend(pool)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_045', 'ON_ATTACK', _memottarudo_on_attack, workstream=WS)
register_trigger_handler('dm26rp3_045', 'SPELL_RESOLVE', _memomemo_spell, workstream=WS)
register_choice_handler('W02_JCHANGE_SWAP', _jchange_swap_choice)
register_choice_handler('W02_LOOK_PICK_BOTTOM', _look_pick_bottom_choice)
register_spec_override('dm26rp1_or001', lambda cd, sp: patch_spec(sp, z_rush=True, opp_must_attack=False, hyper_breakers=99), workstream=WS)
register_static_hook('dm26rp1_or001', 'CAN_BLOCK', lambda e, o, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)
register_static_hook('dm26rp1_or001', 'BREAKERS_MOD', lambda e, o, t, base, ho, hs: 99 if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)

def _heavy_win_metal_cip_or_atk(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    others = [s for s in owner.battle_zone if s is not source_stack and engine._is_stack_creature(owner, s) and (not s.is_sealed)]
    if not others:
        return True
    opp = engine.state.players[1 - owner.player_id]
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(owner, others[0])
        engine._draw(owner, 1)
        opp_t = _targetable_opp_creatures(engine, opp)
        if opp_t:
            engine._destroy_stack(opp, opp_t[0])
        return True
    pc = PendingChoice(effect_id='W02_HEAVY_WIN_SAC', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='逆転龍神ヘヴィ・ウィン・メタル', prompt='自分の他のクリーチャーを1体破壊してもよい（そうしたら1ドロー＆相手1体破壊）', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _heavy_win_sac_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    tid = pc.target_instance_ids[int(act['index'])]
    sac = me.find_stack(tid) if tid is not None else None
    if sac is None:
        engine._finish_effect_choice(pc)
        return True
    engine._destroy_stack(me, sac)
    engine._draw(me, 1)
    opp_targets = _targetable_opp_creatures(engine, opp)
    if opp_targets:
        next_pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=me.player_id, source_card_name='逆転龍神ヘヴィ・ウィン・メタル', prompt='破壊する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in opp_targets], target_instance_ids=[s.instance_id for s in opp_targets], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
        _open_choice(engine, next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _heavy_win_on_ally_destroy(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    if not opp.shields and (not owner.shields):
        return True
    if not ctx.get('allow_interactive', True):
        if opp.shields:
            engine._break_shields(owner, opp, 1, reason='逆転龍神ヘヴィ・ウィン・メタル', attacker=source_stack, allow_choose=False)
        return True
    dummy = source_card or (source_stack.top_card if source_stack else opp.shields[0] if opp.shields else owner.shields[0])
    labels: list[str] = []
    sides: list[str] = []
    if opp.shields:
        labels.append(f'相手のシールドを1つブレイク（残{len(opp.shields)}）')
        sides.append('OPP')
    if owner.shields:
        labels.append(f'自分のシールドを1つブレイク（残{len(owner.shields)}）')
        sides.append('SELF')
    pc = PendingChoice(effect_id='W02_HEAVY_WIN_BREAK', choice_kind='MODE', owner_id=owner.player_id, source_card_name='逆転龍神ヘヴィ・ウィン・メタル', prompt='シールドを1つブレイクしてもよい', candidates=[dummy] * len(labels), candidate_labels=labels, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'sides': sides, 'source_stack_id': source_stack.instance_id if source_stack else None})
    return _open_choice(engine, pc)

def _heavy_win_break_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        side = pc.meta['sides'][int(act['index'])]
        sid = pc.meta.get('source_stack_id')
        atk = me.find_stack(sid) if sid is not None else None
        target_p = opp if side == 'OPP' else me
        if target_p.shields:
            engine._break_shields(me, target_p, 1, reason='逆転龍神ヘヴィ・ウィン・メタル', attacker=atk, allow_choose=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_or001', 'ON_PLAY', _heavy_win_metal_cip_or_atk, workstream=WS)
register_trigger_handler('dm26rp1_or001', 'ON_ATTACK', _heavy_win_metal_cip_or_atk, workstream=WS)
register_trigger_handler('dm26rp1_or001', 'ON_ALLY_DESTROY', _heavy_win_on_ally_destroy, workstream=WS)
register_choice_handler('W02_HEAVY_WIN_SAC', _heavy_win_sac_choice)
register_choice_handler('W02_HEAVY_WIN_BREAK', _heavy_win_break_choice)
register_spec_override('dm26rp1_s002', lambda cd, sp: patch_spec(sp, z_rush=True, meta_spell_lock_max_cost=None, hyper_breakers=2), workstream=WS)
register_static_hook('dm26rp1_s002', 'CAN_BLOCK', lambda e, o, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)

def _chakra_tap_lock(engine: 'BattleEngine', owner: PlayerZoneState, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    until_gt = _until_my_next_turn(engine, owner)
    if not ctx.get('allow_interactive', True):
        engine._set_stack_tapped(opp, targets[0], True)
        targets[0].cannot_untap_until_global_turn = max(targets[0].cannot_untap_until_global_turn, until_gt)
        return True
    pc = PendingChoice(effect_id='W02_CHAKRA_FREEZE', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='世界のY チャクラ・デル・フィン', prompt='タップし次の自分のターンのはじめまでアンタップできなくする相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'until_gt': until_gt})
    return _open_choice(engine, pc)

def _chakra_freeze_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = opp.find_stack(tid) if tid is not None else None
        if target is not None:
            until_gt = int(pc.meta['until_gt'])
            engine._set_stack_tapped(opp, target, True)
            target.cannot_untap_until_global_turn = max(target.cannot_untap_until_global_turn, until_gt)
    engine._finish_effect_choice(pc)
    return True

def _chakra_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        sc = owner.deck.pop(0)
        sc.tapped = False
        owner.shields.append(sc)
        engine.state.event_log.append(f'[{owner.name}] 《世界のY チャクラ・デル・フィン》CIP: 山札上1枚をシールド化')
        return _chakra_tap_lock(engine, owner, ctx)
    return True
register_trigger_handler('dm26rp1_s002', 'ON_PLAY', _chakra_on_play, workstream=WS)
register_trigger_handler('dm26rp1_s002', 'ON_SHIELD_ADD', lambda e, o, sc, ss, ctx: _chakra_tap_lock(e, o, ctx), workstream=WS)
register_choice_handler('W02_CHAKRA_FREEZE', _chakra_freeze_choice)
register_spec_override('dm26rp1_009', lambda cd, sp: patch_spec(sp, z_rush=True, leave_replacement_dest='', hyper_breakers=2), workstream=WS)

def _dokkoi_destroy_replacement(engine: 'BattleEngine', owner: PlayerZoneState, target: ElementStack, h_stack: ElementStack) -> bool:
    if not engine._is_stack_creature(owner, target) or target not in owner.battle_zone:
        return False
    owner.battle_zone.remove(target)
    owner.cannot_leave_until.pop(target.instance_id, None)
    to_mana = len(owner.mana_zone) < 5
    for c in target.all_cards():
        if to_mana:
            engine._put_to_mana(owner, c)
        else:
            c.tapped = False
            owner.hand.append(c)
    dest = 'マナゾーン' if to_mana else '手札'
    engine.state.event_log.append(f'  -> ドッコイ置換: 《{target.top_card.name}》を破壊のかわりに{dest}へ')
    return True

def _dokkoi_on_opp_tap(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    if not ctx.get('allow_interactive', True):
        engine._draw(owner, 1)
        return True
    dummy = source_card or (source_stack.top_card if source_stack else owner.hand[0] if owner.hand else None)
    if dummy is None:
        return True
    pc = PendingChoice(effect_id='W02_DOKKOI_DRAW', choice_kind='MODE', owner_id=owner.player_id, source_card_name='空神のD ドッコイ', prompt='カードを1枚引いてもよい（その後、手札を1枚マナゾーンに置いてもよい）', candidates=[dummy], candidate_labels=['カードを1枚引く'], allow_pass=True, pass_label='引かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _dokkoi_draw_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        engine._draw(me, 1)
    if me.hand:
        next_pc = PendingChoice(effect_id='W02_DOKKOI_MANA', choice_kind='CARD', owner_id=me.player_id, source_card_name='空神のD ドッコイ', prompt='手札を1枚マナゾーンに置いてもよい', candidates=list(me.hand), allow_pass=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
        _open_choice(engine, next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _dokkoi_mana_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            engine._put_to_mana(me, chosen)
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm26rp1_009', 'ON_DESTROY', _dokkoi_destroy_replacement, workstream=WS)
register_trigger_handler('dm26rp1_009', 'ON_TAP', lambda e, o, sc, ss, ctx: True, workstream=WS)
register_trigger_handler('dm26rp1_009', 'ON_OPP_TAP', _dokkoi_on_opp_tap, workstream=WS)
register_choice_handler('W02_DOKKOI_DRAW', _dokkoi_draw_choice)
register_choice_handler('W02_DOKKOI_MANA', _dokkoi_mana_choice)
register_spec_override('dm26rp1_010', lambda cd, sp: patch_spec(sp, mach_fighter=True, z_rush=True, hyper_breakers=2), workstream=WS)

def _paroro_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=True)
    if not owner.mana_zone:
        return True
    if not ctx.get('allow_interactive', True):
        c = owner.mana_zone.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        return True
    pc = PendingChoice(effect_id='W02_PARORO_MANA_TO_GRAVE', choice_kind='CARD', owner_id=owner.player_id, source_card_name='魅神のG パロロ', prompt='自分のマナゾーンから墓地に置くカードを1枚選ぶ', candidates=list(owner.mana_zone), allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _paroro_mana_to_grave_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.mana_zone:
            me.mana_zone.remove(chosen)
            chosen.tapped = False
            me.graveyard.append(chosen)
    engine._finish_effect_choice(pc)
    return True

def _paroro_on_turn_end(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    if source_stack is None or not source_stack.tapped:
        return True
    limit = len(owner.mana_zone)
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= limit]
    if not cands:
        return True
    if not ctx.get('allow_interactive', True):
        chosen = cands[0]
        owner.graveyard.remove(chosen)
        engine._enter_battle_zone(owner, chosen, from_zone='GRAVE', paid_mana=False)
        return True
    pc = PendingChoice(effect_id='W02_PARORO_REVIVE', choice_kind='CARD', owner_id=owner.player_id, source_card_name='魅神のG パロロ', prompt=f'墓地からコスト{limit}以下のクリーチャーを1体出してもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _paroro_revive_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.graveyard:
            me.graveyard.remove(chosen)
            engine._enter_battle_zone(me, chosen, from_zone='GRAVE', paid_mana=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_010', 'ON_PLAY', _paroro_on_play, workstream=WS)
register_trigger_handler('dm26rp1_010', 'ON_TURN_END', _paroro_on_turn_end, workstream=WS)
register_choice_handler('W02_PARORO_MANA_TO_GRAVE', _paroro_mana_to_grave_choice)
register_choice_handler('W02_PARORO_REVIVE', _paroro_revive_choice)
register_spec_override('dm26rp1_013', lambda cd, sp: patch_spec(sp, guard_strike=True, z_rush=True, win_all_battles=False, hyper_breakers=2), workstream=WS)
register_static_hook('dm26rp1_013', 'CAN_BLOCK', lambda e, o, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)

def _sol_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    fd_idx = next((i for i, sc in enumerate(owner.shields) if sc.uid not in owner.face_up_shield_uids), None)
    if fd_idx is not None:
        engine._pop_shield_card(owner, fd_idx, to_hand=True, allow_st=False)
    if not owner.hand:
        return True
    if not ctx.get('allow_interactive', True):
        c = owner.hand.pop(0)
        c.tapped = False
        owner.shields.append(c)
        owner.face_up_shield_uids.add(c.uid)
        return True
    pc = PendingChoice(effect_id='W02_SOL_HAND_TO_SHIELD', choice_kind='CARD', owner_id=owner.player_id, source_card_name='戦技の炎 ボルメテウス・ソル', prompt='表向きでシールド化する手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _sol_hand_to_shield_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            chosen.tapped = False
            me.shields.append(chosen)
            me.face_up_shield_uids.add(chosen.uid)
            engine.state.event_log.append(f'[{me.name}] 《{chosen.name}》を表向きでシールド化した')
    engine._finish_effect_choice(pc)
    return True

def _sol_on_tap(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None and _is_hyper(engine, owner, source_stack, ctx):
        source_stack.granted_win_all_battles_until_turn = engine.state.global_turn
        engine.state.event_log.append(f'[{owner.name}] 《戦技の炎 ボルメテウス・ソル》タップ時: このターンすべてのバトルに勝つ')
    return True
register_trigger_handler('dm26rp1_013', 'ON_PLAY', _sol_on_play, workstream=WS)
register_trigger_handler('dm26rp1_013', 'ON_TAP', _sol_on_tap, workstream=WS)
register_choice_handler('W02_SOL_HAND_TO_SHIELD', _sol_hand_to_shield_choice)
register_spec_override('dm26rp1_014', lambda cd, sp: patch_spec(sp, z_rush=True, meta_no_non_hand_enter=True), workstream=WS)
register_static_hook('dm26rp1_014', 'CAN_ATTACK', lambda e, p, t, ho, hs: False if _is_hyper(e, ho, hs) and p.player_id != ho.player_id and (t.entered_turn == p.turn_count) else None, workstream=WS)
register_spec_override('dm26rp1_016', lambda cd, sp: patch_spec(sp, z_rush=True, hyper_breakers=2), workstream=WS)

def _goddama_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        return True
    if not ctx.get('allow_interactive', True):
        engine._pop_shield_card(owner, 0, to_hand=True, allow_st=False)
        for _ in range(min(3, len(owner.deck))):
            c = owner.deck.pop(0)
            c.tapped = False
            owner.graveyard.append(c)
        return True
    pc = PendingChoice(effect_id='W02_GODDAMA_SHIELD', choice_kind='CARD', owner_id=owner.player_id, source_card_name='ゴッダマ・ルピア', prompt='自分のシールドを1つ手札に加えてもよい（S・トリガー不可。そうしたら山札上3枚墓地）', candidates=list(owner.shields), candidate_labels=[f'自分のシールド #{i + 1}' for i in range(len(owner.shields))], allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _goddama_shield_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(me.shields):
            engine._pop_shield_card(me, idx, to_hand=True, allow_st=False)
            for _ in range(min(3, len(me.deck))):
                c = me.deck.pop(0)
                c.tapped = False
                me.graveyard.append(c)
    engine._finish_effect_choice(pc)
    return True

def _goddama_destroy_replacement(engine: 'BattleEngine', owner: PlayerZoneState, target: ElementStack, h_stack: ElementStack) -> bool:
    if not _is_hyper(engine, owner, h_stack):
        return False
    if not engine._is_stack_creature(owner, target) or len(owner.graveyard) < 3:
        return False
    if not mark_once_per_turn(engine, h_stack, owner.player_id, 'goddama_destroy_repl'):
        return False
    for _ in range(3):
        c = owner.graveyard.pop(0)
        c.tapped = False
        owner.deck.append(c)
    engine.state.event_log.append(f'  -> ゴッダマ・ルピア置換(ターン1回): 墓地3枚を山札下に戻し《{target.top_card.name}》の破壊を回避')
    return True
register_trigger_handler('dm26rp1_016', 'ON_PLAY', _goddama_on_play, workstream=WS)
register_choice_handler('W02_GODDAMA_SHIELD', _goddama_shield_choice)
register_replacement_hook('dm26rp1_016', 'ON_DESTROY', _goddama_destroy_replacement, workstream=WS)
register_spec_override('dm26rp1_019', lambda cd, sp: patch_spec(sp, speed_attacker=True, z_rush=True, hyper_breakers=2), workstream=WS)

def _apollonus_on_opp_tap(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id:
        return True
    opp = engine.state.players[1 - owner.player_id]
    tapped_stack = ctx.get('tapped_stack')
    if isinstance(tapped_stack, ElementStack) and tapped_stack in opp.battle_zone:
        engine._destroy_stack(opp, tapped_stack)
    return True

def _apollonus_on_turn_end(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    if source_stack is None or not source_stack.tapped:
        return True
    opp = engine.state.players[1 - owner.player_id]
    victims = [s for s in list(opp.battle_zone) if engine._is_stack_creature(opp, s) and (not s.is_sealed) and (not s.tapped) and (s.top_card.card_def.cost <= 4)]
    for v in victims:
        engine._destroy_stack(opp, v)
    return True
register_trigger_handler('dm26rp1_019', 'ON_TAP', lambda e, o, sc, ss, ctx: True, workstream=WS)
register_trigger_handler('dm26rp1_019', 'ON_OPP_TAP', _apollonus_on_opp_tap, workstream=WS)
register_trigger_handler('dm26rp1_019', 'ON_TURN_END', _apollonus_on_turn_end, workstream=WS)
register_spec_override('dm26rp1_021', lambda cd, sp: patch_spec(sp, mach_fighter=True, z_rush=True, unblockable=False, hyper_breakers=3), workstream=WS)

def _olmegas_can_block(engine: 'BattleEngine', owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack) -> bool | None:
    if engine.state.phase == 'BLOCK_DECLARE' and engine.state.pending_attacker_id == h_stack.instance_id and (owner.player_id != h_owner.player_id):
        if engine._stack_effective_power(owner, target) < engine._stack_effective_power(h_owner, h_stack):
            return False
    return None

def _olmegas_on_turn_end(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    opp = engine.state.players[1 - owner.player_id]
    my_max = max((engine._stack_effective_power(owner, s) for s in owner.battle_zone if engine._is_stack_creature(owner, s) and (not s.is_sealed)), default=-1)
    opp_max = max((engine._stack_effective_power(opp, s) for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed)), default=-1)
    if my_max >= 0 and my_max >= opp_max:
        engine._draw(owner, 2)
    return True
register_static_hook('dm26rp1_021', 'CAN_BLOCK', _olmegas_can_block, workstream=WS)
register_trigger_handler('dm26rp1_021', 'ON_TURN_END', _olmegas_on_turn_end, workstream=WS)
register_spec_override('dm26rp1_030', lambda cd, sp: patch_spec(sp, blocker=True, z_rush=True, grant_all_creatures_blocker=False, hyper_breakers=2), workstream=WS)
register_static_hook('dm26rp1_030', 'CAN_BLOCK', lambda e, o, t, ho, hs: True if _is_hyper(e, ho, hs) and o.player_id == ho.player_id and (t is not hs) and e._is_stack_creature(o, t) else None, workstream=WS)

def _prodigy_on_turn_end(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    for s in owner.battle_zone:
        if s is not source_stack and engine._is_stack_creature(owner, s) and (not s.is_sealed):
            engine._set_stack_tapped(owner, s, False)
    return True
register_trigger_handler('dm26rp1_030', 'ON_TURN_END', _prodigy_on_turn_end, workstream=WS)
register_spec_override('dm26rp1_034', lambda cd, sp: patch_spec(sp, z_rush=True, draw_replacement='', hyper_breakers=2), workstream=WS)

def _electron_on_attack(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    if not owner.hand:
        return True
    if not ctx.get('allow_interactive', True):
        c = owner.hand.pop(0)
        c.tapped = False
        owner.graveyard.append(c)
        return True
    pc = PendingChoice(effect_id='W02_ELECTRON_DISCARD', choice_kind='CARD', owner_id=owner.player_id, source_card_name='源神のH エレクトロン', prompt='捨てる手札を1枚選ぶ', candidates=list(owner.hand), allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _electron_discard_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            chosen.tapped = False
            me.graveyard.append(chosen)
    engine._finish_effect_choice(pc)
    return True

def _electron_draw_replacement(engine: 'BattleEngine', player: PlayerZoneState, h_stack: ElementStack) -> bool:
    if not _is_hyper(engine, player, h_stack):
        return False
    for _ in range(2):
        if not player.deck:
            engine.state.winner = 1 - player.player_id
            engine.state.win_reason = 'DECK_OUT'
            engine.state.phase = 'GAME_OVER'
            return True
        c = player.deck.pop(0)
        c.tapped = False
        player.hand.append(c)
    engine.state.event_log.append(f'[{player.name}] 《源神のH エレクトロン》置換: かわりに2枚引いた')
    return True
register_trigger_handler('dm26rp1_034', 'ON_ATTACK', _electron_on_attack, workstream=WS)
register_choice_handler('W02_ELECTRON_DISCARD', _electron_discard_choice)
register_replacement_hook('dm26rp1_034', 'ON_DRAW', _electron_draw_replacement, workstream=WS)
register_spec_override('dm26rp1_038', lambda cd, sp: patch_spec(sp, z_rush=True, hyper_breakers=2), workstream=WS)

def _obli_on_opp_free_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player == owner.player_id:
        return True
    opp = engine.state.players[1 - owner.player_id]
    opp_creatures = [s for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed)]
    if not opp_creatures:
        return True
    if not ctx.get('allow_interactive', True) or len(opp_creatures) == 1:
        engine._destroy_stack(opp, opp_creatures[0])
        return True
    pc = PendingChoice(effect_id='W02_OBLI_OPP_SAC', choice_kind='TARGET_CREATURE', owner_id=opp.player_id, source_card_name='撃滅神オブリ＆レイト', prompt='自身のクリーチャーを1体選び、破壊する', candidates=[s.top_card for s in opp_creatures], target_instance_ids=[s.instance_id for s in opp_creatures], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _obli_opp_sac_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = me.find_stack(tid) if tid is not None else None
        if target is not None:
            engine._destroy_stack(me, target)
    engine._finish_effect_choice(pc)
    return True

def _obli_open_discard(engine: 'BattleEngine', actor: PlayerZoneState, opp: PlayerZoneState, remaining: int, ret_phase: str, ret_dp: int, allow_interactive: bool) -> bool:
    if remaining <= 0 or not opp.hand or _has_hand_discard_immune(opp):
        return True
    if not allow_interactive:
        discarded: list[CardInstance] = []
        for _ in range(min(remaining, len(opp.hand))):
            c = opp.hand.pop(0)
            c.tapped = False
            opp.graveyard.append(c)
            discarded.append(c)
        engine._on_opp_cards_discarded(actor, opp, discarded)
        return True
    pc = PendingChoice(effect_id='W02_OBLI_DISCARD', choice_kind='CARD', owner_id=opp.player_id, source_card_name='撃滅神オブリ＆レイト', prompt=f'捨てる自分の手札を選ぶ（残り{min(remaining, len(opp.hand))}枚）', candidates=list(opp.hand), allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, meta={'remaining': remaining, 'actor_id': actor.player_id})
    return _open_choice(engine, pc)

def _obli_on_blocked(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    opp = engine.state.players[1 - owner.player_id]
    return _obli_open_discard(engine, owner, opp, 3, _ret_phase(engine, ctx), _ret_dp(engine, ctx), bool(ctx.get('allow_interactive', True)))

def _obli_discard_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    actor = engine.state.players[int(pc.meta['actor_id'])]
    rem = int(pc.meta['remaining'])
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.hand:
            me.hand.remove(chosen)
            chosen.tapped = False
            me.graveyard.append(chosen)
            engine._on_opp_cards_discarded(actor, me, [chosen])
            rem -= 1
    if rem > 0 and me.hand and (not _has_hand_discard_immune(me)):
        _obli_open_discard(engine, actor, me, rem, pc.return_phase, pc.return_decision_player if pc.return_decision_player is not None else actor.player_id, True)
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_038', 'ON_OPP_FREE_PLAY', _obli_on_opp_free_play, workstream=WS)
register_trigger_handler('dm26rp1_038', 'ON_BLOCKED', _obli_on_blocked, workstream=WS)
register_choice_handler('W02_OBLI_OPP_SAC', _obli_opp_sac_choice)
register_choice_handler('W02_OBLI_DISCARD', _obli_discard_choice)
register_spec_override('dm26rp1_042', lambda cd, sp: patch_spec(sp, speed_attacker=True, z_rush=True, hyper_breakers=2), workstream=WS)

def _garyo_on_opp_free_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not _is_hyper(engine, owner, source_stack, ctx):
        return True
    if not owner.deck:
        return True
    top = owner.deck.pop(0)
    if top.card_def.card_type == CardType.CREATURE and top.card_def.cost <= 5:
        engine._enter_battle_zone(owner, top, from_zone='DECK', paid_mana=False)
        engine.state.event_log.append(f'[{owner.name}] 《朱神のC ガリョウ》: 《{top.name}》を山札上から出した')
    else:
        top.tapped = False
        owner.deck.append(top)
        engine.state.event_log.append(f'[{owner.name}] 《朱神のC ガリョウ》: 《{top.name}》を山札の下へ')
    return True
register_trigger_handler('dm26rp1_042', 'ON_OPP_PLAY', lambda e, o, sc, ss, ctx: True, workstream=WS)
register_trigger_handler('dm26rp1_042', 'ON_OPP_FREE_PLAY', _garyo_on_opp_free_play, workstream=WS)
register_spec_override('dm26rp1_045', lambda cd, sp: patch_spec(sp, mach_fighter=True, z_rush=True, must_be_attacked=False, hyper_breakers=2), workstream=WS)

def _emerald_pharaoh_on_battle_win(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    if not opp.shields:
        return True
    if not ctx.get('allow_interactive', True):
        engine._break_shields(owner, opp, 1, reason='護神のP エメラルド・ファラオ', attacker=source_stack, allow_choose=False)
        return True
    dummy = source_card or (source_stack.top_card if source_stack else opp.shields[0])
    pc = PendingChoice(effect_id='W02_EMERALD_BREAK', choice_kind='MODE', owner_id=owner.player_id, source_card_name='護神のP エメラルド・ファラオ', prompt='相手のシールドを1つブレイクしてもよい', candidates=[dummy], candidate_labels=[f'相手のシールドを1つブレイク（残{len(opp.shields)}）'], allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'source_stack_id': source_stack.instance_id if source_stack else None})
    return _open_choice(engine, pc)

def _emerald_break_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS' and opp.shields:
        sid = pc.meta.get('source_stack_id')
        atk = me.find_stack(sid) if sid is not None else None
        engine._break_shields(me, opp, 1, reason='護神のP エメラルド・ファラオ', attacker=atk, allow_choose=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_045', 'ON_BATTLE_WIN', _emerald_pharaoh_on_battle_win, workstream=WS)
register_choice_handler('W02_EMERALD_BREAK', _emerald_break_choice)
register_spec_override('dm26rp1_054', lambda cd, sp: patch_spec(sp, blocker=True, z_rush=True, cant_attack_players=False, hyper_breakers=2), workstream=WS)

def _ganastora_can_attack(engine: 'BattleEngine', player: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack) -> bool | None:
    if target is not h_stack:
        return None
    if _is_hyper(engine, h_owner, h_stack):
        return None
    opp = engine.state.players[1 - player.player_id]
    has_tapped_opp = any((s.tapped and (not s.is_sealed) and engine._is_stack_creature(opp, s) for s in opp.battle_zone))
    if not has_tapped_opp:
        return False
    return None
register_static_hook('dm26rp1_054', 'CAN_ATTACK', _ganastora_can_attack, workstream=WS)
register_spec_override('dm26rp1_063', lambda cd, sp: patch_spec(sp, z_rush=True, hyper_breakers=2), workstream=WS)
register_static_hook('dm26rp1_063', 'CAN_BLOCK', lambda e, o, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)
register_trigger_handler('dm26rp1_063', 'ON_PLAY', lambda e, o, sc, ss, ctx: _power_minus_opp_spell(e, o, 4000, '腐食の炎 ボルメテウス・ザンジ', ctx), workstream=WS)
register_spec_override('dm26rp1_069', lambda cd, sp: patch_spec(sp, z_rush=True, cost_reduction_amount=0, cost_reduction_target=''), workstream=WS)

def _kottopi_cost_mod(engine: 'BattleEngine', player: PlayerZoneState, card: CardInstance, evo: ElementStack | None, cost: int, civs: Civ, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int | None:
    if h_stack is None or player.player_id != h_owner.player_id:
        return None
    if card.card_def.card_type != CardType.CREATURE:
        return None
    if _has_race(card.card_def, 'ドラゴン', '超化獣'):
        return max(1, cost - 1)
    return None

def _kottopi_can_attack(engine: 'BattleEngine', player: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack) -> bool | None:
    if not _is_hyper(engine, h_owner, h_stack) or player.player_id != h_owner.player_id:
        return None
    if not engine._is_stack_creature(player, target):
        return None
    cd = target.top_card.card_def
    if _has_race(cd, 'ドラゴン') or (target is not h_stack and _has_race(cd, '超化獣')):
        return True
    return None
register_static_hook('dm26rp1_069', 'COST_MOD', _kottopi_cost_mod, workstream=WS)
register_static_hook('dm26rp1_069', 'CAN_ATTACK', _kottopi_can_attack, workstream=WS)
register_spec_override('spdeck13_001', lambda cd, sp: patch_spec(sp, z_rush=True, hyper_breakers=3), workstream=WS)
register_static_hook('spdeck13_001', 'CAN_ATTACK', lambda e, p, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)

def _spdeck13_heavy_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp, blocker_only=True)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='逆札神ヘヴィ・ウィン・メタル', prompt='破壊する相手の「ブロッカー」を持つクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)
register_trigger_handler('spdeck13_001', 'ON_PLAY', _spdeck13_heavy_on_play, workstream=WS)
register_spec_override('promoy25_p1', lambda cd, sp: patch_spec(sp, z_rush=True, hyper_breakers=2), workstream=WS)
register_static_hook('promoy25_p1', 'CAN_ATTACK', lambda e, p, t, ho, hs: True if t is hs and _is_hyper(e, ho, hs) else None, workstream=WS)

def _promoy25_heavy_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_elements(engine, opp, non_creature_only=True)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='逆札神ヘヴィ・メタル', prompt='破壊する相手のクリーチャーではないエレメントを1つ選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)
register_trigger_handler('promoy25_p1', 'ON_PLAY', _promoy25_heavy_on_play, workstream=WS)
register_spec_override('promoy24_033', lambda cd, sp: patch_spec(sp, breakers=2, power_mod_dynamic='', charger=True), workstream=WS)

def _bolshack_attack_power_mod(engine: 'BattleEngine', owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack) -> int:
    if target is not h_stack:
        return 0
    if engine.state.turn_player != h_owner.player_id:
        return 0
    if engine.state.pending_attacker_id != h_stack.instance_id:
        return 0
    return 1000 * sum((1 for c in h_owner.graveyard if bool(c.card_def.civs & Civ.FIRE)))

def _duelist_charger_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    revealed = [owner.deck.pop(0) for _ in range(n)]
    rest: list[CardInstance] = []
    for c in revealed:
        cd = c.card_def
        if 'ボルシャック' in (cd.name or '') or 'ボルシャック' in (cd.spell_side_name or ''):
            c.tapped = False
            owner.hand.append(c)
        else:
            rest.append(c)
    owner.deck.extend(rest)
    return True
register_static_hook('promoy24_033', 'POWER_MOD', _bolshack_attack_power_mod, workstream=WS)
register_trigger_handler('promoy24_033', 'SPELL_RESOLVE', _duelist_charger_spell, workstream=WS)
register_spec_override('dm26rp4_003', lambda cd, sp: patch_spec(sp, blocker=True, just_diver=True, shield_trigger=True), workstream=WS)

def _tsuwamono_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_elements(engine, opp)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        _send_stack_to_deck(engine, opp, targets[0], top=False)
        return True
    pc = PendingChoice(effect_id='W02_TSUWAMONO_PICK', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='邪楽 ツワモノ＝モンド', prompt='山札の上か下に置かせる相手のエレメントを1つ選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _tsuwamono_pick_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    tid = pc.target_instance_ids[int(act['index'])]
    target = opp.find_stack(tid) if tid is not None else None
    if target is None:
        engine._finish_effect_choice(pc)
        return True
    next_pc = PendingChoice(effect_id='W02_TSUWAMONO_TOP_BOT', choice_kind='MODE', owner_id=opp.player_id, source_card_name='邪楽 ツワモノ＝モンド', prompt=f'《{target.top_card.name}》を山札の上か下に置く', candidates=[target.top_card, target.top_card], candidate_labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'target_id': target.instance_id})
    _open_choice(engine, next_pc)
    return True

def _tsuwamono_top_bot_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    target = me.find_stack(int(pc.meta['target_id']))
    if target is not None:
        _send_stack_to_deck(engine, me, target, top=int(act['index']) == 0)
    engine._finish_effect_choice(pc)
    return True

def _tsuwamono_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    victims = [s for s in list(opp.battle_zone) if engine._is_stack_creature(opp, s) and (not s.is_sealed) and (s.top_card.card_def.cost <= 3)]
    for v in victims:
        _bounce_stack(engine, opp, v)
    if source_card is not None:
        for zone in (engine.state.resolving_zone, owner.graveyard, owner.hand, owner.shields):
            if source_card in zone:
                zone.remove(source_card)
        engine._enter_battle_zone(owner, source_card, from_zone='SPELL', paid_mana=False)
    return True
register_trigger_handler('dm26rp4_003', 'ON_PLAY', _tsuwamono_on_play, workstream=WS)
register_trigger_handler('dm26rp4_003', 'SPELL_RESOLVE', _tsuwamono_spell, workstream=WS)
register_choice_handler('W02_TSUWAMONO_PICK', _tsuwamono_pick_choice)
register_choice_handler('W02_TSUWAMONO_TOP_BOT', _tsuwamono_top_bot_choice)
register_spec_override('dm26rp4_012', lambda cd, sp: patch_spec(sp, stay_burst=True, shield_trigger=True), workstream=WS)

def _shikigami_on_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        sc = owner.deck.pop(0)
        sc.tapped = False
        owner.shields.append(sc)
    return True

def _shikigami_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    until_gt = _until_my_next_turn(engine, owner)
    prev = getattr(owner, 'shields_st_until_global_turn', -1)
    setattr(owner, 'shields_st_until_global_turn', max(prev, until_gt))
    engine.state.event_log.append(f'[{owner.name}] 《邪沌忍法 メカ巻きの術》: 次の自ターン開始まで自シールドすべてにS・トリガー付与')
    return True
register_trigger_handler('dm26rp4_012', 'ON_PLAY', _shikigami_on_play, workstream=WS)
register_trigger_handler('dm26rp4_012', 'SPELL_RESOLVE', _shikigami_spell, workstream=WS)
register_spec_override('dm26rp4_013', lambda cd, sp: patch_spec(sp, cant_be_attacked=True, stay_burst=True), workstream=WS)

def _suzuri_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    pool = [owner.deck.pop(0) for _ in range(n)]
    cands = [c for c in pool if _has_race(c.card_def, 'マジック', 'アビス') and (c.card_def.cost <= 5 or (c.card_def.spell_side_cost is not None and c.card_def.spell_side_cost <= 5))]
    if not cands:
        owner.deck.extend(pool)
        return True
    if not ctx.get('allow_interactive', True):
        chosen = cands[0]
        pool.remove(chosen)
        owner.deck.extend(pool)
        _execute_card_free(engine, owner, chosen, from_zone='DECK', max_cost=5)
        return True
    pc = PendingChoice(effect_id='W02_SUZURI_MEKRAID', choice_kind='CARD', owner_id=owner.player_id, source_card_name='♪イキルスミモ シンダスミモ スミズミスル', prompt='マジック+アビス・メクレイド5: コスト5以下のカードを1枚無料実行してもよい', candidates=cands, allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), pool=pool)
    return _open_choice(engine, pc)

def _suzuri_mekraid_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    chosen = None
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in pool:
            pool.remove(chosen)
    me.deck.extend(pool)
    if chosen is not None:
        _execute_card_free(engine, me, chosen, from_zone='DECK', max_cost=5)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_013', 'SPELL_RESOLVE', _suzuri_spell, workstream=WS)
register_choice_handler('W02_SUZURI_MEKRAID', _suzuri_mekraid_choice)
register_spec_override('dm26rp4_017', lambda cd, sp: patch_spec(sp, slayer=True, stay_burst=True, shield_trigger=True), workstream=WS)

def _shishiodoshi_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        engine._destroy_stack(opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_GERACCHO_DESTROY', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='「驚いたか？」', prompt='破壊する相手のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)
register_trigger_handler('dm26rp4_017', 'SPELL_RESOLVE', _shishiodoshi_spell, workstream=WS)
register_spec_override('dm26rp4_018', lambda cd, sp: patch_spec(sp, battle_power_bonus=3000, stay_burst=True, shield_trigger=True), workstream=WS)

def _all_battle_candidates(engine: 'BattleEngine', owner: PlayerZoneState, exclude: tuple[int, int] | None=None) -> list[tuple[int, ElementStack]]:
    opp = engine.state.players[1 - owner.player_id]
    out: list[tuple[int, ElementStack]] = []
    for s in owner.battle_zone:
        if not s.is_sealed and engine._is_stack_creature(owner, s):
            if exclude != (owner.player_id, s.instance_id):
                out.append((owner.player_id, s))
    for s in opp.battle_zone:
        if not s.is_sealed and engine._is_stack_creature(opp, s) and (not engine._is_untargetable(opp, s)):
            if exclude != (opp.player_id, s.instance_id):
                out.append((opp.player_id, s))
    return out

def _ark_bolshack_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = _all_battle_candidates(engine, owner)
    if len(cands) < 2:
        return True
    if not ctx.get('allow_interactive', True):
        (p1_id, s1), (p2_id, s2) = (cands[0], cands[1])
        engine._resolve_creature_battle(engine.state.players[p1_id], s1, engine.state.players[p2_id], s2)
        return True
    pc = PendingChoice(effect_id='W02_ARK_BATTLE_1', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='「詰めが甘いわ！」', prompt='バトルさせる1体目のクリーチャーを選ぶ', candidates=[s.top_card for _, s in cands], target_instance_ids=[s.instance_id for _, s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'owner_ids': [pid for pid, _ in cands]})
    return _open_choice(engine, pc)

def _ark_battle_1_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    p1_id = int(pc.meta['owner_ids'][idx])
    s1_id = int(pc.target_instance_ids[idx])
    cands2 = _all_battle_candidates(engine, me, exclude=(p1_id, s1_id))
    if not cands2:
        engine._finish_effect_choice(pc)
        return True
    next_pc = PendingChoice(effect_id='W02_ARK_BATTLE_2', choice_kind='TARGET_CREATURE', owner_id=me.player_id, source_card_name='「詰めが甘いわ！」', prompt='バトルさせる2体目のクリーチャーを選ぶ', candidates=[s.top_card for _, s in cands2], target_instance_ids=[s.instance_id for _, s in cands2], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'p1_id': p1_id, 's1_id': s1_id, 'owner_ids': [pid for pid, _ in cands2]})
    _open_choice(engine, next_pc)
    return True

def _ark_battle_2_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    p1 = engine.state.players[int(pc.meta['p1_id'])]
    s1 = p1.find_stack(int(pc.meta['s1_id']))
    p2 = engine.state.players[int(pc.meta['owner_ids'][idx])]
    s2 = p2.find_stack(int(pc.target_instance_ids[idx]))
    if s1 is not None and s2 is not None:
        engine._resolve_creature_battle(p1, s1, p2, s2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_018', 'SPELL_RESOLVE', _ark_bolshack_spell, workstream=WS)
register_choice_handler('W02_ARK_BATTLE_1', _ark_battle_1_choice)
register_choice_handler('W02_ARK_BATTLE_2', _ark_battle_2_choice)
register_spec_override('dm26rp4_019', lambda cd, sp: patch_spec(sp, cant_attack_players=True, stay_burst=True), workstream=WS)

def _chouchin_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.mana_zone if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 6 and _has_race(c.card_def, 'アビス', 'ジャイアント')]
    if not cands:
        return True
    if not ctx.get('allow_interactive', True):
        chosen = cands[0]
        owner.mana_zone.remove(chosen)
        engine._enter_battle_zone(owner, chosen, from_zone='MANA', paid_mana=False)
        return True
    pc = PendingChoice(effect_id='W02_CHOUCHIN_MANA_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name='キユリのDSGラジオ', prompt='マナゾーンからコスト6以下のアビスまたはジャイアント・クリーチャーを1体出す', candidates=cands, allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _chouchin_mana_play_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in me.mana_zone:
            me.mana_zone.remove(chosen)
            engine._enter_battle_zone(me, chosen, from_zone='MANA', paid_mana=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_019', 'SPELL_RESOLVE', _chouchin_spell, workstream=WS)
register_choice_handler('W02_CHOUCHIN_MANA_PLAY', _chouchin_mana_play_choice)
register_spec_override('dm26rp4_029', lambda cd, sp: patch_spec(sp, hand_discard_immune=True), workstream=WS)

def _steam_spear_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    if not opp.hand:
        return True
    if not ctx.get('allow_interactive', True):
        c = opp.hand.pop(0)
        c.tapped = False
        opp.shields.append(c)
        return True
    pc = PendingChoice(effect_id='W02_LOCOMOXUS_PEEP', choice_kind='CARD', owner_id=owner.player_id, source_card_name='スチーム・スピア', prompt='相手の手札を見て、1枚選びシールド化してもよい', candidates=list(opp.hand), allow_pass=True, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _locomoxus_peep_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        chosen = pc.candidates[int(act['index'])]
        if chosen in opp.hand:
            opp.hand.remove(chosen)
            chosen.tapped = False
            opp.shields.append(chosen)
            engine.state.event_log.append(f'[{me.name}] 《スチーム・スピア》: 相手手札の《{chosen.name}》をシールド化')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_029', 'SPELL_RESOLVE', _steam_spear_spell, workstream=WS)
register_choice_handler('W02_LOCOMOXUS_PEEP', _locomoxus_peep_choice)
register_spec_override('dm26rp4_032', lambda cd, sp: sp, workstream=WS)

def _kawazu_on_opp_free_play(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    entered = ctx.get('entered_stack')
    if not isinstance(entered, ElementStack) or entered not in opp.battle_zone:
        creatures = [s for s in opp.battle_zone if engine._is_stack_creature(opp, s) and (not s.is_sealed)]
        entered = creatures[-1] if creatures else None
    if entered is not None:
        _bounce_stack(engine, opp, entered)
    return True

def _kawazu_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    n = min(3, len(owner.deck))
    if n == 0:
        return True
    pool = [owner.deck.pop(0) for _ in range(n)]
    if not ctx.get('allow_interactive', True) or len(pool) == 1:
        chosen = pool.pop(0)
        chosen.tapped = False
        owner.hand.append(chosen)
        for c in pool:
            c.tapped = False
            owner.graveyard.append(c)
        return True
    pc = PendingChoice(effect_id='W02_KAWAZU_PICK', choice_kind='CARD', owner_id=owner.player_id, source_card_name='♪カエルカエル スガタカエル ワタシワカル？', prompt='手札に加えるカードを1枚選ぶ（残りは墓地へ）', candidates=list(pool), allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), pool=pool)
    return _open_choice(engine, pc)

def _kawazu_pick_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    chosen = pc.candidates[int(act['index'])]
    if chosen in pool:
        pool.remove(chosen)
    chosen.tapped = False
    me.hand.append(chosen)
    for c in pool:
        c.tapped = False
        me.graveyard.append(c)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_032', 'ON_OPP_PLAY', lambda e, o, sc, ss, ctx: True, workstream=WS)
register_trigger_handler('dm26rp4_032', 'ON_OPP_FREE_PLAY', _kawazu_on_opp_free_play, workstream=WS)
register_trigger_handler('dm26rp4_032', 'SPELL_RESOLVE', _kawazu_spell, workstream=WS)
register_choice_handler('W02_KAWAZU_PICK', _kawazu_pick_choice)
register_spec_override('dm26rp4_037', lambda cd, sp: sp, workstream=WS)

def _tsurubeo_on_opp_attack(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    atk_id = engine.state.pending_attacker_id
    attacker = opp.find_stack(atk_id) if atk_id is not None else None
    if attacker is not None:
        engine._destroy_stack(opp, attacker)
    if source_stack is not None and source_stack in owner.battle_zone:
        engine._destroy_stack(owner, source_stack)
    return True

def _tsurubeo_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    moved = [c for c in owner.graveyard if c is not source_card]
    owner.graveyard = [c for c in owner.graveyard if c is source_card]
    for c in moved:
        c.tapped = False
        owner.hand.append(c)
    return True
register_trigger_handler('dm26rp4_037', 'ON_OPP_ATTACK', _tsurubeo_on_opp_attack, workstream=WS)
register_trigger_handler('dm26rp4_037', 'SPELL_RESOLVE', _tsurubeo_spell, workstream=WS)
register_spec_override('dm26rp4_039', lambda cd, sp: patch_spec(sp, speed_attacker=True, breakers=2, night_rush_cost=3, night_rush_civs=Civ.DARKNESS | Civ.FIRE), workstream=WS)

def _tosshin_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields:
        engine._draw(owner, 2)
        return True
    if not ctx.get('allow_interactive', True) or len(owner.shields) == 1:
        sc = engine._pop_shield_card(owner, 0, to_hand=False, allow_st=False)
        if sc is not None:
            sc.tapped = False
            owner.graveyard.append(sc)
        engine._draw(owner, 2)
        return True
    pc = PendingChoice(effect_id='W02_TOSSHIN_SHIELD', choice_kind='CARD', owner_id=owner.player_id, source_card_name='♪ヒョウリュウモノ エイゴナラバ キャストアウェイ', prompt='墓地に置く自分のシールドを1つ選ぶ（その後カードを2枚引く）', candidates=list(owner.shields), candidate_labels=[f'自分のシールド #{i + 1}' for i in range(len(owner.shields))], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _tosshin_shield_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(me.shields):
        sc = engine._pop_shield_card(me, idx, to_hand=False, allow_st=False)
        if sc is not None:
            sc.tapped = False
            me.graveyard.append(sc)
    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_039', 'SPELL_RESOLVE', _tosshin_spell, workstream=WS)
register_choice_handler('W02_TOSSHIN_SHIELD', _tosshin_shield_choice)
register_spec_override('dm26rp4_056', lambda cd, sp: patch_spec(sp, stay_burst=True), workstream=WS)

def _madonna_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        sc = owner.deck.pop(0)
        sc.tapped = False
        owner.shields.append(sc)
    return True
register_trigger_handler('dm26rp4_056', 'SPELL_RESOLVE', _madonna_spell, workstream=WS)
register_spec_override('dm26rp4_057', lambda cd, sp: patch_spec(sp, night_rush_cost=2, night_rush_civs=Civ.WATER | Civ.DARKNESS), workstream=WS)

def _shingon_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp, max_cost=3)
    if not targets:
        return True
    if not ctx.get('allow_interactive', True):
        _bounce_stack(engine, opp, targets[0])
        return True
    pc = PendingChoice(effect_id='W02_SHINGON_BOUNCE', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='♪コウフクロン サガシタトキ ワカレガール', prompt='手札に戻す相手のコスト3以下のクリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _shingon_bounce_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = opp.find_stack(tid) if tid is not None else None
        if target is not None:
            _bounce_stack(engine, opp, target)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_057', 'SPELL_RESOLVE', _shingon_spell, workstream=WS)
register_choice_handler('W02_SHINGON_BOUNCE', _shingon_bounce_choice)
register_spec_override('dm26rp4_059', lambda cd, sp: patch_spec(sp, stay_burst=True), workstream=WS)

def _naname_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    targets = _targetable_opp_creatures(engine, opp)
    until_gt = _until_my_next_turn(engine, owner)
    if not targets:
        engine._draw(owner, 1)
        return True
    if not ctx.get('allow_interactive', True):
        targets[0].freeze_until_global_turn = max(targets[0].freeze_until_global_turn, until_gt)
        engine._draw(owner, 1)
        return True
    pc = PendingChoice(effect_id='W02_FREEZE_NO_TAP', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='♪ココヲサルト カタルキミニ ムーンサルト', prompt='次の自分のターンのはじめまで攻撃もブロックもできなくする相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in targets], target_instance_ids=[s.instance_id for s in targets], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx), meta={'until_gt': until_gt, 'draw_after': 1})
    return _open_choice(engine, pc)
register_trigger_handler('dm26rp4_059', 'SPELL_RESOLVE', _naname_spell, workstream=WS)
register_spec_override('dm26rp4_063', lambda cd, sp: patch_spec(sp, stay_burst=True), workstream=WS)

def _hitane_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = engine.state.players[1 - owner.player_id]
    if not opp.hand or _has_hand_discard_immune(opp):
        return True
    idx = engine.rng.randrange(len(opp.hand))
    c = opp.hand.pop(idx)
    c.tapped = False
    opp.graveyard.append(c)
    engine._on_opp_cards_discarded(owner, opp, [c])
    return True
register_trigger_handler('dm26rp4_063', 'SPELL_RESOLVE', _hitane_spell, workstream=WS)
register_spec_override('dm26rp4_065', lambda cd, sp: patch_spec(sp, stay_burst=True), workstream=WS)

def _kajii_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    allies = [s for s in owner.battle_zone if engine._is_stack_creature(owner, s) and (not s.is_sealed)]
    if not allies:
        return True
    if not ctx.get('allow_interactive', True):
        chosen = next((s for s in allies if not s.tapped), allies[0])
        chosen.temp_sa_turn = owner.turn_count
        owner.sa_granted_ids.add(chosen.instance_id)
        return True
    pc = PendingChoice(effect_id='W02_KAJII_SA', choice_kind='TARGET_CREATURE', owner_id=owner.player_id, source_card_name='「下は大火事だッピ！」', prompt='このターン「スピードアタッカー」を与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in allies], target_instance_ids=[s.instance_id for s in allies], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, ctx))
    return _open_choice(engine, pc)

def _kajii_sa_choice(engine: 'BattleEngine', me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act['kind'] != 'PASS':
        tid = pc.target_instance_ids[int(act['index'])]
        target = me.find_stack(tid) if tid is not None else None
        if target is not None:
            target.temp_sa_turn = me.turn_count
            me.sa_granted_ids.add(target.instance_id)
            engine.state.event_log.append(f'[{me.name}] 《{target.top_card.name}》にスピードアタッカー付与')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_065', 'SPELL_RESOLVE', _kajii_spell, workstream=WS)
register_choice_handler('W02_KAJII_SA', _kajii_sa_choice)
register_spec_override('dm26rp4_069', lambda cd, sp: patch_spec(sp, stay_burst=True), workstream=WS)

def _azuki_spell(engine: 'BattleEngine', owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if owner.deck:
        engine._put_to_mana(owner, owner.deck.pop(0), force_tapped=True)
    return True
register_trigger_handler('dm26rp4_069', 'SPELL_RESOLVE', _azuki_spell, workstream=WS)
