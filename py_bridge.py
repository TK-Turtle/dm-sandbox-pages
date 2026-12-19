from __future__ import annotations
import copy
import json
from pathlib import Path
from typing import Any
from src.battle.battle_engine import BattleEngine
from src.battle.effect_dsl import compile_card_effect_spec, load_2block_card_defs
from src.battle.effect_executor import get_compiled_spec
from src.engine.models import CardDef, CardInstance, CardType, Civ, ElementStack, format_civs
from src.engine.state import load_card_catalog
_ENGINE: BattleEngine | None = None
_HISTORY: list[Any] = []
_ACTION_HISTORY: list[str] = []
_REPLAY_STATES: list[Any] = []
_REPLAY_META: list[dict[str, Any]] = []
_REPLAY_TURN_STEPS: list[int] = []
_MANUAL_MANA_PLAYERS: set[int] = {0}
_NEXT_INJECT_UID = 90000
_CATALOG_CACHE: dict[str, CardDef] | None = None
_POOL2B_CACHE: dict[str, CardDef] | None = None
_DECKS_CACHE: dict[str, Any] | None = None

def _get_catalog() -> dict[str, CardDef]:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = load_card_catalog()
    return _CATALOG_CACHE

def _get_2block() -> dict[str, CardDef]:
    global _POOL2B_CACHE
    if _POOL2B_CACHE is None:
        _POOL2B_CACHE = load_2block_card_defs()
    return _POOL2B_CACHE

def _get_decks() -> dict[str, Any]:
    global _DECKS_CACHE
    if _DECKS_CACHE is None:
        data_path = Path('data/decks.json')
        raw = json.loads(data_path.read_text(encoding='utf-8'))
        _DECKS_CACHE = raw.get('decks', {})
    return _DECKS_CACHE

def set_manual_mana_players_json(players_json: str) -> str:
    global _MANUAL_MANA_PLAYERS
    try:
        raw = json.loads(players_json) if isinstance(players_json, str) else players_json
        _MANUAL_MANA_PLAYERS = {int(x) for x in raw or []}
        if _ENGINE is not None:
            _ENGINE.set_manual_mana_players(_MANUAL_MANA_PLAYERS)
        return json.dumps({'ok': True, 'manual_mana_players': sorted(_MANUAL_MANA_PLAYERS)}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)

def list_decks_json() -> str:
    decks = _get_decks()
    out = [{'id': dk, 'name': dv.get('name', dk), 'archetype': dv.get('archetype', '')} for dk, dv in decks.items()]
    return json.dumps(out, ensure_ascii=False)

def search_cards_json(query: str='', limit: int=40) -> str:
    q = (query or '').strip().lower()
    cat = _get_catalog()
    pool2b = _get_2block()
    results: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    def _add(source: str, cid: str, cd: CardDef) -> None:
        if q and (q not in cd.name.lower() and q not in cid.lower() and (q not in (cd.text or '').lower())):
            return
        results.append({'key': f'{source}:{cid}', 'source': source, 'card_id': cid, 'name': cd.name, 'card_type': cd.card_type.value, 'cost': cd.cost, 'power': cd.power, 'civs': format_civs(cd.civs, True), 'text': cd.text})
    for cid, cd in cat.items():
        _add('cat', cid, cd)
        seen_names.add(cd.name)
        if len(results) >= limit:
            return json.dumps(results, ensure_ascii=False)
    for cid, cd in pool2b.items():
        if cd.name in seen_names:
            continue
        _add('2b', cid, cd)
        if len(results) >= limit:
            break
    return json.dumps(results, ensure_ascii=False)

def _resolve_card_def(card_key: str) -> CardDef | None:
    if ':' in card_key:
        src, cid = card_key.split(':', 1)
        if src == 'cat':
            return _get_catalog().get(cid)
        if src == '2b':
            return _get_2block().get(cid)
    return _get_catalog().get(card_key) or _get_2block().get(card_key)

def _new_uid() -> int:
    global _NEXT_INJECT_UID
    _NEXT_INJECT_UID += 1
    return _NEXT_INJECT_UID

def _alloc_iid(player: Any) -> int:
    iid = int(player.next_instance_id)
    player.next_instance_id = iid + 1
    return iid

def _mk_test_card(cid: str, name: str, text: str='', *, card_type: CardType=CardType.CREATURE, civs: Civ=Civ.FIRE, cost: int=3, power: int=3000, breakers: int=1, has_sa: bool=False, is_blocker: bool=False) -> CardDef:
    return CardDef(card_id=cid, numeric_id=999, name=name, card_type=card_type, civs=civs, cost=cost, power=power, breakers=breakers, has_sa=has_sa, is_blocker=is_blocker, text=text)

