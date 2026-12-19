from __future__ import annotations
from typing import TYPE_CHECKING, Any
from src.battle.battle_state import PendingChoice, canonical_card_id
from src.battle.cards.registry import mark_once_per_turn, patch_spec, register_choice_handler, register_replacement_hook, register_spec_override, register_static_hook, register_trigger_handler
from src.battle.effect_dsl import EffectAction
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
WS = 'W01_non_creature_elements'
ALL_FIVE_CIVS = Civ.LIGHT | Civ.WATER | Civ.DARKNESS | Civ.FIRE | Civ.NATURE
DIMENSION_CELL_IDS: frozenset[str] = frozenset({'dm26rp4_spr002', 'dm26rp4_spr003', 'dm26rp4_spr004', 'dm26rp4_spr005'})

def _ret_phase(engine: BattleEngine, ctx: dict[str, Any]) -> str:
    return str(ctx.get('return_phase') or engine.state.phase or 'MAIN')

def _ret_dp(engine: BattleEngine, owner: PlayerZoneState, ctx: dict[str, Any]) -> int:
    dp = ctx.get('return_decision_player')
    return owner.player_id if dp is None else int(dp)

def _repl_ret_phase_dp(engine: BattleEngine, owner: PlayerZoneState) -> tuple[str, int]:
    st = engine.state
    ret_p = st.pending_choice.return_phase if st.pending_choice is not None else st.phase if st.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE') else st.return_phase
    if ret_p in ('EFFECT_CHOICE', 'RESOLVE_CHOICE'):
        ret_p = 'MAIN'
    ret_d = st.pending_choice.return_decision_player if st.pending_choice is not None and st.pending_choice.return_decision_player is not None else st.decision_player
    if ret_d is None:
        ret_d = owner.player_id
    return (str(ret_p), int(ret_d))

def _open_w01_deck_bottom_order_choice(engine: BattleEngine, owner: PlayerZoneState, source_card_name: str, cards: list[CardInstance], *, return_phase: str, return_decision_player: int | None) -> bool:
    if not cards:
        return False
    if len(cards) == 1:
        cards[0].tapped = False
        owner.deck.append(cards[0])
        return False
    pc = PendingChoice(effect_id='W01_DECK_BOTTOM_ORDER', choice_kind='SELECT_CARD', owner_id=owner.player_id, source_card_name=source_card_name, prompt=f'《{source_card_name}》: 山札の下に置くカードを順に選んでください（残り{len(cards)}枚）', candidates=list(cards), candidate_labels=[f'[山札の下へ] {c.name}（コスト{c.card_def.cost}）' for c in cards], allow_pass=False, return_phase=return_phase, return_decision_player=return_decision_player, pool=list(cards))
    engine._open_effect_choice(pc)
    return True

