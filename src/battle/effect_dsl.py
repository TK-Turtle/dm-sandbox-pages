from __future__ import annotations
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from src.engine.models import CIV_CODE_MAP, CardDef, CardType, Civ
DEFAULT_2BLOCK_CARDS_PATH = Path('data/cards_2block.json')
_PAREN_RE = re.compile('\\([^()]*\\)')
_DDD_CODE_RE = re.compile('D・D・D\\s*\\[([a-zA-Z]+)(\\d+)\\]')
_DDD_JP_RE = re.compile('D・D・D\\s*\\[([^\\]]*)\\((\\d+)\\)\\]')
_DDD_ALT_GRAVE_RE = re.compile('D・D・D\\s*[:：]\\s*自分の墓地にあるカードを(\\d+)枚')
_DDD_ALT_DISCARD_RE = re.compile('D・D・D\\s*[:：]\\s*(?:([^。]*?)のカード(\\d+)枚を自分の手札から捨て)')
_DDD_GRANT_MANA_CIVS_RE = re.compile('自分のマナゾーンに([^。]+?)の各文明があれば、このカードに「D・D・D')
_DDD_FROM_GRAVE_RE = re.compile('「D・D・D」を墓地から使ってもよい')
_DDD_FROM_MANA_RE = re.compile('「D・D・D」をマナゾーンから使ってもよい')
_REPLACEMENT_CLAUSE_RE = re.compile('(?:時|場合|なら)、かわりに')
_SHIELD_TRIGGER_LINE_RE = re.compile('(?:^|[■\\n])\\s*(?:スーパー・)?S・トリガー(?:\\s|$|\\(|・)')
_SUPER_ST_LINE_RE = re.compile('(?:^|[■\\n])\\s*スーパー・S・トリガー')
_GUARD_STRIKE_LINE_RE = re.compile('(?:^|[■\\n\\s}])G・ストライク(?:\\s|$|\\()')
_NINJA_URA_RE = re.compile('ウラ・ニンジャ・ストライク\\s*(\\d+)\\s*\\(([^)]+)\\)')
_NINJA_STD_RE = re.compile('(?:^|[■\\n\\s])ニンジャ・ストライク\\s*(\\d+)')
_REV_CHANGE_RE = re.compile('革命チェンジ\\s*[:：]\\s*([^\\n■(]+)')
_OPP_EOT_FREE_CAST_RE = re.compile('相手のターンの終わりに、そのターン、クリーチャーが(\\d+)体以上出ていれば、この呪文をコストを支払わずに唱えてもよい')
_RE_OPTIONAL = re.compile('(?<!同じものを選ん)(?:してもよい|てもよい|でもよい)(?:。|$)')
_RE_NON_ACTION_OPTIONAL = re.compile('(?:進化|かわりに|支払って|入れ替えてもよい)')
_RE_UP_TO = re.compile('(?:\\d+(?:枚|体|つ|回)まで(?!しか)|最大\\d+(?:枚|体|つ|回)|好きな(?:数|枚数))')
_RE_REQ_PREV_SUCCESS = re.compile('(?:^(?:そうしたら|そうして)|(?:^|、)こうして)')
_RE_REQ_PREV_FAIL = re.compile('^そうしなければ')
_RE_MODE_HEADER = re.compile('(?:次の中から(\\d+)回選ぶ|次のうちいずれか(\\d+)つを選ぶ)')
_RE_MODE_REPEAT = re.compile('同じものを選んでもよい')
_JP_CIV_MAP: dict[str, Civ] = {'光': Civ.LIGHT, '水': Civ.WATER, '闇': Civ.DARKNESS, '火': Civ.FIRE, '自然': Civ.NATURE}
_DRAW_RE = re.compile('(?:カードを(\\d+)枚(?:まで)?引|(\\d+)枚(?:まで)?引|手札が(\\d+)枚になるように.*引)')
_MANA_BOOST_RE = re.compile('山札の上から(\\d+)枚(?:を)?([^。]*?)マナゾーンに置')
_MILL_RE = re.compile('山札の上から(\\d+)枚(?:を)?(?:[^。]*?)墓地に置')
_ADD_SHIELD_RE = re.compile('(?:山札の上から(\\d+)枚(?:を)?[^。]*?シールド(?:化|ゾーンに置|[^。]*?下に置|[^。]*?上に[^。]*?置)|シールド・プラス)')
_DISCARD_OPP_RE = re.compile('(?:相手の手札を(\\d+)枚([^。]*?)捨てさせ|相手の手札をすべて捨てさせ|相手は(?:自身の)?手札を(\\d+)枚(?:選び、)?捨てる|各プレイヤーは(?:自身の|自分の)?手札を(\\d+)枚捨てる)')
_DISCARD_SELF_RE = re.compile('自分の手札を(\\d+)枚(?:まで)?(?:選び、)?捨て')
_LOOK_TOP_RE = re.compile('山札の上から(\\d+)枚(?:を)?(?:見|表向きに)(.*)')
_PICK_N_RE = re.compile('(\\d+)(?:枚|体|つ)(?:まで)?(?:を)?手札に加え')
_RECOVER_GRAVE_RE = re.compile('墓地から([^。]*?)(?:(\\d+)(?:枚|体|つ))?([^。]*?)手札に(?:戻|加え)')
_RECOVER_MANA_RE = re.compile('マナゾーンから([^。]*?)(?:(\\d+)(?:枚|体|つ))?([^。]*?)手札に(?:戻|加え)')
_DESTROY_OPP_RE = re.compile('(?:相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)破壊|相手は自身の(?:クリーチャー|エレメント)を(\\d+)(?:体|つ)選び、破壊|パワー(\\d+)以下の相手のクリーチャーを(?:すべて|(\\d+)体)破壊|コスト(\\d+)以下の相手の(?:クリーチャー|エレメント)を(?:すべて|(\\d+)(?:体|つ))破壊)')
_BOUNCE_OPP_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)手札に戻')
_SEND_OPP_MANA_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)マナゾーンに置')
_SHIELDIZE_OPP_RE = re.compile('(?:相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)シールド(?:化|ゾーンに置)|クリーチャーを(\\d+)体選び、シールド化)')
_POWER_MINUS_RE = re.compile('パワーを[-−ー](\\d+)する|パワーを0にする')
_FREEZE_OPP_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)攻撃もブロックもできない')
_TAP_OPP_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)タップ')
_POWER_PLUS_ALL_RE = re.compile('自分のクリーチャーすべてのパワーを[+＋](\\d+)')
_POWER_PLUS_ONE_RE = re.compile('(?:自分の)?クリーチャー(?:を)?[１1]体(?:選び|選ぶ|のパワーを)[^。]*?パワーを[+＋](\\d+)')
_UNTAP_MANA_RE = re.compile('自分のマナゾーンにあるカードを(\\d+)枚(?:まで)?アンタップ')
_BREAK_SELF_SHIELD_RE = re.compile('自分のシールドを[１1]つブレイク')
_BREAK_OPP_SHIELD_RE = re.compile('相手は自身のシールドを[１1]つ選び[^。]*?ブレイク')
_BATTLE_PAIR_RE = re.compile('自分と相手のクリーチャーを[１1]体ずつ選び[^。]*?バトルさせる')
_POWERED_BREAKER_LINE_RE = re.compile('(?:^|[■・●\\n])\\s*パワード・ブレイカー')
_HYPER_BLOCK_RE = re.compile('(?:^|\\n)\\s*\\[[^\\]]+\\]\\s*\\n[\\s\\S]*')
_UNTAP_SELF_RE = re.compile('(?:このクリーチャーをアンタップ|自分のクリーチャーを(?:すべて|\\d+体)アンタップ)')
_GRANT_SA_RE = re.compile('(?:「スピードアタッカー」を与え|スピードアタッカー.*を与え)')
_PLAY_FREE_RE = re.compile('(?:コスト(\\d+)以下の[^。]*?(?:手札|墓地)から(?:[^。]*?)(?:出す|召喚|唱え|実行)|(?:手札|墓地)から(?:[^。]*?)コストを支払わずに(?:召喚|唱え|実行|出す)|コストを支払わずに(?:召喚|唱え|実行|出す))')
_MAX_POWER_RE = re.compile('パワー(\\d+)以下')
_MAX_COST_RE = re.compile('コスト(\\d+)以下')
_COUNT_ENTITY_RE = re.compile('(\\d+)(?:体|つ|枚)')