def _setup_scenario(scenario: str, p0_deck: str, p1_deck: str, seed: int, first_player: int=0) -> BattleEngine:
    fp = 1 if scenario == 'normal' and int(first_player) == 1 else 0
    eng = BattleEngine(human_deck_id=p0_deck, ai_deck_id=p1_deck, seed=seed, first_player=fp, manual_mana_players=_MANUAL_MANA_PLAYERS)
    eng.state.players[0].name = 'P1 (先攻)' if fp == 0 else 'P1 (後攻)'
    eng.state.players[1].name = 'P2 (後攻)' if fp == 0 else 'P2 (先攻)'
    if scenario == 'normal':
        return eng
    defs_2b = _get_2block()
    p0, p1 = (eng.state.players[0], eng.state.players[1])
    if scenario == 'petency':
        eng.state.global_turn = 3
        p0.turn_count = 2
        p1.turn_count = 1
        eng.state.phase = 'ATTACK_DECLARE'
        eng.state.turn_player = 0
        eng.state.decision_player = 0
        eng.state.creatures_entered_this_turn = 3
        petency_cd = next((cd for cd in defs_2b.values() if cd.name == '真気楼と誠偽感の決断'))
        p1.hand.insert(0, CardInstance(uid=_new_uid(), card_def=petency_cd))
        p0.battle_zone.append(ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('t_pet', '検証用クリーチャー', power=4000)), entered_turn=1))
        eng.state.event_log.append('★【検証シナリオ: ペテンシー】登場3体済み。P1が攻撃終了(PASS)するとP2に相手EOT無料詠唱が割り込みます。')
        return eng
    if scenario == 'ninja_strike':
        eng.state.global_turn = 3
        p0.turn_count = 2
        p1.turn_count = 1
        eng.state.phase = 'ATTACK_DECLARE'
        eng.state.turn_player = 0
        eng.state.decision_player = 0
        p0.hand = []
        p0.battle_zone = [ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('atk_ns', '攻撃獣', power=2000)), entered_turn=1)]
        p1.mana_zone = [CardInstance(uid=_new_uid(), card_def=_mk_test_card(f'wm{i}', '水マナ', civs=Civ.WATER)) for i in range(4)]
        suiton_cd = next((cd for cd in defs_2b.values() if cd.name == 'スイトン・クロウラー'))
        p1.hand.insert(0, CardInstance(uid=_new_uid(), card_def=suiton_cd))
        eng.state.event_log.append('★【検証シナリオ: 裏ニンジャ・ストライク】P1が攻撃すると、ブロック宣言前にP2が《スイトン・クロウラー》を召喚して即ブロック→EOT山札下へ戻ります。')
        return eng
    if scenario == 'ddd_revchange':
        eng.state.global_turn = 3
        p0.turn_count = 2
        p1.turn_count = 1
        eng.state.phase = 'ATTACK_DECLARE'
        eng.state.turn_player = 0
        eng.state.decision_player = 0
        p0.battle_zone = [ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('atk_f', '火コマンド5000', civs=Civ.FIRE, power=5000)), entered_turn=1), ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('atk_l', '光8000獣', civs=Civ.LIGHT, power=8000)), entered_turn=1)]
        p0.mana_zone = [CardInstance(uid=_new_uid(), card_def=_mk_test_card(f'fm{i}', '火マナ', civs=Civ.FIRE)) for i in range(5)]
        ddd_cd = next((cd for cd in defs_2b.values() if cd.name == '轟く邪道 レッドゾーン'))
        rc_cd = next((cd for cd in defs_2b.values() if cd.name == '時の団長 ミラダンテ槍'))
        p0.hand = [CardInstance(uid=_new_uid(), card_def=ddd_cd), CardInstance(uid=_new_uid(), card_def=rc_cd)]
        eng.state.event_log.append('★【検証シナリオ: D・D・D & 革命チェンジ】火コマンド攻撃でD・D・D、光8000攻撃で《時の団長 ミラダンテ槍》へ革命チェンジできます。')
        return eng
    if scenario == 'st_gs':
        eng.state.global_turn = 3
        p0.turn_count = 2
        p1.turn_count = 1
        eng.state.phase = 'ATTACK_DECLARE'
        eng.state.turn_player = 0
        eng.state.decision_player = 0
        p0.battle_zone = [ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('a1', 'アタッカー1', power=4000)), entered_turn=1), ElementStack(instance_id=_alloc_iid(p0), top_card=CardInstance(uid=_new_uid(), card_def=_mk_test_card('a2', 'アタッカー2', power=5000)), entered_turn=1)]
        gs_cd = _mk_test_card('gs_test', 'テストGS獣', '■G・ストライク', civs=Civ.LIGHT, power=2000)
        st_cd = _mk_test_card('st_test', 'テストSTドロー呪文', '■S・トリガー\n■カードを2枚引く。', card_type=CardType.SPELL, civs=Civ.WATER, cost=4, power=0, breakers=0)
        p1.shields = [CardInstance(uid=_new_uid(), card_def=gs_cd), CardInstance(uid=_new_uid(), card_def=st_cd), *p1.shields[:2]]
        eng.state.event_log.append('★【検証シナリオ: S・トリガー & G・ストライク】P2のシールド1枚目がGS、2枚目がSTドローです。P1で攻撃して割り込みを確認できます。')
        return eng
    return eng