def _choice_w01_deck_bottom_order(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    chosen = pc.candidates[idx]
    chosen.tapped = False
    me.deck.append(chosen)
    rem = [c for c in pc.pool if c is not chosen]
    if len(rem) >= 2:
        next_pc = PendingChoice(effect_id='W01_DECK_BOTTOM_ORDER', choice_kind='SELECT_CARD', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 山札の下に置くカードを順に選んでください（残り{len(rem)}枚）', candidates=rem, candidate_labels=[f'[山札の下へ] {c.name}（コスト{c.card_def.cost}）' for c in rem], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, pool=rem)
        engine._open_effect_choice(next_pc)
        return True
    if len(rem) == 1:
        rem[0].tapped = False
        me.deck.append(rem[0])
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W01_DECK_BOTTOM_ORDER', _choice_w01_deck_bottom_order)

def _interactive(ctx: dict[str, Any]) -> bool:
    return bool(ctx.get('allow_interactive', True))

def _opp_of(engine: BattleEngine, player: PlayerZoneState) -> PlayerZoneState:
    return engine.state.players[1 - player.player_id]

def _card_name(source_card: CardInstance | None, source_stack: ElementStack | None, fallback: str) -> str:
    if source_card is not None:
        return source_card.name
    if source_stack is not None:
        return source_stack.top_card.name
    return fallback

def _stack_contains_card_id(stack: ElementStack, card_id: str) -> bool:
    canon = canonical_card_id(card_id)
    if canonical_card_id(stack.top_card.card_id) == canon:
        return True
    return any((canonical_card_id(u.card_id) == canon for u in stack.under_cards))

def _is_neo_or_evo_host(stack: ElementStack) -> bool:
    if stack.is_sealed or not stack.is_creature:
        return False
    return stack.is_evolution or stack.top_card.card_def.is_neo_creature()

def _targetable_opp_stacks(engine: BattleEngine, opp: PlayerZoneState, *, element_target: bool=False, max_cost: int | None=None, max_power: int | None=None, untapped_only: bool=False, tapped_only: bool=False) -> list[ElementStack]:
    out: list[ElementStack] = []
    for s in opp.battle_zone:
        if s.is_sealed:
            continue
        if not element_target and (not s.is_creature):
            continue
        if engine._is_untargetable(opp, s):
            continue
        if max_cost is not None and s.top_card.card_def.cost > max_cost:
            continue
        if max_power is not None:
            if not s.is_creature:
                continue
            if engine._stack_effective_power(opp, s) > max_power:
                continue
        if untapped_only and s.tapped:
            continue
        if tapped_only and (not s.tapped):
            continue
        out.append(s)
    return out

def _own_creatures(owner: PlayerZoneState, *, exclude_id: int | None=None) -> list[ElementStack]:
    return [s for s in owner.battle_zone if not s.is_sealed and s.is_creature and (exclude_id is None or s.instance_id != exclude_id)]

def _shield_under_map(player: PlayerZoneState) -> dict[int, list[CardInstance]]:
    m = getattr(player, 'shield_under_cards', None)
    if m is None:
        m = {}
        setattr(player, 'shield_under_cards', m)
    return m

def _total_shield_zone_cards(player: PlayerZoneState) -> int:
    under = _shield_under_map(player)
    extra = sum((len(v) for uid, v in under.items() if any((sh.uid == uid for sh in player.shields))))
    return len(player.shields) + extra

def _discard_from_hand(engine: BattleEngine, player: PlayerZoneState, card: CardInstance) -> bool:
    if card not in player.hand:
        return False
    player.hand.remove(card)
    card.tapped = False
    player.graveyard.append(card)
    engine.state.event_log.append(f'  -> {player.name} は手札から《{card.name}》を捨てた')
    engine._on_self_cards_discarded(player, [card])
    engine._on_cards_put_to_grave(player, [card])
    return True

def _resolve_played_stack(player: PlayerZoneState, ctx: dict[str, Any]) -> ElementStack | None:
    entered: ElementStack | None = ctx.get('entered_stack')
    if entered is not None:
        return entered
    pid = ctx.get('played_stack_id')
    if pid is not None:
        return player.find_stack(int(pid))
    return None

def _can_enter_bz_for_creature(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance) -> bool:
    from src.engine.state import MAX_BZ_SLOTS
    if not engine._can_player_play_creature(owner):
        return False
    if len(owner.battle_zone) < MAX_BZ_SLOTS:
        return True
    return bool(engine._find_neo_evo_targets(owner, card.card_def))

def _remove_element_to_deck_top(engine: BattleEngine, actor: PlayerZoneState, target_owner: PlayerZoneState, target: ElementStack, reason: str, *, is_targeted: bool=False) -> None:
    if is_targeted and actor.player_id != target_owner.player_id:
        engine._notify_creature_targeted_by_opp(target_owner, target)
    if engine._has_leave_immunity(target_owner, target):
        engine.state.event_log.append(f'  -> コハク耐性: {target.top_card.name} は場を離れない（{reason}無効）')
        return
    if target.top_card.card_def.is_g_neo and target.is_evolution:
        moved = list(target.under_cards)
        target.under_cards.clear()
        for c in reversed(moved):
            c.tapped = False
            target_owner.deck.insert(0, c)
        engine.state.event_log.append(f'  -> G-NEO置換: {target.top_card.name} の下から{len(moved)}枚を山札の上へ（{reason}）')
        return
    for g in list(target_owner.battle_zone):
        if g.crossed_to_id == target.instance_id:
            g.crossed_to_id = None
    engine._restore_copied_card(target)
    was_hyper = target.is_hyper_active(target_owner.turn_count, engine.state.global_turn)
    top = target.top_card
    if target in target_owner.battle_zone:
        target_owner.battle_zone.remove(target)
    for c in reversed(target.all_cards()):
        c.tapped = False
        target_owner.deck.insert(0, c)
    engine.state.event_log.append(f'  -> 《{reason}》: 《{top.name}》を山札の上に置いた')
    if engine._stack_has_dsl_trigger(target_owner, target, 'ON_LEAVE'):
        engine._enqueue_trigger(owner_id=target_owner.player_id, trigger_type='ON_LEAVE', source_card=top, source_stack_id=None, payload={'was_hyper': was_hyper, 'reason': 'DECK_TOP'})

def _is_dimension_cell(card: CardInstance) -> bool:
    cd = card.card_def
    if cd.card_id in DIMENSION_CELL_IDS:
        return True
    if 'ディメンジョン・セル' in cd.text or any(('ディメンジョン・セル' in r for r in cd.races)):
        return True
    return cd.card_type == CardType.SPELL and cd.name.startswith('久遠の本質')

def _open_opt_draw_choice(engine: BattleEngine, owner: PlayerZoneState, source_name: str, count: int, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    if not _interactive(ctx):
        engine._draw(owner, count)
        return True
    dummy = owner.deck[0]
    pc = PendingChoice(effect_id='W01_OPT_DRAW', choice_kind='MODE', owner_id=owner.player_id, source_card_name=source_name, prompt=f'《{source_name}》: カードを{count}枚引きますか？', candidates=[dummy], candidate_labels=[f'カードを{count}枚引く'], allow_pass=True, pass_label='引かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'draw_count': count})
    engine._open_effect_choice(pc)
    return True

def _choice_opt_draw(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        cnt = int(pc.meta.get('draw_count', 1))
        engine._draw(me, cnt)
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W01_OPT_DRAW', _choice_opt_draw)

def _open_put_self_under_neo_or_evo(engine: BattleEngine, owner: PlayerZoneState, source_stack: ElementStack | None, source_name: str, return_phase: str, return_dp: int, *, interactive: bool=True) -> bool:
    if source_stack is None or source_stack not in owner.battle_zone:
        return False
    hosts = [s for s in owner.battle_zone if s is not source_stack and _is_neo_or_evo_host(s)]
    if not hosts:
        return False
    if not interactive:
        host = hosts[0]
        owner.battle_zone.remove(source_stack)
        host.add_under_cards(source_stack.all_cards())
        engine.state.event_log.append(f'  -> 《{source_name}》を《{host.top_card.name}》の下に置いた')
        return False
    pc = PendingChoice(effect_id='W01_PUT_SELF_UNDER_NEO_OR_EVO', choice_kind='STACK', owner_id=owner.player_id, source_card_name=source_name, prompt=f'《{source_name}》: 自分のNEO/進化クリーチャー1体の下に置きますか？', candidates=[h.top_card for h in hosts], target_instance_ids=[h.instance_id for h in hosts], candidate_labels=[f'{h.top_card.name} の下に置く' for h in hosts], allow_pass=True, pass_label='置かない', return_phase=return_phase, return_decision_player=return_dp, meta={'source_stack_id': source_stack.instance_id})
    engine._open_effect_choice(pc)
    return True

def _choice_put_self_under_neo_or_evo(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        src_id = int(pc.meta.get('source_stack_id', -1))
        src_stack = me.find_stack(src_id)
        host_id = pc.target_instance_ids[idx] if idx < len(pc.target_instance_ids) else None
        host = me.find_stack(int(host_id)) if host_id is not None else None
        if src_stack is not None and host is not None and (src_stack is not host) and (src_stack in me.battle_zone):
            me.battle_zone.remove(src_stack)
            host.add_under_cards(src_stack.all_cards())
            engine.state.event_log.append(f'  -> 《{pc.source_card_name}》を《{host.top_card.name}》の下に置いた')
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W01_PUT_SELF_UNDER_NEO_OR_EVO', _choice_put_self_under_neo_or_evo)

def _powered_breaker_hook(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, base: int, h_owner: PlayerZoneState, h_stack: ElementStack, *, card_id: str) -> int:
    if owner.player_id != h_owner.player_id:
        return base
    if target is h_stack and _stack_contains_card_id(target, card_id):
        pw = engine._stack_effective_power(owner, target)
        pb = 1 + pw // 6000 if pw >= 6000 else 1
        return max(base, pb)
    return base

def _w01_sasageru_declined(engine: BattleEngine, stack: ElementStack) -> bool:
    declined = getattr(engine, '_decline_opt_cost_ids', None) or getattr(engine.state, '_decline_opt_cost_ids', None)
    if declined and 'SASAGERU' in declined:
        return True
    active_uids = getattr(engine, '_active_sasageru_uids', None)
    if active_uids is not None and stack.instance_id not in active_uids and (stack.top_card.uid not in active_uids):
        return True
    return False

def _make_sasageru_cost_mod(reduction: int):

    def _cost_mod(engine: BattleEngine, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
        if h_stack is None or player.player_id != h_owner.player_id:
            return cost
        if _w01_sasageru_declined(engine, h_stack) or getattr(card, '_skip_sasageru_destroy', False):
            return cost
        cd = card.card_def
        if cd.card_type == CardType.CREATURE and any(('ディスペクター' in r for r in cd.races)):
            return max(1, cost - reduction)
        return cost
    return _cost_mod

def _make_sasageru_on_ally_play(card_id: str, reduction: int):

    def _on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
        if source_stack is None or source_stack not in owner.battle_zone:
            return True
        entered = _resolve_played_stack(owner, ctx)
        if entered is None or entered is source_stack or (not entered.is_creature):
            return True
        if _w01_sasageru_declined(engine, source_stack) or ctx.get('skip_sasageru') or getattr(entered, '_skip_sasageru_destroy', False) or (ctx.get('is_summon') is False) or (ctx.get('paid_mana') is False):
            return True
        if not any(('ディスペクター' in r for r in entered.top_card.card_def.races)):
            return True
        engine.state.event_log.append(f'  -> ササゲール{reduction}: 《{source_stack.top_card.name}》を破壊して《{entered.top_card.name}》を召喚')
        engine._destroy_stack(owner, source_stack)
        return True
    return _on_ally_play
register_spec_override('dm26rp3_035', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, untargetable=False, actions=()), workstream=WS)
register_static_hook('dm26rp3_035', 'COST_MOD', _make_sasageru_cost_mod(3), workstream=WS)
register_trigger_handler('dm26rp3_035', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_035', 3), workstream=WS)

def _aarkaite_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    top_cards = owner.deck[:4]
    if not top_cards:
        return True
    del owner.deck[:len(top_cards)]
    name = _card_name(source_card, source_stack, 'アアルカイトの電影')
    if not _interactive(ctx):
        picked = top_cards[0]
        picked.tapped = False
        owner.hand.append(picked)
        for rest in top_cards[1:]:
            rest.tapped = False
            owner.deck.append(rest)
        return True
    pc = PendingChoice(effect_id='W01_AARKAITE_LOOK4', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 山札の上から{len(top_cards)}枚から1枚を手札に加える', candidates=list(top_cards), candidate_labels=[c.name for c in top_cards], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), pool=list(top_cards))
    engine._open_effect_choice(pc)
    return True

def _choice_aarkaite_look4(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    pool = list(pc.pool)
    picked = pool.pop(idx)
    picked.tapped = False
    me.hand.append(picked)
    engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{picked.name}》を手札に加え、残りを山札の下へ')
    if _open_w01_deck_bottom_order_choice(engine, me, pc.source_card_name, pool, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
        return True
    engine._finish_effect_choice(pc)
    return True

def _aarkaite_on_destroy(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = _own_creatures(owner)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'アアルカイトの電影')
    if not _interactive(ctx):
        t = cands[0]
        until_turn = owner.turn_count + 1
        setattr(t, 'spell_untargetable_until_turn', until_turn)
        m = getattr(owner, 'spell_untargetable_until', None)
        if m is None:
            m = {}
            setattr(owner, 'spell_untargetable_until', m)
        m[t.instance_id] = until_turn
        return True
    pc = PendingChoice(effect_id='W01_AARKAITE_ON_DESTROY', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 次の自分のターンのはじめまで呪文によって選ばれない自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_aarkaite_on_destroy(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = me.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        until_turn = me.turn_count + 1
        setattr(target, 'spell_untargetable_until_turn', until_turn)
        m = getattr(me, 'spell_untargetable_until', None)
        if m is None:
            m = {}
            setattr(me, 'spell_untargetable_until', m)
        m[target.instance_id] = until_turn
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》は次の自分のターンのはじめまで相手の呪文によって選ばれない')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_035', 'ON_PLAY', _aarkaite_on_play, workstream=WS)
register_trigger_handler('dm26rp3_035', 'ON_DESTROY', _aarkaite_on_destroy, workstream=WS)
register_choice_handler('W01_AARKAITE_LOOK4', _choice_aarkaite_look4)
register_choice_handler('W01_AARKAITE_ON_DESTROY', _choice_aarkaite_on_destroy)
register_spec_override('dm26rp3_040', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, summon_from_grave=False, actions=()), workstream=WS)
register_static_hook('dm26rp3_040', 'GRAVE_SUMMON_GRANT', lambda e, player, h_owner, h_stack, card=None: player.player_id == h_owner.player_id and e.state.turn_player == player.player_id and (h_stack is None or (not h_stack.is_sealed and h_stack.used_once_per_turn.get('grave_summon_grant') != e.state.global_turn)) and (card is None or any(('ディスペクター' in r for r in card.card_def.races or ()))), workstream=WS)
register_static_hook('dm26rp3_040', 'COST_MOD', _make_sasageru_cost_mod(3), workstream=WS)
register_trigger_handler('dm26rp3_040', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_040', 3), workstream=WS)

def _astra_seele_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    tp_id = engine.state.turn_player
    order = [tp_id, 1 - tp_id]
    name = _card_name(source_card, source_stack, 'ア・ストラ・ゼーレの電影')
    if not _interactive(ctx):
        for pid in order:
            pl = engine.state.players[pid]
            if pl.hand:
                _discard_from_hand(engine, pl, pl.hand[-1])
        return True

    def _open_for_queue(queue: list[int], ret_phase: str, ret_dp: int) -> bool:
        while queue:
            pid = queue.pop(0)
            pl = engine.state.players[pid]
            if not pl.hand:
                continue
            pc = PendingChoice(effect_id='W01_ASTRA_SEELE_DISCARD', choice_kind='CARD', owner_id=pid, source_card_name=name, prompt=f'《{name}》: 手札を1枚選び捨てる', candidates=list(pl.hand), candidate_labels=[c.name for c in pl.hand], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, meta={'remaining_pids': list(queue)})
            engine._open_effect_choice(pc)
            return True
        return False
    _open_for_queue(order, _ret_phase(engine, ctx), _ret_dp(engine, owner, ctx))
    return True

def _choice_astra_seele_discard(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(pc.candidates):
        _discard_from_hand(engine, me, pc.candidates[idx])
    rem = list(pc.meta.get('remaining_pids') or [])
    while rem:
        next_pid = rem.pop(0)
        next_pl = engine.state.players[next_pid]
        if not next_pl.hand:
            continue
        next_pc = PendingChoice(effect_id='W01_ASTRA_SEELE_DISCARD', choice_kind='CARD', owner_id=next_pid, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 手札を1枚選び捨てる', candidates=list(next_pl.hand), candidate_labels=[c.name for c in next_pl.hand], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining_pids': rem})
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_040', 'ON_PLAY', _astra_seele_on_play, workstream=WS)
register_choice_handler('W01_ASTRA_SEELE_DISCARD', _choice_astra_seele_discard)
register_spec_override('dm26rp3_057', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, shield_trigger=False, is_twinpact=True), workstream=WS)
register_static_hook('dm26rp3_057', 'COST_MOD', _make_sasageru_cost_mod(2), workstream=WS)
register_trigger_handler('dm26rp3_057', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_057', 2), workstream=WS)

def _crysta_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'シディアン・ニーラム')
    if not _interactive(ctx):
        engine._remove_specific_opp_element(owner, opp, cands[0], 'shield', name)
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のクリーチャーを1体選び、シールド化する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'shield', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True

def _choice_remove_opp_single(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        iid = pc.target_instance_ids[idx] if idx < len(pc.target_instance_ids) else None
        t_pid = int(pc.meta.get('target_pid', opp.player_id))
        if isinstance(pc.meta.get('target_pids'), list) and idx < len(pc.meta['target_pids']):
            t_pid = int(pc.meta['target_pids'][idx])
        target_owner = engine.state.players[t_pid]
        target = target_owner.find_stack(int(iid)) if iid is not None else None
        dest = str(pc.meta.get('dest', 'grave'))
        if target is not None:
            if dest == 'destroy':
                engine._destroy_stack(target_owner, target)
            else:
                engine._remove_specific_opp_element(me, target_owner, target, dest, pc.source_card_name)
    if pc.meta.get('chain_put_self_under'):
        src_id = int(pc.meta.get('source_stack_id', -1))
        src_stack = me.find_stack(src_id)
        if _open_put_self_under_neo_or_evo(engine, me, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id):
            return True
    engine._finish_effect_choice(pc)
    return True
register_choice_handler('W01_REMOVE_OPP_SINGLE', _choice_remove_opp_single)
register_trigger_handler('dm26rp3_057', 'SPELL_RESOLVE', _crysta_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_057__spell', 'SPELL_RESOLVE', _crysta_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_057__spell_side', 'SPELL_RESOLVE', _crysta_spell_resolve, workstream=WS)
register_spec_override('dm26rp3_061', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, shield_trigger=False, is_twinpact=True, actions=(EffectAction(trigger='SPELL_RESOLVE', op='BOUNCE_OPP', count=1, element_target=True),)), workstream=WS)
register_static_hook('dm26rp3_061', 'COST_MOD', _make_sasageru_cost_mod(2), workstream=WS)
register_trigger_handler('dm26rp3_061', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_061', 2), workstream=WS)

def _zaessa_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=True)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '六奇怪の無 ～氾濫する覇王～')
    if not _interactive(ctx):
        engine._remove_specific_opp_element(owner, opp, cands[0], 'hand', name)
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のエレメントを1つ選び、持ち主の手札に戻す', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'hand', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_061', 'SPELL_RESOLVE', _zaessa_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_061__spell', 'SPELL_RESOLVE', _zaessa_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_061__spell_side', 'SPELL_RESOLVE', _zaessa_spell_resolve, workstream=WS)
register_spec_override('dm26rp3_066', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, shield_trigger=False, is_twinpact=True), workstream=WS)
register_static_hook('dm26rp3_066', 'COST_MOD', _make_sasageru_cost_mod(2), workstream=WS)
register_trigger_handler('dm26rp3_066', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_066', 2), workstream=WS)

def _bagin_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False, untapped_only=True)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '卑劣な裏切り')
    if not _interactive(ctx):
        engine._destroy_stack(opp, cands[0])
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のアンタップしているクリーチャーを1体選び、破壊する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'destroy', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_066', 'SPELL_RESOLVE', _bagin_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_066__spell', 'SPELL_RESOLVE', _bagin_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_066__spell_side', 'SPELL_RESOLVE', _bagin_spell_resolve, workstream=WS)
register_spec_override('dm26rp3_071', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, shield_trigger=False, is_twinpact=True, actions=(EffectAction(trigger='SPELL_RESOLVE', op='DESTROY_OPP', count=1, max_power=6000),)), workstream=WS)
register_static_hook('dm26rp3_071', 'COST_MOD', _make_sasageru_cost_mod(2), workstream=WS)
register_trigger_handler('dm26rp3_071', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_071', 2), workstream=WS)

def _chuchuris_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False, max_power=6000)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '“無我怒”駆乱襲')
    if not _interactive(ctx):
        engine._destroy_stack(opp, cands[0])
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のパワー6000以下のクリーチャーを1体選び、破壊する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'destroy', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_071', 'SPELL_RESOLVE', _chuchuris_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_071__spell', 'SPELL_RESOLVE', _chuchuris_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_071__spell_side', 'SPELL_RESOLVE', _chuchuris_spell_resolve, workstream=WS)
register_spec_override('dm26rp3_075', lambda cd, sp: patch_spec(sp, breakers=0, sasageru=0, shield_trigger=False, is_twinpact=True), workstream=WS)
register_static_hook('dm26rp3_075', 'COST_MOD', _make_sasageru_cost_mod(2), workstream=WS)
register_trigger_handler('dm26rp3_075', 'ON_ALLY_PLAY', _make_sasageru_on_ally_play('dm26rp3_075', 2), workstream=WS)

def _lugundodo_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    opp_cands = _targetable_opp_stacks(engine, opp, element_target=True, max_cost=5)
    own_cands = [s for s in owner.battle_zone if not s.is_sealed and s.top_card.card_def.cost <= 5]
    all_pairs: list[tuple[int, ElementStack]] = [(opp.player_id, s) for s in opp_cands] + [(owner.player_id, s) for s in own_cands]
    if not all_pairs:
        return True
    name = _card_name(source_card, source_stack, 'マメ・ウィズ・ア・ミッション')
    if not _interactive(ctx):
        t_pid, target = all_pairs[0]
        engine._remove_specific_opp_element(owner, engine.state.players[t_pid], target, 'mana', name)
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: コスト5以下のエレメントを1つ選び、持ち主のマナゾーンに置く', candidates=[s.top_card for _, s in all_pairs], target_instance_ids=[s.instance_id for _, s in all_pairs], candidate_labels=[f"{('相手' if pid == opp.player_id else '自分')}: {s.top_card.name}" for pid, s in all_pairs], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'mana', 'target_pids': [pid for pid, _ in all_pairs]})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp3_075', 'SPELL_RESOLVE', _lugundodo_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_075__spell', 'SPELL_RESOLVE', _lugundodo_spell_resolve, workstream=WS)
register_trigger_handler('dm26rp3_075__spell_side', 'SPELL_RESOLVE', _lugundodo_spell_resolve, workstream=WS)
register_spec_override('dm26rp2_015', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, actions=()), workstream=WS)

def _is_d2_field_stack(s: ElementStack) -> bool:
    if not s.is_field:
        return False
    cd = s.top_card.card_def
    return 'D2フィールド' in cd.text or 'Dスイッチ' in cd.text or cd.name.startswith('Dの')

def _vice_virtue_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for pl in engine.state.players:
        for s in list(pl.battle_zone):
            if s is source_stack:
                continue
            if _is_d2_field_stack(s):
                engine._destroy_stack(pl, s)
    return True

def _vice_virtue_on_turn_end(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, 'Dの機動 ヴァイス・ヴァーチュー'), 1, ctx)

def _vice_virtue_eligible_non_creatures(owner: PlayerZoneState) -> list[tuple[CardInstance, bool]]:
    mana_civs = owner.mana_civs()
    res: list[tuple[CardInstance, bool]] = []
    for c in owner.hand:
        cd = c.card_def
        if cd.card_type != CardType.CREATURE:
            if cd.cost <= 5 and cd.civs & mana_civs == cd.civs:
                res.append((c, False))
        if cd.spell_side_cost is not None and cd.spell_side_cost <= 5:
            sp_civs = cd.spell_side_civs or cd.civs
            if sp_civs & mana_civs == sp_civs:
                res.append((c, True))
    return res

def _execute_non_creature_free(engine: BattleEngine, owner: PlayerZoneState, card: CardInstance, *, cast_spell_side: bool=False, allow_interactive: bool=True, return_phase: str | None=None, return_decision_player: int | None=None) -> bool:
    from src.battle.effect_executor import _execute_free_card, execute_triggered_effects
    if card in owner.hand:
        owner.hand.remove(card)
    cd = card.card_def
    if cast_spell_side or cd.card_type == CardType.SPELL:
        return bool(_execute_free_card(engine, owner, card, from_zone='HAND', cast_spell_side=cast_spell_side, allow_interactive=allow_interactive))
    if cd.card_type == CardType.CASTLE:
        card.tapped = False
        owner.shields.append(card)
        owner.face_up_shield_uids.add(card.uid)
        return bool(execute_triggered_effects(engine, owner.player_id, cd, 'ON_PLAY', source_card=card, allow_interactive=allow_interactive, return_phase=return_phase, return_decision_player=return_decision_player))
    st_el = engine._enter_battle_zone(owner, card, from_zone='HAND')
    return bool(execute_triggered_effects(engine, owner.player_id, cd, 'ON_PLAY', source_stack=st_el, source_card=card, allow_interactive=allow_interactive, return_phase=return_phase, return_decision_player=return_decision_player))

def _vice_virtue_on_opp_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.d_switch_used:
        return True
    if ctx.get('target_id') is not None or ctx.get('attack_target_id') is not None or engine.state.pending_attack_target_id is not None:
        return True
    eligible = _vice_virtue_eligible_non_creatures(owner)
    name = _card_name(source_card, source_stack, 'Dの機動 ヴァイス・ヴァーチュー')
    if not _interactive(ctx):
        if eligible:
            source_stack.d_switch_used = True
            c, sp_side = eligible[0]
            _execute_non_creature_free(engine, owner, c, cast_spell_side=sp_side, allow_interactive=False)
        return True
    if not eligible:
        return True
    pc = PendingChoice(effect_id='W01_VICE_VIRTUE_DSWITCH', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》Dスイッチ: 上下逆さまにし、コスト5以下の非クリーチャーを無料で実行しますか？', candidates=[c for c, _ in eligible], candidate_labels=[f'{c.card_def.spell_side_name or c.name} (呪文側)' if sp else c.name for c, sp in eligible], allow_pass=True, pass_label='Dスイッチを使わない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'source_stack_id': source_stack.instance_id, 'cast_spell_sides': [sp for _, sp in eligible]})
    engine._open_effect_choice(pc)
    return True

def _choice_vice_virtue_dswitch(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
        if src_stack is not None and (not src_stack.d_switch_used):
            src_stack.d_switch_used = True
            idx = int(act['index'])
            card = pc.candidates[idx]
            sp_sides = pc.meta.get('cast_spell_sides') or []
            sp_side = bool(sp_sides[idx]) if idx < len(sp_sides) else False
            engine.state.event_log.append(f'  -> Dスイッチ発動: 《{pc.source_card_name}》を上下逆さまにした')
            paused = _execute_non_creature_free(engine, me, card, cast_spell_side=sp_side, allow_interactive=True, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            if paused:
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp2_015', 'ON_PLAY', _vice_virtue_on_play, workstream=WS)
register_trigger_handler('dm26rp2_015', 'ON_TURN_END', _vice_virtue_on_turn_end, workstream=WS)
register_trigger_handler('dm26rp2_015', 'ON_OPP_ATTACK', _vice_virtue_on_opp_attack, workstream=WS)
register_choice_handler('W01_VICE_VIRTUE_DSWITCH', _choice_vice_virtue_dswitch)
register_spec_override('dm26rp1_008', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, cross_gear_grant_sa=True, cross_gear_free_cross_on_etb=True, cross_gear_recross_on_attack=True, actions=()), workstream=WS)

def _shiden_opp_tap_untapped(engine: BattleEngine, owner: PlayerZoneState, name: str, ret_phase: str, ret_dp: int, *, interactive: bool=True) -> bool:
    opp = _opp_of(engine, owner)
    untapped = [s for s in opp.battle_zone if not s.is_sealed and s.is_creature and (not s.tapped)]
    if not untapped:
        return False
    if not interactive:
        untapped[0].tapped = True
        engine.state.event_log.append(f'  -> 《{name}》: 相手は《{untapped[0].top_card.name}》をタップした')
        return False
    pc = PendingChoice(effect_id='W01_SHIDEN_OPP_TAP', choice_kind='STACK', owner_id=opp.player_id, source_card_name=name, prompt=f'《{name}》: 自身のアンタップしているクリーチャーを1体選びタップする', candidates=[s.top_card for s in untapped], target_instance_ids=[s.instance_id for s in untapped], candidate_labels=[s.top_card.name for s in untapped], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp)
    engine._open_effect_choice(pc)
    return True

def _shiden_on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = _card_name(source_card, source_stack, '聖竜鎧 シデンズ・ソウル')
    entered_stack: ElementStack | None = _resolve_played_stack(owner, ctx)
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    if source_stack is not None and entered_stack is not None and entered_stack.is_creature:
        if not _interactive(ctx):
            source_stack.crossed_to_id = entered_stack.instance_id
            _shiden_opp_tap_untapped(engine, owner, name, ret_phase, ret_dp, interactive=False)
            return True
        pc = PendingChoice(effect_id='W01_SHIDEN_FREE_CROSS', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 《{entered_stack.top_card.name}》にコストを支払わずにクロスしますか？', candidates=[entered_stack.top_card], candidate_labels=[f'《{entered_stack.top_card.name}》にクロスする'], allow_pass=True, pass_label='クロスしない', return_phase=ret_phase, return_decision_player=ret_dp, meta={'gear_stack_id': source_stack.instance_id, 'entered_stack_id': entered_stack.instance_id, 'owner_pid': owner.player_id})
        engine._open_effect_choice(pc)
        return True
    _shiden_opp_tap_untapped(engine, owner, name, ret_phase, ret_dp, interactive=_interactive(ctx))
    return True

def _choice_shiden_free_cross(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        gear = me.find_stack(int(pc.meta.get('gear_stack_id', -1)))
        entered_id = int(pc.meta.get('entered_stack_id', -1))
        if gear is not None and me.find_stack(entered_id) is not None:
            gear.crossed_to_id = entered_id
            engine.state.event_log.append(f'  -> 《{pc.source_card_name}》を無料でクロスした')
    if _shiden_opp_tap_untapped(engine, me, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id, interactive=True):
        return True
    engine._finish_effect_choice(pc)
    return True

def _choice_shiden_opp_tap(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = me.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        target.tapped = True
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 相手は《{target.top_card.name}》をタップした')
    engine._finish_effect_choice(pc)
    return True

def _shiden_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or source_stack.crossed_to_id is None:
        return True
    others = _own_creatures(owner, exclude_id=source_stack.crossed_to_id)
    if not others:
        return True
    name = _card_name(source_card, source_stack, '聖竜鎧 シデンズ・ソウル')
    if not _interactive(ctx):
        source_stack.crossed_to_id = others[0].instance_id
        return True
    pc = PendingChoice(effect_id='W01_SHIDEN_RECROSS', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 他の自分のクリーチャーに無料でクロスしますか？', candidates=[s.top_card for s in others], target_instance_ids=[s.instance_id for s in others], candidate_labels=[s.top_card.name for s in others], allow_pass=True, pass_label='クロスし直さない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'gear_stack_id': source_stack.instance_id})
    engine._open_effect_choice(pc)
    return True

def _choice_shiden_recross(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        gear = me.find_stack(int(pc.meta.get('gear_stack_id', -1)))
        new_id = pc.target_instance_ids[idx]
        if gear is not None and new_id is not None and (me.find_stack(int(new_id)) is not None):
            gear.crossed_to_id = int(new_id)
            engine.state.event_log.append(f'  -> 《{pc.source_card_name}》を他のクリーチャーに再クロスした')
    engine._finish_effect_choice(pc)
    return True

def _shiden_repl_destroy(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_stack: ElementStack) -> bool:
    skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None) or set()
    if h_stack.instance_id in skip_ids:
        return False
    if h_stack.crossed_to_id is not None and target.instance_id == h_stack.crossed_to_id:
        leave_ctx = getattr(engine.state, '_active_leave_ctx', None) or {}
        leave_kind = str(leave_ctx.get('kind', 'DESTROY'))
        ret_p, ret_d = _repl_ret_phase_dp(engine, owner)
        pc = PendingChoice(effect_id='W01_SHIDEN_LEAVE_REPL', choice_kind='MODE', owner_id=owner.player_id, source_card_name=h_stack.top_card.name, prompt=f'《{h_stack.top_card.name}》: 《{target.top_card.name}》が場を離れるかわりにクロスを外しますか？（任意）', candidates=[target.top_card], target_instance_ids=[target.instance_id], candidate_labels=[f'[置換] クロスを外して《{target.top_card.name}》をとどまらせる'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, return_decision_player=ret_d, meta={'h_stack_id': h_stack.instance_id, 'target_stack_id': target.instance_id, 'leave_kind': leave_kind})
        engine._open_effect_choice(pc)
        return True
    return False

def _choice_w01_shiden_leave_repl(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    h_id = pc.meta.get('h_stack_id')
    t_id = pc.meta.get('target_stack_id')
    gear = me.find_stack(int(h_id)) if h_id is not None else None
    target = me.find_stack(int(t_id)) if t_id is not None else None
    if act.get('kind') != 'PASS':
        if gear is not None:
            gear.crossed_to_id = None
        if target is not None:
            engine.state.event_log.append(f'  -> 《聖竜鎧 シデンズ・ソウル》置換: クロスを外して《{target.top_card.name}》は場にとどまる')
        engine._finish_effect_choice(pc)
        return True
    if target is not None and gear is not None:
        skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None)
        if skip_ids is None:
            skip_ids = set()
            setattr(target, '_skip_w01_leave_repl_ids', skip_ids)
        skip_ids.add(gear.instance_id)
        try:
            _reinvoke_leave(engine, me, opp, target, str(pc.meta.get('leave_kind', 'DESTROY')))
        finally:
            skip_ids.discard(gear.instance_id)
    if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
        return True
    engine._finish_effect_choice(pc)
    return True

def _reinvoke_leave(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, target: ElementStack, leave_kind: str) -> None:
    if leave_kind == 'DESTROY':
        engine._destroy_stack(me, target)
    else:
        dest = {'BOUNCE': 'hand', 'MANA': 'mana', 'DECK_BOTTOM': 'deck_bottom', 'DECK_TOP': 'deck_top', 'SHIELD': 'shield'}.get(leave_kind, 'hand')
        engine._remove_specific_opp_element(opp, me, target, dest, '離脱置換辞退')
register_trigger_handler('dm26rp1_008', 'ON_ALLY_PLAY', _shiden_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp1_008', 'ON_ATTACK', _shiden_on_attack, workstream=WS)
register_replacement_hook('dm26rp1_008', 'ON_DESTROY', _shiden_repl_destroy, workstream=WS)
register_replacement_hook('dm26rp1_008', 'ON_LEAVE', _shiden_repl_destroy, workstream=WS)
register_choice_handler('W01_SHIDEN_FREE_CROSS', _choice_shiden_free_cross)
register_choice_handler('W01_SHIDEN_OPP_TAP', _choice_shiden_opp_tap)
register_choice_handler('W01_SHIDEN_RECROSS', _choice_shiden_recross)
register_choice_handler('W01_SHIDEN_LEAVE_REPL', _choice_w01_shiden_leave_repl)
register_spec_override('dm26rp1_001', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _lamoon_on_placed(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    castle_uid = source_card.uid if source_card is not None else -1
    under = _shield_under_map(owner).setdefault(castle_uid, [])
    added = 0
    for _ in range(2):
        if not owner.deck:
            break
        c = owner.deck.pop(0)
        c.tapped = False
        under.append(c)
        added += 1
    if added:
        engine.state.event_log.append(f'  -> 《神羅の銀月 ザ・ラムーン》: 山札の上から{added}枚をこのシールドの下に裏向きで置いた')
    return True

def _lamoon_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    key = f'lamoon_first_atk_{(source_card.uid if source_card else 0)}'
    if not mark_once_per_turn(engine, None, owner.player_id, key):
        return True
    attacker: ElementStack | None = ctx.get('attacker_stack') or source_stack
    if attacker is None and engine.state.pending_attacker_id is not None:
        attacker = owner.find_stack(engine.state.pending_attacker_id)
    if attacker is not None:
        owner.cannot_leave_until[attacker.instance_id] = max(owner.cannot_leave_until.get(attacker.instance_id, 0), owner.turn_count + 1)
        engine.state.event_log.append(f'  -> 《神羅の銀月 ザ・ラムーン》: 《{attacker.top_card.name}》は次の自分のターンのはじめまで離れない')
    engine._draw(owner, 1)
    return True
register_trigger_handler('dm26rp1_001', 'ON_PLAY', _lamoon_on_placed, workstream=WS)
register_trigger_handler('dm26rp1_001', 'ON_SHIELD_ADD', _lamoon_on_placed, workstream=WS)
register_trigger_handler('dm26rp1_001', 'ON_ATTACK', _lamoon_on_attack, workstream=WS)
register_spec_override('dm26rp1_002', lambda cd, sp: patch_spec(sp, breakers=0, opp_choice_steal=True, actions=()), workstream=WS)

def _original_bounce_tapped(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    tapped = _targetable_opp_stacks(engine, opp, element_target=False, tapped_only=True)
    if not tapped:
        return True
    name = _card_name(source_card, source_stack, '神帝の黒月 ジ・オリジナル')
    if not _interactive(ctx):
        for s in list(tapped):
            engine._remove_specific_opp_element(owner, opp, s, 'hand', name)
        return True
    pc = PendingChoice(effect_id='W01_ORIGINAL_BOUNCE_TAPPED', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のタップしているクリーチャーを手札に戻す（好きな数・終了はスキップ）', candidates=[s.top_card for s in tapped], target_instance_ids=[s.instance_id for s in tapped], candidate_labels=[s.top_card.name for s in tapped], allow_pass=True, pass_label='選択を終了する', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_original_bounce_tapped(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = opp.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        engine._remove_specific_opp_element(me, opp, target, 'hand', pc.source_card_name)
    remaining = _targetable_opp_stacks(engine, opp, element_target=False, tapped_only=True)
    if remaining:
        next_pc = PendingChoice(effect_id='W01_ORIGINAL_BOUNCE_TAPPED', choice_kind='STACK', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: さらに相手のタップしているクリーチャーを手札に戻しますか？', candidates=[s.top_card for s in remaining], target_instance_ids=[s.instance_id for s in remaining], candidate_labels=[s.top_card.name for s in remaining], allow_pass=True, pass_label='選択を終了する', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _original_on_turn_end(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, '神帝の黒月 ジ・オリジナル'), 1, ctx)
register_trigger_handler('dm26rp1_002', 'ON_PLAY', _original_bounce_tapped, workstream=WS)
register_trigger_handler('dm26rp1_002', 'ON_SHIELD_ADD', _original_bounce_tapped, workstream=WS)
register_trigger_handler('dm26rp1_002', 'ON_SHIELD_LEAVE', _original_bounce_tapped, workstream=WS)
register_trigger_handler('dm26rp1_002', 'ON_TURN_END', _original_on_turn_end, workstream=WS)
register_choice_handler('W01_ORIGINAL_BOUNCE_TAPPED', _choice_original_bounce_tapped)
register_spec_override('dm26rp1_023', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _white_neowave_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 1)
    if engine.state.phase == 'GAME_OVER':
        return True
    cands = [c for c in owner.hand if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 4 and _can_enter_bz_for_creature(engine, owner, c)]
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '創造の天空城 ホワイト・ネオウェーブ')
    if not _interactive(ctx):
        c = cands[0]
        owner.hand.remove(c)
        engine._deploy_creature_with_neo_choice(owner, c, from_zone='HAND')
        return True
    pc = PendingChoice(effect_id='W01_WHITE_NEOWAVE_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札からコスト4以下のクリーチャーを1体出してもよい', candidates=cands, candidate_labels=[c.name for c in cands], allow_pass=True, pass_label='出さない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_white_neowave_play(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.hand and _can_enter_bz_for_creature(engine, me, card):
            me.hand.remove(card)
            _, paused = engine._deploy_creature_with_neo_choice(me, card, from_zone='HAND', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            if paused:
                return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_023', 'ON_PLAY', _white_neowave_trigger, workstream=WS)
register_trigger_handler('dm26rp1_023', 'ON_SHIELD_ADD', _white_neowave_trigger, workstream=WS)
register_trigger_handler('dm26rp1_023', 'ON_TURN_START', _white_neowave_trigger, workstream=WS)
register_choice_handler('W01_WHITE_NEOWAVE_PLAY', _choice_white_neowave_play)
register_spec_override('dm26rp1_024', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _w01_opt_cost_declined(engine: BattleEngine, *keys: str, ctx: dict[str, Any] | None=None) -> bool:
    for container in (getattr(engine, '_decline_opt_cost_ids', None), getattr(engine.state, '_decline_opt_cost_ids', None), ctx.get('decline_opt_cost_ids') if isinstance(ctx, dict) else None):
        if container:
            for k in keys:
                if k in container:
                    return True
    return False

def _green_grandcross_cost_mod(engine: BattleEngine, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if player.player_id != h_owner.player_id or card.card_def.card_type != CardType.CREATURE:
        return cost
    if _w01_opt_cost_declined(engine, 'GREEN_GRANDCROSS', 'dm26rp1_024'):
        return cost
    p_map = getattr(player, 'used_once_per_turn', None) or {}
    if p_map.get('green_grandcross_cost') == engine.state.global_turn:
        return cost
    return max(1, cost - 1)

def _green_grandcross_on_turn_end(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    my_cnt = len(_own_creatures(owner))
    opp_cnt = len(_own_creatures(opp))
    if my_cnt <= opp_cnt:
        return True
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, '魂が休む庭園 グリーン・グランドクロス'), 1, ctx)

def _green_grandcross_on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if _w01_opt_cost_declined(engine, 'GREEN_GRANDCROSS', 'dm26rp1_024', ctx=ctx):
        return True
    if ctx.get('is_summon') is False or ctx.get('paid_mana') is False or ctx.get('from_zone') in ('DECK', 'EFFECT', 'REV_CHANGE', 'SHIELD', 'GRAVE'):
        return True
    entered = _resolve_played_stack(owner, ctx)
    if entered is not None and entered.is_creature and (not getattr(entered, '_entered_free', False)):
        p_map = getattr(owner, 'used_once_per_turn', None)
        if p_map is None:
            p_map = {}
            setattr(owner, 'used_once_per_turn', p_map)
        p_map['green_grandcross_cost'] = engine.state.global_turn
    return True
register_static_hook('dm26rp1_024', 'COST_MOD', _green_grandcross_cost_mod, workstream=WS)
register_trigger_handler('dm26rp1_024', 'ON_ALLY_PLAY', _green_grandcross_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp1_024', 'ON_TURN_END', _green_grandcross_on_turn_end, workstream=WS)
register_spec_override('dm26rp1_025', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _blue_tsunami_on_draw(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if engine.state.turn_player != owner.player_id:
        return True
    opp = _opp_of(engine, owner)
    if not opp.hand:
        return True
    name = _card_name(source_card, source_stack, '深き知識の神殿 ブルー・ツナミ')
    if not _interactive(ctx):
        _discard_from_hand(engine, opp, opp.hand[-1])
        return True
    pc = PendingChoice(effect_id='W01_OPP_SELF_DISCARD', choice_kind='CARD', owner_id=opp.player_id, source_card_name=name, prompt=f'《{name}》: 自身の手札を1枚選び、捨てる', candidates=list(opp.hand), candidate_labels=[c.name for c in opp.hand], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_opp_self_discard(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(pc.candidates):
        _discard_from_hand(engine, me, pc.candidates[idx])
    engine._finish_effect_choice(pc)
    return True

def _blue_tsunami_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    key = f'blue_tsunami_first_atk_{(source_card.uid if source_card else 0)}'
    if not mark_once_per_turn(engine, None, owner.player_id, key):
        return True
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, '深き知識の神殿 ブルー・ツナミ'), 1, ctx)
register_trigger_handler('dm26rp1_025', 'ON_DRAW', _blue_tsunami_on_draw, workstream=WS)
register_trigger_handler('dm26rp1_025', 'ON_ATTACK', _blue_tsunami_on_attack, workstream=WS)
register_choice_handler('W01_OPP_SELF_DISCARD', _choice_opp_self_discard)
register_spec_override('dm26rp1_026', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _black_explode_revive(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = [c for c in owner.graveyard if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 3 and _can_enter_bz_for_creature(engine, owner, c)]
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '覇王の前線基地 ブラック・エクスプロード')
    if not _interactive(ctx):
        c = cands[0]
        owner.graveyard.remove(c)
        engine._deploy_creature_with_neo_choice(owner, c, from_zone='GRAVE')
        return True
    pc = PendingChoice(effect_id='W01_BLACK_EXPLODE_REVIVE', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 自分の墓地からコスト3以下のクリーチャーを1体出してもよい', candidates=cands, candidate_labels=[c.name for c in cands], allow_pass=True, pass_label='出さない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_black_explode_revive(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.graveyard and _can_enter_bz_for_creature(engine, me, card):
            me.graveyard.remove(card)
            _, paused = engine._deploy_creature_with_neo_choice(me, card, from_zone='GRAVE', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
            if paused:
                return True
    engine._finish_effect_choice(pc)
    return True

def _black_explode_on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    castle_uid = source_card.uid if source_card is not None else -1
    other_shields = [sh for sh in owner.shields if sh.uid != castle_uid]
    if not other_shields:
        return True
    key = f'black_explode_ally_{castle_uid}'
    p_map = getattr(owner, 'used_once_per_turn', None) or {}
    if p_map.get(key) == engine.state.global_turn:
        return True
    name = _card_name(source_card, source_stack, '覇王の前線基地 ブラック・エクスプロード')
    if not _interactive(ctx):
        mark_once_per_turn(engine, None, owner.player_id, key)
        sh = other_shields[0]
        engine._execute_break_shields_by_uids(owner, owner, [sh.uid], reason=name)
        cands = _own_creatures(owner)
        if cands:
            cands[0].temp_sa_turn = owner.turn_count
            owner.sa_granted_ids.add(cands[0].instance_id)
        return True
    pc = PendingChoice(effect_id='W01_BLACK_EXPLODE_BREAK_OWN', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 自分の他のシールドを1つブレイクしますか？（そうしたら自軍1体にSA付与）', candidates=other_shields, candidate_labels=[f'シールド({i + 1})' for i in range(len(other_shields))], allow_pass=True, pass_label='ブレイクしない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'opt_key': key, 'castle_card': source_card})
    engine._open_effect_choice(pc)
    return True

def _black_explode_sa_followup(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    own_c = _own_creatures(owner)
    if not own_c:
        return True
    name = _card_name(source_card, source_stack, '覇王の前線基地 ブラック・エクスプロード')
    if not _interactive(ctx):
        own_c[0].temp_sa_turn = owner.turn_count
        owner.sa_granted_ids.add(own_c[0].instance_id)
        return True
    sa_pc = PendingChoice(effect_id='W01_GRANT_SA_OWN', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: このターン「スピードアタッカー」を与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in own_c], target_instance_ids=[s.instance_id for s in own_c], candidate_labels=[s.top_card.name for s in own_c], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(sa_pc)
    return True

def _choice_black_explode_break_own(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        sh = pc.candidates[idx]
        if sh in me.shields:
            opt_key = pc.meta.get('opt_key')
            if opt_key:
                mark_once_per_turn(engine, None, me.player_id, str(opt_key))
            paused = engine._execute_break_shields_by_uids(me, me, [sh.uid], reason=pc.source_card_name)
            if paused:
                castle_card = pc.meta.get('castle_card') or sh
                engine._enqueue_trigger(owner_id=me.player_id, trigger_type='W01_BLACK_EXPLODE_SA_FOLLOWUP', source_card=castle_card, source_stack_id=None, payload={'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
                return True
            own_c = _own_creatures(me)
            if own_c:
                sa_pc = PendingChoice(effect_id='W01_GRANT_SA_OWN', choice_kind='STACK', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: このターン「スピードアタッカー」を与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in own_c], target_instance_ids=[s.instance_id for s in own_c], candidate_labels=[s.top_card.name for s in own_c], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
                engine._open_effect_choice(sa_pc)
                return True
    engine._finish_effect_choice(pc)
    return True

def _choice_grant_sa_own(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = me.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        target.temp_sa_turn = me.turn_count
        me.sa_granted_ids.add(target.instance_id)
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》にスピードアタッカーを付与')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_026', 'ON_PLAY', _black_explode_revive, workstream=WS)
register_trigger_handler('dm26rp1_026', 'ON_SHIELD_ADD', _black_explode_revive, workstream=WS)
register_trigger_handler('dm26rp1_026', 'ON_SHIELD_LEAVE', _black_explode_revive, workstream=WS)
register_trigger_handler('dm26rp1_026', 'ON_ALLY_PLAY', _black_explode_on_ally_play, workstream=WS)
register_trigger_handler('dm26rp1_026', 'W01_BLACK_EXPLODE_SA_FOLLOWUP', _black_explode_sa_followup, workstream=WS)
register_choice_handler('W01_BLACK_EXPLODE_REVIVE', _choice_black_explode_revive)
register_choice_handler('W01_BLACK_EXPLODE_BREAK_OWN', _choice_black_explode_break_own)
register_choice_handler('W01_GRANT_SA_OWN', _choice_grant_sa_own)
register_spec_override('dm26rp1_027', lambda cd, sp: patch_spec(sp, breakers=0, grant_mana_summon_once_per_turn=True, actions=()), workstream=WS)

def _red_prominence_on_mana_summon(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.deck:
        return True
    name = _card_name(source_card, source_stack, '燃え尽きぬ館 レッド・プロミネンス')
    if not _interactive(ctx):
        c = owner.deck.pop(0)
        engine._put_to_mana(owner, c, force_tapped=True)
        return True
    pc = PendingChoice(effect_id='W01_OPT_MANA_BOOST_TAPPED', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 山札の上から1枚をタップしてマナゾーンに置きますか？', candidates=[owner.deck[0]], candidate_labels=['山札の上から1枚をタップしてマナゾーンに置く'], allow_pass=True, pass_label='置かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_opt_mana_boost_tapped(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        c = me.deck.pop(0)
        engine._put_to_mana(me, c, force_tapped=True)
    engine._finish_effect_choice(pc)
    return True

def _red_prominence_on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('from_zone') != 'MANA':
        return True
    entered: ElementStack | None = _resolve_played_stack(owner, ctx)
    if entered is None or not entered.is_creature:
        return True
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '燃え尽きぬ館 レッド・プロミネンス')
    if not _interactive(ctx):
        engine._resolve_creature_battle(owner, entered, opp, cands[0])
        return True
    pc = PendingChoice(effect_id='W01_RED_PROMINENCE_BATTLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 《{entered.top_card.name}》とバトルさせる相手のクリーチャーを1体選んでもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=True, pass_label='バトルしない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'entered_stack_id': entered.instance_id})
    engine._open_effect_choice(pc)
    return True

def _choice_red_prominence_battle(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        entered = me.find_stack(int(pc.meta.get('entered_stack_id', -1)))
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(int(iid)) if iid is not None else None
        if entered is not None and target is not None:
            engine._resolve_creature_battle(me, entered, opp, target)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_027', 'ON_MANA_SUMMON', _red_prominence_on_mana_summon, workstream=WS)
register_trigger_handler('dm26rp1_027', 'ON_ALLY_PLAY', _red_prominence_on_ally_play, workstream=WS)
register_choice_handler('W01_OPT_MANA_BOOST_TAPPED', _choice_opt_mana_boost_tapped)
register_choice_handler('W01_RED_PROMINENCE_BATTLE', _choice_red_prominence_battle)
register_spec_override('dm26rp1_031', lambda cd, sp: patch_spec(sp, breakers=0, opp_turn_power_bonus=0, actions=()), workstream=WS)

def _silver_glory_power_mod(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if owner.player_id == h_owner.player_id and target.is_creature and (engine.state.turn_player != h_owner.player_id):
        return 2000
    return 0

def _silver_glory_on_ally_destroy(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    destroyed_cards: list[CardInstance] = list(ctx.get('destroyed_cards') or [])
    if not destroyed_cards and ctx.get('destroyed_card') is not None:
        destroyed_cards = [ctx['destroyed_card']]
    in_grave = [c for c in destroyed_cards if c in owner.graveyard and c.card_def.card_type == CardType.CREATURE]
    if not in_grave:
        return True
    castle_uid = source_card.uid if source_card is not None else -1
    name = _card_name(source_card, source_stack, '我竜塔第六層 シルヴァー・グローリー')
    if not _interactive(ctx):
        under = _shield_under_map(owner).setdefault(castle_uid, [])
        for c in in_grave:
            owner.graveyard.remove(c)
            under.append(c)
        return True
    pc = PendingChoice(effect_id='W01_SILVER_GLORY_UNDER_SHIELD', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 破壊された《{in_grave[0].name}》を裏向きでこのシールドの下に置きますか？', candidates=[in_grave[0]], candidate_labels=[f'《{in_grave[0].name}》をこのシールドの下に置く'], allow_pass=True, pass_label='置かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'castle_uid': castle_uid, 'card_uids': [c.uid for c in in_grave]})
    engine._open_effect_choice(pc)
    return True

def _choice_silver_glory_under_shield(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        castle_uid = int(pc.meta.get('castle_uid', -1))
        uids = set(pc.meta.get('card_uids') or [])
        under = _shield_under_map(me).setdefault(castle_uid, [])
        for c in list(me.graveyard):
            if c.uid in uids:
                me.graveyard.remove(c)
                c.tapped = False
                under.append(c)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp1_031', 'POWER_MOD', _silver_glory_power_mod, workstream=WS)
register_trigger_handler('dm26rp1_031', 'ON_ALLY_DESTROY', _silver_glory_on_ally_destroy, workstream=WS)
register_choice_handler('W01_SILVER_GLORY_UNDER_SHIELD', _choice_silver_glory_under_shield)
register_spec_override('dm26rp1_035', lambda cd, sp: patch_spec(sp, breakers=0, cost_reduction_amount=0, cost_reduction_target='', actions=()), workstream=WS)

def _t2_cost_mod(engine: BattleEngine, player: PlayerZoneState, card: CardInstance, evo_target: ElementStack | None, cost: int, civs: Civ, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if player.player_id != h_owner.player_id or card.card_def.card_type != CardType.CREATURE:
        return cost
    from src.battle.effect_executor import get_compiled_spec
    if card.card_def.is_blocker or get_compiled_spec(card.card_def).blocker:
        return max(1, cost - 1)
    return cost

def _t2_can_block_hook(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> bool | None:
    until_gt = getattr(target, 'cannot_block_until_global_turn', -1)
    if engine.state.global_turn <= until_gt:
        return False
    return None

def _t2_lock_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if ctx.get('trigger') == 'ON_ATTACK':
        key = f't2_first_atk_{(source_card.uid if source_card else 0)}'
        if not mark_once_per_turn(engine, None, owner.player_id, key):
            return True
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '究極我竜塔 ティーツー')
    until_gt = engine.state.global_turn + 1 if owner.player_id == engine.state.turn_player else engine.state.global_turn
    if not _interactive(ctx):
        t = cands[0]
        t.cannot_attack_until_global_turn = max(t.cannot_attack_until_global_turn, until_gt)
        setattr(t, 'cannot_block_until_global_turn', max(getattr(t, 'cannot_block_until_global_turn', -1), until_gt))
        return True
    pc = PendingChoice(effect_id='W01_T2_LOCK', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 次の自分のターンのはじめまで攻撃もブロックもできない相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'until_gt': until_gt})
    engine._open_effect_choice(pc)
    return True

def _choice_t2_lock(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = opp.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        until_gt = int(pc.meta.get('until_gt', engine.state.global_turn + 1))
        target.cannot_attack_until_global_turn = max(target.cannot_attack_until_global_turn, until_gt)
        setattr(target, 'cannot_block_until_global_turn', max(getattr(target, 'cannot_block_until_global_turn', -1), until_gt))
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》は次の自分のターンのはじめまで攻撃もブロックもできない')
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp1_035', 'COST_MOD', _t2_cost_mod, workstream=WS)
register_static_hook('dm26rp1_035', 'CAN_BLOCK', _t2_can_block_hook, workstream=WS)
register_trigger_handler('dm26rp1_035', 'ON_PLAY', _t2_lock_trigger, workstream=WS)
register_trigger_handler('dm26rp1_035', 'ON_SHIELD_ADD', _t2_lock_trigger, workstream=WS)
register_trigger_handler('dm26rp1_035', 'ON_ATTACK', _t2_lock_trigger, workstream=WS)
register_choice_handler('W01_T2_LOCK', _choice_t2_lock)
register_spec_override('dm26rp1_039', lambda cd, sp: patch_spec(sp, breakers=0, opp_max_breakers=1, actions=()), workstream=WS)

def _rose_castle_breakers_mod(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, base: int, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if owner.player_id != h_owner.player_id:
        return min(base, 1)
    return base

def _rose_castle_on_battle(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    opp_stack: ElementStack | None = ctx.get('opp_stack')
    if opp_stack is None:
        for k in ('attacker_id', 'target_id'):
            if ctx.get(k) is not None:
                cand = opp.find_stack(int(ctx[k]))
                if cand is not None:
                    opp_stack = cand
                    break
    if opp_stack is None:
        return True
    opp_stack.power_mod_turn -= 4000
    debuffs = getattr(engine.state, '_w01_rose_castle_battle_debuffs', None)
    if debuffs is None:
        debuffs = []
        setattr(engine.state, '_w01_rose_castle_battle_debuffs', debuffs)
    debuffs.append((opp.player_id, opp_stack.instance_id, 4000))
    engine.state.event_log.append(f'  -> 《我竜塔最高層 ローズ・キャッスル》: そのバトルの終わりまでバトル相手の《{opp_stack.top_card.name}》をパワー-4000')
    if engine._stack_effective_power(opp, opp_stack) <= 0:
        engine._destroy_stack(opp, opp_stack, ignore_opp_leave_immunity=True)
    return True

def _rose_castle_on_battle_end(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    debuffs = getattr(engine.state, '_w01_rose_castle_battle_debuffs', None)
    if not debuffs:
        return True
    for pid, iid, amt in list(debuffs):
        pl = engine.state.players[pid]
        stk = pl.find_stack(iid)
        if stk is not None:
            stk.power_mod_turn += amt
    debuffs.clear()
    return True
register_static_hook('dm26rp1_039', 'BREAKERS_MOD', _rose_castle_breakers_mod, workstream=WS)
register_trigger_handler('dm26rp1_039', 'ON_BATTLE', _rose_castle_on_battle, workstream=WS)
register_trigger_handler('dm26rp1_039', 'ON_BATTLE_END', _rose_castle_on_battle_end, workstream=WS)
register_trigger_handler('dm26rp1_039', 'ON_ATTACK_END', _rose_castle_on_battle_end, workstream=WS)
register_spec_override('dm26rp1_043', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _balzaak_on_self_discard(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    key = f'balzaak_discard_{(source_card.uid if source_card else 0)}'
    if not mark_once_per_turn(engine, None, owner.player_id, key):
        return True
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, '我竜塔第八層 バルザーク'), 1, ctx)

def _balzaak_on_shield_leave(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = _card_name(source_card, source_stack, '我竜塔第八層 バルザーク')
    if not owner.hand:
        engine._draw(owner, 2)
        return True
    if not _interactive(ctx):
        _discard_from_hand(engine, owner, owner.hand[-1])
        engine._draw(owner, 2)
        return True
    pc = PendingChoice(effect_id='W01_BALZAAK_DISCARD_THEN_DRAW2', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札を1枚選び捨てる（その後2枚引く）', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_balzaak_discard_then_draw2(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(pc.candidates):
        _discard_from_hand(engine, me, pc.candidates[idx])
    engine._draw(me, 2)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_043', 'ON_SELF_DISCARD', _balzaak_on_self_discard, workstream=WS)
register_trigger_handler('dm26rp1_043', 'ON_SHIELD_LEAVE', _balzaak_on_shield_leave, workstream=WS)
register_choice_handler('W01_BALZAAK_DISCARD_THEN_DRAW2', _choice_balzaak_discard_then_draw2)
register_spec_override('dm26rp1_057', lambda cd, sp: patch_spec(sp, breakers=0, shield_break_redirect=True, actions=()), workstream=WS)

def _saint_castle_repl_shield_break(engine: BattleEngine, defender: PlayerZoneState, castle_card: CardInstance, ctx: dict[str, Any] | None=None, **kwargs: Any) -> bool:
    break_ctx: dict[str, Any] = {}
    if isinstance(ctx, dict):
        break_ctx.update(ctx)
    if kwargs:
        break_ctx.update(kwargs)
    if not break_ctx.get('is_creature_attack', True):
        return False
    if break_ctx.get('skip_saint_castle', False):
        return False
    if castle_card not in defender.shields or castle_card.uid not in defender.face_up_shield_uids:
        return False
    if getattr(castle_card, '_skip_saint_castle_repl', False):
        return False
    ret_p, ret_d = _repl_ret_phase_dp(engine, defender)
    pc = PendingChoice(effect_id='W01_SAINT_CASTLE_REPL', choice_kind='MODE', owner_id=defender.player_id, source_card_name=castle_card.name, prompt=f'《{castle_card.name}》: シールドブレイクのかわりにこのシールドをブレイクさせますか？（任意）', candidates=[castle_card], candidate_labels=[f'[置換] 《{castle_card.name}》のみをブレイクさせる'], allow_pass=True, pass_label='使わない（通常のブレイクを受ける）', return_phase=ret_p, return_decision_player=ret_d, pool=[castle_card], meta=dict(break_ctx))
    setattr(pc, 'extra', dict(break_ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_w01_saint_castle_repl(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    castle_card = pc.pool[0] if pc.pool else None
    if act.get('kind') != 'PASS' and castle_card is not None and (castle_card in me.shields):
        idx = me.shields.index(castle_card)
        popped = engine._pop_shield_card(me, idx, to_hand=False, allow_st=False, by_replacement=True)
        if popped is not None:
            popped.tapped = False
            me.graveyard.append(popped)
            if hasattr(engine, '_on_cards_put_to_grave'):
                engine._on_cards_put_to_grave(me, [popped])
            engine.state.event_log.append(f'  -> 《我竜塔第一層 セイント・キャッスル》置換: かわりにこのシールドのみをブレイクさせ墓地へ')
        engine._finish_effect_choice(pc)
        return True
    engine.state.event_log.append('  -> 《我竜塔第一層 セイント・キャッスル》置換を使用しない')
    saved = getattr(pc, 'extra', None)
    if not isinstance(saved, dict) or not saved:
        saved = pc.meta if isinstance(pc.meta, dict) else {}
    shield_uids = saved.get('shield_uids')
    raw_count = saved.get('count') if saved.get('count') is not None else saved.get('break_count')
    has_resume = bool(shield_uids) or (raw_count is not None and int(raw_count) > 0)
    if has_resume:
        atk_pl = saved.get('attacker_player')
        if atk_pl is None:
            atk_pid = saved.get('attacker_player_id')
            atk_pl = engine.state.players[int(atk_pid)] if atk_pid is not None else opp
        def_pl = saved.get('defender')
        if def_pl is None:
            def_pid = saved.get('defender_id')
            def_pl = engine.state.players[int(def_pid)] if def_pid is not None else me
        attacker = saved.get('attacker')
        if attacker is None:
            aid = saved.get('attacker_id') if saved.get('attacker_id') is not None else saved.get('break_attacker_id')
            if aid is not None:
                attacker = atk_pl.find_stack(int(aid))
        reason = str(saved.get('reason') or saved.get('break_reason') or '')
        resume_meta = saved.get('resume_meta') or saved.get('break_resume_meta')
        allow_choose = bool(saved.get('allow_choose', True))
        if castle_card is not None:
            setattr(castle_card, '_skip_saint_castle_repl', True)
        try:
            if shield_uids and hasattr(engine, '_execute_break_shields_by_uids'):
                try:
                    engine._execute_break_shields_by_uids(atk_pl, def_pl, list(shield_uids), reason=reason, resume_meta=resume_meta, attacker=attacker, skip_saint_castle=True)
                except TypeError:
                    engine._execute_break_shields_by_uids(atk_pl, def_pl, list(shield_uids), reason=reason, resume_meta=resume_meta, attacker=attacker)
            elif raw_count is not None and int(raw_count) > 0:
                cnt = int(raw_count)
                if hasattr(engine, '_break_shields'):
                    engine._break_shields(atk_pl, def_pl, cnt, reason=reason, resume_meta=resume_meta, attacker=attacker, allow_choose=allow_choose)
                elif hasattr(engine, '_execute_break_shields_by_uids'):
                    uids = [sh.uid for sh in def_pl.shields[:cnt]]
                    try:
                        engine._execute_break_shields_by_uids(atk_pl, def_pl, uids, reason=reason, resume_meta=resume_meta, attacker=attacker, skip_saint_castle=True)
                    except TypeError:
                        engine._execute_break_shields_by_uids(atk_pl, def_pl, uids, reason=reason, resume_meta=resume_meta, attacker=attacker)
        finally:
            if castle_card is not None:
                setattr(castle_card, '_skip_saint_castle_repl', False)
    if engine.state.phase == 'GAME_OVER':
        return True
    if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None and (engine.state.pending_choice is not pc):
        return True
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm26rp1_057', 'ON_SHIELD_BREAK', _saint_castle_repl_shield_break, workstream=WS)
register_choice_handler('W01_SAINT_CASTLE_REPL', _choice_w01_saint_castle_repl)
register_spec_override('dm26rp1_062', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _kaitei_on_placed(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '我竜塔第五層 海底鬼面城')
    if not _interactive(ctx):
        for s in cands[:2]:
            engine._remove_specific_opp_element(owner, opp, s, 'hand', name)
        return True
    pc = PendingChoice(effect_id='W01_KAITEI_BOUNCE2', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のクリーチャーを2体まで選び手札に戻す（残り2体）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=True, pass_label='これ以上戻さない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'remaining': 2})
    engine._open_effect_choice(pc)
    return True

def _choice_kaitei_bounce2(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') == 'PASS':
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = opp.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        engine._remove_specific_opp_element(me, opp, target, 'hand', pc.source_card_name)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0:
        cands = _targetable_opp_stacks(engine, opp, element_target=False)
        if cands:
            next_pc = PendingChoice(effect_id='W01_KAITEI_BOUNCE2', choice_kind='STACK', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: もう1体相手のクリーチャーを手札に戻しますか？', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=True, pass_label='これ以上戻さない', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining': rem})
            engine._open_effect_choice(next_pc)
            return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp1_062', 'ON_PLAY', _kaitei_on_placed, workstream=WS)
register_trigger_handler('dm26rp1_062', 'ON_SHIELD_ADD', _kaitei_on_placed, workstream=WS)
register_choice_handler('W01_KAITEI_BOUNCE2', _choice_kaitei_bounce2)
register_spec_override('dm26rp1_067', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _potemkin_on_any_destroy(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    dc = ctx.get('destroyed_card')
    if dc is not None and dc.card_def.card_type != CardType.CREATURE:
        return True
    key = f'potemkin_destroy_{(source_card.uid if source_card else 0)}'
    if not mark_once_per_turn(engine, None, owner.player_id, key):
        return True
    return _open_opt_draw_choice(engine, owner, _card_name(source_card, source_stack, '我竜塔第四層 ポチョムキン'), 1, ctx)
register_trigger_handler('dm26rp1_067', 'ON_ANY_DESTROY', _potemkin_on_any_destroy, workstream=WS)
register_spec_override('dm26rp1_072', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _choshachijo_on_opp_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    entered: ElementStack | None = _resolve_played_stack(opp, ctx)
    if entered is None or entered not in opp.battle_zone or (not entered.is_creature) or entered.is_sealed:
        return True
    if entered.top_card.card_def.cost > len(opp.mana_zone):
        engine.state.event_log.append(f'  -> 《我竜塔第三層 超鯱城》: コスト{entered.top_card.card_def.cost} > マナ{len(opp.mana_zone)} の《{entered.top_card.name}》を破壊')
        engine._destroy_stack(opp, entered)
    return True
register_trigger_handler('dm26rp1_072', 'ON_OPP_PLAY', _choshachijo_on_opp_play, workstream=WS)
register_spec_override('dm26rp1_077', lambda cd, sp: patch_spec(sp, breakers=0, hyper_mode=False, actions=()), workstream=WS)

def _dalmandi_on_ally_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    from src.battle.effect_executor import get_compiled_spec
    until_turn = owner.turn_count + 1
    unlocked = 0
    for s in _own_creatures(owner):
        sp = get_compiled_spec(s.top_card.card_def)
        if sp.hyper_mode or s.top_card.card_def.hyper_power is not None or s.top_card.card_def.hyper_text:
            s.hyper_mode_until_turn = max(s.hyper_mode_until_turn, until_turn)
            unlocked += 1
    if unlocked:
        engine.state.event_log.append(f'  -> 《我竜塔第二層 ダルマンディ》: 自分のクリーチャー{unlocked}体のハイパーモードを次の自分のターンのはじめまで解放')
    return True
register_trigger_handler('dm26rp1_077', 'ON_ALLY_PLAY', _dalmandi_on_ally_play, workstream=WS)
register_spec_override('dm25rp4_001', lambda cd, sp: patch_spec(sp, breakers=0, actions=(), ssx_actions=()), workstream=WS)

def _petrova_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.shields or not owner.deck:
        return True
    name = _card_name(source_card, source_stack, 'ペトローバの天宝')
    shield_uids = [sh.uid for sh in owner.shields]
    if not _interactive(ctx):
        under = _shield_under_map(owner)
        for uid in shield_uids:
            if not owner.deck:
                break
            c = owner.deck.pop(0)
            c.tapped = False
            under.setdefault(uid, []).append(c)
            owner.face_up_shield_uids.add(c.uid)
        return True
    pc = PendingChoice(effect_id='W01_PETROVA_STACK_SHIELD', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: シールド(1/{len(shield_uids)})の上に山札の上から1枚を表向きで置きますか？', candidates=[owner.deck[0]], candidate_labels=['表向きで重ねる'], allow_pass=True, pass_label='重ねない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'remaining_uids': shield_uids[1:], 'current_uid': shield_uids[0], 'total': len(shield_uids), 'step': 1})
    engine._open_effect_choice(pc)
    return True

def _choice_petrova_stack_shield(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        cur_uid = int(pc.meta['current_uid'])
        c = me.deck.pop(0)
        c.tapped = False
        _shield_under_map(me).setdefault(cur_uid, []).append(c)
        me.face_up_shield_uids.add(c.uid)
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{c.name}》をシールドの上に表向きで重ねた')
    rem = list(pc.meta.get('remaining_uids') or [])
    if rem and me.deck:
        step = int(pc.meta.get('step', 1)) + 1
        total = int(pc.meta.get('total', step))
        next_pc = PendingChoice(effect_id='W01_PETROVA_STACK_SHIELD', choice_kind='MODE', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: シールド({step}/{total})の上に山札の上から1枚を表向きで置きますか？', candidates=[me.deck[0]], candidate_labels=['表向きで重ねる'], allow_pass=True, pass_label='重ねない', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining_uids': rem[1:], 'current_uid': rem[0], 'total': total, 'step': step})
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _petrova_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    total_sh_cards = _total_shield_zone_cards(owner)
    element_types = (CardType.CREATURE, CardType.TAMASEED, CardType.FIELD, CardType.CROSS_GEAR)
    from src.engine.state import MAX_BZ_SLOTS
    cands = [c for c in owner.hand if c.card_def.card_type in element_types and c.card_def.cost < total_sh_cards and (_can_enter_bz_for_creature(engine, owner, c) if c.card_def.card_type == CardType.CREATURE else len(owner.battle_zone) < MAX_BZ_SLOTS)]
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'ペトローバの天宝')
    if not _interactive(ctx):
        c = cands[0]
        owner.hand.remove(c)
        if c.card_def.card_type == CardType.CREATURE:
            engine._deploy_creature_with_neo_choice(owner, c, from_zone='HAND')
        else:
            engine._enter_battle_zone(owner, c, from_zone='HAND')
        return True
    pc = PendingChoice(effect_id='W01_PETROVA_SSX_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: コスト{total_sh_cards - 1}以下のエレメントを1つ手札から出してもよい', candidates=cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in cands], allow_pass=True, pass_label='出さない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_petrova_ssx_play(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.hand:
            me.hand.remove(card)
            if card.card_def.card_type == CardType.CREATURE:
                _, paused = engine._deploy_creature_with_neo_choice(me, card, from_zone='HAND', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
                if paused:
                    return True
            else:
                st_el = engine._enter_battle_zone(me, card, from_zone='HAND')
                engine._finalize_deployed_creature(me, card, st_el, enqueue_on_play=True)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_001', 'ON_PLAY', _petrova_on_play, workstream=WS)
register_trigger_handler('dm25rp4_001', 'ON_ATTACK', _petrova_on_attack, workstream=WS)
register_choice_handler('W01_PETROVA_STACK_SHIELD', _choice_petrova_stack_shield)
register_choice_handler('W01_PETROVA_SSX_PLAY', _choice_petrova_ssx_play)
register_spec_override('dm25rp4_006', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, actions=(), ssx_actions=()), workstream=WS)

def _ankoku_maken_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = _card_name(source_card, source_stack, '暗雲タル漆黒ノ魔剣')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    if not owner.hand:
        engine._draw(owner, 1)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        disc = 0
        for _ in range(min(2, len(owner.hand))):
            _discard_from_hand(engine, owner, owner.hand[-1])
            disc += 1
        engine._draw(owner, disc + 1)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_ANKOKU_DISCARD', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札を2枚まで捨てる（捨てた枚数+1枚引く・1枚目）', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=True, pass_label='捨てずに1枚引く', return_phase=ret_phase, return_decision_player=ret_dp, meta={'discarded': 0, 'remaining': 2, 'source_stack_id': src_id})
    engine._open_effect_choice(pc)
    return True

def _choice_ankoku_discard(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    discarded = int(pc.meta.get('discarded', 0))
    remaining = int(pc.meta.get('remaining', 0))
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        if 0 <= idx < len(pc.candidates) and _discard_from_hand(engine, me, pc.candidates[idx]):
            discarded += 1
        remaining -= 1
        if remaining > 0 and me.hand:
            next_pc = PendingChoice(effect_id='W01_ANKOKU_DISCARD', choice_kind='CARD', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: もう1枚手札を捨てますか？（現在{discarded}枚捨て）', candidates=list(me.hand), candidate_labels=[c.name for c in me.hand], allow_pass=True, pass_label=f'終了して{discarded + 1}枚引く', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'discarded': discarded, 'remaining': remaining, 'source_stack_id': pc.meta.get('source_stack_id', -1)})
            engine._open_effect_choice(next_pc)
            return True
    engine._draw(me, discarded + 1)
    src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if _open_put_self_under_neo_or_evo(engine, me, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _ankoku_maken_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None:
        return True
    if source_stack.top_card.name != '究極の虚 ジャシン＝ヴリドガルド':
        return True
    icons = set(source_stack.effective_soul_icons())
    if _stack_contains_card_id(source_stack, 'dm25rp4_006'):
        icons.add('剣・ソウル')
    if len(icons) < 3:
        return True
    opp = _opp_of(engine, owner)
    for s in list(opp.battle_zone):
        if s.is_creature and (not s.is_sealed):
            engine._destroy_stack(opp, s)
    if opp.shields:
        max_b = len(opp.shields)
        source_stack.extra_breakers_until_turn = engine.state.global_turn
        source_stack.extra_breakers_value = max(source_stack.extra_breakers_value, max_b)
        engine.state.event_log.append(f'  -> 《暗雲タル漆黒ノ魔剣》超魂X: 相手クリーチャー全破壊＆シールドを好きな数(最大{max_b})ブレイク可能')
        if _interactive(ctx) and max_b >= 2:
            name = _card_name(source_card, source_stack, '暗雲タル漆黒ノ魔剣')
            counts = list(range(max_b, 0, -1))
            pc = PendingChoice(effect_id='W01_ANKOKU_CHOOSE_BREAKS', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: ブレイクするシールド枚数を選ぶ（最大{max_b}枚）', candidates=[source_stack.top_card for _ in counts], candidate_labels=[f'{n}枚ブレイク' for n in counts], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'source_stack_id': source_stack.instance_id, 'counts': counts})
            engine._open_effect_choice(pc)
    return True

def _choice_ankoku_choose_breaks(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    counts = list(pc.meta.get('counts') or [])
    src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if src_stack is not None and 0 <= idx < len(counts):
        chosen = int(counts[idx])
        src_stack.extra_breakers_until_turn = engine.state.global_turn
        src_stack.extra_breakers_value = chosen
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: ブレイク枚数を{chosen}枚に設定')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_006', 'ON_PLAY', _ankoku_maken_on_play, workstream=WS)
register_trigger_handler('dm25rp4_006', 'ON_ATTACK', _ankoku_maken_on_attack, workstream=WS)
register_choice_handler('W01_ANKOKU_DISCARD', _choice_ankoku_discard)
register_choice_handler('W01_ANKOKU_CHOOSE_BREAKS', _choice_ankoku_choose_breaks)
register_spec_override('dm25rp4_008', lambda cd, sp: patch_spec(sp, breakers=0, ssx_grant_mana_summon=True, actions=()), workstream=WS)

def _kyoran_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = _card_name(source_card, source_stack, '凶乱タル月光ノ夜鏡')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    if not owner.hand:
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        c = owner.hand.pop(0)
        engine._put_to_mana(owner, c, force_tapped=True)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_KYORAN_HAND_TO_MANA', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札を1枚タップしてマナゾーンに置きますか？', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=True, pass_label='置かない', return_phase=ret_phase, return_decision_player=ret_dp, meta={'source_stack_id': src_id})
    engine._open_effect_choice(pc)
    return True

def _choice_kyoran_hand_to_mana(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if card in me.hand:
            me.hand.remove(card)
            engine._put_to_mana(me, card, force_tapped=True)
    src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if _open_put_self_under_neo_or_evo(engine, me, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _kyoran_mana_exec_grant(engine: BattleEngine, player: PlayerZoneState, card: CardInstance | None, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> bool:
    if h_stack is None or h_stack.is_sealed or player.player_id != h_owner.player_id:
        return False
    if engine.state.turn_player != player.player_id:
        return False
    if player.mana_summon_used_turn >= player.turn_count:
        return False
    if card is None:
        return True
    return any(('デーモン・コマンド' in r for r in card.card_def.races or ()))
register_static_hook('dm25rp4_008', 'MANA_EXEC_GRANT', _kyoran_mana_exec_grant, workstream=WS)
register_trigger_handler('dm25rp4_008', 'ON_PLAY', _kyoran_on_play, workstream=WS)
register_choice_handler('W01_KYORAN_HAND_TO_MANA', _choice_kyoran_hand_to_mana)
register_spec_override('dm25rp4_024', lambda cd, sp: patch_spec(sp, breakers=0, ssx_blocker=True, ssx_slayer=True, actions=()), workstream=WS)

def _melnia_can_block(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> bool | None:
    if owner.player_id == h_owner.player_id and target.is_creature and _stack_contains_card_id(target, 'dm25rp4_024'):
        return True
    return None

def _melnia_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    n = len(opp.hand)
    if n <= 0:
        return True
    hand_before = len(owner.hand)
    engine._draw(owner, n)
    if engine.state.phase == 'GAME_OVER':
        return True
    actually_drawn = max(0, len(owner.hand) - hand_before)
    to_discard = max(0, actually_drawn - 1)
    if to_discard <= 0 or not owner.hand:
        return True
    name = _card_name(source_card, source_stack, 'メルニアの虹勲章')
    if not _interactive(ctx):
        for _ in range(min(to_discard, len(owner.hand))):
            _discard_from_hand(engine, owner, owner.hand[-1])
        return True
    pc = PendingChoice(effect_id='W01_MELNIA_DISCARD', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札を捨てる（残り{to_discard}枚）', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'remaining': to_discard})
    engine._open_effect_choice(pc)
    return True

def _choice_melnia_discard(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    if 0 <= idx < len(pc.candidates):
        _discard_from_hand(engine, me, pc.candidates[idx])
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.hand:
        next_pc = PendingChoice(effect_id='W01_MELNIA_DISCARD', choice_kind='CARD', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 手札を捨てる（残り{rem}枚）', candidates=list(me.hand), candidate_labels=[c.name for c in me.hand], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining': rem})
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm25rp4_024', 'CAN_BLOCK', _melnia_can_block, workstream=WS)
register_trigger_handler('dm25rp4_024', 'ON_PLAY', _melnia_on_play, workstream=WS)
register_choice_handler('W01_MELNIA_DISCARD', _choice_melnia_discard)
register_spec_override('dm25rp4_025', lambda cd, sp: patch_spec(sp, breakers=0, unblockable=True, ssx_unblockable=True, ssx_counter_non_creature_to_mana=True, actions=()), workstream=WS)

def _delphin_send_others_to_mana(engine: BattleEngine, pl: PlayerZoneState, keep_id: int, name: str) -> None:
    for s in list(_own_creatures(pl)):
        if s.instance_id == keep_id:
            continue
        engine._remove_specific_opp_element(pl, pl, s, 'mana', name, is_targeted=False)

def _delphin_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    tp_id = engine.state.turn_player
    order = [tp_id, 1 - tp_id]
    name = _card_name(source_card, source_stack, 'デル・フィンの虹勲章')
    if not _interactive(ctx):
        for pid in order:
            pl = engine.state.players[pid]
            cs = _own_creatures(pl)
            if len(cs) > 1:
                _delphin_send_others_to_mana(engine, pl, cs[0].instance_id, name)
        return True
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    while order:
        pid = order.pop(0)
        pl = engine.state.players[pid]
        cs = _own_creatures(pl)
        if len(cs) <= 1:
            continue
        pc = PendingChoice(effect_id='W01_DELPHIN_KEEP_ONE', choice_kind='STACK', owner_id=pid, source_card_name=name, prompt=f'《{name}》: 残す自分のクリーチャーを1体選ぶ（残りはすべてマナゾーンへ）', candidates=[s.top_card for s in cs], target_instance_ids=[s.instance_id for s in cs], candidate_labels=[s.top_card.name for s in cs], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, meta={'remaining_pids': list(order)})
        engine._open_effect_choice(pc)
        return True
    return True

def _choice_delphin_keep_one(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    keep_id = int(pc.target_instance_ids[idx])
    _delphin_send_others_to_mana(engine, me, keep_id, pc.source_card_name)
    rem = list(pc.meta.get('remaining_pids') or [])
    while rem:
        next_pid = rem.pop(0)
        next_pl = engine.state.players[next_pid]
        cs = _own_creatures(next_pl)
        if len(cs) <= 1:
            continue
        next_pc = PendingChoice(effect_id='W01_DELPHIN_KEEP_ONE', choice_kind='STACK', owner_id=next_pid, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 残す自分のクリーチャーを1体選ぶ（残りはすべてマナゾーンへ）', candidates=[s.top_card for s in cs], target_instance_ids=[s.instance_id for s in cs], candidate_labels=[s.top_card.name for s in cs], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining_pids': rem})
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _delphin_repl_non_creature_exec(engine: BattleEngine, opp_player: PlayerZoneState, card: CardInstance, h_stack: ElementStack) -> bool:
    if not h_stack.tapped or card.card_def.card_type == CardType.CREATURE:
        return False
    if h_stack.used_once_per_turn.get('delphin_counter_non_creature') == engine.state.global_turn:
        return False
    owner_pid = 1 - opp_player.player_id
    owner = engine.state.players[owner_pid]
    ret_p, ret_d = _repl_ret_phase_dp(engine, owner)
    pc = PendingChoice(effect_id='W01_DELPHIN_NON_CREATURE_REPL', choice_kind='MODE', owner_id=owner_pid, source_card_name=h_stack.top_card.name, prompt=f'《{h_stack.top_card.name}》: 相手の《{card.name}》の実行のかわりにマナゾーンに置きますか？（任意）', candidates=[card], candidate_labels=[f'[置換] 《{card.name}》を持ち主のマナゾーンへ置く'], allow_pass=True, pass_label='使わない（通常通り実行させる）', return_phase=ret_p, return_decision_player=ret_d, pool=[card], meta={'h_stack_id': h_stack.instance_id, 'opp_id': opp_player.player_id, 'owner_id': owner_pid})
    engine._open_effect_choice(pc)
    return True

def _choice_w01_delphin_non_creature_repl(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    card = pc.pool[0] if pc.pool else None
    h_id = pc.meta.get('h_stack_id')
    h_stack = me.find_stack(int(h_id)) if h_id is not None else None
    opp_p = engine.state.players[int(pc.meta.get('opp_id', opp.player_id))]
    if act.get('kind') != 'PASS':
        if h_stack is not None:
            mark_once_per_turn(engine, h_stack, me.player_id, 'delphin_counter_non_creature')
        if card is not None:
            engine._put_to_mana(opp_p, card)
            engine.state.event_log.append(f'  -> 《デル・フィンの虹勲章》置換: 《{card.name}》の実行のかわりに持ち主のマナゾーンへ')
        engine._finish_effect_choice(pc)
        return True
    if card is not None:
        if card.card_def.card_type == CardType.SPELL:
            opp_p.spells_cast_this_turn += 1
            engine._begin_resolving_spell(opp_p, card)
            engine._apply_simple_card_effect(opp_p, card, None)
            engine._flush_resolving_spells()
            engine._check_state_based_actions()
            if engine.state.phase not in ('EFFECT_CHOICE', 'RESOLVE_CHOICE', 'GAME_OVER'):
                engine._drain_pending_triggers()
        else:
            engine._enter_battle_zone(opp_p, card, skip_replacement=True)
    if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_025', 'ON_PLAY', _delphin_on_play, workstream=WS)
register_replacement_hook('dm25rp4_025', 'ON_OPP_NON_CREATURE_EXEC', _delphin_repl_non_creature_exec, workstream=WS)
register_choice_handler('W01_DELPHIN_KEEP_ONE', _choice_delphin_keep_one)
register_choice_handler('W01_DELPHIN_NON_CREATURE_REPL', _choice_w01_delphin_non_creature_repl)
register_spec_override('dm25rp4_026', lambda cd, sp: patch_spec(sp, breakers=0, ssx_power_bonus=0, grant_all_creatures_sa=True, ignore_cannot_attack=True, actions=()), workstream=WS)

def _koala_power_mod(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if owner.player_id == h_owner.player_id and target.is_creature:
        return 3000
    return 0

def _koala_breakers_mod(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, base: int, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> int:
    if owner.player_id == h_owner.player_id and target.is_creature:
        pw = engine._stack_effective_power(owner, target)
        pb = 1 + pw // 6000 if pw >= 6000 else 1
        return max(base, pb)
    return base

def _koala_can_attack(engine: BattleEngine, player: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> bool | None:
    if engine.state.global_turn <= 1:
        return None
    if player.player_id == h_owner.player_id and target.is_creature and (not target.tapped):
        if engine.state.global_turn <= max(target.cannot_attack_until_global_turn, target.freeze_until_global_turn):
            return False
        return True
    return None

def _koala_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    top_cards = owner.deck[:4]
    if not top_cards:
        return True
    del owner.deck[:len(top_cards)]
    name = _card_name(source_card, source_stack, 'コアラ大佐の虹勲章')
    cands = [c for c in top_cards if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= 4]
    if not cands or not engine._can_player_play_creature(owner):
        if _interactive(ctx):
            _open_w01_deck_bottom_order_choice(engine, owner, name, list(top_cards), return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
            return True
        for c in top_cards:
            c.tapped = False
            owner.deck.append(c)
        return True
    if not _interactive(ctx):
        budget = 4
        picks = 0
        rest = list(top_cards)
        for c in list(cands):
            if picks >= 2:
                break
            if c.card_def.cost <= budget and engine._can_player_play_creature(owner):
                budget -= c.card_def.cost
                picks += 1
                rest.remove(c)
                engine._deploy_creature_with_neo_choice(owner, c, from_zone='DECK')
        for c in rest:
            c.tapped = False
            owner.deck.append(c)
        return True
    pc = PendingChoice(effect_id='W01_KOALA_PICK_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: コスト合計4以下になるように2体まで出す（残りコスト4・残り2体）', candidates=cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in cands], allow_pass=True, pass_label='出さない（残りを山札の下へ）', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), pool=list(top_cards), meta={'budget': 4, 'picks_left': 2})
    engine._open_effect_choice(pc)
    return True

def _choice_koala_pick_play(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    pool = list(pc.pool)
    if act.get('kind') == 'PASS':
        if _open_w01_deck_bottom_order_choice(engine, me, pc.source_card_name, pool, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
            return True
        engine._finish_effect_choice(pc)
        return True
    idx = int(act['index'])
    chosen = pc.candidates[idx]
    budget = int(pc.meta.get('budget', 0)) - chosen.card_def.cost
    picks_left = int(pc.meta.get('picks_left', 1)) - 1
    if chosen in pool:
        pool.remove(chosen)
    _, paused = engine._deploy_creature_with_neo_choice(me, chosen, from_zone='DECK', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player)
    if paused:
        engine._enqueue_trigger(owner_id=me.player_id, trigger_type='W01_KOALA_CONTINUE', source_card=chosen, source_stack_id=None, payload={'pool': pool, 'budget': budget, 'picks_left': picks_left, 'source_card_name': pc.source_card_name, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
        return True
    if picks_left > 0 and budget > 0 and engine._can_player_play_creature(me):
        next_cands = [c for c in pool if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= budget and _can_enter_bz_for_creature(engine, me, c)]
        if next_cands:
            next_pc = PendingChoice(effect_id='W01_KOALA_PICK_PLAY', choice_kind='CARD', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: もう1体出しますか？（残りコスト{budget}）', candidates=next_cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in next_cands], allow_pass=True, pass_label='これ以上出さない（残りを山札の下へ）', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, pool=pool, meta={'budget': budget, 'picks_left': picks_left})
            engine._open_effect_choice(next_pc)
            return True
    if _open_w01_deck_bottom_order_choice(engine, me, pc.source_card_name, pool, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player):
        return True
    engine._finish_effect_choice(pc)
    return True

def _koala_continue(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    pool = list(ctx.get('pool') or [])
    budget = int(ctx.get('budget', 0))
    picks_left = int(ctx.get('picks_left', 0))
    name = str(ctx.get('source_card_name') or 'コアラ大佐の虹勲章')
    if picks_left > 0 and budget > 0 and engine._can_player_play_creature(owner):
        next_cands = [c for c in pool if c.card_def.card_type == CardType.CREATURE and c.card_def.cost <= budget and _can_enter_bz_for_creature(engine, owner, c)]
        if next_cands:
            next_pc = PendingChoice(effect_id='W01_KOALA_PICK_PLAY', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: もう1体出しますか？（残りコスト{budget}）', candidates=next_cands, candidate_labels=[f'{c.name} (コスト{c.card_def.cost})' for c in next_cands], allow_pass=True, pass_label='これ以上出さない（残りを山札の下へ）', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), pool=pool, meta={'budget': budget, 'picks_left': picks_left})
            engine._open_effect_choice(next_pc)
            return True
    _open_w01_deck_bottom_order_choice(engine, owner, name, pool, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    return True
register_static_hook('dm25rp4_026', 'POWER_MOD', _koala_power_mod, workstream=WS)
register_static_hook('dm25rp4_026', 'BREAKERS_MOD', _koala_breakers_mod, workstream=WS)
register_static_hook('dm25rp4_026', 'CAN_ATTACK', _koala_can_attack, workstream=WS)
register_trigger_handler('dm25rp4_026', 'ON_PLAY', _koala_on_play, workstream=WS)
register_trigger_handler('dm25rp4_026', 'W01_KOALA_CONTINUE', _koala_continue, workstream=WS)
register_choice_handler('W01_KOALA_PICK_PLAY', _choice_koala_pick_play)
register_spec_override('dm25rp4_028', lambda cd, sp: patch_spec(sp, breakers=0, static_power_bonus=6000, ssx_power_bonus=6000, power_mod_dynamic='', actions=(), ssx_actions=()), workstream=WS)
register_static_hook('dm25rp4_028', 'BREAKERS_MOD', lambda e, o, t, b, ho, hs: _powered_breaker_hook(e, o, t, b, ho, hs, card_id='dm25rp4_028'), workstream=WS)

def _kiryu_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    name = _card_name(source_card, source_stack, 'キリューの虹勲章')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    minus = 2000 * len(owner.mana_zone)
    if not cands:
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        t = cands[0]
        t.power_mod_turn -= minus
        if engine._stack_effective_power(opp, t) <= 0:
            engine._destroy_stack(opp, t, ignore_opp_leave_immunity=True)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_KIRYU_POWER_MINUS', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: パワーを-{minus}する相手クリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, meta={'minus': minus, 'source_stack_id': src_id})
    engine._open_effect_choice(pc)
    return True

def _choice_kiryu_power_minus(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = opp.find_stack(int(iid)) if iid is not None else None
    minus = int(pc.meta.get('minus', 0))
    if target is not None and minus > 0:
        target.power_mod_turn -= minus
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》のパワーを-{minus}')
        if engine._stack_effective_power(opp, target) <= 0:
            engine._destroy_stack(opp, target, ignore_opp_leave_immunity=True)
    src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if _open_put_self_under_neo_or_evo(engine, me, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _kiryu_before_break(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    attacker_id = ctx.get('attacker_id')
    if attacker_id is None:
        attacker_id = getattr(engine.state, 'pending_attacker_id', None)
    if attacker_id is not None and source_stack is not None and (source_stack.instance_id != int(attacker_id)):
        return True
    if not owner.deck:
        return True
    break_count = max(1, int(ctx.get('break_count', 1)))
    name = _card_name(source_card, source_stack, 'キリューの虹勲章')
    if not _interactive(ctx):
        for _ in range(min(break_count, len(owner.deck))):
            c = owner.deck.pop(0)
            engine._put_to_mana(owner, c)
        return True
    pc = PendingChoice(effect_id='W01_KIRYU_BREAK_BOOST', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: ブレイクの前に山札の上から1枚をマナゾーンに置きますか？（残り{break_count}回）', candidates=[owner.deck[0]], candidate_labels=['山札の上から1枚をマナゾーンに置く'], allow_pass=True, pass_label='置かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'remaining': break_count})
    engine._open_effect_choice(pc)
    return True

def _choice_kiryu_break_boost(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS' and me.deck:
        c = me.deck.pop(0)
        engine._put_to_mana(me, c)
    rem = int(pc.meta.get('remaining', 1)) - 1
    if rem > 0 and me.deck:
        next_pc = PendingChoice(effect_id='W01_KIRYU_BREAK_BOOST', choice_kind='MODE', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: さらに山札の上から1枚をマナゾーンに置きますか？（残り{rem}回）', candidates=[me.deck[0]], candidate_labels=['山札の上から1枚をマナゾーンに置く'], allow_pass=True, pass_label='置かない', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining': rem})
        engine._open_effect_choice(next_pc)
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_028', 'ON_PLAY', _kiryu_on_play, workstream=WS)
register_trigger_handler('dm25rp4_028', 'ON_BEFORE_BREAK', _kiryu_before_break, workstream=WS)
register_choice_handler('W01_KIRYU_POWER_MINUS', _choice_kiryu_power_minus)
register_choice_handler('W01_KIRYU_BREAK_BOOST', _choice_kiryu_break_boost)
register_spec_override('dm25rp4_031', lambda cd, sp: patch_spec(sp, breakers=0, static_power_bonus=3000, ssx_power_bonus=3000, actions=()), workstream=WS)
register_static_hook('dm25rp4_031', 'BREAKERS_MOD', lambda e, o, t, b, ho, hs: _powered_breaker_hook(e, o, t, b, ho, hs, card_id='dm25rp4_031'), workstream=WS)

def _galia_zole_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(2):
        if not owner.deck:
            break
        c = owner.deck.pop(0)
        c.tapped = False
        owner.shields.append(c)
    name = _card_name(source_card, source_stack, 'ガリア・ゾールの天宝')
    _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, _ret_phase(engine, ctx), _ret_dp(engine, owner, ctx), interactive=_interactive(ctx))
    return True
register_trigger_handler('dm25rp4_031', 'ON_PLAY', _galia_zole_on_play, workstream=WS)
register_spec_override('dm25rp4_036', lambda cd, sp: patch_spec(sp, breakers=0, static_power_bonus=3000, ssx_power_bonus=3000, actions=()), workstream=WS)
register_static_hook('dm25rp4_036', 'BREAKERS_MOD', lambda e, o, t, b, ho, hs: _powered_breaker_hook(e, o, t, b, ho, hs, card_id='dm25rp4_036'), workstream=WS)

def _twinhead_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=True)
    name = _card_name(source_card, source_stack, 'ツインヘッドの海幻')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    if not cands:
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        engine._remove_specific_opp_element(owner, opp, cands[0], 'deck_bottom', name)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_TWINHEAD_PICK_ELEM', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のエレメントを1つ選ぶ（相手が山札の上か下に置く）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp, meta={'source_stack_id': src_id, 'owner_pid': owner.player_id})
    engine._open_effect_choice(pc)
    return True

def _choice_twinhead_pick_elem(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = opp.find_stack(int(iid)) if iid is not None else None
    if target is None:
        engine._finish_effect_choice(pc)
        return True
    opp_pc = PendingChoice(effect_id='W01_TWINHEAD_TOP_OR_BOTTOM', choice_kind='MODE', owner_id=opp.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 《{target.top_card.name}》を山札の上か下のどちらに置きますか？', candidates=[target.top_card, target.top_card], candidate_labels=['山札の上に置く', '山札の下に置く'], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'target_iid': target.instance_id, 'source_stack_id': pc.meta.get('source_stack_id', -1), 'actor_pid': me.player_id})
    engine._open_effect_choice(opp_pc)
    return True

def _choice_twinhead_top_or_bottom(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    target = me.find_stack(int(pc.meta.get('target_iid', -1)))
    if target is not None:
        if idx == 0:
            _remove_element_to_deck_top(engine, opp, me, target, pc.source_card_name, is_targeted=False)
        else:
            engine._remove_specific_opp_element(opp, me, target, 'deck_bottom', pc.source_card_name)
    actor = engine.state.players[int(pc.meta.get('actor_pid', opp.player_id))]
    src_stack = actor.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if _open_put_self_under_neo_or_evo(engine, actor, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or actor.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_036', 'ON_PLAY', _twinhead_on_play, workstream=WS)
register_choice_handler('W01_TWINHEAD_PICK_ELEM', _choice_twinhead_pick_elem)
register_choice_handler('W01_TWINHEAD_TOP_OR_BOTTOM', _choice_twinhead_top_or_bottom)
register_spec_override('dm25rp4_043', lambda cd, sp: patch_spec(sp, breakers=0, static_power_bonus=3000, ssx_power_bonus=3000, actions=()), workstream=WS)
register_static_hook('dm25rp4_043', 'BREAKERS_MOD', lambda e, o, t, b, ho, hs: _powered_breaker_hook(e, o, t, b, ho, hs, card_id='dm25rp4_043'), workstream=WS)

def _bladerush_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    name = _card_name(source_card, source_stack, 'ブレイドラッシュの炎霊')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    sh_pairs: list[tuple[int, CardInstance]] = [(opp.player_id, sh) for sh in opp.shields] + [(owner.player_id, sh) for sh in owner.shields]
    if not sh_pairs:
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        t_pid, sh = sh_pairs[0]
        engine._execute_break_shields_by_uids(owner, engine.state.players[t_pid], [sh.uid], reason=name)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_BLADERUSH_BREAK', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: シールドを1つ選び、ブレイクしてもよい', candidates=[sh for _, sh in sh_pairs], candidate_labels=[f"{('相手のシールド' if pid == opp.player_id else '自分のシールド')}({i + 1})" for i, (pid, _) in enumerate(sh_pairs)], allow_pass=True, pass_label='ブレイクしない', return_phase=ret_phase, return_decision_player=ret_dp, meta={'shield_pids': [pid for pid, _ in sh_pairs], 'source_stack_id': src_id})
    engine._open_effect_choice(pc)
    return True

def _choice_bladerush_break(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        sh = pc.candidates[idx]
        t_pid = int(pc.meta['shield_pids'][idx])
        target_pl = engine.state.players[t_pid]
        if sh in target_pl.shields:
            paused = engine._execute_break_shields_by_uids(me, target_pl, [sh.uid], reason=pc.source_card_name)
            if paused:
                src_id = int(pc.meta.get('source_stack_id', -1))
                src_stack = me.find_stack(src_id)
                if src_stack is not None:
                    engine._enqueue_trigger(owner_id=me.player_id, trigger_type='W01_BLADERUSH_PUT_UNDER_FOLLOWUP', source_card=src_stack.top_card, source_stack_id=src_stack.instance_id, payload={'source_card_name': pc.source_card_name, 'return_phase': pc.return_phase, 'return_decision_player': pc.return_decision_player})
                return True
    src_stack = me.find_stack(int(pc.meta.get('source_stack_id', -1)))
    if _open_put_self_under_neo_or_evo(engine, me, src_stack, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id):
        return True
    engine._finish_effect_choice(pc)
    return True

def _bladerush_put_under_followup(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    name = str(ctx.get('source_card_name') or _card_name(source_card, source_stack, 'ブレイドラッシュの炎霊'))
    _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, _ret_phase(engine, ctx), _ret_dp(engine, owner, ctx), interactive=_interactive(ctx))
    return True
register_trigger_handler('dm25rp4_043', 'ON_PLAY', _bladerush_on_play, workstream=WS)
register_trigger_handler('dm25rp4_043', 'W01_BLADERUSH_PUT_UNDER_FOLLOWUP', _bladerush_put_under_followup, workstream=WS)
register_choice_handler('W01_BLADERUSH_BREAK', _choice_bladerush_break)
register_spec_override('dm25rp4_047', lambda cd, sp: patch_spec(sp, breakers=0, static_power_bonus=3000, ssx_power_bonus=3000, actions=()), workstream=WS)
register_static_hook('dm25rp4_047', 'BREAKERS_MOD', lambda e, o, t, b, ho, hs: _powered_breaker_hook(e, o, t, b, ho, hs, card_id='dm25rp4_047'), workstream=WS)

def _shell_factory_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=True, max_cost=5)
    name = _card_name(source_card, source_stack, 'シェル・ファクトリーの地版')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    src_id = source_stack.instance_id if source_stack is not None else -1
    if not cands:
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        engine._remove_specific_opp_element(owner, opp, cands[0], 'mana', name)
        _open_put_self_under_neo_or_evo(engine, owner, source_stack, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のコスト5以下のエレメントを1つ選び、持ち主のマナゾーンに置いてもよい', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=True, pass_label='置かない', return_phase=ret_phase, return_decision_player=ret_dp, meta={'dest': 'mana', 'target_pid': opp.player_id, 'chain_put_self_under': True, 'source_stack_id': src_id})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_047', 'ON_PLAY', _shell_factory_on_play, workstream=WS)
register_spec_override('dm25rp4_058', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, ssx_leave_tap_replace=True, actions=()), workstream=WS)

def _kurt_repl_destroy(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_stack: ElementStack) -> bool:
    skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None) or set()
    if h_stack.instance_id in skip_ids:
        return False
    if target is h_stack and _stack_contains_card_id(target, 'dm25rp4_058') and (not target.tapped):
        leave_ctx = getattr(engine.state, '_active_leave_ctx', None) or {}
        leave_kind = str(leave_ctx.get('kind', 'DESTROY'))
        ret_p, ret_d = _repl_ret_phase_dp(engine, owner)
        pc = PendingChoice(effect_id='W01_KURT_LEAVE_REPL', choice_kind='MODE', owner_id=owner.player_id, source_card_name='クルトの天宝', prompt=f'《クルトの天宝》: 《{target.top_card.name}》が場を離れるかわりにタップしますか？（任意）', candidates=[target.top_card], target_instance_ids=[target.instance_id], candidate_labels=[f'[置換] 《{target.top_card.name}》をタップして場にとどまる'], allow_pass=True, pass_label='使わない（場から離れる）', return_phase=ret_p, return_decision_player=ret_d, meta={'h_stack_id': h_stack.instance_id, 'target_stack_id': target.instance_id, 'leave_kind': leave_kind})
        engine._open_effect_choice(pc)
        return True
    return False

def _choice_w01_kurt_leave_repl(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    h_id = pc.meta.get('h_stack_id')
    t_id = pc.meta.get('target_stack_id')
    target = me.find_stack(int(t_id)) if t_id is not None else None
    if act.get('kind') != 'PASS':
        if target is not None:
            target.tapped = True
            engine.state.event_log.append(f'  -> 《クルトの天宝》置換: 《{target.top_card.name}》をタップしてバトルゾーンにとどまる')
        engine._finish_effect_choice(pc)
        return True
    if target is not None and h_id is not None:
        skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None)
        if skip_ids is None:
            skip_ids = set()
            setattr(target, '_skip_w01_leave_repl_ids', skip_ids)
        skip_ids.add(int(h_id))
        try:
            _reinvoke_leave(engine, me, opp, target, str(pc.meta.get('leave_kind', 'DESTROY')))
        finally:
            skip_ids.discard(int(h_id))
    if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
        return True
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp4_058', 'ON_DESTROY', _kurt_repl_destroy, workstream=WS)
register_replacement_hook('dm25rp4_058', 'ON_LEAVE', _kurt_repl_destroy, workstream=WS)
register_choice_handler('W01_KURT_LEAVE_REPL', _choice_w01_kurt_leave_repl)
register_spec_override('dm25rp4_063', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, untargetable=False, ssx_cost_protection=True, actions=()), workstream=WS)

def _soldier_untargetable(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None, source_cost: int | None=None) -> bool:
    if source_cost is None:
        return False
    if owner.player_id == h_owner.player_id and target.is_creature and _stack_contains_card_id(target, 'dm25rp4_063'):
        return source_cost <= target.top_card.card_def.cost
    return False
register_static_hook('dm25rp4_063', 'UNTARGETABLE', _soldier_untargetable, workstream=WS)
register_spec_override('dm25rp4_067', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, actions=(), ssx_actions=()), workstream=WS)

def _abyss_monument_on_attack(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is None or not owner.deck:
        return True
    n = source_stack.top_card.card_def.cost
    if n <= 0:
        return True
    name = _card_name(source_card, source_stack, '深淵の記念碑')
    if not _interactive(ctx):
        for _ in range(min(n, len(owner.deck))):
            c = owner.deck.pop(0)
            c.tapped = False
            owner.graveyard.append(c)
            engine._on_card_milled(owner, c)
        return True
    pc = PendingChoice(effect_id='W01_ABYSS_MONUMENT_MILL', choice_kind='MODE', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 山札の上から{n}枚を墓地に置きますか？', candidates=[owner.deck[0]], candidate_labels=[f'山札の上から{n}枚を墓地に置く'], allow_pass=True, pass_label='置かない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'mill_n': n})
    engine._open_effect_choice(pc)
    return True

def _choice_abyss_monument_mill(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        n = int(pc.meta.get('mill_n', 0))
        for _ in range(min(n, len(me.deck))):
            c = me.deck.pop(0)
            c.tapped = False
            me.graveyard.append(c)
            engine._on_card_milled(me, c)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm25rp4_067', 'ON_ATTACK', _abyss_monument_on_attack, workstream=WS)
register_choice_handler('W01_ABYSS_MONUMENT_MILL', _choice_abyss_monument_mill)
register_spec_override('dm25rp4_073', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, cant_be_attacked=True, actions=()), workstream=WS)

def _cook_polon_can_be_attacked(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> bool | None:
    if owner.player_id == h_owner.player_id and target.is_creature and _stack_contains_card_id(target, 'dm25rp4_073'):
        return False
    return None
register_static_hook('dm25rp4_073', 'CAN_BE_ATTACKED', _cook_polon_can_be_attacked, workstream=WS)
register_spec_override('dm25rp4_077', lambda cd, sp: patch_spec(sp, breakers=0, shield_trigger=True, ssx_on_evolve_mach_fighter=True, actions=()), workstream=WS)

def _smash_horn_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'スマッシュ・ホーンの地版')
    if not _interactive(ctx):
        engine._remove_specific_opp_element(owner, opp, cands[0], 'mana', name)
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のクリーチャーを1体選び、持ち主のマナゾーンに置く', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'mana', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True

def _smash_horn_on_evolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if source_stack is not None:
        source_stack.granted_mf_until_turn = max(source_stack.granted_mf_until_turn, owner.turn_count)
        setattr(source_stack, 'granted_mf_until_global_turn', max(getattr(source_stack, 'granted_mf_until_global_turn', -1), engine.state.global_turn))
        engine.state.event_log.append(f'  -> 《スマッシュ・ホーンの地版》超魂X: 《{source_stack.top_card.name}》にマッハファイターを付与')
    return True
register_trigger_handler('dm25rp4_077', 'ON_PLAY', _smash_horn_on_play, workstream=WS)
register_trigger_handler('dm25rp4_077', 'ON_EVOLVE', _smash_horn_on_evolve, workstream=WS)
register_spec_override('dm25rp4_078', lambda cd, sp: patch_spec(sp, breakers=0, guard_strike=True, ssx_leave_to_mana_replace=True, actions=()), workstream=WS)

def _melissa_repl_destroy(engine: BattleEngine, owner: PlayerZoneState, target: ElementStack, h_stack: ElementStack) -> bool:
    skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None) or set()
    if h_stack.instance_id in skip_ids:
        return False
    if target is h_stack and _stack_contains_card_id(target, 'dm25rp4_078'):
        leave_ctx = getattr(engine.state, '_active_leave_ctx', None) or {}
        leave_kind = str(leave_ctx.get('kind', 'DESTROY'))
        ret_p, ret_d = _repl_ret_phase_dp(engine, owner)
        pc = PendingChoice(effect_id='W01_MELISSA_LEAVE_REPL', choice_kind='MODE', owner_id=owner.player_id, source_card_name='メリッサの地版', prompt=f'《メリッサの地版》: 《{target.top_card.name}》が場を離れるかわりにタップしてマナゾーンに置きますか？（任意）', candidates=[target.top_card], target_instance_ids=[target.instance_id], candidate_labels=[f'[置換] 《{target.top_card.name}》をタップしてマナゾーンへ置く'], allow_pass=True, pass_label='使わない（通常通り離れる）', return_phase=ret_p, return_decision_player=ret_d, meta={'h_stack_id': h_stack.instance_id, 'target_stack_id': target.instance_id, 'leave_kind': leave_kind})
        engine._open_effect_choice(pc)
        return True
    return False

def _choice_w01_melissa_leave_repl(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    h_id = pc.meta.get('h_stack_id')
    t_id = pc.meta.get('target_stack_id')
    target = me.find_stack(int(t_id)) if t_id is not None else None
    if act.get('kind') != 'PASS':
        if target is not None:
            if target in me.battle_zone:
                me.battle_zone.remove(target)
            me.cannot_leave_until.pop(target.instance_id, None)
            for c in target.all_cards():
                engine._put_to_mana(me, c, force_tapped=True)
            engine.state.event_log.append(f'  -> 《メリッサの地版》置換: 《{target.top_card.name}》をかわりにタップしてマナゾーンへ')
        engine._finish_effect_choice(pc)
        return True
    if target is not None and h_id is not None:
        skip_ids = getattr(target, '_skip_w01_leave_repl_ids', None)
        if skip_ids is None:
            skip_ids = set()
            setattr(target, '_skip_w01_leave_repl_ids', skip_ids)
        skip_ids.add(int(h_id))
        try:
            _reinvoke_leave(engine, me, opp, target, str(pc.meta.get('leave_kind', 'DESTROY')))
        finally:
            skip_ids.discard(int(h_id))
    if engine.state.phase == 'EFFECT_CHOICE' and engine.state.pending_choice is not None:
        return True
    engine._finish_effect_choice(pc)
    return True
register_replacement_hook('dm25rp4_078', 'ON_DESTROY', _melissa_repl_destroy, workstream=WS)
register_replacement_hook('dm25rp4_078', 'ON_LEAVE', _melissa_repl_destroy, workstream=WS)
register_choice_handler('W01_MELISSA_LEAVE_REPL', _choice_w01_melissa_leave_repl)
register_spec_override('dm26rp4_071', lambda cd, sp: patch_spec(sp, breakers=0, shield_trigger=True, actions=()), workstream=WS)

def _fock_opp_destroy_untapped(engine: BattleEngine, owner: PlayerZoneState, name: str, ret_phase: str, ret_dp: int, *, interactive: bool=True) -> bool:
    opp = _opp_of(engine, owner)
    untapped = [s for s in opp.battle_zone if not s.is_sealed and s.is_creature and (not s.tapped)]
    if not untapped:
        return False
    if not interactive:
        engine._destroy_stack(opp, untapped[0])
        return False
    pc = PendingChoice(effect_id='W01_FOCK_OPP_DESTROY', choice_kind='STACK', owner_id=opp.player_id, source_card_name=name, prompt=f'《{name}》: 自身のアンタップしているクリーチャーを1体選び、破壊する', candidates=[s.top_card for s in untapped], target_instance_ids=[s.instance_id for s in untapped], candidate_labels=[s.top_card.name for s in untapped], allow_pass=False, return_phase=ret_phase, return_decision_player=ret_dp)
    engine._open_effect_choice(pc)
    return True

def _fock_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    name = _card_name(source_card, source_stack, 'フォックの深像')
    ret_phase = _ret_phase(engine, ctx)
    ret_dp = _ret_dp(engine, owner, ctx)
    if not cands:
        _fock_opp_destroy_untapped(engine, owner, name, ret_phase, ret_dp, interactive=_interactive(ctx))
        return True
    if not _interactive(ctx):
        cands[0].tapped = True
        _fock_opp_destroy_untapped(engine, owner, name, ret_phase, ret_dp, interactive=False)
        return True
    pc = PendingChoice(effect_id='W01_FOCK_TAP', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のクリーチャーを1体選びタップしてもよい（その後相手はアンタップ1体破壊）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=True, pass_label='タップしない', return_phase=ret_phase, return_decision_player=ret_dp)
    engine._open_effect_choice(pc)
    return True

def _choice_fock_tap(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        iid = pc.target_instance_ids[idx]
        target = opp.find_stack(int(iid)) if iid is not None else None
        if target is not None:
            target.tapped = True
            engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》をタップした')
    if _fock_opp_destroy_untapped(engine, me, pc.source_card_name, pc.return_phase, pc.return_decision_player or me.player_id, interactive=True):
        return True
    engine._finish_effect_choice(pc)
    return True

def _choice_fock_opp_destroy(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = me.find_stack(int(iid)) if iid is not None else None
    if target is not None and (not target.tapped):
        engine._destroy_stack(me, target)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_071', 'ON_PLAY', _fock_trigger, workstream=WS)
register_trigger_handler('dm26rp4_071', 'ON_LEAVE', _fock_trigger, workstream=WS)
register_choice_handler('W01_FOCK_TAP', _choice_fock_tap)
register_choice_handler('W01_FOCK_OPP_DESTROY', _choice_fock_opp_destroy)
register_spec_override('dm26rp4_073', lambda cd, sp: patch_spec(sp, breakers=0, shield_trigger=True, actions=()), workstream=WS)

def _totelot_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'トートロットの深像')
    if len(cands) == 1:
        engine._destroy_stack(opp, cands[0])
        return True
    if not _interactive(ctx):
        engine._destroy_stack(opp, cands[0])
        engine._remove_specific_opp_element(owner, opp, cands[1], 'hand', name)
        return True
    pc = PendingChoice(effect_id='W01_TOTELOT_PICK_TWO', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のクリーチャーを2体選ぶ（1体目）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'chosen_ids': []})
    engine._open_effect_choice(pc)
    return True

def _choice_totelot_pick_two(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    chosen_ids = list(pc.meta.get('chosen_ids') or [])
    chosen_ids.append(int(pc.target_instance_ids[idx]))
    if len(chosen_ids) < 2:
        rem = [s for s in _targetable_opp_stacks(engine, opp, element_target=False) if s.instance_id not in chosen_ids]
        if rem:
            next_pc = PendingChoice(effect_id='W01_TOTELOT_PICK_TWO', choice_kind='STACK', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 相手のクリーチャーを2体選ぶ（2体目）', candidates=[s.top_card for s in rem], target_instance_ids=[s.instance_id for s in rem], candidate_labels=[s.top_card.name for s in rem], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'chosen_ids': chosen_ids})
            engine._open_effect_choice(next_pc)
            return True
    pair = [s for iid in chosen_ids if (s := opp.find_stack(iid)) is not None]
    if len(pair) == 1:
        engine._destroy_stack(opp, pair[0])
        engine._finish_effect_choice(pc)
        return True
    if len(pair) >= 2:
        opp_pc = PendingChoice(effect_id='W01_TOTELOT_OPP_SPLIT', choice_kind='STACK', owner_id=opp.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: 破壊する1体を選ぶ（もう1体は手札に戻る）', candidates=[s.top_card for s in pair[:2]], target_instance_ids=[s.instance_id for s in pair[:2]], candidate_labels=[f'{s.top_card.name} を破壊' for s in pair[:2]], allow_pass=False, return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'actor_pid': me.player_id})
        engine._open_effect_choice(opp_pc)
        return True
    engine._finish_effect_choice(pc)
    return True

def _choice_totelot_opp_split(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    destroy_iid = int(pc.target_instance_ids[idx])
    bounce_iid = int(pc.target_instance_ids[1 - idx])
    d_target = me.find_stack(destroy_iid)
    b_target = me.find_stack(bounce_iid)
    actor = engine.state.players[int(pc.meta.get('actor_pid', opp.player_id))]
    if d_target is not None:
        engine._destroy_stack(me, d_target)
    if b_target is not None and b_target in me.battle_zone:
        engine._remove_specific_opp_element(actor, me, b_target, 'hand', pc.source_card_name, is_targeted=False)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_073', 'ON_PLAY', _totelot_trigger, workstream=WS)
register_trigger_handler('dm26rp4_073', 'ON_LEAVE', _totelot_trigger, workstream=WS)
register_choice_handler('W01_TOTELOT_PICK_TWO', _choice_totelot_pick_two)
register_choice_handler('W01_TOTELOT_OPP_SPLIT', _choice_totelot_opp_split)
register_spec_override('dm26rp4_075', lambda cd, sp: patch_spec(sp, breakers=0, shield_trigger=True, actions=()), workstream=WS)

def _danma_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=True, max_cost=4)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'ダンマの深像')
    if not _interactive(ctx):
        engine._destroy_stack(opp, cands[0])
        return True
    pc = PendingChoice(effect_id='W01_REMOVE_OPP_SINGLE', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 相手のコスト4以下のエレメントを1つ選び、破壊する', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'dest': 'destroy', 'target_pid': opp.player_id})
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_075', 'ON_PLAY', _danma_trigger, workstream=WS)
register_trigger_handler('dm26rp4_075', 'ON_LEAVE', _danma_trigger, workstream=WS)
register_spec_override('dm26rp4_077', lambda cd, sp: patch_spec(sp, breakers=0, shield_trigger=True, actions=()), workstream=WS)

def _row_trigger(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    cands = _own_creatures(owner)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, 'ロウの深像')
    if not _interactive(ctx):
        cands[0].granted_slayer_until_turn = max(cands[0].granted_slayer_until_turn, engine.state.global_turn)
        return True
    pc = PendingChoice(effect_id='W01_ROW_SLAYER', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: このターン「スレイヤー」を与える自分のクリーチャーを1体選ぶ', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[s.top_card.name for s in cands], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_row_slayer(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    iid = pc.target_instance_ids[idx]
    target = me.find_stack(int(iid)) if iid is not None else None
    if target is not None:
        target.granted_slayer_until_turn = max(target.granted_slayer_until_turn, engine.state.global_turn)
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: 《{target.top_card.name}》にスレイヤーを付与')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_077', 'ON_PLAY', _row_trigger, workstream=WS)
register_trigger_handler('dm26rp4_077', 'ON_LEAVE', _row_trigger, workstream=WS)
register_choice_handler('W01_ROW_SLAYER', _choice_row_slayer)
register_spec_override('dm26rp4_spr001', lambda cd, sp: patch_spec(sp, breakers=0, actions=()), workstream=WS)

def _kuon_moon_mana_civs_mod(engine: BattleEngine, owner: PlayerZoneState, mana_card: CardInstance, h_owner: PlayerZoneState, h_stack: ElementStack | None) -> Civ:
    from src.battle.effect_executor import get_compiled_spec
    if owner.player_id == h_owner.player_id:
        if mana_card.card_def.spell_side_cost is not None or get_compiled_spec(mana_card.card_def).is_twinpact:
            return ALL_FIVE_CIVS
    return mana_card.card_def.civs

def _kuon_moon_on_play(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    if not owner.hand:
        return True
    name = _card_name(source_card, source_stack, '久遠の本質の月面')
    if not _interactive(ctx):
        cells = [c for c in owner.hand if _is_dimension_cell(c)][:2]
        cell_cnt = 0
        for c in cells:
            if _discard_from_hand(engine, owner, c):
                cell_cnt += 1
        if cell_cnt > 0:
            engine._draw(owner, cell_cnt)
        return True
    pc = PendingChoice(effect_id='W01_KUON_MOON_DISCARD', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 手札を2枚まで捨てる（捨てたセル1つにつき1枚引く・1枚目）', candidates=list(owner.hand), candidate_labels=[f"{c.name}{(' [セル]' if _is_dimension_cell(c) else '')}" for c in owner.hand], allow_pass=True, pass_label='捨てない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'remaining': 2, 'cell_count': 0})
    engine._open_effect_choice(pc)
    return True

def _choice_kuon_moon_discard(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    cell_cnt = int(pc.meta.get('cell_count', 0))
    rem = int(pc.meta.get('remaining', 0))
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        card = pc.candidates[idx]
        if _discard_from_hand(engine, me, card) and _is_dimension_cell(card):
            cell_cnt += 1
        rem -= 1
        if rem > 0 and me.hand:
            next_pc = PendingChoice(effect_id='W01_KUON_MOON_DISCARD', choice_kind='CARD', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: もう1枚手札を捨てますか？（セル{cell_cnt}枚捨て済み）', candidates=list(me.hand), candidate_labels=[f"{c.name}{(' [セル]' if _is_dimension_cell(c) else '')}" for c in me.hand], allow_pass=True, pass_label=f'終了して{cell_cnt}枚引く' if cell_cnt > 0 else '終了する', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'remaining': rem, 'cell_count': cell_cnt})
            engine._open_effect_choice(next_pc)
            return True
    if cell_cnt > 0:
        engine._draw(me, cell_cnt)
    engine._finish_effect_choice(pc)
    return True
register_static_hook('dm26rp4_spr001', 'MANA_CIVS_MOD', _kuon_moon_mana_civs_mod, workstream=WS)
register_trigger_handler('dm26rp4_spr001', 'ON_PLAY', _kuon_moon_on_play, workstream=WS)
register_choice_handler('W01_KUON_MOON_DISCARD', _choice_kuon_moon_discard)
register_spec_override('dm26rp4_spr002', lambda cd, sp: patch_spec(sp, shield_trigger=True, dimension_cell_part=True, lose_replacement=False, can_attack_player_on_enter=False), workstream=WS)

def _kuon_light_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    tapped_cnt = 0
    for s in opp.battle_zone:
        if s.is_creature and (not s.is_sealed) and (not s.tapped):
            s.tapped = True
            tapped_cnt += 1
    engine.state.event_log.append(f'  -> 《久遠の本質の光芒》: 相手のクリーチャーすべて({tapped_cnt}体)をタップ')
    return True
register_trigger_handler('dm26rp4_spr002', 'SPELL_RESOLVE', _kuon_light_spell_resolve, workstream=WS)
register_spec_override('dm26rp4_spr003', lambda cd, sp: patch_spec(sp, shield_trigger=True, dimension_cell_part=True, lose_replacement=False, can_attack_player_on_enter=False), workstream=WS)

def _kuon_water_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    engine._draw(owner, 2)
    if engine.state.phase == 'GAME_OVER' or not owner.hand:
        return True
    name = _card_name(source_card, source_stack, '久遠の本質の湧水')
    if not _interactive(ctx):
        _discard_from_hand(engine, owner, owner.hand[-1])
        return True
    pc = PendingChoice(effect_id='W01_OPP_SELF_DISCARD', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 自分の手札を1枚選び捨てる', candidates=list(owner.hand), candidate_labels=[c.name for c in owner.hand], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_spr003', 'SPELL_RESOLVE', _kuon_water_spell_resolve, workstream=WS)
register_spec_override('dm26rp4_spr004', lambda cd, sp: patch_spec(sp, shield_trigger=True, dimension_cell_part=True, lose_replacement=False, can_attack_player_on_enter=False, actions=()), workstream=WS)

def _kuon_fire_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    opp = _opp_of(engine, owner)
    cands = _targetable_opp_stacks(engine, opp, element_target=False, max_cost=5)
    if not cands:
        return True
    name = _card_name(source_card, source_stack, '久遠の本質の燎火')
    if not _interactive(ctx):
        budget = 5
        destroyed = 0
        for s in list(cands):
            if destroyed >= 2:
                break
            if s.top_card.card_def.cost <= budget:
                budget -= s.top_card.card_def.cost
                destroyed += 1
                engine._destroy_stack(opp, s)
        return True
    pc = PendingChoice(effect_id='W01_KUON_FIRE_DESTROY', choice_kind='STACK', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: コスト合計5以下になるように相手のクリーチャーを2体まで選び破壊する（残りコスト5）', candidates=[s.top_card for s in cands], target_instance_ids=[s.instance_id for s in cands], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in cands], allow_pass=True, pass_label='破壊しない', return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx), meta={'budget': 5, 'picks_left': 2, 'chosen_ids': []})
    engine._open_effect_choice(pc)
    return True

def _choice_kuon_fire_destroy(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    chosen_ids = list(pc.meta.get('chosen_ids') or [])
    if act.get('kind') != 'PASS':
        idx = int(act['index'])
        iid = int(pc.target_instance_ids[idx])
        target = opp.find_stack(iid)
        if target is not None:
            chosen_ids.append(iid)
            budget = int(pc.meta.get('budget', 0)) - target.top_card.card_def.cost
            picks_left = int(pc.meta.get('picks_left', 1)) - 1
            if picks_left > 0 and budget > 0:
                next_cands = [s for s in _targetable_opp_stacks(engine, opp, element_target=False, max_cost=budget) if s.instance_id not in chosen_ids]
                if next_cands:
                    next_pc = PendingChoice(effect_id='W01_KUON_FIRE_DESTROY', choice_kind='STACK', owner_id=me.player_id, source_card_name=pc.source_card_name, prompt=f'《{pc.source_card_name}》: もう1体破壊する相手クリーチャーを選びますか？（残りコスト{budget}）', candidates=[s.top_card for s in next_cands], target_instance_ids=[s.instance_id for s in next_cands], candidate_labels=[f'{s.top_card.name} (コスト{s.top_card.card_def.cost})' for s in next_cands], allow_pass=True, pass_label='これ以上選ばず破壊を実行', return_phase=pc.return_phase, return_decision_player=pc.return_decision_player, meta={'budget': budget, 'picks_left': picks_left, 'chosen_ids': chosen_ids})
                    engine._open_effect_choice(next_pc)
                    return True
    for iid in chosen_ids:
        t = opp.find_stack(iid)
        if t is not None:
            engine._destroy_stack(opp, t)
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_spr004', 'SPELL_RESOLVE', _kuon_fire_spell_resolve, workstream=WS)
register_choice_handler('W01_KUON_FIRE_DESTROY', _choice_kuon_fire_destroy)
register_spec_override('dm26rp4_spr005', lambda cd, sp: patch_spec(sp, shield_trigger=True, dimension_cell_part=True, lose_replacement=False, can_attack_player_on_enter=False), workstream=WS)

def _kuon_nature_spell_resolve(engine: BattleEngine, owner: PlayerZoneState, source_card: CardInstance | None, source_stack: ElementStack | None, ctx: dict[str, Any]) -> bool:
    for _ in range(2):
        if not owner.deck:
            break
        c = owner.deck.pop(0)
        engine._put_to_mana(owner, c, force_tapped=True)
    if not owner.mana_zone:
        return True
    name = _card_name(source_card, source_stack, '久遠の本質の霊脈')
    if not _interactive(ctx):
        c = owner.mana_zone.pop(-1)
        c.tapped = False
        owner.graveyard.append(c)
        return True
    pc = PendingChoice(effect_id='W01_KUON_NATURE_MANA_GRAVE', choice_kind='CARD', owner_id=owner.player_id, source_card_name=name, prompt=f'《{name}》: 自分のマナゾーンからカードを1枚選び、墓地に置く', candidates=list(owner.mana_zone), candidate_labels=[c.name for c in owner.mana_zone], allow_pass=False, return_phase=_ret_phase(engine, ctx), return_decision_player=_ret_dp(engine, owner, ctx))
    engine._open_effect_choice(pc)
    return True

def _choice_kuon_nature_mana_grave(engine: BattleEngine, me: PlayerZoneState, opp: PlayerZoneState, pc: PendingChoice, act: dict[str, Any]) -> bool:
    idx = int(act['index'])
    card = pc.candidates[idx]
    if card in me.mana_zone:
        me.mana_zone.remove(card)
        card.tapped = False
        me.graveyard.append(card)
        engine.state.event_log.append(f'  -> 《{pc.source_card_name}》: マナから《{card.name}》を墓地へ')
    engine._finish_effect_choice(pc)
    return True
register_trigger_handler('dm26rp4_spr005', 'SPELL_RESOLVE', _kuon_nature_spell_resolve, workstream=WS)
register_choice_handler('W01_KUON_NATURE_MANA_GRAVE', _choice_kuon_nature_mana_grave)