@dataclass(frozen=True)
class EffectAction:
    trigger: str
    op: str
    count: int = 1
    tapped: bool = False
    random_discard: bool = True
    look_n: int = 0
    pick_n: int = 1
    filter_kind: str = 'ANY'
    max_power: int | None = None
    max_cost: int | None = None
    amount: int = 0
    zero_kill: bool = True
    source: str = 'HAND'
    optional: bool = False
    up_to: bool = False
    require_prev_success: bool = False
    require_prev_fail: bool = False
    is_final_revolution: bool = False

@dataclass(frozen=True)
class CardEffectSpec:
    name: str
    card_type: str
    blocker: bool = False
    speed_attacker: bool = False
    mach_fighter: bool = False
    slayer: bool = False
    shield_trigger: bool = False
    super_shield_trigger: bool = False
    guard_strike: bool = False
    just_diver: bool = False
    neo_evolution: bool = False
    g_neo: bool = False
    star_evolution: bool = False
    cant_attack_players: bool = False
    untap_end_of_turn: bool = False
    ignore_cannot_attack: bool = False
    breakers: int = 1
    powered_breaker: bool = False
    world_breaker: bool = False
    hyper_mode: bool = False
    ddd_cost: int | None = None
    ddd_civs: Civ = Civ.NONE
    ddd_alt_cost: str | None = None
    ddd_requires_mana_civs: Civ = Civ.NONE
    ddd_cost_reduce_by_attacker_cost: bool = False
    ddd_from_grave: bool = False
    ddd_from_mana: bool = False
    ninja_strike_mana: int | None = None
    ninja_strike_civ: Civ = Civ.NONE
    has_rev_change: bool = False
    rev_change_civs: Civ = Civ.NONE
    rev_change_min_power: int | None = None
    final_revolution: bool = False
    opp_turn_end_free_cast_min_creatures: int | None = None
    mode_count: int = 0
    mode_allow_repeat: bool = False
    modes: tuple[tuple[str, tuple[EffectAction, ...]], ...] = ()
    actions: tuple[EffectAction, ...] = ()
    escape: bool = False
    grant_escape_others: bool = False
    guardman: bool = False
    super_guardman: bool = False
    s_max_evolution: bool = False
    z_rush: bool = False
    turbo_rush: bool = False
    ex_life: bool = False
    abyss_rush: bool = False
    extreme_final_revolution: bool = False
    opp_max_creatures_per_turn: int | None = None
    opp_max_spells_per_turn: int | None = None
    opp_cant_win: bool = False
    lose_replacement: bool = False
    cross_gear_grant_sa: bool = False
    cross_gear_free_cross_on_etb: bool = False
    cross_gear_recross_on_attack: bool = False
    is_twinpact: bool = False
    spell_side_name: str = ''
    spell_side_cost: int | None = None
    spell_side_civs: Civ = Civ.NONE
    spell_side_text: str = ''
    hyper_power: int | None = None
    hyper_breakers: int = 0
    hyper_text: str = ''
    hyper_actions: tuple[EffectAction, ...] = ()
    ssx_actions: tuple[EffectAction, ...] = ()
    ssx_blocker: bool = False
    ssx_slayer: bool = False
    ssx_speed_attacker: bool = False
    ssx_neo_cost_minus_1: bool = False
    ssx_cost_protection: bool = False

    def effect_tags(self) -> list[str]:
        tags: list[str] = []
        if self.blocker:
            tags.append('KW:BLOCKER')
        if self.speed_attacker:
            tags.append('KW:SPEED_ATTACKER')
        if self.mach_fighter:
            tags.append('KW:MACH_FIGHTER')
        if self.slayer:
            tags.append('KW:SLAYER')
        if self.shield_trigger:
            tags.append('KW:SHIELD_TRIGGER')
        if self.guard_strike:
            tags.append('KW:GUARD_STRIKE')
        if self.just_diver:
            tags.append('KW:JUST_DIVER')
        if self.neo_evolution:
            tags.append('KW:NEO_EVOLUTION')
        if self.g_neo:
            tags.append('KW:G_NEO')
        if self.star_evolution:
            tags.append('KW:STAR_EVOLUTION')
        if self.cant_attack_players:
            tags.append('KW:CANT_ATTACK_PLAYERS')
        if self.untap_end_of_turn:
            tags.append('KW:UNTAP_END_OF_TURN')
        if self.world_breaker:
            tags.append('KW:WORLD_BREAKER')
        if self.powered_breaker:
            tags.append('KW:POWERED_BREAKER')
        if self.breakers >= 2:
            tags.append(f'KW:BREAKERS_{self.breakers}')
        if self.hyper_mode:
            tags.append('KW:HYPER_MODE')
        if self.ddd_cost is not None or self.ddd_alt_cost is not None:
            tags.append('KW:DDD')
        if self.ninja_strike_mana is not None:
            tags.append('KW:NINJA_STRIKE')
        if self.has_rev_change:
            tags.append('KW:REV_CHANGE')
        if self.opp_turn_end_free_cast_min_creatures is not None:
            tags.append('KW:OPP_EOT_FREE_CAST')
        if self.mode_count > 0:
            tags.append('KW:MODE_SELECT')
        seen_actions: set[str] = set()
        for act in self.actions:
            tag = f'EFF:{act.trigger}:{act.op}'
            if tag not in seen_actions:
                seen_actions.add(tag)
                tags.append(tag)
        return tags

    def has_parsed_ability(self) -> bool:
        return bool(self.effect_tags())