def new_game_json(p0_deck: str='area26_deari_redzone', p1_deck: str='area26_golgy_oger', seed: int=42, scenario: str='normal', reveal_shields: bool=True, first_player: int=0) -> str:
    global _ENGINE, _HISTORY, _ACTION_HISTORY
    _ENGINE = _setup_scenario(scenario, p0_deck, p1_deck, int(seed), first_player=int(first_player))
    _HISTORY = []
    _ACTION_HISTORY = []
    return get_hotseat_state_json(reveal_shields=reveal_shields)

def step_action_json(action_key: str, reveal_shields: bool=True) -> str:
    if _ENGINE is None:
        return json.dumps({'error': 'ゲームが開始されていません'}, ensure_ascii=False)
    _HISTORY.append(copy.deepcopy(_ENGINE.state))
    if len(_HISTORY) > 60:
        _HISTORY.pop(0)
    try:
        _ENGINE.step(action_key)
        _ACTION_HISTORY.append(str(action_key))
    except (ValueError, KeyError, IndexError, RuntimeError) as exc:
        _ENGINE.state = _HISTORY.pop()
        return json.dumps({'error': str(exc)}, ensure_ascii=False)
    return get_hotseat_state_json(reveal_shields=reveal_shields)

def undo_step_json(reveal_shields: bool=True) -> str:
    if _ENGINE is None or not _HISTORY:
        return get_hotseat_state_json(reveal_shields=reveal_shields)
    _ENGINE.state = _HISTORY.pop()
    if _ACTION_HISTORY:
        _ACTION_HISTORY.pop()
    return get_hotseat_state_json(reveal_shields=reveal_shields)

def inject_card_json(player_id: int, zone: str, card_key: str, reveal_shields: bool=True) -> str:
    if _ENGINE is None:
        return json.dumps({'error': 'ゲームが開始されていません'}, ensure_ascii=False)
    cd = _resolve_card_def(card_key)
    if cd is None:
        return json.dumps({'error': f'カードが見つかりません: {card_key}'}, ensure_ascii=False)
    _HISTORY.append(copy.deepcopy(_ENGINE.state))
    if len(_HISTORY) > 60:
        _HISTORY.pop(0)
    p = _ENGINE.state.players[int(player_id)]
    ci = CardInstance(uid=_new_uid(), card_def=cd)
    if zone == 'hand':
        p.hand.append(ci)
    elif zone == 'mana_zone':
        p.mana_zone.append(ci)
    elif zone == 'shields':
        p.shields.insert(0, ci)
    elif zone == 'graveyard':
        p.graveyard.append(ci)
    elif zone == 'battle_zone':
        stack = ElementStack(instance_id=_alloc_iid(p), top_card=ci, entered_turn=max(1, p.turn_count - 1))
        p.battle_zone.append(stack)
    _ENGINE.state.event_log.append(f'★[サンドボックス追加] {p.name} の {zone} に《{cd.name}》を追加')
    return get_hotseat_state_json(reveal_shields=reveal_shields)