def _normalize(text: str) -> str:
    return unicodedata.normalize('NFKC', text or '')

def _strip_parens(text: str) -> str:
    prev = text
    for _ in range(3):
        nxt = _PAREN_RE.sub('', prev)
        if nxt == prev:
            break
        prev = nxt
    return prev

def _parse_ddd_civ_code(code_str: str) -> Civ:
    result = Civ.NONE
    for ch in code_str.upper():
        if ch in CIV_CODE_MAP:
            result |= CIV_CODE_MAP[ch]
    return result

def _parse_jp_civs(text: str) -> Civ:
    result = Civ.NONE
    for jp, civ in _JP_CIV_MAP.items():
        if jp in text:
            result |= civ
    return result

def _infer_filter_kind(segment: str) -> str:
    if 'S・トリガー' in segment:
        return 'ST_CARD'
    if 'タマシード' in segment and 'クリーチャー' not in segment and ('呪文' not in segment):
        return 'TAMASEED'
    if '呪文' in segment and 'クリーチャー' not in segment:
        return 'SPELL'
    if 'クリーチャー' in segment and 'クリーチャーではない' not in segment and ('呪文' not in segment):
        return 'CREATURE'
    return 'ANY'

def _extract_count(segment: str, default: int=1, cap: int=6) -> int:
    if 'すべて' in segment:
        return min(cap, 5)
    m = _COUNT_ENTITY_RE.search(segment)
    if m:
        return max(1, min(cap, int(m.group(1))))
    return default

def _extract_max_power(segment: str) -> int | None:
    m = _MAX_POWER_RE.search(segment)
    return int(m.group(1)) if m else None

def _extract_max_cost(segment: str) -> int | None:
    m = _MAX_COST_RE.search(segment)
    return int(m.group(1)) if m else None

def _split_clauses(norm_text: str) -> list[str]:
    if '■' in norm_text:
        parts = [p.strip() for p in norm_text.split('■') if p.strip()]
        return parts
    return [line.strip() for line in norm_text.splitlines() if line.strip()]

def _split_sentences(clause_clean: str) -> list[str]:
    raw_parts = re.split('(?<=。)|\\n+', clause_clean)
    return [p.strip() for p in raw_parts if p.strip()]

def _detect_triggers(clause_clean: str, card_type: str) -> list[str]:
    if card_type == 'SPELL':
        if _OPP_EOT_FREE_CAST_RE.search(clause_clean):
            return []
        return ['SPELL_RESOLVE']
    first_sentence = clause_clean.split('。', 1)[0]
    if _REPLACEMENT_CLAUSE_RE.search(first_sentence):
        return []
    triggers: list[str] = []
    is_opp_subject = bool(re.search('相手の(?:クリーチャー|エレメント|カード)が(?:出た時|攻撃する時|攻撃した時|攻撃またはブロックした時|ブロックした時|破壊された時)', first_sentence))
    if is_opp_subject:
        if re.search('相手の(?:クリーチャー|エレメント|カード)が(?:攻撃する時|攻撃した時|攻撃またはブロックした時)', first_sentence):
            triggers.append('ON_OPP_ATTACK')
        if re.search('相手の(?:クリーチャー|エレメント|カード)が(?:攻撃またはブロックした時|ブロックした時)', first_sentence):
            triggers.append('ON_OPP_BLOCK')
        return triggers
    if '出た時' in clause_clean or '超魂レイド' in clause_clean or 'シールド・プラス' in clause_clean:
        triggers.append('ON_PLAY')
    if '攻撃の終わりに' in clause_clean:
        triggers.append('ON_ATTACK_END')
    elif '攻撃する時' in clause_clean or 'アタックする時' in clause_clean or '攻撃した時' in clause_clean or ('攻撃またはブロックした時' in clause_clean):
        triggers.append('ON_ATTACK')
    if 'ブロックした時' in clause_clean or 'ブロックする時' in clause_clean:
        triggers.append('ON_BLOCK')
    if re.search('(?<!アン)タップした時', first_sentence):
        triggers.append('ON_TAP')
    if 'アンタップした時' in first_sentence:
        triggers.append('ON_UNTAP')
    if 'シールドをブレイクした時' in first_sentence:
        triggers.append('ON_BREAK')
    if '破壊された時' in clause_clean or 'バトルゾーンを離れた時' in clause_clean or re.search('この(?:クリーチャー|タマシード|エレメント)が離れた時', clause_clean):
        triggers.append('ON_DESTROY')
    if '自分のターンのはじめに' in clause_clean and '次の' not in clause_clean:
        triggers.append('ON_TURN_START')
    if '各ターンの終わりに' in clause_clean and 'このターンの終わりに' not in clause_clean:
        triggers.append('ON_TURN_END')
        triggers.append('ON_OPP_TURN_END')
    elif '相手のターンの終わりに' in clause_clean and 'このターンの終わりに' not in clause_clean:
        triggers.append('ON_OPP_TURN_END')
    elif '自分のターンの終わりに' in clause_clean and 'このターンの終わりに' not in clause_clean:
        triggers.append('ON_TURN_END')
    return triggers