def _serialize_hotseat_stack(engine: BattleEngine, s: ElementStack, slot: int, owner: Any=None) -> dict[str, Any]:
    st = engine.state
    dto = engine._serialize_stack(s, slot=slot, owner=owner)
    spec = get_compiled_spec(s.top_card.card_def)
    badges: list[str] = []
    if s.has_just_diver(st.global_turn):
        badges.append('ジャストダイバー')
    if st.global_turn <= s.cannot_attack_until_global_turn:
        badges.append('攻撃不可(GS等)')
    if st.global_turn <= s.freeze_until_global_turn:
        badges.append('攻撃&ブロック不可')
    if s.cant_leave_until_turn >= st.global_turn:
        badges.append('離れない')
    if s.power_mod_turn != 0:
        sign = '+' if s.power_mod_turn > 0 else ''
        badges.append(f'P{sign}{s.power_mod_turn}')
    if spec.powered_breaker or s.powered_breaker_until_turn >= st.global_turn:
        badges.append('パワードB')
    if spec.world_breaker:
        badges.append('ワールドB')
    if s.top_card.card_def.has_sa or spec.speed_attacker:
        badges.append('SA')
    if s.top_card.card_def.has_mf or spec.mach_fighter:
        badges.append('MF')
    if spec.slayer:
        badges.append('スレイヤー')
    if s.is_sealed:
        badges.append(f'封印x{len(s.seals)}')
    owner_turn = owner.turn_count if owner is not None else st.global_turn
    if s.is_hyper_active(owner_turn, st.global_turn):
        badges.append('ハイパー')
    if s.attack_end_untap_global_turn == st.global_turn:
        badges.append('攻撃終了時アンタップ')
    if s.is_cross_gear:
        badges.append('クロス済' if s.crossed_to_id is not None else 'クロスギア')
    if s.is_castle:
        badges.append('城')
    if s.is_field:
        badges.append('フィールド')
    if spec.super_guardman:
        badges.append('スーパー・ガードマン')
    elif spec.guardman:
        badges.append('ガードマン')
    if spec.ex_life and s.ex_life_shield_uid is not None:
        badges.append('EXライフ')
    if spec.escape:
        badges.append('エスケープ')
    if spec.s_max_evolution:
        badges.append('S-MAX進化')
    if spec.turbo_rush:
        badges.append('ターボラッシュ')
    dto['badges'] = badges
    dto['dsl_tags'] = spec.effect_tags()
    dto['under_card_details'] = [_serialize_hotseat_card(engine, u, slot=i) for i, u in enumerate(s.under_cards)]
    return dto

def _serialize_hotseat_card(engine: BattleEngine, c: CardInstance, slot: int, include_tapped: bool=False, face_down: bool | None=None) -> dict[str, Any]:
    dto = engine._serialize_card(c, slot=slot, include_tapped=include_tapped, face_down=face_down)
    cd = c.card_def
    spec = compile_card_effect_spec(cd.name, cd.card_type.value, cd.text or '')
    dto['dsl_tags'] = spec.effect_tags()
    if bool(cd.spell_side_name or cd.spell_side_cost is not None):
        dto['is_twinpact'] = True
        dto['spell_side_name'] = cd.spell_side_name or cd.name
        dto['spell_side_cost'] = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
        sp_civs = cd.spell_side_civs if cd.spell_side_civs != Civ.NONE else cd.civs
        dto['spell_side_civ_codes'] = [code for flag, code in ((Civ.LIGHT, 'L'), (Civ.WATER, 'W'), (Civ.DARKNESS, 'D'), (Civ.FIRE, 'F'), (Civ.NATURE, 'N')) if sp_civs & flag]
        dto['spell_side_text'] = cd.spell_side_text or ''
    return dto

def get_hotseat_state_json(reveal_shields: bool=True) -> str:
    if _ENGINE is None:
        return json.dumps({'error': 'ゲームが開始されていません'}, ensure_ascii=False)
    st = _ENGINE.state
    dp = st.decision_player
    players_dto = []
    for p in st.players:
        players_dto.append({'player_id': p.player_id, 'name': p.name, 'deck_id': p.deck_id, 'turn_count': p.turn_count, 'deck_count': len(p.deck), 'shield_count': len(p.shields), 'shields': [_serialize_hotseat_card(_ENGINE, c, slot=i) if reveal_shields or c.uid in p.face_up_shield_uids else None for i, c in enumerate(p.shields)], 'hand_count': len(p.hand), 'hand': [_serialize_hotseat_card(_ENGINE, c, slot=i) if p.player_id == 0 or reveal_shields else None for i, c in enumerate(p.hand)], 'mana_zone': [_serialize_hotseat_card(_ENGINE, c, slot=i, include_tapped=True, face_down=p.is_mana_face_down(c)) for i, c in enumerate(p.mana_zone)], 'battle_zone': [_serialize_hotseat_stack(_ENGINE, s, slot=j, owner=p) for j, s in enumerate(p.battle_zone)], 'graveyard': [_serialize_hotseat_card(_ENGINE, c, slot=i) for i, c in enumerate(p.graveyard)], 'graveyard_count': len(p.graveyard), 'abyss_count': len(p.abyss_zone), 'abyss_zone': [_serialize_hotseat_card(_ENGINE, c, slot=i) for i, c in enumerate(p.abyss_zone)], 'face_up_shield_uids': list(p.face_up_shield_uids), 'mana_civs': format_civs(p.mana_civs(), True), 'untapped_mana': p.untapped_mana_count(), 'total_mana': len(p.mana_zone)})
    pc_dto = _ENGINE._serialize_pending_choice(viewer_player=dp, reveal_shields=reveal_shields)
    if pc_dto is not None and st.pending_choice is not None:
        pc_dto['effect_id'] = st.pending_choice.effect_id
    legal = _ENGINE.get_legal_actions(reveal_shields=reveal_shields)
    payload = {'global_turn': st.global_turn, 'turn_player': st.turn_player, 'decision_player': dp, 'phase': st.phase, 'winner': st.winner, 'win_reason': st.win_reason, 'creatures_entered_this_turn': st.creatures_entered_this_turn, 'pending_triggers_count': len(st.pending_triggers), 'can_undo': len(_HISTORY) > 0, 'pending_choice': pc_dto, 'players': players_dto, 'legal_actions': legal, 'event_log': st.event_log[-60:]}
    return json.dumps(payload, ensure_ascii=False)