def _parse_actions_from_sentence(sentence: str, triggers: list[str], *, optional: bool, up_to: bool, require_prev_success: bool, require_prev_fail: bool, is_final_revolution: bool=False) -> list[EffectAction]:
    found: list[EffectAction] = []
    flags = {'optional': optional, 'up_to': up_to, 'require_prev_success': require_prev_success, 'require_prev_fail': require_prev_fail, 'is_final_revolution': is_final_revolution}
    m_look = _LOOK_TOP_RE.search(sentence)
    if m_look and ('手札に加え' in m_look.group(2) or '手札に戻' in m_look.group(2)):
        look_n = max(1, min(10, int(m_look.group(1))))
        tail = m_look.group(2)
        m_pick = _PICK_N_RE.search(tail)
        pick_n = max(1, min(look_n, int(m_pick.group(1)))) if m_pick else 1
        fkind = _infer_filter_kind(tail)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_ADD_HAND', count=pick_n, look_n=look_n, pick_n=pick_n, filter_kind=fkind, **flags))
        return found
    m_draw = _DRAW_RE.search(sentence)
    if m_draw:
        raw_n = m_draw.group(1) or m_draw.group(2) or m_draw.group(3)
        cnt = max(1, min(5, int(raw_n))) if raw_n else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DRAW', count=cnt, **flags))
    m_dself = _DISCARD_SELF_RE.search(sentence)
    if m_dself and '相手' not in m_dself.group(0):
        cnt = max(1, min(5, int(m_dself.group(1))))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DISCARD_SELF', count=cnt, **flags))
    m_mana = _MANA_BOOST_RE.search(sentence)
    if m_mana:
        cnt = max(1, min(5, int(m_mana.group(1))))
        tapped = 'タップして' in m_mana.group(2)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='MANA_BOOST', count=cnt, tapped=tapped, **flags))
    m_mill = _MILL_RE.search(sentence)
    if m_mill:
        cnt = max(1, min(10, int(m_mill.group(1))))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='MILL', count=cnt, **flags))
    m_sh = _ADD_SHIELD_RE.search(sentence)
    if m_sh:
        cnt = max(1, min(5, int(m_sh.group(1)))) if m_sh.group(1) else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ADD_SHIELD', count=cnt, **flags))
    m_disc = _DISCARD_OPP_RE.search(sentence)
    if m_disc:
        if 'すべて捨てさせ' in m_disc.group(0):
            cnt = 5
            rand_disc = True
        else:
            raw_n = m_disc.group(1) or m_disc.group(3) or m_disc.group(4)
            cnt = max(1, min(5, int(raw_n))) if raw_n else 1
            rand_disc = '見ないで' in (m_disc.group(2) or '') or m_disc.group(1) is not None
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DISCARD_OPP', count=cnt, random_discard=rand_disc, **flags))
    m_rg = _RECOVER_GRAVE_RE.search(sentence)
    if m_rg:
        seg = m_rg.group(0)
        cnt = int(m_rg.group(2)) if m_rg.group(2) else _extract_count(seg, default=1, cap=3)
        fkind = _infer_filter_kind(seg)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='RECOVER_GRAVE_TO_HAND', count=max(1, min(3, cnt)), filter_kind=fkind, **flags))
    m_rm = _RECOVER_MANA_RE.search(sentence)
    if m_rm:
        seg = m_rm.group(0)
        cnt = int(m_rm.group(2)) if m_rm.group(2) else _extract_count(seg, default=1, cap=3)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='RECOVER_MANA_TO_HAND', count=max(1, min(3, cnt)), **flags))
    m_des = _DESTROY_OPP_RE.search(sentence)
    if m_des and 'バトル中破壊されない' not in sentence:
        seg = m_des.group(0)
        max_p = _extract_max_power(seg) or _extract_max_power(sentence)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DESTROY_OPP', count=cnt, max_power=max_p, max_cost=max_c, **flags))
    m_bnc = _BOUNCE_OPP_RE.search(sentence)
    if m_bnc:
        seg = m_bnc.group(0)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BOUNCE_OPP', count=cnt, max_cost=max_c, **flags))
    m_sm = _SEND_OPP_MANA_RE.search(sentence)
    if m_sm:
        seg = m_sm.group(0)
        cnt = _extract_count(seg, default=1, cap=3)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_OPP_TO_MANA', count=cnt, **flags))
    m_shz = _SHIELDIZE_OPP_RE.search(sentence)
    if m_shz:
        seg = m_shz.group(0)
        cnt = _extract_count(seg, default=1, cap=3)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SHIELDIZE_OPP', count=cnt, **flags))
    m_pm = _POWER_MINUS_RE.search(sentence)
    if m_pm:
        amount = int(m_pm.group(1)) if m_pm.group(1) else 999999
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_OPP', count=1, amount=amount, zero_kill=True, **flags))
    m_tap = _TAP_OPP_RE.search(sentence)
    if m_tap:
        seg = m_tap.group(0)
        cnt = _extract_count(seg, default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='TAP_OPP', count=cnt, **flags))
    if _UNTAP_SELF_RE.search(sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_SELF', count=1, **flags))
    if _GRANT_SA_RE.search(sentence) and 'そのクリーチャーに' not in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_SA_ALL', count=1, **flags))
    m_play = _PLAY_FREE_RE.search(sentence)
    if m_play:
        max_c = int(m_play.group(1)) if m_play.group(1) else _extract_max_cost(sentence)
        fkind = _infer_filter_kind(sentence)
        if '手札または墓地' in sentence or '墓地または手札' in sentence:
            src = 'HAND_OR_GRAVE'
        elif '墓地から' in sentence:
            src = 'GRAVE'
        else:
            src = 'HAND'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=1, max_cost=max_c, filter_kind=fkind, source=src, **flags))
    m_frz = _FREEZE_OPP_RE.search(sentence)
    if m_frz:
        cnt = _extract_count(m_frz.group(0), default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='FREEZE_OPP', count=cnt, **flags))
    m_ppa = _POWER_PLUS_ALL_RE.search(sentence)
    if m_ppa:
        amt = int(m_ppa.group(1))
        grant_tag = 'T_BREAKER' if 'T・ブレイカー' in sentence else 'POWERED_BREAKER' if 'パワード・ブレイカー' in sentence else 'NONE'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_PLUS_SELF_ALL', count=1, amount=amt, filter_kind=grant_tag, **flags))
    m_ppo = _POWER_PLUS_ONE_RE.search(sentence)
    if m_ppo and '自分と相手' not in sentence:
        amt = int(m_ppo.group(1))
        grant_tag = 'POWERED_BREAKER' if 'パワード・ブレイカー' in sentence else 'NONE'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_PLUS_SELF_ONE', count=1, amount=amt, filter_kind=grant_tag, **flags))
    m_um = _UNTAP_MANA_RE.search(sentence)
    if m_um:
        cnt = max(1, min(10, int(m_um.group(1))))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_MANA_N', count=cnt, **flags))
    if _BREAK_SELF_SHIELD_RE.search(sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_SELF_SHIELD', count=1, **flags))
    if _BREAK_OPP_SHIELD_RE.search(sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=1, **flags))
    if _BATTLE_PAIR_RE.search(sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, **flags))
    if '深淵送り' in sentence:
        cnt = 5 if 'すべて' in sentence else _extract_count(sentence, default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_TO_ABYSS', count=cnt, **flags))
    m_seal_opp = re.search('相手のクリーチャーを[^。]*?選び、相手はそれに封印を(\\d+)つ付け', sentence)
    if m_seal_opp:
        cnt = max(1, min(6, int(m_seal_opp.group(1))))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ADD_SEAL_OPP', count=cnt, **flags))
    else:
        m_seal_self = re.search('(?:このクリーチャー|自分のクリーチャー\\d*体)に封印を(\\d+)つ付け', sentence)
        if m_seal_self:
            cnt = max(1, min(6, int(m_seal_self.group(1))))
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='ADD_SEAL_SELF', count=cnt, **flags))
    return found