def get_preset_deck_cards_json(deck_id: str) -> str:
    decks = _get_decks()
    dv = decks.get(deck_id)
    if not dv:
        return json.dumps({'error': f'デッキが見つかりません: {deck_id}'}, ensure_ascii=False)
    cat = _get_catalog()
    pool2b = _get_2block()
    items = []
    for cid, cnt in dv.get('cards', {}).items():
        if cid in cat:
            cd = cat[cid]
            key = f'cat:{cid}'
        elif cid in pool2b:
            cd = pool2b[cid]
            key = f'2b:{cid}'
        else:
            continue
        items.append({'key': key, 'name': cd.name, 'count': int(cnt), 'cost': cd.cost, 'civs': format_civs(cd.civs, True)})
    return json.dumps(items, ensure_ascii=False)

def parse_deck_text_json(raw_text: str) -> str:
    import re
    cat = _get_catalog()
    pool2b = _get_2block()
    by_name: dict[str, tuple[str, CardDef]] = {}
    for cid, cd in pool2b.items():
        by_name[cd.name.strip()] = (f'2b:{cid}', cd)
    for cid, cd in cat.items():
        by_name[cd.name.strip()] = (f'cat:{cid}', cd)
    counts: dict[str, int] = {}
    meta: dict[str, CardDef] = {}
    unmatched: list[str] = []
    for raw_line in (raw_text or '').splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('#', '//')):
            continue
        cnt = 1
        name_part = line
        m_head = re.match('^(\\d+)\\s*[x×\\*]?\\s+(.+)$', line)
        m_tail = re.match('^(.+?)\\s*[x×\\*]\\s*(\\d+)$', line)
        m_tail2 = re.match('^(.+?)\\s+(\\d+)枚?$', line)
        if m_head:
            cnt = int(m_head.group(1))
            name_part = m_head.group(2).strip()
        elif m_tail:
            name_part = m_tail.group(1).strip()
            cnt = int(m_tail.group(2))
        elif m_tail2:
            name_part = m_tail2.group(1).strip()
            cnt = int(m_tail2.group(2))
        name_part = name_part.strip('《》「」')
        hit = by_name.get(name_part)
        if hit is None:
            for nm, pair in by_name.items():
                if name_part in nm:
                    hit = pair
                    break
        if hit is None:
            unmatched.append(line)
            continue
        key, cd = hit
        counts[key] = min(4, counts.get(key, 0) + max(1, min(4, cnt)))
        meta[key] = cd
    items = [{'key': k, 'name': meta[k].name, 'count': c, 'cost': meta[k].cost, 'civs': format_civs(meta[k].civs, True)} for k, c in counts.items()]
    return json.dumps({'items': items, 'unmatched': unmatched}, ensure_ascii=False)

def _expand_deck_spec(deck_spec: str | list[dict[str, Any]]) -> list[CardDef]:
    if isinstance(deck_spec, str):
        decks = _get_decks()
        dv = decks.get(deck_spec)
        if not dv:
            raise ValueError(f'不明なデッキID: {deck_spec}')
        cat = _get_catalog()
        pool2b = _get_2block()
        cards: list[CardDef] = []
        for cid, cnt in dv.get('cards', {}).items():
            cd = cat.get(cid) or pool2b.get(cid)
            if cd is not None:
                cards.extend([cd] * int(cnt))
        return cards
    cards = []
    for entry in deck_spec:
        key = str(entry.get('key', ''))
        cnt = int(entry.get('count', 0))
        cd = _resolve_card_def(key)
        if cd is None:
            raise ValueError(f'カードが見つかりません: {key}')
        cards.extend([cd] * cnt)
    return cards