def _parse_actions_from_clause(clause_clean: str, triggers: list[str]) -> list[EffectAction]:
    if not triggers:
        return []
    found: list[EffectAction] = []
    clause_is_fr = 'ファイナル革命' in clause_clean
    look_consumed = False
    m_look = _LOOK_TOP_RE.search(clause_clean)
    if m_look and ('手札に加え' in m_look.group(2) or '手札に戻' in m_look.group(2)):
        look_n = max(1, min(10, int(m_look.group(1))))
        tail = m_look.group(2)
        m_pick = _PICK_N_RE.search(tail)
        pick_n = max(1, min(look_n, int(m_pick.group(1)))) if m_pick else 1
        fkind = _infer_filter_kind(tail)
        pick_sent = next((s for s in _split_sentences(tail) if '手札に加え' in s or '手札に戻' in s), tail)
        is_opt = bool(_RE_OPTIONAL.search(pick_sent)) and (not bool(_RE_NON_ACTION_OPTIONAL.search(pick_sent)))
        is_up_to = bool(_RE_UP_TO.search(pick_sent))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_ADD_HAND', count=pick_n, look_n=look_n, pick_n=pick_n, filter_kind=fkind, optional=is_opt, up_to=is_up_to, is_final_revolution=clause_is_fr))
        look_consumed = True
    for sentence in _split_sentences(clause_clean):
        if look_consumed and ('山札の上から' in sentence or '手札に加え' in sentence or '山札の下に置' in sentence):
            continue
        is_opt = bool(_RE_OPTIONAL.search(sentence)) and (not bool(_RE_NON_ACTION_OPTIONAL.search(sentence)))
        is_up_to = bool(_RE_UP_TO.search(sentence))
        req_succ = bool(_RE_REQ_PREV_SUCCESS.search(sentence))
        req_fail = bool(_RE_REQ_PREV_FAIL.search(sentence))
        found.extend(_parse_actions_from_sentence(sentence, triggers, optional=is_opt, up_to=is_up_to, require_prev_success=req_succ, require_prev_fail=req_fail, is_final_revolution=clause_is_fr))
    existing_ops = {a.op for a in found}
    if 'FREEZE_OPP' not in existing_ops and '相手のクリーチャー' in clause_clean and ('攻撃もブロックもできない' in clause_clean):
        cnt = _extract_count(clause_clean, default=1, cap=5)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='FREEZE_OPP', count=cnt))
    if 'BREAK_OPP_SHIELD' not in existing_ops and '相手は自身のシールドを' in clause_clean and ('ブレイク' in clause_clean):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=1))
    if 'BATTLE_SELF_AND_OPP' not in existing_ops and '自分と相手のクリーチャーを' in clause_clean and ('バトルさせる' in clause_clean):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1))
    if 'POWER_PLUS_SELF_ONE' not in existing_ops and 'パワーを+' in clause_clean and ('すべてのパワー' not in clause_clean):
        m_p = re.search('パワーを\\+(\\d+)', clause_clean)
        if m_p:
            amt = int(m_p.group(1))
            grant_tag = 'POWERED_BREAKER' if 'パワード・ブレイカー' in clause_clean else 'NONE'
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='POWER_PLUS_SELF_ONE', count=1, amount=amt, filter_kind=grant_tag))
    return found

def _parse_mode_clause(clause_norm: str) -> tuple[int, bool, tuple[tuple[str, tuple[EffectAction, ...]], ...]]:
    m_hdr = _RE_MODE_HEADER.search(clause_norm)
    if not m_hdr:
        return (0, False, ())
    raw_n = m_hdr.group(1) or m_hdr.group(2)
    mode_count = max(1, min(3, int(raw_n))) if raw_n else 1
    allow_repeat = bool(_RE_MODE_REPEAT.search(clause_norm))
    if '▶' not in clause_norm:
        return (0, False, ())
    parts = [p.strip() for p in clause_norm.split('▶')[1:] if p.strip()]
    parsed_modes: list[tuple[str, tuple[EffectAction, ...]]] = []
    for p in parts:
        p_clean = _strip_parens(p)
        acts = tuple(_parse_actions_from_clause(p_clean, ['MODE']))
        label = p.splitlines()[0].strip()
        if len(label) > 60:
            label = label[:57] + '...'
        parsed_modes.append((label, acts))
    if not parsed_modes:
        return (0, False, ())
    return (mode_count, allow_repeat, tuple(parsed_modes))