def new_custom_game_json(p0_spec_json: str, p1_spec_json: str, seed: int=42, reveal_shields: bool=True, first_player: int=0) -> str:
    global _ENGINE, _HISTORY
    try:
        p0_spec = json.loads(p0_spec_json)
        p1_spec = json.loads(p1_spec_json)
        p0_cards = _expand_deck_spec(p0_spec)
        p1_cards = _expand_deck_spec(p1_spec)
        if len(p0_cards) != 40:
            return json.dumps({'error': f'P1のデッキは40枚にしてください（現在 {len(p0_cards)}枚）'}, ensure_ascii=False)
        if len(p1_cards) != 40:
            return json.dumps({'error': f'P2のデッキは40枚にしてください（現在 {len(p1_cards)}枚）'}, ensure_ascii=False)
        fp = 1 if int(first_player) == 1 else 0
        p0_lbl = 'P1 (先攻)' if fp == 0 else 'P1 (後攻)'
        p1_lbl = 'P2 (後攻)' if fp == 0 else 'P2 (先攻)'
        eng = BattleEngine.from_card_defs(p0_cards, p1_cards, seed=int(seed), p0_name=p0_lbl, p1_name=p1_lbl, first_player=fp, manual_mana_players=_MANUAL_MANA_PLAYERS)
        _ENGINE = eng
        _HISTORY = []
        return get_hotseat_state_json(reveal_shields=reveal_shields)
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        return json.dumps({'error': str(exc)}, ensure_ascii=False)
_PPO_AGENTS: dict[str, Any] = {}

def _to_raw_bytes(data: Any) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    if hasattr(data, 'to_py'):
        py_obj = data.to_py()
        return bytes(py_obj)
    return bytes(data)

def load_ppo_model_bytes_json(model_id: str, npz_bytes: Any) -> str:
    try:
        from src.ai.numpy_ppo_inference import NumpyMaskablePPOAgent
        raw = _to_raw_bytes(npz_bytes)
        agent = NumpyMaskablePPOAgent.from_npz(raw)
        key = str(model_id or agent.meta.get('model_id') or 'default')
        _PPO_AGENTS[key] = agent
        info = agent.info()
        info['model_id'] = key
        info['size_bytes'] = len(raw)
        return json.dumps({'ok': True, **info}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)

def load_ppo_model_file_json(model_id: str, file_path: str) -> str:
    try:
        from src.ai.numpy_ppo_inference import NumpyMaskablePPOAgent
        path = Path(file_path)
        agent = NumpyMaskablePPOAgent.from_npz(path)
        key = str(model_id or agent.meta.get('model_id') or path.stem)
        _PPO_AGENTS[key] = agent
        info = agent.info()
        info['model_id'] = key
        info['size_bytes'] = path.stat().st_size if path.exists() else 0
        return json.dumps({'ok': True, **info}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)

def list_loaded_ppo_models_json() -> str:
    items = []
    for mid, agent in _PPO_AGENTS.items():
        info = agent.info()
        info['model_id'] = mid
        items.append(info)
    return json.dumps(items, ensure_ascii=False)
_OBS_VERSION_RANK: dict[str, int] = {'v5': 50, 'v4b': 45, 'v4': 40, 'v3': 30, 'v3_ext': 25, 'v2': 20, 'v1': 10, 'legacy_288': 5}

def _agent_obs_rank(agent: Any) -> int:
    ver = str(getattr(agent, 'obs_version', '') or '')
    if not ver and hasattr(agent, 'meta') and isinstance(agent.meta, dict):
        ver = str(agent.meta.get('obs_version', '') or '')
    if not ver and hasattr(agent, 'info'):
        try:
            ver = str((agent.info() or {}).get('obs_version', '') or '')
        except Exception:
            ver = ''
    return _OBS_VERSION_RANK.get(ver, 0)

def _resolve_ppo_agent(model_id: str) -> tuple[str | None, Any | None]:
    if model_id and model_id != 'auto' and (model_id in _PPO_AGENTS):
        return (model_id, _PPO_AGENTS[model_id])
    if _ENGINE is not None:
        dp = int(_ENGINE.state.decision_player)
        deck_id = str(_ENGINE.state.players[dp].deck_id or '')
        if deck_id:
            matched = [(mid, ag) for mid, ag in _PPO_AGENTS.items() if mid == deck_id or mid.startswith(f'{deck_id}_') or str((getattr(ag, 'meta', None) or {}).get('deck_id') or '') == deck_id]
            if matched:
                best_mid, best_ag = max(matched, key=lambda item: _agent_obs_rank(item[1]))
                return (best_mid, best_ag)
    if _PPO_AGENTS:
        best_mid, best_ag = max(_PPO_AGENTS.items(), key=lambda item: _agent_obs_rank(item[1]))
        return (best_mid, best_ag)
    return (None, None)