def compile_card_effect_spec(name: str, card_type: str, text: str, sides: list[dict[str, Any]] | None=None) -> CardEffectSpec:
    norm_main = _normalize(text)
    side_entries: list[tuple[str, str]] = [(card_type, norm_main)]
    if sides:
        for side in sides:
            s_text = _normalize(str(side.get('text', '') or ''))
            s_type = str(side.get('card_type', card_type) or card_type)
            if s_text and s_text != norm_main:
                side_entries.append((s_type, s_text))
    combined_norm = '\n'.join((t for _, t in side_entries))
    combined_clean = _strip_parens(combined_norm)
    base_creature_text = ''
    for s_type, s_norm in side_entries:
        if s_type == 'CREATURE':
            base_creature_text = _strip_parens(_HYPER_BLOCK_RE.sub('', s_norm))
            break
    base_kw_text = re.sub('■超魂X[\\s\\S]*?(?=■|$)', '', base_creature_text)
    sa_without_grant = re.sub('「スピードアタッカー」を与え|スピードアタッカー[^。]*?を与え', '', base_kw_text)
    if card_type == 'CREATURE':
        blocker = bool(re.search('(?:^|[■・●\\n])\\s*ブロッカー', base_kw_text))
        speed_attacker = 'スピードアタッカー' in sa_without_grant
        mach_fighter = 'マッハファイター' in base_kw_text
        slayer = 'スレイヤー' in base_kw_text
    else:
        blocker = False
        speed_attacker = False
        mach_fighter = False
        slayer = False
    shield_trigger = bool(_SHIELD_TRIGGER_LINE_RE.search(combined_clean))
    super_shield_trigger = bool(_SUPER_ST_LINE_RE.search(combined_clean))
    guard_strike = bool(_GUARD_STRIKE_LINE_RE.search(combined_clean))
    just_diver = 'ジャストダイバー' in combined_clean
    g_neo = 'G-NEO進化' in combined_clean
    neo_evolution = g_neo or 'NEO進化' in combined_clean
    star_evolution = bool(re.search('スター進化|レクスターズ進化|S-MAX進化', combined_clean))
    cant_attack_players = bool(re.search('プレイヤーを攻撃できない|このクリーチャーは攻撃できない', combined_clean))
    untap_end_of_turn = bool(re.search('自分のターンの終わりに、このクリーチャーをアンタップ', combined_clean))
    ignore_cannot_attack = bool(re.search('攻撃できない効果を無視して攻撃できる', combined_clean))
    hyper_mode = bool(re.search('ハイパー化|ハイパーモード|Zラッシュ', combined_clean))
    world_breaker = False
    powered_breaker = False
    if card_type == 'CREATURE':
        world_breaker = 'ワールド・ブレイカー' in base_creature_text or 'マスター・G・ブレイカー' in base_creature_text
        powered_breaker = bool(_POWERED_BREAKER_LINE_RE.search(base_creature_text))
        if world_breaker:
            breakers = 5
        elif 'Q・ブレイカー' in base_creature_text:
            breakers = 4
        elif 'T・ブレイカー' in base_creature_text:
            breakers = 3
        elif 'W・ブレイカー' in base_creature_text:
            breakers = 2
        else:
            breakers = 1
    else:
        breakers = 0
    ddd_cost: int | None = None
    ddd_civs: Civ = Civ.NONE
    ddd_alt_cost: str | None = None
    m_ddd_code = _DDD_CODE_RE.search(combined_norm)
    if m_ddd_code:
        ddd_civs = _parse_ddd_civ_code(m_ddd_code.group(1))
        ddd_cost = int(m_ddd_code.group(2))
    else:
        m_ddd_jp = _DDD_JP_RE.search(combined_norm)
        if m_ddd_jp:
            ddd_civs = _parse_jp_civs(m_ddd_jp.group(1))
            ddd_cost = int(m_ddd_jp.group(2))
        elif (m_alt_g := _DDD_ALT_GRAVE_RE.search(combined_norm)):
            ddd_alt_cost = f'GRAVE_{int(m_alt_g.group(1))}'
        elif (m_alt_d := _DDD_ALT_DISCARD_RE.search(combined_norm)):
            civ_hint = _parse_jp_civs(m_alt_d.group(1) or '')
            ddd_civs = civ_hint
            ddd_alt_cost = f'DISCARD_{int(m_alt_d.group(2))}'
    ddd_requires_mana_civs = Civ.NONE
    m_ddd_grant = _DDD_GRANT_MANA_CIVS_RE.search(combined_clean)
    if m_ddd_grant:
        ddd_requires_mana_civs = _parse_jp_civs(m_ddd_grant.group(1))
    ddd_cost_reduce_by_attacker_cost = '攻撃中のクリーチャーのコストの数少なくする' in combined_clean
    ddd_from_grave = bool(_DDD_FROM_GRAVE_RE.search(combined_clean))
    ddd_from_mana = bool(_DDD_FROM_MANA_RE.search(combined_clean))
    ninja_strike_mana: int | None = None
    ninja_strike_civ: Civ = Civ.NONE
    m_ns_ura = _NINJA_URA_RE.search(combined_norm)
    if m_ns_ura:
        ninja_strike_mana = int(m_ns_ura.group(1))
        ninja_strike_civ = _parse_jp_civs(m_ns_ura.group(2))
    else:
        m_ns_std = _NINJA_STD_RE.search(combined_clean)
        if m_ns_std:
            ninja_strike_mana = int(m_ns_std.group(1))
    has_rev_change = False
    rev_change_civs = Civ.NONE
    rev_change_min_power: int | None = None
    m_rc = _REV_CHANGE_RE.search(combined_clean)
    if m_rc:
        has_rev_change = True
        cond = m_rc.group(1)
        rev_change_civs = _parse_jp_civs(cond)
        m_pw = re.search('パワー(\\d+)以上', cond)
        if m_pw:
            rev_change_min_power = int(m_pw.group(1))
    final_revolution = 'ファイナル革命' in combined_clean
    opp_turn_end_free_cast_min_creatures: int | None = None
    m_eot_fc = _OPP_EOT_FREE_CAST_RE.search(combined_clean)
    if m_eot_fc:
        opp_turn_end_free_cast_min_creatures = int(m_eot_fc.group(1))
    is_twinpact = bool(sides and len(sides) >= 2 and (card_type != 'SPELL') and (str(sides[1].get('card_type', '')) == 'SPELL'))
    spell_side_name = ''
    spell_side_cost: int | None = None
    spell_side_civs = Civ.NONE
    spell_side_text = ''
    if is_twinpact and sides:
        s1 = sides[1]
        spell_side_name = str(s1.get('name', '') or '')
        if s1.get('cost') is not None:
            spell_side_cost = int(s1['cost'])
        spell_side_civs = _map_civs(s1.get('civs', []))
        spell_side_text = str(s1.get('text', '') or '')
    hyper_power: int | None = None
    hyper_breakers = 0
    hyper_text = ''
    if hyper_mode and sides and (len(sides) >= 2) and (str(sides[1].get('card_type', '')) == 'CREATURE'):
        s1 = sides[1]
        if s1.get('power') is not None:
            hyper_power = int(s1['power'])
        hyper_text = str(s1.get('text', '') or '')
        h_clean = _strip_parens(_normalize(hyper_text))
        if 'ワールド・ブレイカー' in h_clean or 'マスター・G・ブレイカー' in h_clean:
            hyper_breakers = 5
        elif 'Q・ブレイカー' in h_clean:
            hyper_breakers = 4
        elif 'T・ブレイカー' in h_clean:
            hyper_breakers = 3
        elif 'W・ブレイカー' in h_clean:
            hyper_breakers = 2
        else:
            hyper_breakers = 1
    escape = bool(re.search('(?:^|[■・●\\n])\\s*エスケープ', base_kw_text))
    grant_escape_others = 'に「エスケープ」を与える' in combined_clean
    super_guardman = 'スーパーガードマン' in base_kw_text
    guardman = super_guardman or bool(re.search('(?:^|[■・●\\n])\\s*ガードマン', base_kw_text))
    s_max_evolution = 'S-MAX進化' in combined_clean
    z_rush = 'Zラッシュ' in combined_clean
    turbo_rush = 'ターボラッシュ' in combined_clean
    ex_life = 'EXライフ' in combined_clean
    abyss_rush = 'アビスラッシュ' in combined_clean
    extreme_final_revolution = '究極ファイナル革命' in combined_clean
    opp_max_creatures_per_turn: int | None = None
    m_opp_cr = re.search('相手は各ターン、クリーチャーを(\\d+)体しか出せない', combined_clean)
    if m_opp_cr:
        opp_max_creatures_per_turn = int(m_opp_cr.group(1))
    elif '相手は各ターン、1体しかクリーチャーを出せない' in combined_clean:
        opp_max_creatures_per_turn = 1
    opp_max_spells_per_turn: int | None = None
    m_opp_sp = re.search('相手は各ターン、呪文を(\\d+)回しか唱えられない', combined_clean)
    if m_opp_sp:
        opp_max_spells_per_turn = int(m_opp_sp.group(1))
    elif '相手は各ターン、1回しか呪文を唱えられない' in combined_clean:
        opp_max_spells_per_turn = 1
    opp_cant_win = 'クリーチャーに攻撃される以外でゲームに負けない' in combined_clean or '相手はゲームに勝てない' in combined_clean
    lose_replacement = s_max_evolution or '自分がゲームに負ける時、かわりに' in combined_clean
    cross_gear_grant_sa = card_type == 'CROSS_GEAR' and '「スピードアタッカー」を与え' in combined_clean
    cross_gear_free_cross_on_etb = card_type == 'CROSS_GEAR' and 'コストを支払わずにそのクリーチャーにクロス' in combined_clean
    cross_gear_recross_on_attack = card_type == 'CROSS_GEAR' and '他のクリーチャー１体にコストを支払わずにクロス' in _normalize(text)
    mode_count = 0
    mode_allow_repeat = False
    modes: tuple[tuple[str, tuple[EffectAction, ...]], ...] = ()
    actions: list[EffectAction] = []
    hyper_actions: list[EffectAction] = []
    ssx_actions: list[EffectAction] = []
    ssx_blocker = False
    ssx_slayer = False
    ssx_speed_attacker = False
    ssx_neo_cost_minus_1 = False
    ssx_cost_protection = False
    seen_keys: set[tuple[Any, ...]] = set()
    seen_hyper_keys: set[tuple[Any, ...]] = set()
    seen_ssx_keys: set[tuple[Any, ...]] = set()

    def _collect_into(target_list: list[EffectAction], seen: set[tuple[Any, ...]], act: EffectAction) -> None:
        key = (act.trigger, act.op, act.count, act.look_n, act.max_power, act.max_cost, act.amount, act.optional, act.up_to, act.require_prev_success)
        if key not in seen:
            seen.add(key)
            target_list.append(act)
    in_ssx = False
    for side_idx, (s_type, s_norm) in enumerate(side_entries):
        is_hyper_side = hyper_mode and side_idx >= 1 and (s_type == 'CREATURE')
        in_ssx = False
        scan_norm = _HYPER_BLOCK_RE.sub('', s_norm) if not is_hyper_side and s_type == 'CREATURE' and hyper_mode else s_norm
        for clause in _split_clauses(scan_norm):
            if clause.startswith('超魂X'):
                in_ssx = True
                continue
            if in_ssx:
                c_clean = _strip_parens(clause)
                if 'ブロッカー' in c_clean:
                    ssx_blocker = True
                if 'スレイヤー' in c_clean:
                    ssx_slayer = True
                if 'スピードアタッカー' in c_clean and '与え' not in c_clean:
                    ssx_speed_attacker = True
                if 'コストを1少なく' in c_clean or 'コストを１少なく' in c_clean:
                    ssx_neo_cost_minus_1 = True
                if 'これよりコストが小さい' in c_clean or ('選べない' in c_clean and 'コスト' in c_clean):
                    ssx_cost_protection = True
                trigs = _detect_triggers(c_clean, s_type)
                for act in _parse_actions_from_clause(c_clean, trigs):
                    _collect_into(ssx_actions, seen_ssx_keys, act)
                continue
            if '▶' in clause and _RE_MODE_HEADER.search(clause):
                mc, mr, mp = _parse_mode_clause(clause)
                if mc > 0 and mode_count == 0:
                    mode_count, mode_allow_repeat, modes = (mc, mr, mp)
                continue
            clause_clean = clause if '超魂レイド' in clause else _strip_parens(clause)
            triggers = _detect_triggers(clause_clean, s_type)
            for act in _parse_actions_from_clause(clause_clean, triggers):
                if is_hyper_side:
                    _collect_into(hyper_actions, seen_hyper_keys, act)
                else:
                    _collect_into(actions, seen_keys, act)
    return CardEffectSpec(name=name, card_type=card_type, blocker=blocker, speed_attacker=speed_attacker, mach_fighter=mach_fighter, slayer=slayer, shield_trigger=shield_trigger, super_shield_trigger=super_shield_trigger, guard_strike=guard_strike, just_diver=just_diver, neo_evolution=neo_evolution, g_neo=g_neo, star_evolution=star_evolution, cant_attack_players=cant_attack_players, untap_end_of_turn=untap_end_of_turn, ignore_cannot_attack=ignore_cannot_attack, breakers=breakers, powered_breaker=powered_breaker, world_breaker=world_breaker, hyper_mode=hyper_mode, ddd_cost=ddd_cost, ddd_civs=ddd_civs, ddd_alt_cost=ddd_alt_cost, ddd_requires_mana_civs=ddd_requires_mana_civs, ddd_cost_reduce_by_attacker_cost=ddd_cost_reduce_by_attacker_cost, ddd_from_grave=ddd_from_grave, ddd_from_mana=ddd_from_mana, ninja_strike_mana=ninja_strike_mana, ninja_strike_civ=ninja_strike_civ, has_rev_change=has_rev_change, rev_change_civs=rev_change_civs, rev_change_min_power=rev_change_min_power, final_revolution=final_revolution, opp_turn_end_free_cast_min_creatures=opp_turn_end_free_cast_min_creatures, mode_count=mode_count, mode_allow_repeat=mode_allow_repeat, modes=modes, actions=tuple(actions), escape=escape, grant_escape_others=grant_escape_others, guardman=guardman, super_guardman=super_guardman, s_max_evolution=s_max_evolution, z_rush=z_rush, turbo_rush=turbo_rush, ex_life=ex_life, abyss_rush=abyss_rush, extreme_final_revolution=extreme_final_revolution, opp_max_creatures_per_turn=opp_max_creatures_per_turn, opp_max_spells_per_turn=opp_max_spells_per_turn, opp_cant_win=opp_cant_win, lose_replacement=lose_replacement, cross_gear_grant_sa=cross_gear_grant_sa, cross_gear_free_cross_on_etb=cross_gear_free_cross_on_etb, cross_gear_recross_on_attack=cross_gear_recross_on_attack, is_twinpact=is_twinpact, spell_side_name=spell_side_name, spell_side_cost=spell_side_cost, spell_side_civs=spell_side_civs, spell_side_text=spell_side_text, hyper_power=hyper_power, hyper_breakers=hyper_breakers, hyper_text=hyper_text, hyper_actions=tuple(hyper_actions), ssx_actions=tuple(ssx_actions), ssx_blocker=ssx_blocker, ssx_slayer=ssx_slayer, ssx_speed_attacker=ssx_speed_attacker, ssx_neo_cost_minus_1=ssx_neo_cost_minus_1, ssx_cost_protection=ssx_cost_protection)

def _load_raw_2block_cards(path: Path=DEFAULT_2BLOCK_CARDS_PATH) -> list[dict[str, Any]]:
    with path.open('r', encoding='utf-8') as fh:
        raw = json.load(fh)
    if isinstance(raw, dict):
        return list(raw.get('cards', []))
    return list(raw)

def compile_2block_pool(path: Path=DEFAULT_2BLOCK_CARDS_PATH) -> dict[str, CardEffectSpec]:
    pool: dict[str, CardEffectSpec] = {}
    for entry in _load_raw_2block_cards(path):
        cid = str(entry['card_id'])
        pool[cid] = compile_card_effect_spec(name=str(entry.get('name', cid)), card_type=str(entry.get('card_type', 'CREATURE')), text=str(entry.get('text', '') or ''), sides=entry.get('sides'))
    return pool

def _map_card_type(raw_type: str) -> CardType:
    if raw_type == 'CREATURE':
        return CardType.CREATURE
    if raw_type == 'SPELL':
        return CardType.SPELL
    if raw_type == 'CROSS_GEAR':
        return CardType.CROSS_GEAR
    if raw_type == 'CASTLE':
        return CardType.CASTLE
    if raw_type == 'FIELD':
        return CardType.FIELD
    return CardType.TAMASEED