def _safe_finite_float(val: Any, default: float=0.0) -> float:
    try:
        f = float(val)
        return f if f == f and f != float('inf') and (f != float('-inf')) else default
    except (TypeError, ValueError):
        return default

def _summarize_belief(belief_vec: list[float] | None) -> dict[str, float] | None:
    if not belief_vec or len(belief_vec) < 5:
        return None
    return {'opp_shield_st': round(_safe_finite_float(belief_vec[0]), 3), 'opp_shield_gs': round(_safe_finite_float(belief_vec[1]), 3), 'opp_shield_defense_ratio': round(_safe_finite_float(belief_vec[3]), 3), 'opp_hand_defense_ratio': round(_safe_finite_float(belief_vec[4]), 3)}

def inspect_ppo_eval_json(model_id: str='', top_k: int=5) -> str:
    if _ENGINE is None:
        return json.dumps({'error': 'ゲームが開始されていません'}, ensure_ascii=False)
    if _ENGINE.state.phase == 'GAME_OVER':
        return json.dumps({'error': '対戦は終了しています'}, ensure_ascii=False)
    resolved_id, agent = _resolve_ppo_agent(model_id)
    if agent is None:
        return json.dumps({'error': 'PPOモデルが読み込まれていません'}, ensure_ascii=False)
    try:
        res = agent.evaluate_state(_ENGINE, deterministic=True, top_k=int(top_k))
        return json.dumps({'ok': True, 'model_id': resolved_id, 'player_id': int(_ENGINE.state.decision_player), 'action': res['action'], 'label': res['label'], 'top_actions': res['top_actions'], 'obs_value': res['obs_value'], 'win_prob': res['win_prob'], 'belief_summary': _summarize_belief(res.get('belief')), 'obs_version': res['obs_version']}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'error': str(exc)}, ensure_ascii=False)

def ai_step_json(ai_type: str='ppo', model_id: str='', deterministic: bool=True, temperature: float=0.0, reveal_shields: bool=True) -> str:
    if _ENGINE is None:
        return json.dumps({'error': 'ゲームが開始されていません'}, ensure_ascii=False)
    if _ENGINE.state.phase == 'GAME_OVER':
        return get_hotseat_state_json(reveal_shields=reveal_shields)
    dp = int(_ENGINE.state.decision_player)
    mode = (ai_type or 'ppo').strip().lower()
    ai_decision: dict[str, Any]
    if mode == 'ppo':
        resolved_id, agent = _resolve_ppo_agent(model_id)
        if agent is None:
            return json.dumps({'error': f"PPOモデル({model_id or 'auto'})が読み込まれていません"}, ensure_ascii=False)
        safe_temp = max(0.0, _safe_finite_float(temperature, 0.0))
        ev = agent.evaluate_state(_ENGINE, player_idx=dp, deterministic=bool(deterministic) or safe_temp <= 0.0, temperature=safe_temp if safe_temp > 0.0 else 1.0, top_k=5)
        chosen_action = str(ev['action'])
        ai_decision = {'ai_type': 'ppo', 'model_id': resolved_id, 'player_id': dp, 'action': chosen_action, 'label': ev['label'], 'top_actions': ev['top_actions'], 'obs_value': ev['obs_value'], 'win_prob': ev['win_prob'], 'belief_summary': _summarize_belief(ev.get('belief')), 'obs_version': ev['obs_version']}
    elif mode in ('weighted', 'rule'):
        from src.ai.weighted_agent import WeightedBattleAgent
        from src.ai.weights import AIWeights
        temp = 0.15 if mode == 'weighted' else 0.0
        agent_w = WeightedBattleAgent(weights=AIWeights(temperature=temp), seed=int(_ENGINE.state.global_turn) * 31 + dp)
        chosen_action, thoughts = agent_w.select_action(_ENGINE)
        top_actions = [{'action': t['action'], 'label': t['label'], 'prob': None, 'score': t['score'], 'reason': t['reason']} for t in thoughts[:5]]
        ai_decision = {'ai_type': mode, 'model_id': mode, 'player_id': dp, 'action': chosen_action, 'label': top_actions[0]['label'] if top_actions else chosen_action, 'top_actions': top_actions, 'obs_value': None, 'win_prob': None, 'belief_summary': None, 'obs_version': None}
    else:
        return json.dumps({'error': f'未対応のAIタイプです: {ai_type}'}, ensure_ascii=False)
    _HISTORY.append(copy.deepcopy(_ENGINE.state))
    if len(_HISTORY) > 60:
        _HISTORY.pop(0)
    try:
        _ENGINE.step(chosen_action)
        _ACTION_HISTORY.append(str(chosen_action))
    except (ValueError, KeyError, IndexError, RuntimeError) as exc:
        _ENGINE.state = _HISTORY.pop()
        return json.dumps({'error': str(exc)}, ensure_ascii=False)
    state_payload = json.loads(get_hotseat_state_json(reveal_shields=reveal_shields))
    state_payload['ai_decision'] = ai_decision
    return json.dumps(state_payload, ensure_ascii=False)