def _map_civs(raw_civs: list[str] | tuple[str, ...]) -> Civ:
    result = Civ.NONE
    for code in raw_civs:
        if code in CIV_CODE_MAP:
            result |= CIV_CODE_MAP[code]
    return result

def load_2block_card_defs(path: Path=DEFAULT_2BLOCK_CARDS_PATH) -> dict[str, CardDef]:
    defs: dict[str, CardDef] = {}
    for idx, entry in enumerate(_load_raw_2block_cards(path), start=1):
        cid = str(entry['card_id'])
        raw_type = str(entry.get('card_type', 'CREATURE'))
        card_type = _map_card_type(raw_type)
        civs = _map_civs(entry.get('civs', []))
        text = str(entry.get('text', '') or '')
        spec = compile_card_effect_spec(name=str(entry.get('name', cid)), card_type=raw_type, text=text, sides=entry.get('sides'))
        card_type_ja = str(entry.get('card_type_ja', '') or '')
        is_dream = 'ドリーム' in card_type_ja
        has_sinkarize = 'シンカライズ' in text
        is_boost = any((a.op == 'MANA_BOOST' for a in spec.actions))
        defs[cid] = CardDef(card_id=cid, numeric_id=idx, name=str(entry.get('name', cid)), card_type=card_type, civs=civs, cost=int(entry.get('cost', 0) or 0), power=int(entry.get('power') or 0), breakers=spec.breakers, races=tuple(entry.get('races', []) or ()), is_neo=spec.neo_evolution and (not spec.g_neo), is_g_neo=spec.g_neo, is_s_neo_grave='S-NEO進化(墓地)' in _normalize(text), is_dream=is_dream, has_sinkarize=has_sinkarize, has_sa=spec.speed_attacker, has_mf=spec.mach_fighter, is_blocker=spec.blocker, evo_civs=civs if spec.neo_evolution else Civ.NONE, ddd_cost=spec.ddd_cost, ddd_civs=spec.ddd_civs if spec.ddd_cost is not None else Civ.NONE, super_soul_x_ids=tuple((tag for tag, cond in (('ssx_blocker', spec.ssx_blocker), ('ssx_slayer', spec.ssx_slayer), ('ssx_speed_attacker', spec.ssx_speed_attacker), ('ssx_neo_cost_minus_1', spec.ssx_neo_cost_minus_1), ('ssx_cost_protection', spec.ssx_cost_protection)) if cond)), is_boost_card=is_boost, text=text, spell_side_name=spec.spell_side_name, spell_side_cost=spec.spell_side_cost, spell_side_civs=spec.spell_side_civs, spell_side_text=spec.spell_side_text, hyper_power=spec.hyper_power, hyper_text=spec.hyper_text)
    return defs