def get_action_history_json() -> str:
    return json.dumps(list(_ACTION_HISTORY), ensure_ascii=False)

def load_replay_json(p0_deck: str, p1_deck: str, seed: int, first_player: int, actions_json: str, reveal_shields: bool=True) -> str:
    global _ENGINE, _HISTORY, _ACTION_HISTORY, _REPLAY_STATES, _REPLAY_META, _REPLAY_TURN_STEPS
    try:
        actions = json.loads(actions_json) if isinstance(actions_json, str) else list(actions_json or [])
    except Exception as exc:
        return json.dumps({'error': f'actions JSON解析エラー: {exc}'}, ensure_ascii=False)
    eng = BattleEngine(human_deck_id=str(p0_deck), ai_deck_id=str(p1_deck), seed=int(seed), first_player=int(first_player))
    states: list[Any] = [copy.deepcopy(eng.state)]
    meta: list[dict[str, Any]] = [{'step': 0, 'gturn': int(eng.state.global_turn), 'phase': str(eng.state.phase), 'dp': int(eng.state.decision_player), 'action': 'START', 'label': '対戦開始', 'last_log': eng.state.event_log[-1] if eng.state.event_log else '対戦開始'}]
    turn_steps: list[int] = [0]
    last_gt = int(eng.state.global_turn)
    applied_actions: list[str] = []
    for idx, act_key in enumerate(actions, start=1):
        if eng.state.phase == 'GAME_OVER':
            break
        dp_before = int(eng.state.decision_player)
        phase_before = str(eng.state.phase)
        label = str(act_key)
        try:
            for a in eng.get_legal_actions():
                if str(a.get('action')) == str(act_key):
                    label = str(a.get('label') or act_key)
                    break
        except Exception:
            pass
        log_len_before = len(eng.state.event_log)
        try:
            eng.step(str(act_key))
        except Exception as exc:
            return json.dumps({'error': f'リプレイ再生エラー (step {idx}, action={act_key}): {exc}'}, ensure_ascii=False)
        applied_actions.append(str(act_key))
        states.append(copy.deepcopy(eng.state))
        new_logs = eng.state.event_log[log_len_before:]
        last_log = new_logs[-1] if new_logs else label
        gt_now = int(eng.state.global_turn)
        if gt_now != last_gt:
            turn_steps.append(idx)
            last_gt = gt_now
        meta.append({'step': idx, 'gturn': gt_now, 'phase': phase_before, 'dp': dp_before, 'action': str(act_key), 'label': label, 'last_log': last_log})
    _REPLAY_STATES = states
    _REPLAY_META = meta
    _REPLAY_TURN_STEPS = turn_steps
    _ENGINE = eng
    _ENGINE.state = copy.deepcopy(_REPLAY_STATES[0])
    _HISTORY = []
    _ACTION_HISTORY = []
    st_dict = json.loads(get_hotseat_state_json(reveal_shields=bool(reveal_shields)))
    return json.dumps({'state': st_dict, 'current_step': 0, 'total_steps': len(_REPLAY_STATES) - 1, 'meta': _REPLAY_META, 'turn_steps': _REPLAY_TURN_STEPS}, ensure_ascii=False)

def seek_replay_json(step_idx: int, reveal_shields: bool=True) -> str:
    global _ENGINE, _HISTORY, _ACTION_HISTORY
    if _ENGINE is None or not _REPLAY_STATES:
        return json.dumps({'error': 'リプレイが読み込まれていません'}, ensure_ascii=False)
    idx = max(0, min(int(step_idx), len(_REPLAY_STATES) - 1))
    _ENGINE.state = copy.deepcopy(_REPLAY_STATES[idx])
    _HISTORY = []
    _ACTION_HISTORY = [m['action'] for m in _REPLAY_META[1:idx + 1]]
    st_dict = json.loads(get_hotseat_state_json(reveal_shields=bool(reveal_shields)))
    return json.dumps({'state': st_dict, 'current_step': idx, 'total_steps': len(_REPLAY_STATES) - 1, 'step_meta': _REPLAY_META[idx]}, ensure_ascii=False)
