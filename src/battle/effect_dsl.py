from __future__ import annotations
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
TargetScope = Literal['OPP', 'SELF', 'ANY']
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
_NIGHT_RUSH_CODE_RE = re.compile('ナイトラッシュ\\s*\\[([a-zA-Z]+)(\\d+)\\]')
_NIGHT_RUSH_RE = re.compile('ナイトラッシュ\\s*\\[([^\\]]*)\\((\\d+)\\)\\]')
_GRANT_GRAVE_ABYSS_NIGHT_RUSH_CODE_RE = re.compile('自分の墓地にあるアビス・クリーチャーすべてに「ナイトラッシュ\\s*\\[([a-zA-Z]+)(\\d+)\\]\\s*」を与え')
_GRANT_GRAVE_ABYSS_NIGHT_RUSH_RE = re.compile('自分の墓地にあるアビス・クリーチャーすべてに「ナイトラッシュ\\s*\\[([^\\]]*)\\((\\d+)\\)\\]\\s*」を与え')
_STAY_BURST_RE = re.compile('(?:^|[■・●\\n])\\s*ステイ・バースト')
_COUNTERATTACK_CODE_RE = re.compile('(?:^|[■・●\\n])\\s*逆転撃\\s*\\[([a-zA-Z]+)(\\d+)\\]')
_COUNTERATTACK_RE = re.compile('(?:^|[■・●\\n])\\s*逆転撃\\s*\\[([^\\]]*)\\((\\d+)\\)\\]')
_SHIELD_TRIGGER_PLUS_RE = re.compile('(?:^|[■\\n])\\s*(?:\\{STP\\}\\s*)?S・トリガー・プラス')
_ON_BREAK_REVIVE_ABYSS_RE = re.compile('シールドをブレイクした時、コスト(\\d+)以下のアビスを1つ、自分の墓地から出してもよい')
_POWER_MINUS_OPP_ALL_RE = re.compile('相手のクリーチャーすべてのパワーを[-−ー](\\d+)する')
_DDD_ALT_TAP_FD_MANA_RE = re.compile('D・D・D\\s*[:：]\\s*自分のマナゾーンにある裏向きのカードを(\\d+)枚タップする')
_NINJA_CHANGE_RE = re.compile('(?:^|[■・●\\n\\s])ニンジャ・チェンジ\\s*(\\d+)')
_CRYSTAL_SOUL_RE = re.compile('水晶ソウル\\s*(\\d+)')
_ETERNAL_K_RE = re.compile('エターナル・[ΚKκk]')
_MEKRAID_RE = re.compile('([ァ-ヶー+＋・]+)・(W・)?メクレイド(\\d+)')
_CIVIL_COUNT_RE = re.compile('シビルカウント\\s*(\\d+)\\s*[:：]\\s*(.+)')
_SELF_MANA_SUMMON_RE = re.compile('自分の墓地にカードが(\\d+)枚以上あれば、このクリーチャーを\\[([^\\]]*)\\((\\d+)\\)\\]支払って自分のマナゾーンから召喚してもよい')
_GRAVE_CREATURE_COND_RE = re.compile('自分の墓地にカードが(\\d+)枚以上なければ、バトルゾーンにあるこのタマシードはクリーチャーとして扱わない')
_POWER_PER_GRAVE_CREATURE_RE = re.compile('このクリーチャーのパワーを、自分の墓地にあるクリーチャー1体につき\\+(\\d+)する')
_OTHER_CREATURES_POWER_PLUS_RE = re.compile('自分の他のクリーチャーすべてのパワーを\\+(\\d+)')
_FLIP_MANA_FD_RE = re.compile('自分のマナゾーンにあるカードを(\\d+)枚(?:まで)?裏向きに')
_MANA_TO_GRAVE_SELF_RE = re.compile('カードを(\\d+)枚、自分のマナゾーンから墓地に置')
_NEXT_CREATURE_DISCOUNT_RE = re.compile('このターン、次に召喚する自分のクリーチャーのコストを(\\d+)少なくする')
_RE_OPTIONAL = re.compile('(?<!同じものを選ん)(?:してもよい|てもよい|でもよい)(?:。|$)')
_RE_NON_ACTION_OPTIONAL = re.compile('(?:^(?:G-NEO|超無限G-NEO|超無限|NEO|スター|S-MAX|墓地|手札|マナ)?進化[：:]|かわりに|支払って(?:召喚|唱え|実行)|入れ替えてもよい)')
_RE_UP_TO = re.compile('(?:\\d+(?:枚|体|つ|回)まで(?!しか)|最大\\d+(?:枚|体|つ|回)|好きな(?:数|枚数))')
_RE_REQ_PREV_SUCCESS = re.compile('(?:^|、)(?:そうしたら|そうして|こうして)')
_RE_REQ_PREV_FAIL = re.compile('(?:^|、)そうしなければ')
_RE_MODE_HEADER = re.compile('(?:次の中から(\\d+)回選ぶ|次のうちいずれか(\\d+)つを選ぶ)')
_RE_MODE_REPEAT = re.compile('同じものを選んでもよい')
_JP_CIV_MAP: dict[str, Civ] = {'光': Civ.LIGHT, '水': Civ.WATER, '闇': Civ.DARKNESS, '火': Civ.FIRE, '自然': Civ.NATURE}
_DRAW_RE = re.compile('(?:カードを(\\d+)枚(?:まで)?引|(\\d+)枚(?:まで)?引|手札が(\\d+)枚になるように.*引)')
_MANA_BOOST_RE = re.compile('山札の上から(\\d+)枚(?:を)?([^。]*?)マナゾーンに置')
_MILL_RE = re.compile('山札の上から(\\d+)枚(?:を)?(?:[^。]*?)墓地に置')
_ADD_SHIELD_RE = re.compile('(?:山札の上から(\\d+)枚(?:を)?[^。]*?シールド(?:化|ゾーンに置|[^。]*?下に置|[^。]*?上に[^。]*?置)|シールド・プラス)')
_DISCARD_OPP_RE = re.compile('(?:相手の手札を(\\d+)枚([^。]*?)捨てさせ|相手の手札をすべて捨てさせ|相手の手札を見て(\\d+)枚(?:まで)?選び、捨てさせ|相手は(?:自身の)?手札を(\\d+)枚(?:選び、)?捨てる|各プレイヤーは(?:自身の|自分の)?手札を(\\d+)枚捨てる)')
_DISCARD_SELF_RE = re.compile('自分の手札を(\\d+)枚(?:まで)?(?:選び、)?捨て')
_LOOK_TOP_RE = re.compile('山札の上から(\\d+)枚(?:を)?(?:見|表向きに)(.*)')
_PICK_N_RE = re.compile('(\\d+)(?:枚|体|つ)(?:まで)?(?:を)?手札に加え')
_RECOVER_GRAVE_RE = re.compile('墓地から([^。]*?)(?:(\\d+)(?:枚|体|つ))?([^。]*?)手札に(?:戻|加え)')
_RECOVER_MANA_RE = re.compile('マナゾーンから([^。]*?)(?:(\\d+)(?:枚|体|つ))?([^。]*?)手札に(?:戻|加え)')
_DESTROY_OPP_RE = re.compile('(?:相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)破壊|相手は自身の(?:クリーチャー|エレメント)を(\\d+)(?:体|つ)選び、破壊|パワー(\\d+)以下の相手のクリーチャーを(?:すべて|(\\d+)体)破壊|コスト(\\d+)以下の相手の(?:クリーチャー|エレメント)を(?:すべて|(\\d+)(?:体|つ))破壊|(?:他の)?エレメントを(\\d+)つ(?:まで)?選び、破壊)')
_BOUNCE_OPP_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)手札に戻')
_SEND_OPP_MANA_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)マナゾーンに置')
_SHIELDIZE_OPP_RE = re.compile('(?:相手の([^。]*?)(?:クリーチャー|エレメント)を([^。]*?)シールド(?:化|ゾーンに置)|(?:クリーチャー|エレメント)を(\\d+)(?:体|つ)(?:まで)?選び、シールド化)')
_POWER_MINUS_RE = re.compile('パワーを[-−ー](\\d+)\\s*する|パワーを0にする')
_FREEZE_OPP_RE = re.compile('相手の([^。]*?)(?:クリーチャー|エレメント)(?:を|は)([^。]*?)攻撃もブロックもできない')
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
    is_ddd_only: bool = False
    untap_lock: str = ''
    race_filter: str = ''
    min_destroyed_this_turn: int = 0
    once_per_turn: bool = False
    keyword: str = ''
    target_opp: bool = False
    evo_only: bool = False
    duration_mode: str = ''
    target_all: bool = False
    element_target: bool = False
    opp_chooses: bool = False
    civ_filter: Civ = Civ.NONE
    non_evo_only: bool = False
    tapped_only: bool = False
    target_scope: TargetScope = 'OPP'
    per_stack_card: bool = False
    bottom_any_order: bool = False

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
    mode_trigger: str = ''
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
    night_rush_cost: int | None = None
    night_rush_civs: Civ = Civ.NONE
    grant_grave_abyss_night_rush_cost: int | None = None
    grant_grave_abyss_night_rush_civs: Civ = Civ.NONE
    stay_burst: bool = False
    counterattack_cost: int | None = None
    counterattack_civs: Civ = Civ.NONE
    shield_trigger_plus: bool = False
    st_plus_actions: tuple[EffectAction, ...] = ()
    battle_send_to_abyss: bool = False
    abyss_leave_discard_2: bool = False
    on_break_revive_abyss_max_cost: int | None = None
    grant_all_creatures_sa: bool = False
    hand_discard_immune: bool = False
    cant_be_attacked: bool = False
    power_bonus_per_empty_hand_player: int = 0
    cost_minus_per_creature: int = 0
    cost_minus_per_distinct_grave_creature_cost: int = 0
    sympathy_grave_and_mana: bool = False
    can_attack_player_on_enter: bool = False
    memotta_copy_from_shield: bool = False
    crystal_soul: int = 0
    eternal_k: int = 0
    opp_low_cost_cant_attack_by_face_down_mana: bool = False
    ninja_change_cost: int | None = None
    power_bonus_per_grave_creature: int = 0
    civil_count_threshold: int = 0
    civil_count_civ: Civ = Civ.NONE
    cc_opp_enters_tapped: bool = False
    cc_opp_tapped_power_minus: int = 0
    cc_opp_tapped_breakers_minus: int = 0
    cc_on_draw_opp_discard: bool = False
    cc_on_shield_leave_break_opp: bool = False
    cc_mill_self_revive: bool = False
    other_creatures_power_plus: int = 0
    other_creatures_powered_breaker: bool = False
    dimension_cell_part: bool = False
    kuon_geldo_attack_bottom_3: bool = False
    leave_or_lose_replace_grave_to_deck_bottom: int = 0
    grave_threshold_creature: int = 0
    self_mana_summon_min_grave: int | None = None
    self_mana_summon_cost: int | None = None
    self_mana_summon_civs: Civ = Civ.NONE
    grant_mana_summon_once_per_turn: bool = False
    leave_or_lose_replace_mana_to_grave: int = 0
    meta_non_hand_opp_to_mana: bool = False
    once_per_turn_shield_to_grave_cost_minus: int = 0
    sacrifice_for_abyss_cost_minus: int = 0
    sasageru: int = 0
    chokon_raid: int = 0
    j_climb: int = 0
    j_big: int = 0
    j_change: int = 0
    joe_cost_minus: int = 0
    smash_burst: bool = False
    recycle: bool = False
    charger: bool = False
    saber_target: str = ''
    shield_saber: bool = False
    sympathy_target: str = ''
    sympathy_double: bool = False
    alt_cast_grave_min: int = 0
    alt_cast_cost: int | None = None
    alt_cast_civs: Civ = Civ.NONE
    kirifudash_cost: int | None = None
    kirifudash_civs: Civ = Civ.NONE
    null_breaker: bool = False
    power_attacker: int = 0
    powered_blocker: int = 0
    battle_power_bonus: int = 0
    cant_attack: bool = False
    unblockable: bool = False
    untargetable: bool = False
    must_attack: bool = False
    must_be_attacked: bool = False
    may_enter_tapped: bool = False
    summon_from_grave: bool = False
    summon_from_mana: bool = False
    neo_cost_minus: int = 0
    power_bonus_per_under_card: int = 0
    static_power_bonus: int = 0
    cost_reduction_amount: int = 0
    cost_reduction_target: str = ''
    leave_replacement_dest: str = ''
    meta_no_non_hand_enter: bool = False
    meta_spell_lock_max_cost: int | None = None
    peek_top_deck: int = 0
    rinne_infinity: bool = False
    space_charge_civs: Civ = Civ.NONE
    mana_arms_threshold: int = 0
    mana_arms_civ: Civ = Civ.NONE
    all_mana_all_civs: bool = False
    ssx_unblockable: bool = False
    ssx_power_bonus: int = 0
    ssx_leave_under_to_grave: bool = False
    fushigiverse_cost: int | None = None
    fushigiverse_civs: Civ = Civ.NONE
    galaxhield_cost: int | None = None
    galaxhield_civs: Civ = Civ.NONE
    vividraw_cost: int | None = None
    vividraw_civs: Civ = Civ.NONE
    buzzrender_cost: int | None = None
    buzzrender_civs: Civ = Civ.NONE
    mugen_climb: int = 0
    majik_bomber: int = 0
    bad_cost_minus: int = 0
    attack_chance_cond: str = ''
    rev_zero_trigger: bool = False
    shield_go: bool = False
    eternal_omega: bool = False
    soul_shift: bool = False
    kizuna: bool = False
    shield_force: bool = False
    conditional_shield_trigger: bool = False
    cast_from_mana: bool = False
    win_all_battles: bool = False
    must_be_chosen: bool = False
    opp_cant_attack_player: bool = False
    summon_from_deck_top: bool = False
    opp_no_creature_on_attack: bool = False
    conditional_leave_immunity: bool = False
    grant_all_creatures_blocker: bool = False
    grant_shield_st: bool = False
    ssx_grant_mana_summon: bool = False
    ssx_grant_grave_summon: bool = False
    ssx_spell_untargetable: bool = False
    ssx_leave_tap_replace: bool = False
    ssx_leave_to_mana_replace: bool = False
    ssx_leave_shield_to_hand: bool = False
    ssx_grant_shield_st: bool = False
    ssx_on_evolve_mach_fighter: bool = False
    ssx_shield_leave_under_to_grave: bool = False
    ssx_counter_non_creature_to_mana: bool = False
    g_zero_cond: str = ''
    alt_summon_cost: int | None = None
    alt_summon_civs: Civ = Civ.NONE
    opp_enters_tapped: bool = False
    opp_mana_enters_tapped: bool = False
    opp_creature_enters_tapped: bool = False
    opp_smaller_creature_enters_tapped: bool = False
    hyper_opp_mana_enters_tapped: bool = False
    hyper_opp_bz_enters_tapped: bool = False
    hyper_self_revive_tapped: bool = False
    enters_tapped: bool = False
    can_attack_untapped: bool = False
    opp_must_attack: bool = False
    indestructible_in_battle: bool = False
    opp_trigger_lock: bool = False
    opp_deck_lock: bool = False
    opp_cost_tax: int = 0
    opp_max_breakers: int | None = None
    opp_turn_power_bonus: int = 0
    shield_burn_on_break: str = ''
    mana_charge_from_grave: bool = False
    grant_tapped_slayer: bool = False
    grant_shield_saber_all: bool = False
    evolve_any_civ: bool = False
    double_mana_value: bool = False
    draw_replacement: str = ''
    discard_replacement_play: bool = False
    opp_choice_steal: bool = False
    battle_redirect_self: bool = False
    summon_restriction: str = ''
    shield_break_redirect: bool = False
    opp_enter_replacement_dest: str = ''
    power_mod_dynamic: str = ''
    ddd_cost_reduction: int = 0
    evo_cost_reduction: int = 0
    total_clauses: int = 0
    unparsed_clauses: tuple[str, ...] = ()

    def parsed_clause_count(self) -> int:
        return max(0, self.total_clauses - len(self.unparsed_clauses))

    def clause_coverage(self) -> float:
        if self.total_clauses <= 0:
            return 1.0
        return self.parsed_clause_count() / self.total_clauses

    def is_fully_parsed(self) -> bool:
        return len(self.unparsed_clauses) == 0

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
        if self.night_rush_cost is not None:
            tags.append('KW:NIGHT_RUSH')
        if self.grant_grave_abyss_night_rush_cost is not None:
            tags.append('KW:GRANT_NIGHT_RUSH')
        if self.stay_burst:
            tags.append('KW:STAY_BURST')
        if self.counterattack_cost is not None:
            tags.append('KW:COUNTERATTACK')
        if self.shield_trigger_plus:
            tags.append('KW:SHIELD_TRIGGER_PLUS')
        if self.battle_send_to_abyss:
            tags.append('KW:BATTLE_SEND_TO_ABYSS')
        if self.abyss_leave_discard_2:
            tags.append('KW:ABYSS_LEAVE_REPLACEMENT')
        if self.on_break_revive_abyss_max_cost is not None:
            tags.append('KW:ON_BREAK_REVIVE_ABYSS')
        if self.grant_all_creatures_sa:
            tags.append('KW:GRANT_ALL_SA')
        if self.hand_discard_immune:
            tags.append('KW:HAND_DISCARD_IMMUNE')
        if self.cant_be_attacked:
            tags.append('KW:CANT_BE_ATTACKED')
        if self.memotta_copy_from_shield:
            tags.append('KW:MEMOTTA_COPY')
        if self.crystal_soul > 0:
            tags.append('KW:CRYSTAL_SOUL')
        if self.eternal_k > 0:
            tags.append('KW:ETERNAL_K')
        if self.opp_low_cost_cant_attack_by_face_down_mana:
            tags.append('KW:FACE_DOWN_MANA_ATTACK_LOCK')
        if self.ninja_change_cost is not None:
            tags.append('KW:NINJA_CHANGE')
        if self.civil_count_threshold > 0:
            tags.append('KW:CIVIL_COUNT')
        if self.dimension_cell_part:
            tags.append('KW:DIMENSION_CELL')
        if self.grave_threshold_creature > 0:
            tags.append('KW:GRAVE_CREATURE_CONDITION')
        if self.self_mana_summon_cost is not None or self.grant_mana_summon_once_per_turn:
            tags.append('KW:MANA_SUMMON')
        if self.leave_or_lose_replace_mana_to_grave > 0 or self.leave_or_lose_replace_grave_to_deck_bottom > 0:
            tags.append('KW:LEAVE_LOSE_REPLACEMENT')
        if self.meta_non_hand_opp_to_mana:
            tags.append('KW:META_NON_HAND_TO_MANA')
        if self.once_per_turn_shield_to_grave_cost_minus > 0:
            tags.append('KW:SHIELD_COST_DISCOUNT')
        if self.sacrifice_for_abyss_cost_minus > 0:
            tags.append('KW:SACRIFICE_ABYSS_DISCOUNT')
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
    is_opp_subject = bool(re.search('相手の(?:クリーチャー|エレメント|カード)が(?:[^。、]*?出た時|攻撃する時|攻撃した時|攻撃またはブロックした時|ブロックした時|破壊された時)', first_sentence))
    if is_opp_subject:
        if re.search('相手の(?:クリーチャー|エレメント|カード)が[^。、]*?出た時', first_sentence):
            if 'コストを支払わずに出た時' in first_sentence:
                triggers.append('ON_OPP_FREE_PLAY')
            elif '召喚以外の方法で出た時' in first_sentence:
                triggers.append('ON_OPP_NON_SUMMON_PLAY')
            elif '手札以外から出た時' in first_sentence:
                triggers.append('ON_OPP_NON_HAND_PLAY')
            elif 'マナゾーンにあるカードの枚数よりコストが大きい' in first_sentence or 'マナゾーンのカードの枚数よりコストが大きい' in first_sentence or 'マナゾーンにあるカードの枚数よりコストが大きい' in clause_clean or ('マナゾーンのカードの枚数よりコストが大きい' in clause_clean):
                triggers.append('ON_OPP_OVER_MANA_PLAY')
            else:
                triggers.append('ON_OPP_PLAY')
        if re.search('相手の(?:クリーチャー|エレメント|カード)が(?:攻撃する時|攻撃した時|攻撃またはブロックした時)', first_sentence):
            triggers.append('ON_OPP_ATTACK')
        if re.search('相手の(?:クリーチャー|エレメント|カード)が(?:攻撃またはブロックした時|ブロックした時)', first_sentence):
            triggers.append('ON_OPP_BLOCK')
        if re.search('相手の(?:クリーチャー|エレメント|カード)が破壊された時', first_sentence):
            triggers.append('ON_OPP_DESTROY')
        return triggers
    if '自分のクリーチャーが出た時' in first_sentence and 'このクロスギア' in first_sentence:
        triggers.append('ON_ALLY_PLAY')
    elif '出た時' in first_sentence or '超魂レイド' in clause_clean or 'シールド・プラス' in clause_clean:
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
    if 'バトルに勝った時' in first_sentence:
        triggers.append('ON_BATTLE_WIN')
    if 'シールドをブレイクした時' in first_sentence or 'シールドがブレイクされた時' in first_sentence:
        triggers.append('ON_BREAK')
    if 'シールドゾーンに置かれた時' in first_sentence:
        triggers.append('ON_SHIELD_ADD')
    if '相手の墓地に置かれた時' in first_sentence or '墓地に置かれた時' in first_sentence:
        triggers.append('ON_GRAVE_PUT')
    if '自分のクリーチャーが破壊された時' in first_sentence or '自分の他のクリーチャーが破壊された時' in first_sentence:
        triggers.append('ON_ALLY_DESTROY')
    if 'このクリーチャーの下を離れた時' in first_sentence or '下を離れた時' in first_sentence:
        triggers.append('ON_UNDER_LEAVE')
    if '呪文を唱えた時' in first_sentence:
        triggers.append('ON_CAST_SPELL')
    if '手札から' in first_sentence and '捨てた時' in first_sentence:
        triggers.append('ON_OPP_DISCARD')
    if 'マナゾーンに置かれた時' in first_sentence or 'マナゾーンに置いた時' in first_sentence:
        triggers.append('ON_MANA_PUT')
    if 'このクリーチャーを選んだ時' in first_sentence or '選ばれた時' in first_sentence:
        triggers.append('ON_TARGETED')
    if '墓地から離れた時' in first_sentence:
        triggers.append('ON_GRAVE_LEAVE')
    if '各ブレイクの前に' in first_sentence:
        triggers.append('ON_BREAK')
    if 'ブロックされた時' in first_sentence:
        triggers.append('ON_BLOCKED')
    if '相手のシールドが離れた時' in first_sentence:
        triggers.append('ON_OPP_SHIELD_LEAVE')
    if 'シールドゾーンを離れた時' in first_sentence or 'このシールドが表向きで離れた時' in first_sentence or 'シールド化したシールドが離れた時' in first_sentence:
        triggers.append('ON_SHIELD_LEAVE')
    if '手札を' in first_sentence and '捨てた時' in first_sentence or '手札から捨て' in first_sentence:
        triggers.append('ON_SELF_DISCARD')
    if '自分がカードを引いた時' in first_sentence:
        triggers.append('ON_DRAW')
    if '山札の上から墓地に置いた時' in first_sentence or '山札から墓地に置いた時' in first_sentence:
        triggers.append('ON_MILL')
    if '他のクリーチャーが離れた時' in first_sentence or '他のエレメントが離れた時' in first_sentence:
        triggers.append('ON_OTHER_LEAVE')
    if 'バトルする時' in first_sentence:
        triggers.append('ON_BATTLE')
    if '進化して出た時' in first_sentence or '進化元になる時' in first_sentence:
        triggers.append('ON_EVOLVE')
    if '各プレイヤーのターンの終わりに' in first_sentence:
        triggers.append('ON_TURN_END')
        triggers.append('ON_OPP_TURN_END')
    if 'カードが破壊された時' in first_sentence:
        triggers.append('ON_ALLY_DESTROY')
    if 'EXライフ' in first_sentence and '離れた時' in first_sentence:
        triggers.append('ON_SHIELD_LEAVE')
    if 'カードを実行した時' in first_sentence or 'タップせずにカードを実行した時' in first_sentence or '相手のクリーチャーがコストを支払わずに出た時' in first_sentence:
        triggers.append('ON_OPP_FREE_PLAY')
    if '相手のクリーチャーが手札以外から出た時' in first_sentence or '相手が手札以外からクリーチャーを出した時' in first_sentence:
        if 'ON_OPP_NON_HAND_PLAY' not in triggers:
            triggers.append('ON_OPP_NON_HAND_PLAY')
    if '召喚以外の方法で' in first_sentence and '出た時' in first_sentence and ('相手' in first_sentence):
        if 'ON_OPP_NON_SUMMON_PLAY' not in triggers:
            triggers.append('ON_OPP_NON_SUMMON_PLAY')
    if ('マナゾーンの枚数よりコストが大きい' in first_sentence or 'マナゾーンにあるカードの枚数よりコストが大きい' in first_sentence) and ('出た時' in first_sentence or '出した時' in first_sentence) and ('相手' in first_sentence):
        if 'ON_OPP_OVER_MANA_PLAY' not in triggers:
            triggers.append('ON_OPP_OVER_MANA_PLAY')
    if '相手が召喚以外の方法でクリーチャーを出した時' in first_sentence:
        if 'ON_OPP_NON_SUMMON_PLAY' not in triggers:
            triggers.append('ON_OPP_NON_SUMMON_PLAY')
    if '相手がコストを支払わずにクリーチャーを出した時' in first_sentence:
        if 'ON_OPP_FREE_PLAY' not in triggers:
            triggers.append('ON_OPP_FREE_PLAY')
    if '自分のシールドゾーンに表向きで置かれた時' in first_sentence:
        triggers.append('ON_SHIELD_ADD')
    if 'このクリーチャーが出る時' in first_sentence and 'ON_PLAY' not in triggers:
        triggers.append('ON_PLAY')
    if 'クリーチャーが自分を攻撃する時' in first_sentence and 'ON_OPP_ATTACK' not in triggers:
        triggers.append('ON_OPP_ATTACK')
    if '自分のシールドが離れた時' in first_sentence:
        triggers.append('ON_SHIELD_LEAVE')
    if 'ON_ALLY_DESTROY' not in triggers and ('破壊された時' in first_sentence or 'バトルゾーンを離れた時' in first_sentence or re.search('この(?:クリーチャー|タマシード|エレメント)が離れた時', first_sentence)):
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

def _parse_actions_from_sentence(sentence: str, triggers: list[str], *, optional: bool, up_to: bool, require_prev_success: bool, require_prev_fail: bool, is_final_revolution: bool=False, is_ddd_only: bool=False, untap_lock: str='') -> list[EffectAction]:
    found: list[EffectAction] = []
    flags = {'optional': optional, 'up_to': up_to, 'require_prev_success': require_prev_success, 'require_prev_fail': require_prev_fail, 'is_final_revolution': is_final_revolution, 'is_ddd_only': is_ddd_only, 'opp_chooses': '相手は自身の' in sentence or '相手は自分の' in sentence, 'per_stack_card': bool(re.search('このクリーチャーに含まれるカード(?:(?:１|1)枚につき|と同じ枚数)', sentence))}
    if '超魂レイド' in sentence:
        m_cr = re.search('上から(\\d+)枚', sentence)
        ln = int(m_cr.group(1)) if m_cr else 3
        for trig in triggers or ['ON_PLAY']:
            found.append(EffectAction(trigger=trig, op='CHOKON_RAID', look_n=ln, optional=True))
        return found
    m_jb = re.search('Jビッグ(\\d+)', sentence)
    if m_jb:
        cnt = int(m_jb.group(1))
        for trig in triggers or ['ON_PLAY']:
            found.append(EffectAction(trigger=trig, op='J_BIG', count=cnt, **flags))
        return found
    if ('このクリーチャーをバトルさせる' in sentence or 'バトルさせる' in sentence) and '自分と相手のクリーチャー' not in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, **flags))
        return found
    m_brk_c = re.search('このクリーチャーは(?:相手の)?シールドを(\\d+)つブレイク', sentence)
    if m_brk_c:
        cnt = int(m_brk_c.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=cnt, **flags))
        return found
    m_s2m = re.search('自分のシールドを(\\d+)つ(?:選び、)?マナゾーンに置', sentence)
    if m_s2m:
        cnt = int(m_s2m.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SHIELD_TO_MANA_SELF', count=cnt, **flags))
        return found
    if 'シールドを' in sentence and '手札に加え' in sentence and ('自分の' in sentence):
        m_s2h = re.search('シールドを(\\d+)つ', sentence)
        cnt = int(m_s2h.group(1)) if m_s2h else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SHIELD_TO_HAND_SELF', count=cnt, **flags))
        if '手札を' in sentence and 'シールド化' in sentence:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='HAND_TO_SHIELD_SELF', count=1, **flags))
        return found
    if '自分の手札を' in sentence and 'シールド化' in sentence:
        m_h2s = re.search('手札を(\\d+)枚', sentence)
        cnt = int(m_h2s.group(1)) if m_h2s else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='HAND_TO_SHIELD_SELF', count=cnt, **flags))
        return found
    if 'このクリーチャーに含まれるカードと同じ枚数のカードを引' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DRAW', count=1, **flags))
        if 'このクリーチャーを破壊する' in sentence:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='DESTROY_SELF', count=1))
        return found
    if '自分のマナゾーンにあるカードをすべてアンタップ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_MANA_N', count=99, **flags))
        return found

    def _infer_target_scope(seg: str, full_sent: str) -> TargetScope:
        if any((k in seg for k in ('相手の', '相手は自身の', '相手は自分の', 'バトルしている相手'))):
            return 'OPP'
        if any((k in seg for k in ('自分のクリーチャーを', '自分のエレメントを', '自身のクリーチャーを', 'このクリーチャーを'))):
            return 'SELF'
        if any((k in full_sent for k in ('相手の', '相手は自身の', '相手は自分の', 'バトルしている相手'))):
            return 'OPP'
        if any((k in full_sent for k in ('自分のクリーチャーを', '自分のエレメントを', '自身のクリーチャーを'))):
            return 'SELF'
        return 'ANY'
    if ('相手の' in sentence or 'エレメントを' in sentence) and ('山札の上か下に置' in sentence or '山札の下に置' in sentence) and ('残りを' not in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        f06 = dict(flags)
        f06['element_target'] = 'エレメント' in sentence
        f06['target_scope'] = _infer_target_scope(sentence, sentence)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DECK_BOTTOM_OPP', count=cnt, max_cost=_extract_max_cost(sentence), **f06))
        return found
    if 'エレメントを' in sentence and 'マナゾーンに置' in sentence and ('相手の' not in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        f07 = dict(flags)
        f07['element_target'] = True
        f07['target_scope'] = _infer_target_scope(sentence, sentence)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_OPP_TO_MANA', count=cnt, max_cost=_extract_max_cost(sentence), **f07))
        return found
    if ('墓地またはマナゾーンから' in sentence or 'マナゾーンから' in sentence) and ('出す' in sentence or '出してもよい' in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        src = 'MANA_OR_GRAVE' if '墓地' in sentence else 'MANA'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=cnt, max_cost=_extract_max_cost(sentence), source=src, **flags))
        return found
    if '次の自分のターンのはじめまで' in sentence and '離れない' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_LEAVE_IMMUNITY_SELF', count=1, **flags))
        return found
    if '自分はゲームに勝つ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='EXTRA_WIN', count=1, **flags))
        return found
    if '自分のターンを追加する' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='EXTRA_TURN', count=1, **flags))
        return found
    if '山札の上から' in sentence and 'マナゾーンに' in sentence and ('残りを墓地に置' in sentence):
        m_ln = re.search('山札の上から(\\d+)枚', sentence)
        ln = int(m_ln.group(1)) if m_ln else 4
        m_pn = re.search('中から(\\d+)枚', sentence)
        pn = int(m_pn.group(1)) if m_pn else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_MANA_AND_MILL', look_n=ln, pick_n=pn, **flags))
        return found
    if 'シールドを' in sentence and '墓地に置' in sentence and ('自分のシールド' not in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BURN_OPP_SHIELD', count=cnt, **flags))
        return found
    if '相手の墓地から' in sentence and '唱え' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='CAST_OPP_GRAVE_SPELL', count=1, max_cost=_extract_max_cost(sentence), **flags))
        return found
    if '下に置' in sentence and 'クリーチャーを' in sentence and ('山札の下に置' not in sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PUT_UNDER_CREATURE', count=1, **flags))
        return found
    if 'パワー・ガチンコ・ジャッジ' in sentence or 'ガチンコ・ジャッジ' in sentence:
        for trig in triggers or ['ON_PLAY']:
            found.append(EffectAction(trigger=trig, op='GACHINKO_JUDGE', count=1, **flags))
        return found
    if '革命0トリガー' in sentence:
        for trig in triggers or ['ON_ATTACK']:
            found.append(EffectAction(trigger=trig, op='REVEAL_TOP_PLAY_OR_BOTTOM', look_n=1, **flags))
        return found
    if 'パワーを' in sentence and '墓地にあるカード1枚につき' in sentence:
        m_pm = re.search('[-−ー](\\d+)', sentence)
        amt = int(m_pm.group(1)) if m_pm else 1000
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_PER_GRAVE', amount=amt, **flags))
        return found
    if 'パワーを2倍' in sentence or 'パワーを２倍' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DOUBLE_POWER_SELF', count=1, **flags))
        return found
    if '自分の手札をすべて捨て' in sentence and '引' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='WHEEL_SELF_PLUS_ONE', count=1, **flags))
        return found
    if 'バトルゾーン、手札、墓地にある自身のカードをすべて山札に加えてシャッフル' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='RESET_PLAYER_TO_DECK', count=1, **flags))
        return found
    if '相手は' in sentence and '呪文を唱えられない' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOCK_OPP_SPELL_TURN', count=1, **flags))
        return found
    if '相手のマナゾーンにあるカードを' in sentence and 'タップ' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='TAP_OPP_MANA', count=cnt, **flags))
        return found
    if 'タップまたはアンタップ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='TAP_OR_UNTAP_CREATURE', count=1, **flags))
        return found
    if '自分の墓地にあるカードをすべて手札に戻' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='RETURN_GRAVE_ALL_TO_HAND', count=99, **flags))
        return found
    if 'このクリーチャーとそのクリーチャーをバトルさせ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, **flags))
        return found
    if '自分の墓地からタップして出' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='REVIVE_SELF_FROM_GRAVE', count=1, **flags))
        return found
    if 'NEOクリーチャー' in sentence and '自分の手札からこの上に置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', source='HAND', count=1, max_cost=_extract_max_cost(sentence), filter_kind='NEO_CREATURE', **flags))
        return found
    if 'コストの合計が' in sentence and 'クリーチャーを' in sentence and ('墓地' in sentence) and ('出す' in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', source='GRAVE', count=cnt, max_cost=_extract_max_cost(sentence), filter_kind='CREATURE', **flags))
        return found
    if '相手の手札を見' in sentence and 'シールド化' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='OPP_HAND_TO_SHIELD', count=cnt, **flags))
        return found
    if 'その中から' in sentence and 'マナゾーンに' in sentence and ('残りを墓地に置' in sentence):
        m_pn = re.search('中から(\\d+)枚', sentence)
        pn = int(m_pn.group(1)) if m_pn else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_MANA_AND_MILL', look_n=4, pick_n=pn, **flags))
        return found
    if ('各プレイヤーは自身のクリーチャーを' in sentence or 'エレメントを' in sentence or 'アンタップしているクリーチャーを' in sentence) and '破壊' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        op_d = 'DESTROY_EACH_PLAYER' if '各プレイヤー' in sentence else 'DESTROY_OPP'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op=op_d, count=cnt, max_cost=_extract_max_cost(sentence), max_power=_extract_max_power(sentence), **flags))
        return found
    if '相手のシールドを' in sentence and 'ブレイク' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=cnt, **flags))
        return found
    if '自分のシールドを' in sentence and 'ブレイク' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_SELF_SHIELD', count=cnt, **flags))
        return found
    if '自分の他のクリーチャーを' in sentence and 'アンタップ' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_ALLY_CREATURE', count=cnt, **flags))
        return found
    if '最初の攻撃の終わりに' in sentence and 'アンタップ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_UNTAP_ON_ATTACK_END', count=1, **flags))
        return found
    if 'バトル中破壊されない' in sentence or '攻撃もブロックもされない' in sentence or 'ゲームに負けない' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_TEMP_PROTECTION', count=1, **flags))
        return found
    if '「ブロッカー」を与え' in sentence or '「マッハファイター」を与え' in sentence or '「スピードアタッカー」を与え' in sentence or ('「スレイヤー」を与え' in sentence) or ('「ジャストダイバー」を与え' in sentence) or ('「S・トリガー」を与え' in sentence) or ('「ササゲール' in sentence) or ('すべてのバトルに勝つ' in sentence) or ('ハイパーモードを解放' in sentence):
        kw = 'BLOCKER'
        if '「マッハファイター」' in sentence:
            kw = 'MACH_FIGHTER'
        elif '「スピードアタッカー」' in sentence:
            kw = 'SPEED_ATTACKER'
        elif '「スレイヤー」' in sentence:
            kw = 'SLAYER'
        elif '「ジャストダイバー」' in sentence:
            kw = 'JUST_DIVER'
        elif 'すべてのバトルに勝つ' in sentence:
            kw = 'WIN_ALL_BATTLES'
        elif 'ハイパーモードを解放' in sentence:
            kw = 'HYPER_MODE'
        elif '「ブロックされない」' in sentence or 'ブロックされない' in sentence:
            kw = 'UNBLOCKABLE'
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_KEYWORD_TURN', count=1, keyword=kw, **flags))
        return found
    if 'そのクリーチャーは攻撃できない' in sentence or ('攻撃もブロックもできない' in sentence and '相手のクリーチャー' not in sentence):
        dur = 'THIS_TURN' if 'このターン' in sentence and '次の自分のターン' not in sentence else 'UNTIL_MY_NEXT_TURN'
        t_all = 'すべて' in sentence
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='CANT_ATTACK_OPP_TURN', count=1, duration_mode=dur, target_all=t_all, **flags))
        return found
    if 'このタマシードを' in sentence and '下に置' in sentence and ('山札の下に置' not in sentence):
        evo_only = '進化クリーチャー' in sentence or 'NEOクリーチャー' in sentence
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PUT_SELF_UNDER_ALLY', count=1, evo_only=evo_only, **flags))
        return found
    if '自分の手札を' in sentence and 'マナゾーンに置' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='HAND_TO_MANA_SELF', count=cnt, **flags))
        return found
    if 'このクリーチャーを自分の墓地から' in sentence and '出' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='REVIVE_SELF_FROM_GRAVE', count=1, **flags))
        return found
    if 'このクリーチャーを破壊する' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DESTROY_SELF', count=1, **flags))
        return found
    if ('山札の上から' in sentence or '山札の下から' in sentence) and ('表向きに' in sentence or '見る' in sentence) and ('出す' in sentence or '出して' in sentence or '出せ' in sentence or ('実行' in sentence) or ('シールド化' in sentence) or ('マナゾーン' in sentence)) and ('裏向きにし' not in sentence) and ('カードの名前を1つ選び' not in sentence):
        m_ln = re.search('から(\\d+)枚', sentence)
        ln = int(m_ln.group(1)) if m_ln else 3
        if 'シールド化' in sentence and 'マナゾーン' in sentence:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='LOOK_TOP_SHIELD_AND_MANA', look_n=ln, **flags))
        else:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='REVEAL_TOP_PLAY_OR_BOTTOM', look_n=ln, max_cost=_extract_max_cost(sentence), **flags))
        return found
    if '墓地から出' in sentence or '手札から出' in sentence or 'マナゾーンから出' in sentence or ('このカードを出す' in sentence) or ('このクリーチャーを出す' in sentence) or ('コストを支払ったものとして召喚' in sentence):
        src = 'GRAVE' if '墓地' in sentence else 'MANA' if 'マナゾーン' in sentence else 'HAND'
        if 'このカードを出す' in sentence or 'このクリーチャーを出す' in sentence or 'コストを支払ったものとして召喚' in sentence:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='PLAY_SELF_FROM_HAND_OR_SHIELD', count=1, **flags))
        else:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=1, max_cost=_extract_max_cost(sentence), source=src, **flags))
        return found
    if '出た時にトリガーする能力' in sentence or '出た時」で始まる能力' in sentence or 'その選んだクリーチャーになる' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='COPY_CREATURE_OR_CIP', count=1, **flags))
        return found
    if 'そのカードをアンタップする' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_MANA_CARD', count=1, **flags))
        return found
    if '相手は自身の' in sentence and 'マナゾーンに置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_OPP_TO_MANA', count=1, **flags))
        return found
    if '相手は' in sentence and ('山札の上か下に置' in sentence or '破壊するか山札の上に置' in sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DECK_BOTTOM_OPP', count=1, **flags))
        return found
    if '相手は自身の手札をすべて捨てる' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DISCARD_OPP', count=99, **flags))
        return found
    if '各プレイヤーは自身の手札を' in sentence and '捨て' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DISCARD_OPP', count=cnt, **flags))
            found.append(EffectAction(trigger=trig, op='DISCARD_SELF', count=cnt, **flags))
        return found
    if '相手はそれらをすべて墓地に置く' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DESTROY_OPP', count=1, **flags))
            found.append(EffectAction(trigger=trig, op='BURN_OPP_SHIELD', count=1, **flags))
            found.append(EffectAction(trigger=trig, op='DISCARD_OPP', count=1, **flags))
        return found
    if 'このクリーチャーのコストと同じ枚数' in sentence and '墓地に置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='MILL', count=3, **flags))
        return found
    if 'このクリーチャーに含まれるカードと同じ枚数のカードを引く' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DRAW', count=2, **flags))
            found.append(EffectAction(trigger=trig, op='DESTROY_SELF', count=1, **flags))
        return found
    if '相手は自身のアンタップしているクリーチャーを' in sentence and 'タップ' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 2
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='TAP_OPP', count=cnt, untap_lock=untap_lock, **flags))
        return found
    if 'そのカードをマナゾーンに置いてもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SHIELD_TO_MANA_ON_LEAVE', count=1, **flags))
        return found
    if 'このクリーチャーの上に置いてもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=1, max_cost=_extract_max_cost(sentence), source='HAND', **flags))
        return found
    if '攻撃する時、その攻撃の終わりにそのクリーチャーを破壊する' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_KEYWORD_TURN', count=1, keyword='DESTROY_AT_ATTACK_END', **flags))
        return found
    if 'このクリーチャーを' in sentence and 'マナゾーンに置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SELF_TO_MANA', count=1, **flags))
        return found
    if 'このクリーチャーの下に置' in sentence or ('下に置' in sentence and ('墓地' in sentence or 'マナゾーン' in sentence) and ('山札の下に置' not in sentence)):
        for trig in triggers:
            _pg_src = 'HAND' if '手札' in sentence else 'MANA' if 'マナゾーン' in sentence else 'GRAVE'
            found.append(EffectAction(trigger=trig, op='PUT_GRAVE_OR_MANA_UNDER_SELF', count=1, source=_pg_src, **flags))
        return found
    if 'このクリーチャーを手札に戻す' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BOUNCE_SELF', count=1, **flags))
        return found
    if 'このクリーチャーのパワーを+' in sentence or 'このクリーチャーのパワーを＋' in sentence:
        m_pw = re.search('[+＋](\\d+)', sentence)
        amt = int(m_pw.group(1)) if m_pw else 2000
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_PLUS_SELF_TURN', amount=amt, **flags))
        return found
    if 'ターンの残りをとばしてもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SKIP_REST_OF_TURN', count=1, **flags))
        return found
    if 'それらを入れ替えてもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SWAP_BZ_AND_MANA', count=1, **flags))
        return found
    if '残りの自身のクリーチャーをすべて持ち主のマナゾーンに置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SACRIFICE_ALL_EXCEPT_ONE_TO_MANA', count=1, **flags))
        return found
    if '自分のシールドを1つ墓地に置き' in sentence and '引' in sentence:
        m_dr = re.search('(\\d+)枚引', sentence)
        cnt = int(m_dr.group(1)) if m_dr else 2
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SHIELD_TO_GRAVE_SELF_AND_DRAW', count=cnt, **flags))
        return found
    if '自分の墓地からマナゾーンに' in sentence and '置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRAVE_TO_MANA_SELF', count=1, **flags))
        return found
    if '自分の進化クリーチャーをすべてアンタップ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_ALL_EVOS', count=99, **flags))
        return found
    if 'アンタップする' in sentence and ('このクリーチャーが出た時' in sentence or 'それをアンタップする' in sentence):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_SELF', count=1, **flags))
        return found
    if '自分のマナゾーンにある' in sentence and 'アンタップ' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='UNTAP_MANA_N', count=2, **flags))
        return found
    if 'クリーチャーを1体選び、破壊' in sentence:
        f_des = dict(flags)
        f_des['target_scope'] = _infer_target_scope(sentence, sentence)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DESTROY_OPP', count=1, **f_des))
        return found
    if 'クリーチャーを1体選び、持ち主のマナゾーンに置' in sentence:
        f_sm = dict(flags)
        f_sm['target_scope'] = _infer_target_scope(sentence, sentence)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_OPP_TO_MANA', count=1, **f_sm))
        return found
    if 'パワーを-∞' in sentence or 'パワーを−∞' in sentence or 'パワーをー∞' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_OPP', amount=999999, **flags))
        return found
    if 'バトルしている相手クリーチャーのパワーを-' in sentence or 'バトルしている相手クリーチャーのパワーを−' in sentence:
        m_pm = re.search('[-−ー](\\d+)', sentence)
        amt = int(m_pm.group(1)) if m_pm else 4000
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_OPP', amount=amt, **flags))
        return found
    if '次のターンのはじめまで、自分のクリーチャーは破壊されない' in sentence or '攻撃されない' in sentence or '自分を攻撃できない' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_TEMP_PROTECTION', count=1, **flags))
        return found
    if '「スレイヤー」を与える' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRANT_KEYWORD_TURN', count=1, keyword='SLAYER', **flags))
        return found
    if '持ち主の手札に戻してもよい' in sentence or '持ち主の手札に戻す' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        f_bnc = dict(flags)
        f_bnc['element_target'] = 'エレメント' in sentence
        f_bnc['target_scope'] = _infer_target_scope(sentence, sentence)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BOUNCE_OPP', count=max(1, min(5, cnt)), **f_bnc))
        return found
    if 'それを出してもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=1, source='GRAVE', **flags))
        return found
    if 'このクリーチャーは、シールドを' in sentence and 'ブレイク' in sentence:
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=cnt, **flags))
        return found
    if '自分の山札の上から1枚目をシールド化' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ADD_SHIELD', count=1, **flags))
        return found
    if '手札を' in sentence and '捨て' in sentence and ('相手は' in sentence):
        m_cnt = _COUNT_ENTITY_RE.search(sentence)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DISCARD_OPP', count=cnt, **flags))
        return found
    if '墓地から手札に戻' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='RECOVER_GRAVE_TO_HAND', count=1, **flags))
        return found
    if 'このクリーチャーはそのクリーチャーとして出る' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='COPY_CREATURE_OR_CIP', count=1, **flags))
        return found
    if '手札または山札の上からシールド化' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ADD_SHIELD', count=1, **flags))
        return found
    if '進化ではないクリーチャーをすべて、好きな順序で山札の下に置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DECK_BOTTOM_OPP', count=99, **flags))
        return found
    if 'クリーチャーを2体選ぶ' in sentence and 'バトル' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, **flags))
        return found
    m_mek = _MEKRAID_RE.search(sentence)
    if m_mek:
        raw_races = m_mek.group(1)
        is_w = bool(m_mek.group(2))
        max_c = int(m_mek.group(3))
        race_parts = [r.strip() for r in re.split('[+＋・]', raw_races) if r.strip()]
        race_filter = '|'.join(race_parts)
        min_dest = 0
        m_dest = re.search('エレメントが(\\d+)つ以上破壊されていれば', sentence)
        if m_dest:
            min_dest = int(m_dest.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='MEKRAID', count=2 if is_w else 1, look_n=6 if is_w else 3, pick_n=2 if is_w else 1, max_cost=max_c, race_filter=race_filter, min_destroyed_this_turn=min_dest, bottom_any_order=True, **flags))
        return found
    if 'カードの名前を1つ選び' in sentence and '山札の上から' in sentence:
        m_n = re.search('山札の上から(\\d+)枚', sentence)
        ln = int(m_n.group(1)) if m_n else 4
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='DECLARE_NAME_REVEAL_TOP', look_n=ln, **flags))
        return found
    if '自分のシールドゾーンにあるカードを1枚見る' in sentence:
        m_mc = _MAX_COST_RE.search(sentence)
        mc = int(m_mc.group(1)) if m_mc else 3
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='CHECK_SHIELD_PLAY_OR_HAND', max_cost=mc, **flags))
        return found
    if '自分の墓地またはマナゾーンにあるクリーチャーを1体選ぶ' in sentence and '召喚してもよい' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ALLOW_SUMMON_FROM_GRAVE_OR_MANA', count=1, **flags))
        return found
    m_ncd = _NEXT_CREATURE_DISCOUNT_RE.search(sentence)
    if m_ncd:
        amt = int(m_ncd.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='NEXT_CREATURE_COST_DISCOUNT', amount=amt, **flags))
        return found
    if 'クリーチャーではないカードを1枚、自分の墓地からコストを支払わずに実行' in sentence:
        m_mc = _MAX_COST_RE.search(sentence)
        mc = int(m_mc.group(1)) if m_mc else 6
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='PLAY_NON_CREATURE_FROM_GRAVE_SPELL_BOTTOM', max_cost=mc, source='GRAVE', **flags))
        return found
    if '自分の墓地にあるカードを好きな枚数、タップしてマナゾーンに置' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='GRAVE_TO_MANA_TAPPED_ANY', tapped=True, **flags))
        return found
    if '自分のマナゾーンにある裏向きのカードの枚数以下のコストを持つ相手のクリーチャーをすべて' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='SEND_OPP_CREATURES_LE_FACE_DOWN_MANA_TO_MANA_FACEDOWN', **flags))
        return found
    m_flip = _FLIP_MANA_FD_RE.search(sentence)
    if m_flip:
        cnt = int(m_flip.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='FLIP_MANA_FACE_DOWN', count=cnt, **flags))
        if 'ゼニス・カードまたは無色カードなら手札に加える' in sentence:
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='REVEAL_TOP_ADD_ZENITH_OR_COLORLESS', count=1, **flags))
        return found
    if 'ゼニス・カードまたは無色カードなら手札に加える' in sentence:
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='REVEAL_TOP_ADD_ZENITH_OR_COLORLESS', count=1, **flags))
        return found
    if '自分の墓地にあるカード1枚につき-' in sentence and 'アンタップしているクリーチャー' in sentence:
        m_amt = re.search('カード1枚につき[-−ー](\\d+)', sentence)
        amt = int(m_amt.group(1)) if m_amt else 1000
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_OPP_UNTAPPED_BY_GRAVE', amount=amt, **flags))
        return found
    m_mtg = _MANA_TO_GRAVE_SELF_RE.search(sentence)
    if m_mtg:
        cnt = int(m_mtg.group(1))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='MANA_TO_GRAVE_SELF', count=cnt, **flags))
        return found
    m_look = _LOOK_TOP_RE.search(sentence)
    if m_look and ('手札に加え' in m_look.group(2) or '手札に戻' in m_look.group(2)):
        look_n = max(1, min(10, int(m_look.group(1))))
        tail = m_look.group(2)
        m_pick = _PICK_N_RE.search(tail)
        pick_n = max(1, min(look_n, int(m_pick.group(1)))) if m_pick else 1
        fkind = _infer_filter_kind(tail)
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_ADD_HAND', count=pick_n, look_n=look_n, pick_n=pick_n, filter_kind=fkind, bottom_any_order='好きな順序' in tail, **flags))
        return found
    positioned: list[tuple[int, int, EffectAction]] = []
    _seq = 0

    def _emit(pos: int, act: EffectAction) -> None:
        nonlocal _seq
        positioned.append((pos, _seq, act))
        _seq += 1
    m_draw = _DRAW_RE.search(sentence)
    if m_draw:
        raw_n = m_draw.group(1) or m_draw.group(2) or m_draw.group(3)
        cnt = max(1, min(5, int(raw_n))) if raw_n else 1
        for trig in triggers:
            _emit(m_draw.start(), EffectAction(trigger=trig, op='DRAW', count=cnt, **flags))
    m_dself = _DISCARD_SELF_RE.search(sentence)
    if m_dself and '相手' not in m_dself.group(0):
        cnt = max(1, min(5, int(m_dself.group(1))))
        for trig in triggers:
            _emit(m_dself.start(), EffectAction(trigger=trig, op='DISCARD_SELF', count=cnt, **flags))
    m_mana = _MANA_BOOST_RE.search(sentence)
    if m_mana:
        cnt = max(1, min(5, int(m_mana.group(1))))
        tapped = 'タップして' in m_mana.group(2)
        for trig in triggers:
            _emit(m_mana.start(), EffectAction(trigger=trig, op='MANA_BOOST', count=cnt, tapped=tapped, **flags))
    m_mill = _MILL_RE.search(sentence)
    if m_mill:
        cnt = max(1, min(10, int(m_mill.group(1))))
        is_opp_mill = '相手は自身の山札' in sentence or '相手の山札' in sentence
        for trig in triggers:
            _emit(m_mill.start(), EffectAction(trigger=trig, op='MILL', count=cnt, target_opp=is_opp_mill, **flags))
    m_sh = _ADD_SHIELD_RE.search(sentence)
    if m_sh:
        cnt = max(1, min(5, int(m_sh.group(1)))) if m_sh.group(1) else 1
        for trig in triggers:
            _emit(m_sh.start(), EffectAction(trigger=trig, op='ADD_SHIELD', count=cnt, **flags))
    m_disc = _DISCARD_OPP_RE.search(sentence)
    if m_disc:
        seg_disc = m_disc.group(0)
        peeping = '手札を見' in seg_disc
        if 'すべて捨てさせ' in seg_disc:
            cnt = 5
            rand_disc = True
        else:
            raw_n = m_disc.group(1) or m_disc.group(3) or m_disc.group(4) or m_disc.group(5)
            cnt = max(1, min(5, int(raw_n))) if raw_n else 1
            rand_disc = not peeping and ('見ないで' in (m_disc.group(2) or '') or m_disc.group(1) is not None)
        for trig in triggers:
            _emit(m_disc.start(), EffectAction(trigger=trig, op='DISCARD_OPP', count=cnt, random_discard=rand_disc, filter_kind='PEEPING' if peeping else 'ANY', **flags))
    m_rg = _RECOVER_GRAVE_RE.search(sentence)
    if m_rg:
        seg = m_rg.group(0)
        cnt = int(m_rg.group(2)) if m_rg.group(2) else _extract_count(seg, default=1, cap=3)
        fkind = _infer_filter_kind(seg)
        for trig in triggers:
            _emit(m_rg.start(), EffectAction(trigger=trig, op='RECOVER_GRAVE_TO_HAND', count=max(1, min(3, cnt)), filter_kind=fkind, **flags))
    m_rm = _RECOVER_MANA_RE.search(sentence)
    if m_rm:
        seg = m_rm.group(0)
        cnt = int(m_rm.group(2)) if m_rm.group(2) else _extract_count(seg, default=1, cap=3)
        for trig in triggers:
            _emit(m_rm.start(), EffectAction(trigger=trig, op='RECOVER_MANA_TO_HAND', count=max(1, min(3, cnt)), **flags))

    def _target_extras(seg: str) -> dict[str, Any]:
        combined_s = seg + ' ' + sentence
        t_all = 'すべて' in seg or '相手のクリーチャーをすべて' in sentence or '相手のエレメントをすべて' in sentence
        elem = 'エレメント' in seg or '相手のエレメント' in sentence
        non_evo = '進化ではない' in combined_s or '非進化' in combined_s
        tap_only = 'タップしている' in combined_s and 'アンタップしている' not in combined_s
        civ_f = Civ.NONE
        m_cf = re.search('相手の([光水闇火自然・]+)の(?:クリーチャー|エレメント)', combined_s)
        if m_cf:
            civ_f = _parse_jp_civs(m_cf.group(1))
        return {'target_all': t_all, 'element_target': elem, 'non_evo_only': non_evo, 'tapped_only': tap_only, 'civ_filter': civ_f, 'target_scope': _infer_target_scope(seg, sentence)}
    m_des = _DESTROY_OPP_RE.search(sentence)
    if m_des and 'バトル中破壊されない' not in sentence:
        seg = m_des.group(0)
        max_p = _extract_max_power(seg) or _extract_max_power(sentence)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=5)
        ext = _target_extras(seg)
        for trig in triggers:
            _emit(m_des.start(), EffectAction(trigger=trig, op='DESTROY_OPP', count=cnt, max_power=max_p, max_cost=max_c, **ext, **flags))
    m_bnc = _BOUNCE_OPP_RE.search(sentence)
    if m_bnc:
        seg = m_bnc.group(0)
        max_p = _extract_max_power(seg) or _extract_max_power(sentence)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=5)
        ext = _target_extras(seg)
        for trig in triggers:
            _emit(m_bnc.start(), EffectAction(trigger=trig, op='BOUNCE_OPP', count=cnt, max_power=max_p, max_cost=max_c, **ext, **flags))
    m_sm = _SEND_OPP_MANA_RE.search(sentence)
    if m_sm:
        seg = m_sm.group(0)
        max_p = _extract_max_power(seg) or _extract_max_power(sentence)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=3)
        ext = _target_extras(seg)
        for trig in triggers:
            _emit(m_sm.start(), EffectAction(trigger=trig, op='SEND_OPP_TO_MANA', count=cnt, max_power=max_p, max_cost=max_c, **ext, **flags))
    m_shz = _SHIELDIZE_OPP_RE.search(sentence)
    if m_shz:
        seg = m_shz.group(0)
        max_p = _extract_max_power(seg) or _extract_max_power(sentence)
        max_c = _extract_max_cost(seg) or _extract_max_cost(sentence)
        cnt = _extract_count(seg, default=1, cap=3)
        ext = _target_extras(seg)
        for trig in triggers:
            _emit(m_shz.start(), EffectAction(trigger=trig, op='SHIELDIZE_OPP', count=cnt, max_power=max_p, max_cost=max_c, **ext, **flags))
    m_pma = _POWER_MINUS_OPP_ALL_RE.search(sentence)
    if m_pma:
        amt = int(m_pma.group(1))
        for trig in triggers:
            _emit(m_pma.start(), EffectAction(trigger=trig, op='POWER_MINUS_OPP_ALL', amount=amt, **flags))
    m_pm = _POWER_MINUS_RE.search(sentence)
    if m_pm and 'このクリーチャーのパワーを' not in sentence:
        amount = int(m_pm.group(1)) if m_pm.group(1) else 999999
        for trig in triggers:
            _emit(m_pm.start(), EffectAction(trigger=trig, op='POWER_MINUS_OPP', count=1, amount=amount, zero_kill=True, **flags))
    m_tap = _TAP_OPP_RE.search(sentence)
    if m_tap:
        seg = m_tap.group(0)
        cnt = _extract_count(seg, default=1, cap=5)
        for trig in triggers:
            _emit(m_tap.start(), EffectAction(trigger=trig, op='TAP_OPP', count=cnt, untap_lock=untap_lock, **flags))
    m_us = _UNTAP_SELF_RE.search(sentence)
    if m_us:
        for trig in triggers:
            _emit(m_us.start(), EffectAction(trigger=trig, op='UNTAP_SELF', count=1, **flags))
    m_gsa = _GRANT_SA_RE.search(sentence)
    if m_gsa and 'そのクリーチャーに' not in sentence:
        for trig in triggers:
            _emit(m_gsa.start(), EffectAction(trigger=trig, op='GRANT_SA_ALL', count=1, **flags))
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
            _emit(m_play.start(), EffectAction(trigger=trig, op='PLAY_FROM_HAND_OR_GRAVE', count=1, max_cost=max_c, filter_kind=fkind, source=src, **flags))
    m_frz = _FREEZE_OPP_RE.search(sentence)
    if m_frz:
        seg_frz = m_frz.group(0)
        cnt = _extract_count(seg_frz, default=1, cap=5)
        frz_all = 'すべて' in seg_frz or '相手のクリーチャーはすべて' in sentence or '相手のクリーチャーをすべて' in sentence or ('相手のエレメントはすべて' in sentence) or ('相手のエレメントをすべて' in sentence)
        for trig in triggers:
            _emit(m_frz.start(), EffectAction(trigger=trig, op='FREEZE_OPP', count=cnt, target_all=frz_all, **flags))
    m_ppa = _POWER_PLUS_ALL_RE.search(sentence)
    if m_ppa:
        amt = int(m_ppa.group(1))
        grant_tag = 'T_BREAKER' if 'T・ブレイカー' in sentence else 'POWERED_BREAKER' if 'パワード・ブレイカー' in sentence else 'NONE'
        for trig in triggers:
            _emit(m_ppa.start(), EffectAction(trigger=trig, op='POWER_PLUS_SELF_ALL', count=1, amount=amt, filter_kind=grant_tag, **flags))
    m_ppo = _POWER_PLUS_ONE_RE.search(sentence)
    if m_ppo and '自分と相手' not in sentence:
        amt = int(m_ppo.group(1))
        grant_tag = 'POWERED_BREAKER' if 'パワード・ブレイカー' in sentence else 'NONE'
        for trig in triggers:
            _emit(m_ppo.start(), EffectAction(trigger=trig, op='POWER_PLUS_SELF_ONE', count=1, amount=amt, filter_kind=grant_tag, **flags))
    m_um = _UNTAP_MANA_RE.search(sentence)
    if m_um:
        cnt = max(1, min(10, int(m_um.group(1))))
        for trig in triggers:
            _emit(m_um.start(), EffectAction(trigger=trig, op='UNTAP_MANA_N', count=cnt, **flags))
    m_bss = _BREAK_SELF_SHIELD_RE.search(sentence)
    if m_bss:
        for trig in triggers:
            _emit(m_bss.start(), EffectAction(trigger=trig, op='BREAK_SELF_SHIELD', count=1, **flags))
    m_bos = _BREAK_OPP_SHIELD_RE.search(sentence)
    if m_bos:
        for trig in triggers:
            _emit(m_bos.start(), EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=1, **flags))
    m_bat = _BATTLE_PAIR_RE.search(sentence)
    if m_bat:
        for trig in triggers:
            _emit(m_bat.start(), EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, **flags))
    if '深淵送り' in sentence:
        cnt = 5 if 'すべて' in sentence else _extract_count(sentence, default=1, cap=5)
        pos_ab = sentence.find('深淵送り')
        for trig in triggers:
            _emit(pos_ab, EffectAction(trigger=trig, op='SEND_TO_ABYSS', count=cnt, **flags))
    m_seal_opp = re.search('相手のクリーチャーを[^。]*?選び、相手はそれに封印を(\\d+)つ付け', sentence)
    if m_seal_opp:
        cnt = max(1, min(6, int(m_seal_opp.group(1))))
        for trig in triggers:
            _emit(m_seal_opp.start(), EffectAction(trigger=trig, op='ADD_SEAL_OPP', count=cnt, **flags))
    else:
        m_seal_self = re.search('(?:このクリーチャー|自分のクリーチャー\\d*体)に封印を(\\d+)つ付け', sentence)
        if m_seal_self:
            cnt = max(1, min(6, int(m_seal_self.group(1))))
            for trig in triggers:
                _emit(m_seal_self.start(), EffectAction(trigger=trig, op='ADD_SEAL_SELF', count=cnt, **flags))
    if positioned:
        positioned.sort(key=lambda x: (x[0], x[1]))
        found.extend((act for _, _, act in positioned))
    return found

def _parse_actions_from_clause(clause_clean: str, triggers: list[str]) -> list[EffectAction]:
    res = _parse_actions_from_clause_inner(clause_clean, triggers)
    if res and re.search('(?:各ターン|自分のターン|ターン)(?:、)?(?:に[1１一]度|はじめて|初めて)', clause_clean):
        from dataclasses import replace as _dc_replace
        return [_dc_replace(a, once_per_turn=True) for a in res]
    return res

def _parse_actions_from_clause_inner(clause_clean: str, triggers: list[str]) -> list[EffectAction]:
    if not triggers:
        return []
    if any((tok in clause_clean for tok in ('支払ってこの呪文を唱えてもよい', '支払って召喚してもよい', '支払って実行してもよい', 'コストを支払う代わりに', 'コストを支払うかわりに'))):
        return []
    found: list[EffectAction] = []
    clause_is_fr = 'ファイナル革命' in clause_clean
    clause_is_ddd_only = bool(re.search('「?D・D・D」?によって出た時', clause_clean))
    clause_untap_lock = ''
    if 'アンタップしない' in clause_clean:
        if '次の自分のターンのはじめまで' in clause_clean:
            clause_untap_lock = 'UNTIL_MY_NEXT_TURN'
        elif '次の相手のターンのはじめに' in clause_clean:
            clause_untap_lock = 'SKIP_OPP_NEXT_UNTAP'
    _clause_sents = _split_sentences(clause_clean)

    def _sent_opt_up_to(*keywords: str) -> tuple[bool, bool]:
        matched_idxs = [i for i, s in enumerate(_clause_sents) if any((kw in s for kw in keywords))]
        if not matched_idxs:
            return (bool(_RE_OPTIONAL.search(clause_clean)) and (not bool(_RE_NON_ACTION_OPTIONAL.search(clause_clean))), bool(_RE_UP_TO.search(clause_clean)))
        opt = False
        up_to = False
        for i in matched_idxs:
            s = _clause_sents[i]
            if _RE_OPTIONAL.search(s) and (not _RE_NON_ACTION_OPTIONAL.search(s)):
                opt = True
            if _RE_UP_TO.search(s):
                up_to = True
            if i > 0 and any((tok in s for tok in ('その', 'それら', 'そのうち', 'バトルさせる'))):
                prev_s = _clause_sents[i - 1]
                if '選んでもよい' in prev_s or (_RE_OPTIONAL.search(prev_s) and (not _RE_NON_ACTION_OPTIONAL.search(prev_s)) and ('選' in prev_s)):
                    opt = True
                if _RE_UP_TO.search(prev_s) and '選' in prev_s:
                    up_to = True
        return (opt, up_to)
    if '相手の手札を見' in clause_clean and 'シールド化' in clause_clean:
        m_cnt = _COUNT_ENTITY_RE.search(clause_clean)
        cnt = int(m_cnt.group(1)) if m_cnt else 1
        _opt, _ = _sent_opt_up_to('シールド化')
        return [EffectAction(trigger=t, op='OPP_HAND_TO_SHIELD', count=cnt, optional=_opt) for t in triggers]
    if 'このクリーチャーはそのクリーチャーとして出る' in clause_clean:
        _opt, _ = _sent_opt_up_to('そのクリーチャーとして出る')
        return [EffectAction(trigger=t, op='COPY_CREATURE_OR_CIP', count=1, optional=_opt) for t in triggers]
    if '超魂レイド' in clause_clean:
        m_cr_ln = re.search('上から(\\d+)枚', clause_clean)
        ln_cr = int(m_cr_ln.group(1)) if m_cr_ln else 3
        return [EffectAction(trigger=t, op='CHOKON_RAID', look_n=ln_cr, optional=True) for t in triggers or ['ON_PLAY']]
    if ('山札の上から' in clause_clean or '山札の下から' in clause_clean or '山札をシャッフルし、その後、上から' in clause_clean or ('山札をシャッフルし、上から' in clause_clean)) and ('表向きに' in clause_clean or '見る' in clause_clean or '見て' in clause_clean):
        m_ln = re.search('から(\\d+)枚', clause_clean)
        ln = int(m_ln.group(1)) if m_ln else 3
        if 'シールド化' in clause_clean and 'マナゾーン' in clause_clean:
            _opt, _ = _sent_opt_up_to('シールド化', 'マナゾーン')
            return [EffectAction(trigger=t, op='LOOK_TOP_SHIELD_AND_MANA', look_n=ln, optional=_opt) for t in triggers]
        if 'このクリーチャーの下に置' in clause_clean:
            _opt, _ = _sent_opt_up_to('このクリーチャーの下に置')
            return [EffectAction(trigger=t, op='PUT_DECK_TOP_UNDER_SELF', look_n=ln, optional=_opt) for t in triggers]
        if '手札に加え' in clause_clean and '残りを墓地に置' in clause_clean and ('カードの名前を1つ選び' not in clause_clean):
            _opt, _ = _sent_opt_up_to('手札に加え')
            return [EffectAction(trigger=t, op='LOOK_TOP_ADD_HAND', look_n=ln, pick_n=1, optional=_opt) for t in triggers]
        if 'マナゾーンに' in clause_clean and '残りを墓地に置' in clause_clean:
            m_pn = re.search('中から(\\d+)枚', clause_clean)
            pn = int(m_pn.group(1)) if m_pn else 1
            _opt, _ = _sent_opt_up_to('マナゾーンに')
            return [EffectAction(trigger=t, op='LOOK_TOP_MANA_AND_MILL', look_n=ln, pick_n=pn, optional=_opt) for t in triggers]
        if '墓地に置' in clause_clean and '山札の下に置' in clause_clean and ('手札に加え' not in clause_clean) and ('マナゾーン' not in clause_clean):
            _opt, _ = _sent_opt_up_to('墓地に置')
            return [EffectAction(trigger=t, op='MILL', count=ln, optional=_opt) for t in triggers]
        if ('出す' in clause_clean or '出して' in clause_clean or '出せ' in clause_clean or ('実行' in clause_clean)) and ('手札に加え' not in clause_clean or 'そうしなければ、手札に加える' in clause_clean):
            _opt, _ = _sent_opt_up_to('出す', '出して', '出せ', '実行')
            return [EffectAction(trigger=t, op='REVEAL_TOP_PLAY_OR_BOTTOM', look_n=ln, max_cost=_extract_max_cost(clause_clean), optional=_opt, is_ddd_only=clause_is_ddd_only) for t in triggers]
        if '見る' in clause_clean and '手札に加え' not in clause_clean and ('墓地に置' not in clause_clean) and ('マナゾーン' not in clause_clean) and ('シールド' not in clause_clean):
            _opt, _ = _sent_opt_up_to('見る')
            return [EffectAction(trigger=t, op='LOOK_TOP_VIEW', look_n=ln, pick_n=0, optional=_opt) for t in triggers]
    if '自分の手札をすべて捨て' in clause_clean and '引' in clause_clean:
        _opt, _ = _sent_opt_up_to('すべて捨て')
        return [EffectAction(trigger=t, op='WHEEL_SELF_PLUS_ONE', count=1, optional=_opt) for t in triggers]
    if '自身の墓地をシャッフルし、山札の下に置' in clause_clean:
        _opt, _ = _sent_opt_up_to('シャッフルし')
        return [EffectAction(trigger=t, op='SHUFFLE_GRAVE_TO_DECK', count=1, optional=_opt) for t in triggers]
    if 'それらを墓地に置き、こうして墓地に置いたクリーチャーをすべて出す' in clause_clean:
        _opt, _ = _sent_opt_up_to('すべて出す')
        return [EffectAction(trigger=t, op='PLAY_CREATURES_FROM_OPP_SHIELD_BURN', count=2, optional=_opt) for t in triggers]
    if '相手のエレメントを2つまで選ぶ' in clause_clean and 'シールド化' in clause_clean:
        _opt, _ = _sent_opt_up_to('シールド化', '相手のエレメントを2つまで選ぶ')
        return [EffectAction(trigger=t, op='SEND_OPP_TO_MANA', count=1, optional=_opt, up_to=True) for t in triggers] + [EffectAction(trigger=t, op='SHIELDIZE_OPP', count=1, optional=_opt, up_to=True) for t in triggers]
    if '相手はその中から1体を破壊し、もう1体を手札に戻す' in clause_clean:
        return [EffectAction(trigger=t, op='DESTROY_OPP', count=1) for t in triggers] + [EffectAction(trigger=t, op='BOUNCE_OPP', count=1) for t in triggers]
    if 'コストの合計が' in clause_clean and 'マナゾーンに置くか破壊する' in clause_clean:
        _opt, _up_to = _sent_opt_up_to('マナゾーンに置くか破壊する')
        return [EffectAction(trigger=t, op='DESTROY_OPP', count=2, max_cost=_extract_max_cost(clause_clean), optional=_opt, up_to=_up_to) for t in triggers]
    if 'アンタップしているクリーチャーを攻撃できる' in clause_clean:
        return [EffectAction(trigger=t, op='GRANT_KEYWORD_TURN', count=1, keyword='ATTACK_UNTAPPED') for t in triggers]
    if '持ち主の手札に戻すか、マナゾーンに置くか、シールド化する' in clause_clean:
        _opt, _ = _sent_opt_up_to('持ち主の手札に戻すか')
        return [EffectAction(trigger=t, op='BOUNCE_OPP', count=1, optional=_opt) for t in triggers]
    look_consumed = False
    m_look = _LOOK_TOP_RE.search(clause_clean)
    if m_look and ('手札に加え' in m_look.group(2) or '手札に戻' in m_look.group(2)) and ('カードの名前を1つ選び' not in clause_clean) and ('ゼニス・カードまたは無色カードなら手札に加える' not in clause_clean):
        look_n = max(1, min(10, int(m_look.group(1))))
        tail = m_look.group(2)
        m_pick = _PICK_N_RE.search(tail)
        pick_n = max(1, min(look_n, int(m_pick.group(1)))) if m_pick else 1
        fkind = _infer_filter_kind(tail)
        pick_sent = next((s for s in _split_sentences(tail) if '手札に加え' in s or '手札に戻' in s), tail)
        is_opt = bool(_RE_OPTIONAL.search(pick_sent)) and (not bool(_RE_NON_ACTION_OPTIONAL.search(pick_sent)))
        is_up_to = bool(_RE_UP_TO.search(pick_sent))
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='LOOK_TOP_ADD_HAND', count=pick_n, look_n=look_n, pick_n=pick_n, filter_kind=fkind, optional=is_opt, up_to=is_up_to, is_final_revolution=clause_is_fr, is_ddd_only=clause_is_ddd_only, bottom_any_order='好きな順序' in tail))
        look_consumed = True
    prev_select_optional = False
    prev_select_up_to = False
    prev_opt_unmodeled = False
    for sentence in _split_sentences(clause_clean):
        if look_consumed and ('山札の上から' in sentence or '手札に加え' in sentence or '山札の下に置' in sentence):
            continue
        is_opt = bool(_RE_OPTIONAL.search(sentence)) and (not bool(_RE_NON_ACTION_OPTIONAL.search(sentence)))
        is_up_to = bool(_RE_UP_TO.search(sentence))
        req_succ = bool(_RE_REQ_PREV_SUCCESS.search(sentence))
        req_fail = bool(_RE_REQ_PREV_FAIL.search(sentence))
        ref_prev = any((tok in sentence for tok in ('その選んだ', 'そのクリーチャー', 'それら', 'そのうち', 'バトルさせる')))
        if not is_opt and prev_select_optional and ref_prev:
            is_opt = True
        if not is_up_to and prev_select_up_to and ref_prev:
            is_up_to = True
        if not is_opt and prev_opt_unmodeled and req_succ:
            is_opt = True
        sent_actions = _parse_actions_from_sentence(sentence, triggers, optional=is_opt, up_to=is_up_to, require_prev_success=req_succ, require_prev_fail=req_fail, is_final_revolution=clause_is_fr, is_ddd_only=clause_is_ddd_only, untap_lock=clause_untap_lock)
        found.extend(sent_actions)
        prev_select_optional = '選んでもよい' in sentence or (is_opt and '選んで' in sentence)
        prev_select_up_to = is_up_to and ('選ぶ' in sentence or '選んで' in sentence)
        prev_opt_unmodeled = is_opt and (not sent_actions)
    existing_ops = {a.op for a in found}
    if 'FREEZE_OPP' not in existing_ops and '相手のクリーチャー' in clause_clean and ('攻撃もブロックもできない' in clause_clean):
        cnt = _extract_count(clause_clean, default=1, cap=5)
        frz_all = '相手のクリーチャーはすべて' in clause_clean or '相手のクリーチャーをすべて' in clause_clean or '相手のエレメントはすべて' in clause_clean or ('相手のエレメントをすべて' in clause_clean)
        _frz_opt, _frz_up_to = _sent_opt_up_to('攻撃もブロックもできない')
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='FREEZE_OPP', count=cnt, target_all=frz_all, optional=_frz_opt, up_to=_frz_up_to, is_final_revolution=clause_is_fr))
    if 'BREAK_OPP_SHIELD' not in existing_ops and '相手は自身のシールドを' in clause_clean and ('ブレイク' in clause_clean):
        _brk_opt, _brk_up_to = _sent_opt_up_to('ブレイク')
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BREAK_OPP_SHIELD', count=1, optional=_brk_opt, up_to=_brk_up_to, is_final_revolution=clause_is_fr))
    if 'BATTLE_SELF_AND_OPP' not in existing_ops and '自分と相手のクリーチャーを' in clause_clean and ('バトルさせる' in clause_clean):
        _bat_opt, _bat_up_to = _sent_opt_up_to('バトルさせる')
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='BATTLE_SELF_AND_OPP', count=1, optional=_bat_opt, up_to=_bat_up_to, is_final_revolution=clause_is_fr))
    if 'POWER_MINUS_OPP_UNTAPPED_BY_GRAVE' not in existing_ops and 'アンタップしているクリーチャー' in clause_clean and ('自分の墓地にあるカード1枚につき-' in clause_clean):
        m_amt = re.search('カード1枚につき[-−ー](\\d+)', clause_clean)
        amt = int(m_amt.group(1)) if m_amt else 1000
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='POWER_MINUS_OPP_UNTAPPED_BY_GRAVE', amount=amt, is_final_revolution=clause_is_fr))
    if 'ALLOW_SUMMON_FROM_GRAVE_OR_MANA' not in existing_ops and '自分の墓地またはマナゾーンにあるクリーチャーを1体選ぶ' in clause_clean and ('召喚してもよい' in clause_clean):
        for trig in triggers:
            found.append(EffectAction(trigger=trig, op='ALLOW_SUMMON_FROM_GRAVE_OR_MANA', count=1, is_final_revolution=clause_is_fr))
    if 'POWER_PLUS_SELF_ONE' not in existing_ops and 'パワーを+' in clause_clean and ('すべてのパワー' not in clause_clean):
        m_p = re.search('パワーを\\+(\\d+)', clause_clean)
        if m_p:
            amt = int(m_p.group(1))
            grant_tag = 'POWERED_BREAKER' if 'パワード・ブレイカー' in clause_clean else 'NONE'
            for trig in triggers:
                found.append(EffectAction(trigger=trig, op='POWER_PLUS_SELF_ONE', count=1, amount=amt, filter_kind=grant_tag))
    return found

def _is_clause_covered_by_static_or_keyword(clause_raw: str, clause_clean: str, card_type: str) -> bool:
    if 'タマシードが出た時' in clause_clean and '下に置' in clause_clean:
        return True
    'Return True if a single clause is fully represented by a parsed keyword or static spec field.'
    c = clause_clean.strip()
    if not c:
        return True
    if c.startswith('※') or c.startswith('G城は実行したら'):
        return True
    kw_patterns = ('\\{[A-Za-z0-9_+]+\\}', '(?:スーパー・)?S・トリガー・プラス', '(?:スーパー・)?S・トリガー', 'G・ストライク', 'パワード・ブロッカー(?:\\s*[+＋]\\d+)?', 'ブロッカー', 'スピードアタッカー', 'マッハファイター', 'スレイヤー', 'ジャストダイバー', 'ワールド・ブレイカー', 'マスター・G・ブレイカー', '[WTQ]・ブレイカー', 'パワード・ブレイカー', '超無限G-NEO進化(?:\\s*[:：][^\\n。]+。?)?', 'G-NEO進化(?:\\s*[:：][^\\n。]+。?)?', 'S-NEO進化(?:\\s*[:：][^\\n。]+。?)?', 'NEO進化(?:\\s*[:：][^\\n。]+。?)?', 'スター進化(?:\\s*[:：][^\\n。]+。?)?', 'S-MAX進化(?:\\s*[:：][^\\n。]+。?)?', 'シンカライズ', 'ハイパー化', 'クロスギア', 'G城', 'エスケープ', 'スーパーガードマン', 'ガードマン', 'Zラッシュ', 'ターボラッシュ', 'エクストラEXライフ', 'EXライフ', 'アビスラッシュ', 'ステイ・バースト(?:\\s*\\[[^\\]]+\\])?', 'ディメンション・セル', '水晶ソウル\\s*\\d+', 'エターナル・[ΚKκk]', 'ニンジャ・チェンジ\\s*\\d+', 'ウラ・ニンジャ・ストライク\\s*\\d+', 'ニンジャ・ストライク\\s*\\d+', '革命チェンジ\\s*[:：][^\\n。]+', 'D・D・D\\s*\\[[^\\]]+\\]', 'ナイトラッシュ\\s*\\[[^\\]]+\\]', '逆転撃\\s*\\[[^\\]]+\\]', 'ササゲール\\s*\\d+(?:\\s*\\[[^\\]]+\\])?', 'Jクライム\\s*\\d+', 'Jチェンジ\\s*\\d+', 'J・O・E\\s*\\d+', 'スマッシュ・バースト(?:\\s*\\[[^\\]]+\\])?', 'リサイクル(?:\\s*\\[[^\\]]+\\])?', 'チャージャー', 'セイバー\\s*[:：][^\\n。]+', 'シールド・セイバー', 'W・シンパシー\\s*[:：][^\\n。]+', 'ダブル・シンパシー\\s*[:：][^\\n。]+', 'シンパシー\\s*[:：][^\\n。]+', 'キリフダッシュ\\s*\\[[^\\]]+\\]', 'ヌル・ブレイカー', 'パワーアタッカー\\s*[+＋]\\d+', 'スペース・チャージ(?:\\s*[:：][^\\n。]+)?', '超無限G-NEO進化\\s*[:：][^\\n。]+。?', '超無限進化\\s*[:：][^\\n。]+。?', '墓地進化\\s*[:：][^\\n。]+。?', '手札進化\\s*[:：][^\\n。]+。?', 'マナ進化\\s*[:：][^\\n。]+。?', '進化\\s*[:：][^\\n。]+。?', 'フシギバース\\s*\\[[^\\]]+\\]', 'ギャラクシールド\\s*\\[[^\\]]+\\]', 'ビビッドロー\\s*\\[[^\\]]+\\]', 'バズレンダ\\s*\\[[^\\]]+\\]', 'ムゲンクライム\\s*\\d+', 'マジボンバー\\s*\\d+', 'B・A・D\\s*\\d+', 'アタック・チャンス\\s*[:：][^\\n。]+', 'シールド・ゴー', 'エクストラEXライフ', 'エターナル・Ω', 'ソウルシフト', 'キズナ', 'シールド・フォース', 'W・シンパシー\\s*[:：][^\\n。]+', 'ダブル・シンパシー\\s*[:：][^\\n。]+', '手札進化\\s*[:：][^\\n。]+。?', '超無限G-NEO進化\\s*[:：][^\\n。]+。?', 'G・ゼロ\\s*[:：][^\\n。]+。?', 'ナイトラッシュ\\s*\\[[^\\]]+\\]')
    rem = c
    for pat in kw_patterns:
        rem = re.sub(pat, '', rem)
    rem = re.sub('[\\s・●■、。:：/／\\-−ー\\[\\]()（）「」]+', '', rem)
    if not rem:
        return True
    if _DDD_CODE_RE.search(clause_raw) or _DDD_JP_RE.search(clause_raw):
        stripped_ddd = _DDD_JP_RE.sub('', _DDD_CODE_RE.sub('', _strip_parens(clause_raw)))
        if not re.sub('[\\s・●■、。:：]+', '', stripped_ddd):
            return True
    if re.search('自分の墓地にカードが\\d+枚以上あれば、この呪文を\\[?[a-zA-Z0-9]+\\]?支払って唱えてもよい', clause_raw):
        return True
    if _DDD_ALT_GRAVE_RE.search(c) or _DDD_ALT_DISCARD_RE.search(c) or _DDD_ALT_TAP_FD_MANA_RE.search(c) or _DDD_GRANT_MANA_CIVS_RE.search(c) or _DDD_FROM_GRAVE_RE.search(c) or _DDD_FROM_MANA_RE.search(c) or ('D・D・D' in c and '攻撃するクリーチャーのコスト' in c):
        return True
    if _OPP_EOT_FREE_CAST_RE.search(c) or _GRANT_GRAVE_ABYSS_NIGHT_RUSH_CODE_RE.search(clause_raw) or _GRANT_GRAVE_ABYSS_NIGHT_RUSH_RE.search(clause_raw) or _ON_BREAK_REVIVE_ABYSS_RE.search(c) or _SELF_MANA_SUMMON_RE.search(clause_raw) or _GRAVE_CREATURE_COND_RE.search(c) or _POWER_PER_GRAVE_CREATURE_RE.search(c) or _OTHER_CREATURES_POWER_PLUS_RE.search(c):
        return True
    static_substrings = ('相手プレイヤーを攻撃できない', 'プレイヤーを攻撃できない', '自分のターンの終わりに、このクリーチャーをアンタップする', '自分のターンの終わりに、このクリーチャーをアンタップしてもよい', '攻撃できない効果を受けない', 'に「エスケープ」を与える', '相手は各ターン、クリーチャーを', '相手は各ターン、1体しかクリーチャーを出せない', '相手は各ターン、呪文を', '相手は各ターン、1回しか呪文を唱えられない', 'クリーチャーに攻撃される以外でゲームに負けない', '相手はゲームに勝てない', '自分がゲームに負ける時、かわりに', '相手のクリーチャーとバトルする時、かわりにそれを深淵送りにする', '自分のアビスが離れる時、かわりに自分の手札を2枚捨ててもよい', '自分のクリーチャーすべてに「スピードアタッカー」を与える', '自分の手札は捨てられない', 'このクリーチャーは攻撃されない', '手札がないプレイヤー1人につき、このクリーチャーのパワーを+', 'このクリーチャーの召喚コストを、クリーチャー1体につき', '自分の墓地にあるコストが異なるクリーチャー1体につき', 'シンパシー:自分の墓地またはマナゾーンにあるカード', '出たターンに相手プレイヤーを攻撃できる', '自分の山札の上から1枚を表向きでシールド化する', 'マナゾーンにある裏向きのカード1枚につき', '各ターンに1度、クリーチャーを自分のマナゾーンから召喚してもよい', 'このクリーチャーが離れる時または自分がゲームに負ける時、かわりに自分のマナゾーンにあるカードを5枚、墓地に置いてもよい', 'このクリーチャーが離れる時または自分がゲームに負ける時、かわりに自分の墓地にあるカードを4枚', '相手のクリーチャーが手札以外から出た時、それを持ち主のマナゾーンに置く', '自分のシールドを1つ墓地に置いてもよい', '自分のアビス・クリーチャーを召喚する時、コストを2少なくしてもよい', '「パワード・ブレイカー」を与える', 'このクリーチャーは攻撃できない', 'このクリーチャーはブロックされない', 'ブロックされず、相手に選ばれない', 'パワーが小さいクリーチャーにブロックされない', '相手に選ばれない', '可能なら毎ターン攻撃する', '可能ならこのクリーチャーを攻撃する', 'このクリーチャーをタップして出してもよい', 'このクリーチャーを自分の墓地から召喚してもよい', 'このクリーチャーを自分のマナゾーンから召喚してもよい', 'NEO進化クリーチャーとして召喚するなら、このクリーチャーの召喚コストを', 'バトル中、このクリーチャーのパワーを+', 'このクリーチャーの下にあるカード', '相手のクリーチャーは、相手の手札以外から出ない', '相手のエレメントは、相手の手札以外から出ない', '相手のエレメントは、実行以外の方法で出ない', '相手はコスト', '自分のターン中、自分の山札の上から', '輪廻∞', 'このクリーチャーが破壊される時、墓地のかわりに', '自分のクリーチャーが破壊される時、かわりに', '自分の進化クリーチャーが破壊される時、墓地に置くかわりに', '召喚コストを', '唱えるコストを', 'すべての文明を持つかのようにタップしてもよい', '攻撃できない効果を無視して攻撃できる', '「攻撃できない」効果を無視して攻撃できる', '出たターン、攻撃できない', '自分のシールドゾーンにあるこの', 'この呪文を自分のマナゾーンから唱えてもよい', 'このクリーチャーはすべてのバトルに勝つ', '可能ならこのクリーチャーを選ぶ', '相手のクリーチャーは自分を攻撃できない', '相手はクリーチャーを出せない', '自分の山札の上から召喚してもよい', 'パワーが0以下の間離れない', 'このクリーチャーだけなら、このクリーチャーは離れない', '自分の「EXライフ」シールドすべてに「S・トリガー」を与える', 'に「スピードアタッカー」を与える', 'に「ブロッカー」を与え', 'に「J・O・E', 'に「W・シンパシー', '自分のマナゾーンにあるカードは、すべての文明を持つ', '支払ってこの呪文を唱えてもよい', 'マナ武装', 'スペース・チャージ', 'このクリーチャーのパワーを+5000', 'パワーを∞にする', '攻撃先をこのクリーチャーまたは自分のタップしているクリーチャーに変更', 'かわりに自分のシールドを1つ手札に加えてもよい', 'かわりにそれを相手の超次元ゾーンに置く', 'かわりにそのカードを持ち主の山札の下に置く', '自分のターンに1度、ディスペクター・クリーチャーを自分の墓地から召喚', '自分のターンに1度、クリーチャーを1体、自分の墓地から召喚', '各ターンに1度、クリーチャーを自分の墓地から召喚', '自分のターン中、クリーチャーを1体、自分の墓地から召喚', '各ターン、クリーチャーを1体、自分のマナゾーンから召喚', '自分のターン中、タマシードを1つ、自分のマナゾーンから実行', '自分の山札の上からコストを支払わずに召喚してもよい', '支払って召喚してもよい', '支払って自分のマナゾーンから召喚してもよい', 'コストを支払う代わりに、呪文を', '実行するコストを', '進化するクリーチャーのコストを', 'D・D・D」コストを', '相手のクリーチャーはタップして出る', '相手のカードは、マナゾーンにタップして置かれ', '相手のカードはマナゾーンにタップして置かれる', 'このクリーチャーよりパワーが小さい相手のクリーチャーはタップして出る', 'このクリーチャーはタップして出る', 'このクリーチャーはタップして出て、自分のターンのはじめにアンタップしない', 'アンタップしているクリーチャーを攻撃できる', '相手のクリーチャーは可能なら攻撃する', '相手のクリーチャーが攻撃する時、可能ならクリーチャーを攻撃する', 'このクリーチャーはバトル中破壊されない', 'かわりにその能力はトリガーしない', '自身の山札を見れず、表向きにできない', '自身の山札から手札以外のゾーンにカードを置けない', '相手の墓地またはマナゾーンを離れず', '1度につき最大1つしかシールドをブレイクできない', '相手のクリーチャーの「ブレイカー」能力を無視する', '相手のターン中、', 'そのシールドを手札に加えるかわりに', '相手はそのシールドを手札に加えるかわりに墓地に置く', 'マナチャージステップのマナチャージを墓地から行ってもよい', '自分のタップしているクリーチャーすべてに「スレイヤー」を与える', '自分のクリーチャーすべてに「シールド・セイバー」を与える', 'すべての文明を持つかのように、その上に進化クリーチャーを置いてもよい', 'マナの数字を2にする', '自分がカードを引く時、かわりに', '自分がカードを引く時、自分の山札が3枚以下なら、かわりに', '自分の手札から捨てられる時、墓地に置くかわりに出してもよい', '相手がクリーチャーを選ぶ時、かわりに自分が選ぶ', '自分の他のクリーチャーがバトルする時、かわりにこのクリーチャーにバトルさせてもよい', '実行していなければ召喚できない', '含まれていなければ攻撃できない', 'かわりにこのシールドをブレイクさせてもよい', 'かわりにマナゾーンに置く', 'かわりにそのクリーチャーを墓地に置いてもよい', 'かわりに持ち主の墓地に置かれる', 'かわりにそのクリーチャーをマナゾーンに置く', 'かわりに自分のマナゾーンにあるカードを', 'かわりにこのクロスギアを外してもよい', 'かわりに自分の山札の上から5枚を墓地に置いてもよい', 'かわりにカードを3枚、自分の墓地から山札の下に', 'かわりに自分の墓地にあるカードを5枚シャッフルし、山札の下に', 'かわりに他のアビスを1つ破壊してもよい', 'かわりに自分の他のアビスを1つ破壊してもよい', 'コストを支払うかわりに、呪文を6枚、自分の墓地から好きな順序で山札の下に置いて', '墓地に置くかわりに手札に戻す', 'このクリーチャーのパワーを+', 'このクリーチャーのパワーを-', 'このクリーチャーのパワーを、', '自分のマナゾーンにあるカードを、すべての文明のカードとして扱う', '自分のマナゾーンにあるツインパクトカードは、すべての文明を持つ', '自分のシールドゾーンにあるコスト9以下の', '自分の他の多色クリーチャーすべてに', '相手は光ではない呪文を唱えられない', 'これが進化クリーチャーなら、自分のクリーチャーすべてに', 'これが進化クリーチャーなら、ブロック中', '自分のNEO進化クリーチャーは、カードが3枚以上含まれていて', 'このクリーチャーの下のカードが6枚以下なら、このクリーチャーはバトルを行えず、離れない', '相手のクリーチャーは、出たターンに攻撃できない', '自分または自分のクリーチャーを攻撃できない', '相手は各ターン1回しか呪文を唱えられない', '相手は各ターン1体しかクリーチャーを出せない', '攻撃できない能力を無視する', 'シールド・フォース', 'キズナ', 'バズレンダ')
    if any((sub in c for sub in static_substrings)):
        return True
    if card_type == 'CROSS_GEAR' and ('「スピードアタッカー」を与え' in c or 'コストを支払わずにそのクリーチャーにクロス' in c or '他のクリーチャー1体にコストを支払わずにクロス' in c):
        return True
    return False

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
        elif (m_alt_fd := _DDD_ALT_TAP_FD_MANA_RE.search(combined_norm)):
            ddd_alt_cost = f'TAP_FACE_DOWN_MANA_{int(m_alt_fd.group(1))}'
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
    elif hyper_mode:
        m_ht = re.search('ハイパーモード時[：:]([^）\\)]+)', combined_norm)
        if m_ht:
            hyper_text = m_ht.group(1).strip()
        else:
            m_blk = _HYPER_BLOCK_RE.search(combined_norm)
            if m_blk:
                hyper_text = m_blk.group(0).strip()
        if hyper_text:
            m_hp = re.search('パワー\\s*(\\d+)', hyper_text)
            if m_hp:
                hyper_power = int(m_hp.group(1))
    if hyper_text:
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
    grant_grave_abyss_night_rush_cost: int | None = None
    grant_grave_abyss_night_rush_civs = Civ.NONE
    m_grant_nr_code = _GRANT_GRAVE_ABYSS_NIGHT_RUSH_CODE_RE.search(combined_norm)
    if m_grant_nr_code:
        grant_grave_abyss_night_rush_civs = _parse_ddd_civ_code(m_grant_nr_code.group(1))
        grant_grave_abyss_night_rush_cost = int(m_grant_nr_code.group(2))
    else:
        m_grant_nr = _GRANT_GRAVE_ABYSS_NIGHT_RUSH_RE.search(combined_norm)
        if m_grant_nr:
            grant_grave_abyss_night_rush_civs = _parse_jp_civs(m_grant_nr.group(1))
            grant_grave_abyss_night_rush_cost = int(m_grant_nr.group(2))
    night_rush_cost: int | None = None
    night_rush_civs = Civ.NONE
    nr_scan = _GRANT_GRAVE_ABYSS_NIGHT_RUSH_CODE_RE.sub('', _GRANT_GRAVE_ABYSS_NIGHT_RUSH_RE.sub('', combined_norm))
    m_nr_code = _NIGHT_RUSH_CODE_RE.search(nr_scan)
    if m_nr_code:
        night_rush_civs = _parse_ddd_civ_code(m_nr_code.group(1))
        night_rush_cost = int(m_nr_code.group(2))
    else:
        m_nr = _NIGHT_RUSH_RE.search(nr_scan)
        if m_nr:
            night_rush_civs = _parse_jp_civs(m_nr.group(1))
            night_rush_cost = int(m_nr.group(2))
    stay_burst = bool(_STAY_BURST_RE.search(base_kw_text))
    counterattack_cost: int | None = None
    counterattack_civs = Civ.NONE
    m_ca_code = _COUNTERATTACK_CODE_RE.search(combined_norm)
    if m_ca_code:
        counterattack_civs = _parse_ddd_civ_code(m_ca_code.group(1))
        counterattack_cost = int(m_ca_code.group(2))
    else:
        m_ca = _COUNTERATTACK_RE.search(combined_norm)
        if m_ca:
            counterattack_civs = _parse_jp_civs(m_ca.group(1))
            counterattack_cost = int(m_ca.group(2))
    shield_trigger_plus = bool(_SHIELD_TRIGGER_PLUS_RE.search(combined_clean))
    battle_send_to_abyss = '相手のクリーチャーとバトルする時、かわりにそれを深淵送りにする' in combined_clean
    abyss_leave_discard_2 = '自分のアビスが離れる時、かわりに自分の手札を2枚捨ててもよい' in combined_clean
    m_ob_rev = _ON_BREAK_REVIVE_ABYSS_RE.search(combined_clean)
    on_break_revive_abyss_max_cost = int(m_ob_rev.group(1)) if m_ob_rev else None
    grant_all_creatures_sa = '自分のクリーチャーすべてに「スピードアタッカー」を与える' in combined_clean
    hand_discard_immune = '自分の手札は捨てられない' in combined_clean
    cant_be_attacked = 'このクリーチャーは攻撃されない' in base_creature_text
    m_empty_pw = re.search('手札がないプレイヤー1人につき、このクリーチャーのパワーを\\+(\\d+)する', combined_clean)
    power_bonus_per_empty_hand_player = int(m_empty_pw.group(1)) if m_empty_pw else 0
    m_cost_cr = re.search('このクリーチャーの召喚コストを、クリーチャー1体につき(\\d+)少なくする', combined_clean)
    cost_minus_per_creature = int(m_cost_cr.group(1)) if m_cost_cr else 0
    m_cost_gr = re.search('自分の墓地にあるコストが異なるクリーチャー1体につき(\\d+)少なくする', combined_clean)
    cost_minus_per_distinct_grave_creature_cost = int(m_cost_gr.group(1)) if m_cost_gr else 0
    sympathy_grave_and_mana = 'シンパシー:自分の墓地またはマナゾーンにあるカード' in combined_clean
    can_attack_player_on_enter = '出たターンに相手プレイヤーを攻撃できる' in combined_clean
    memotta_copy_from_shield = '自分の山札の上から1枚を表向きでシールド化する' in combined_clean and 'このクリーチャーはそのクリーチャーになり' in combined_clean
    m_cs = _CRYSTAL_SOUL_RE.search(combined_clean)
    crystal_soul = int(m_cs.group(1)) if m_cs else 0
    eternal_k = 3 if _ETERNAL_K_RE.search(combined_clean) else 0
    opp_low_cost_cant_attack_by_face_down_mana = '自分のマナゾーンにある裏向きのカードの枚数以下のコストを持つ相手のクリーチャーは、自分または自分のクリーチャーを攻撃できない' in combined_clean
    m_nc = _NINJA_CHANGE_RE.search(base_kw_text)
    ninja_change_cost = int(m_nc.group(1)) if m_nc else None
    m_pgc = _POWER_PER_GRAVE_CREATURE_RE.search(combined_clean)
    power_bonus_per_grave_creature = int(m_pgc.group(1)) if m_pgc else 0
    civil_count_threshold = 0
    civil_count_civ = Civ.NONE
    cc_opp_enters_tapped = False
    cc_opp_tapped_power_minus = 0
    cc_opp_tapped_breakers_minus = 0
    cc_on_draw_opp_discard = False
    cc_on_shield_leave_break_opp = False
    cc_mill_self_revive = False
    for m_cc in _CIVIL_COUNT_RE.finditer(combined_clean):
        civil_count_threshold = int(m_cc.group(1))
        cc_body = m_cc.group(2)
        if '闇の' in cc_body:
            civil_count_civ |= Civ.DARKNESS
        elif '光の' in cc_body:
            civil_count_civ |= Civ.LIGHT
        elif '水の' in cc_body:
            civil_count_civ |= Civ.WATER
        elif '火の' in cc_body:
            civil_count_civ |= Civ.FIRE
        elif '自然の' in cc_body:
            civil_count_civ |= Civ.NATURE
        if '相手のクリーチャーはタップして出る' in cc_body:
            cc_opp_enters_tapped = True
        m_pm = re.search('相手のタップ(?:されている|している)クリーチャー(?:すべて)?のパワーを[-−ー](\\d+)', cc_body)
        if m_pm:
            cc_opp_tapped_power_minus = int(m_pm.group(1))
        if 'シールドを1つ少なくブレイクする' in cc_body:
            cc_opp_tapped_breakers_minus = 1
        if '自分がカードを引いた時' in cc_body and '手札を1枚選び、捨てる' in cc_body:
            cc_on_draw_opp_discard = True
        if '自分のシールドが離れた時' in cc_body and '相手のシールドを1つブレイク' in cc_body:
            cc_on_shield_leave_break_opp = True
        if '自分の山札から墓地に置かれた時' in cc_body and '自分の墓地から出してもよい' in cc_body:
            cc_mill_self_revive = True
    m_opp_p = _OTHER_CREATURES_POWER_PLUS_RE.search(combined_clean)
    other_creatures_power_plus = int(m_opp_p.group(1)) if m_opp_p else 0
    other_creatures_powered_breaker = '自分の他のクリーチャーすべて' in combined_clean and '「パワード・ブレイカー」を与える' in combined_clean
    dimension_cell_part = '境界主クゥオーン・ゲルド' in combined_clean and '合体させ' in combined_clean
    kuon_geldo_attack_bottom_3 = name == '境界主クゥオーン・ゲルド' or ('自身のエレメントを1つと、手札とマナゾーンにある自身のカードを1枚ずつ選び' in combined_clean and name == '境界主クゥオーン・ゲルド')
    leave_or_lose_replace_grave_to_deck_bottom = 4 if name == '境界主クゥオーン・ゲルド' and 'かわりに自分の墓地にあるカードを4枚、シャッフルして山札の下に置いてもよい' in combined_clean else 0
    m_gtc = _GRAVE_CREATURE_COND_RE.search(combined_clean)
    grave_threshold_creature = int(m_gtc.group(1)) if m_gtc else 0
    self_mana_summon_min_grave: int | None = None
    self_mana_summon_cost: int | None = None
    self_mana_summon_civs = Civ.NONE
    m_sms = _SELF_MANA_SUMMON_RE.search(combined_norm)
    if m_sms:
        self_mana_summon_min_grave = int(m_sms.group(1))
        self_mana_summon_civs = _parse_jp_civs(m_sms.group(2))
        self_mana_summon_cost = int(m_sms.group(3))
    grant_mana_summon_once_per_turn = '各ターンに1度、クリーチャーを自分のマナゾーンから召喚してもよい' in combined_clean
    leave_or_lose_replace_mana_to_grave = 5 if 'このクリーチャーが離れる時または自分がゲームに負ける時、かわりに自分のマナゾーンにあるカードを5枚、墓地に置いてもよい' in combined_clean else 0
    meta_non_hand_opp_to_mana = '相手のクリーチャーが手札以外から出た時、それを持ち主のマナゾーンに置く' in combined_clean
    once_per_turn_shield_to_grave_cost_minus = 2 if '自分のシールドを1つ墓地に置いてもよい' in combined_clean and '召喚コストを2少なくする' in combined_clean else 0
    sacrifice_for_abyss_cost_minus = 2 if '自分のアビス・クリーチャーを召喚する時、コストを2少なくしてもよい' in combined_clean and 'このクリーチャーを破壊する' in combined_clean else 0
    m_sas = re.search('ササゲール\\s*(\\d+)', combined_clean)
    sasageru = int(m_sas.group(1)) if m_sas else 0
    m_cr = re.search('超魂レイド', combined_clean)
    chokon_raid = 3 if m_cr else 0
    m_jc = re.search('Jクライム\\s*(\\d+)', combined_clean)
    j_climb = int(m_jc.group(1)) if m_jc else 0
    m_jb = re.search('Jビッグ\\s*(\\d+)', combined_clean)
    j_big = int(m_jb.group(1)) if m_jb else 0
    m_jch = re.search('Jチェンジ\\s*(\\d+)', combined_clean)
    j_change = int(m_jch.group(1)) if m_jch else 0
    m_joe = re.search('J・O・E\\s*(\\d+)', combined_clean)
    joe_cost_minus = int(m_joe.group(1)) if m_joe else 0
    smash_burst = 'スマッシュ・バースト' in combined_clean
    recycle = bool(re.search('(?:^|[■・●\\n])\\s*リサイクル', combined_clean))
    charger = bool(re.search('(?:^|[■・●\\n])\\s*チャージャー', combined_clean))
    m_sab = re.search('セイバー\\s*[:：]\\s*([^\\n。■]+)', combined_clean)
    saber_target = m_sab.group(1).strip() if m_sab else ''
    shield_saber = 'シールド・セイバー' in combined_clean
    m_sym = re.search('(?:W・|ダブル・)?シンパシー\\s*[:：]\\s*([^\\n。■]+)', combined_clean)
    sympathy_target = m_sym.group(1).strip() if m_sym else ''
    sympathy_double = bool(re.search('(?:W・|ダブル・)シンパシー\\s*[:：]', combined_clean))
    alt_cast_grave_min = 0
    alt_cast_cost: int | None = None
    alt_cast_civs = Civ.NONE
    m_ac = re.search('自分の墓地にカードが(\\d+)枚以上あれば、この呪文を\\[([a-zA-Z]+)(\\d+)\\]支払って唱えてもよい', combined_norm)
    if m_ac:
        alt_cast_grave_min = int(m_ac.group(1))
        alt_cast_civs = _parse_ddd_civ_code(m_ac.group(2))
        alt_cast_cost = int(m_ac.group(3))
    kirifudash_cost: int | None = None
    kirifudash_civs = Civ.NONE
    m_kd_code = re.search('キリフダッシュ\\s*\\[([a-zA-Z]+)(\\d+)\\]', combined_norm)
    if m_kd_code:
        kirifudash_civs = _parse_ddd_civ_code(m_kd_code.group(1))
        kirifudash_cost = int(m_kd_code.group(2))
    else:
        m_kd_jp = re.search('キリフダッシュ\\s*\\[([^\\]]*)\\((\\d+)\\)\\]', combined_norm)
        if m_kd_jp:
            kirifudash_civs = _parse_jp_civs(m_kd_jp.group(1))
            kirifudash_cost = int(m_kd_jp.group(2))
    null_breaker = 'ヌル・ブレイカー' in combined_clean
    m_pa = re.search('パワーアタッカー\\s*[+＋](\\d+)', combined_clean)
    power_attacker = int(m_pa.group(1)) if m_pa else 0
    m_pb = re.search('パワード・ブロッカー\\s*[+＋](\\d+)', combined_clean)
    powered_blocker = int(m_pb.group(1)) if m_pb else 0
    m_bpb = re.search('バトル中、このクリーチャーのパワーを[+＋](\\d+)', combined_clean)
    battle_power_bonus = int(m_bpb.group(1)) if m_bpb else 0
    cant_attack = 'このクリーチャーは攻撃できない' in combined_clean
    unblockable = bool(re.search('ブロックされ(?:ない|ず)', combined_clean))
    untargetable = '相手に選ばれない' in combined_clean and 'これよりコストが小さいカードの効果によって、相手に選ばれない' not in combined_clean and ('これよりコストが小さい相手の' not in combined_clean)
    must_attack = '可能なら毎ターン攻撃する' in combined_clean
    must_be_attacked = '可能ならこのクリーチャーを攻撃する' in combined_clean
    may_enter_tapped = 'このクリーチャーをタップして出してもよい' in combined_clean
    summon_from_grave = 'このクリーチャーを自分の墓地から召喚してもよい' in combined_clean or 'さらに、自分の墓地から召喚してもよい' in combined_clean
    summon_from_mana = 'このクリーチャーを自分のマナゾーンから召喚してもよい' in combined_clean
    m_neo_m = re.search('NEO進化クリーチャーとして召喚するなら、このクリーチャーの召喚コストを(\\d+)少なくする', combined_clean)
    neo_cost_minus = int(m_neo_m.group(1)) if m_neo_m else 0
    m_pbu = re.search('このクリーチャーの下にあるカード1枚につき、このクリーチャーのパワーを[+＋](\\d+)', combined_clean)
    power_bonus_per_under_card = int(m_pbu.group(1)) if m_pbu else 0
    static_power_bonus = 0
    m_spb = re.search('(?:^|[■\\n])\\s*このクリーチャーのパワーを[+＋](\\d+)する', combined_clean)
    if m_spb:
        static_power_bonus = int(m_spb.group(1))
    cost_reduction_amount = 0
    cost_reduction_target = ''
    _non_ssx_clean = combined_clean.split('超魂X')[0]
    for m_cr_gen in re.finditer('自分の、?([^。■\\n]*?)(?:召喚|唱える)コストを(\\d+)少なくする', _non_ssx_clean):
        tgt_raw = m_cr_gen.group(1).strip()
        if 'このクリーチャー' in tgt_raw or 'この呪文' in tgt_raw or 'マナ武装' in tgt_raw:
            continue
        cost_reduction_target = tgt_raw
        cost_reduction_amount = int(m_cr_gen.group(2))
        break
    leave_replacement_dest = ''
    if '破壊される時、墓地のかわりにマナゾーンに置' in combined_clean:
        leave_replacement_dest = 'MANA'
    elif '破壊される時、かわりに手札に戻すかマナゾーンに置' in combined_clean:
        leave_replacement_dest = 'HAND'
    elif '破壊される時、墓地に置くかわりにシールド化' in combined_clean and '自分の進化クリーチャーが破壊される時' not in combined_clean and ('自分の他のクリーチャーが破壊される時' not in combined_clean):
        leave_replacement_dest = 'SHIELD'
    meta_no_non_hand_enter = bool(re.search('相手の(?:クリーチャー|エレメント)は、(?:相手の手札以外から出ない|実行以外の方法で出ない)', combined_clean))
    meta_spell_lock_max_cost: int | None = None
    m_slock = re.search('相手はコスト(\\d+)以下の呪文を唱えられない', combined_clean)
    if m_slock:
        meta_spell_lock_max_cost = int(m_slock.group(1))
    m_peek = re.search('自分のターン中、自分の山札の上から(\\d+)枚をいつでも見てもよい', combined_clean)
    peek_top_deck = int(m_peek.group(1)) if m_peek else 0
    rinne_infinity = '輪廻∞' in combined_clean
    space_charge_civs = Civ.NONE
    if 'スペース・チャージ' in combined_clean:
        space_charge_civs = _parse_jp_civs(combined_clean) or Civ.DARKNESS
    m_ma = re.search('マナ武装\\s*(\\d+)([^。\\n]*)', combined_clean)
    mana_arms_threshold = int(m_ma.group(1)) if m_ma else 0
    mana_arms_civ = _parse_jp_civs(m_ma.group(2)) if m_ma else Civ.NONE
    all_mana_all_civs = 'すべての文明を持つかのようにタップしてもよい' in combined_clean or '自分のマナゾーンにあるカードは、すべての文明を持つ' in combined_clean
    if 'エクストラEXライフ' in combined_clean:
        ex_life = True
    fushigiverse_cost: int | None = None
    fushigiverse_civs = Civ.NONE
    m_fv = re.search('フシギバース\\s*\\[([a-zA-Z]+)(\\d+)\\]', combined_norm)
    if m_fv:
        fushigiverse_civs = _parse_ddd_civ_code(m_fv.group(1))
        fushigiverse_cost = int(m_fv.group(2))
    galaxhield_cost: int | None = None
    galaxhield_civs = Civ.NONE
    m_gs = re.search('ギャラクシールド\\s*\\[([a-zA-Z]+)(\\d+)\\]', combined_norm)
    if m_gs:
        galaxhield_civs = _parse_ddd_civ_code(m_gs.group(1))
        galaxhield_cost = int(m_gs.group(2))
    vividraw_cost: int | None = None
    vividraw_civs = Civ.NONE
    m_vr = re.search('ビビッドロー\\s*\\[([a-zA-Z]+)(\\d+)\\]', combined_norm)
    if m_vr:
        vividraw_civs = _parse_ddd_civ_code(m_vr.group(1))
        vividraw_cost = int(m_vr.group(2))
    buzzrender_cost: int | None = None
    buzzrender_civs = Civ.NONE
    m_br = re.search('バズレンダ\\s*\\[([a-zA-Z]+)(\\d+)\\]', combined_norm)
    if m_br:
        buzzrender_civs = _parse_ddd_civ_code(m_br.group(1))
        buzzrender_cost = int(m_br.group(2))
    m_mc = re.search('ムゲンクライム\\s*(\\d+)', combined_clean)
    mugen_climb = int(m_mc.group(1)) if m_mc else 0
    m_mb = re.search('マジボンバー\\s*(\\d+)', combined_clean)
    majik_bomber = int(m_mb.group(1)) if m_mb else 0
    m_bad = re.search('B・A・D\\s*(\\d+)', combined_clean)
    bad_cost_minus = int(m_bad.group(1)) if m_bad else 0
    m_ac = re.search('アタック・チャンス\\s*[:：]\\s*([^\\n。■]+)', combined_clean)
    attack_chance_cond = m_ac.group(1).strip() if m_ac else ''
    rev_zero_trigger = '革命0トリガー' in combined_clean
    shield_go = 'シールド・ゴー' in combined_clean
    eternal_omega = 'エターナル・Ω' in combined_clean
    soul_shift = 'ソウルシフト' in combined_clean
    kizuna = 'キズナ' in combined_clean
    shield_force = 'シールド・フォース' in combined_clean
    conditional_shield_trigger = bool(re.search('自分のシールドゾーンにあるこの[^。]+に「S・トリガー」を与える', combined_clean))
    cast_from_mana = 'この呪文を自分のマナゾーンから唱えてもよい' in combined_clean
    win_all_battles = 'このクリーチャーはすべてのバトルに勝つ' in combined_clean
    must_be_chosen = '可能ならこのクリーチャーを選ぶ' in combined_clean
    opp_cant_attack_player = '相手のクリーチャーは自分を攻撃できない' in combined_clean
    summon_from_deck_top = '自分の山札の上から召喚してもよい' in combined_clean
    opp_no_creature_on_attack = 'このクリーチャーの攻撃中、相手はクリーチャーを出せない' in combined_clean
    conditional_leave_immunity = 'パワーが0以下の間離れない' in combined_clean or 'このクリーチャーだけなら、このクリーチャーは離れない' in combined_clean
    grant_all_creatures_blocker = '自分の他のクリーチャーすべてに「ブロッカー」を与え' in combined_clean
    grant_shield_st = '「EXライフ」シールドすべてに「S・トリガー」を与える' in combined_clean or '自分のシールドゾーンにあるコスト9以下の' in combined_clean
    m_gz = re.search('G・ゼロ\\s*[:：]\\s*([^\\n。■]+)', combined_clean)
    g_zero_cond = m_gz.group(1).strip() if m_gz else ''
    alt_summon_cost: int | None = None
    alt_summon_civs = Civ.NONE
    m_asc = re.search('\\[([a-zA-Z]+)(\\d+)\\]支払って(?:自分のマナゾーンから)?(?:召喚|唱え)してもよい', combined_norm)
    if m_asc:
        alt_summon_civs = _parse_ddd_civ_code(m_asc.group(1))
        alt_summon_cost = int(m_asc.group(2))
    base_static_clean = _strip_parens(_normalize(str(sides[0].get('text', '') or ''))) if hyper_mode and sides and (len(sides) >= 2) and (str(sides[1].get('card_type', '')) == 'CREATURE') else combined_clean
    hyper_static_clean = _strip_parens(_normalize(hyper_text)) if hyper_text else ''
    opp_mana_enters_tapped = bool(re.search('相手のカードは(?:、)?マナゾーンにタップして置かれ', base_static_clean))
    opp_smaller_creature_enters_tapped = 'このクリーチャーよりパワーが小さい相手のクリーチャーはタップして出る' in base_static_clean
    opp_creature_enters_tapped = not opp_smaller_creature_enters_tapped and (not cc_opp_enters_tapped) and bool(re.search('相手の(?:クリーチャー|カード)は(?:、)?(?:バトルゾーンに)?タップして出る', base_static_clean))
    hyper_opp_mana_enters_tapped = bool(re.search('相手のカードは(?:、)?マナゾーンにタップして置かれ', hyper_static_clean))
    hyper_opp_bz_enters_tapped = bool(re.search('(?:バトルゾーンにタップして出る|相手の(?:クリーチャー|カード)は(?:、)?タップして出る)', hyper_static_clean))
    hyper_self_revive_tapped = bool(re.search('破壊された時、(?:自分の)?墓地からタップして出してもよい', hyper_static_clean))
    opp_enters_tapped = opp_creature_enters_tapped
    enters_tapped = 'このクリーチャーはタップして出る' in combined_clean or 'このクリーチャーはタップして出て' in combined_clean
    can_attack_untapped = 'アンタップしているクリーチャーを攻撃できる' in combined_clean
    opp_must_attack = '相手のクリーチャーは可能なら攻撃する' in combined_clean or '可能ならクリーチャーを攻撃する' in combined_clean
    indestructible_in_battle = 'このクリーチャーはバトル中破壊されない' in combined_clean
    opp_trigger_lock = 'かわりにその能力はトリガーしない' in combined_clean
    opp_deck_lock = '自身の山札を見れず、表向きにできない' in combined_clean or '自身の山札から手札以外のゾーンにカードを置けない' in combined_clean or '相手の墓地またはマナゾーンを離れず' in combined_clean
    m_tax = re.search('相手の、[^。]*?コストを(\\d+)多くする', combined_clean)
    opp_cost_tax = int(m_tax.group(1)) if m_tax else 0
    opp_max_breakers: int | None = 1 if '最大1つしかシールドをブレイクできない' in combined_clean or '「ブレイカー」能力を無視する' in combined_clean else None
    m_otpb = re.search('相手のターン中、[^。]*?パワーを[+＋](\\d+)', combined_clean)
    opp_turn_power_bonus = int(m_otpb.group(1)) if m_otpb else 0
    shield_burn_on_break = ''
    if 'シールドを手札に加えるかわりに墓地に置く' in combined_clean:
        shield_burn_on_break = 'GRAVE'
    elif 'シールドを手札に加えるかわりに持ち主の山札の下に置く' in combined_clean:
        shield_burn_on_break = 'DECK_BOTTOM'
    mana_charge_from_grave = 'マナチャージを墓地から行ってもよい' in combined_clean
    grant_tapped_slayer = '自分のタップしているクリーチャーすべてに「スレイヤー」を与える' in combined_clean
    grant_shield_saber_all = '自分のクリーチャーすべてに「シールド・セイバー」を与える' in combined_clean
    evolve_any_civ = 'すべての文明を持つかのように、その上に進化クリーチャーを置いてもよい' in combined_clean
    double_mana_value = 'マナの数字を2にする' in combined_clean
    draw_replacement = 'DRAW2' if '自分がカードを引く時、かわりにカードを2枚' in combined_clean else 'GRAVE_RECOVER' if '自分がカードを引く時、自分の山札が3枚以下' in combined_clean else ''
    discard_replacement_play = '自分の手札から捨てられる時、墓地に置くかわりに出してもよい' in combined_clean
    opp_choice_steal = '相手がクリーチャーを選ぶ時、かわりに自分が選ぶ' in combined_clean
    battle_redirect_self = '自分の他のクリーチャーがバトルする時、かわりにこのクリーチャーにバトルさせてもよい' in combined_clean
    summon_restriction = 'NON_CREATURE_FIRST' if '実行していなければ召喚できない' in combined_clean else 'UNDER_3' if '含まれていなければ攻撃できない' in combined_clean else ''
    shield_break_redirect = 'かわりにこのシールドをブレイクさせてもよい' in combined_clean
    opp_enter_replacement_dest = ''
    if '相手のクリーチャーが出る時' in combined_clean and '墓地に置' in combined_clean:
        opp_enter_replacement_dest = 'GRAVE'
    elif ('相手のクリーチャーが召喚以外の方法で出る時' in combined_clean or 'マナゾーンにあるカードの枚数よりコストが大きい相手のクリーチャーが出る時' in combined_clean) and 'マナゾーンに置' in combined_clean:
        opp_enter_replacement_dest = 'MANA'
    power_mod_dynamic = ''
    if 'マナゾーンにあるカード1枚につき' in combined_clean and 'パワーを+' in combined_clean:
        power_mod_dynamic = 'MANA_1000'
    elif '自分のシールド1つにつき' in combined_clean and 'パワーを-' in combined_clean:
        power_mod_dynamic = 'SHIELD_MINUS_2000'
    elif '含まれるカード1枚につき' in combined_clean and 'パワーを+' in combined_clean:
        power_mod_dynamic = 'STACK_2000'
    elif '墓地にあるアビス・カード1枚につき' in combined_clean:
        power_mod_dynamic = 'GRAVE_ABYSS_2000'
    elif '墓地にある火のカード1枚につき' in combined_clean:
        power_mod_dynamic = 'GRAVE_FIRE_1000'
    elif '墓地にあるカード1枚につき、このクリーチャーのパワーを+' in combined_clean:
        power_mod_dynamic = 'GRAVE_ALL_1000'
    elif '自分の手札1枚につき、このクリーチャーのパワーを+' in combined_clean:
        power_mod_dynamic = 'HAND_1000'
    elif '自分のクリーチャーが3体以上あれば' in combined_clean and 'パワーを+' in combined_clean:
        power_mod_dynamic = 'ALLIES3_6000'
    elif 'ブロック中、このクリーチャーのパワーを+' in combined_clean:
        power_mod_dynamic = 'BLOCK_10000'
    elif 'カードが3枚以上含まれていれば、このクリーチャーのパワーを+' in combined_clean:
        power_mod_dynamic = 'STACK3_10000'
    m_dddr = re.search('D・D・D」コストを(\\d+)少なくする', combined_clean)
    ddd_cost_reduction = int(m_dddr.group(1)) if m_dddr else 0
    m_evor = re.search('進化するクリーチャーのコストを(\\d+)少なくする', combined_clean)
    evo_cost_reduction = int(m_evor.group(1)) if m_evor else 0
    mode_count = 0
    mode_allow_repeat = False
    mode_trigger = ''
    modes: tuple[tuple[str, tuple[EffectAction, ...]], ...] = ()
    actions: list[EffectAction] = []
    hyper_actions: list[EffectAction] = []
    ssx_actions: list[EffectAction] = []
    st_plus_actions: list[EffectAction] = []
    ssx_blocker = False
    ssx_slayer = False
    ssx_speed_attacker = False
    ssx_neo_cost_minus_1 = False
    ssx_cost_protection = False
    ssx_unblockable = False
    ssx_power_bonus = 0
    ssx_leave_under_to_grave = False
    ssx_grant_mana_summon = False
    ssx_grant_grave_summon = False
    ssx_spell_untargetable = False
    ssx_leave_tap_replace = False
    ssx_leave_to_mana_replace = False
    ssx_leave_shield_to_hand = False
    ssx_grant_shield_st = False
    ssx_on_evolve_mach_fighter = False
    ssx_shield_leave_under_to_grave = False
    ssx_counter_non_creature_to_mana = False
    seen_keys: set[tuple[Any, ...]] = set()
    seen_hyper_keys: set[tuple[Any, ...]] = set()
    seen_ssx_keys: set[tuple[Any, ...]] = set()
    seen_st_plus_keys: set[tuple[Any, ...]] = set()

    def _collect_into(target_list: list[EffectAction], seen: set[tuple[Any, ...]], act: EffectAction) -> None:
        key = (act.trigger, act.op, act.count, act.look_n, act.max_power, act.max_cost, act.amount, act.optional, act.up_to, act.require_prev_success)
        if key not in seen:
            seen.add(key)
            target_list.append(act)
    in_ssx = False
    total_clauses = 0
    unparsed_clauses: list[str] = []
    for side_idx, (s_type, s_norm) in enumerate(side_entries):
        is_hyper_side = hyper_mode and side_idx >= 1 and (s_type == 'CREATURE')
        in_ssx = False
        scan_norm = _HYPER_BLOCK_RE.sub('', s_norm) if not is_hyper_side and s_type == 'CREATURE' and hyper_mode else s_norm
        if dimension_cell_part and name != '境界主クゥオーン・ゲルド' and ('[境界主クゥオーン・ゲルド]' in scan_norm):
            scan_norm = scan_norm.split('[境界主クゥオーン・ゲルド]', 1)[0]
        _eff_s_type = 'SPELL' if dimension_cell_part and name != '境界主クゥオーン・ゲルド' and (s_type != 'SPELL') else s_type
        clause_pairs: list[tuple[str, str]] = []
        _tp_hdr_re = '\\n\\s*\\[[^\\]]+\\]\\s*(?:\\n|$)' if is_twinpact else '\\n\\s*\\[[^\\]]+/[^\\]]+\\]\\s*(?:\\n|$)'
        if _eff_s_type != 'SPELL' and (not hyper_mode) and re.search(_tp_hdr_re, scan_norm):
            _tp_parts = re.split(_tp_hdr_re, scan_norm, maxsplit=1)
            for _cl in _split_clauses(_tp_parts[0]):
                clause_pairs.append((_eff_s_type, _cl))
            for _cl in _split_clauses(_tp_parts[1]):
                clause_pairs.append(('SPELL', _cl))
        else:
            for _cl in _split_clauses(scan_norm):
                clause_pairs.append((_eff_s_type, _cl))
        for cur_s_type, clause in clause_pairs:
            if clause.startswith('超魂X'):
                in_ssx = True
                _ssx_rem = re.sub('【[^】]*ソウル】', '', _strip_parens(clause).replace('超魂X', '', 1)).strip()
                if not _ssx_rem:
                    continue
                clause = _ssx_rem
            if in_ssx:
                c_clean = _strip_parens(clause)
                if not c_clean.strip():
                    continue
                total_clauses += 1
                ssx_matched = False
                if 'ブロッカー' in c_clean:
                    ssx_blocker = True
                    ssx_matched = True
                if 'スレイヤー' in c_clean:
                    ssx_slayer = True
                    ssx_matched = True
                if 'スピードアタッカー' in c_clean and '与え' not in c_clean:
                    ssx_speed_attacker = True
                    ssx_matched = True
                if 'コストを1少なく' in c_clean or 'コストを１少なく' in c_clean:
                    ssx_neo_cost_minus_1 = True
                    ssx_matched = True
                if 'これよりコストが小さい' in c_clean or ('選べない' in c_clean and 'コスト' in c_clean):
                    ssx_cost_protection = True
                    ssx_matched = True
                if 'ブロックされない' in c_clean:
                    ssx_unblockable = True
                    ssx_matched = True
                m_ssx_pw = re.search('パワーを[+＋](\\d+)', c_clean)
                if m_ssx_pw:
                    ssx_power_bonus = max(ssx_power_bonus, int(m_ssx_pw.group(1)))
                    ssx_matched = True
                if 'カードがこれの下にあれば、かわりに下にあるカードをすべて墓地に置く' in c_clean:
                    ssx_leave_under_to_grave = True
                    ssx_matched = True
                if '自分のマナゾーンから' in c_clean and ('召喚してもよい' in c_clean or '実行してもよい' in c_clean):
                    ssx_grant_mana_summon = True
                    ssx_matched = True
                if '自分の墓地から召喚してもよい' in c_clean:
                    ssx_grant_grave_summon = True
                    ssx_matched = True
                if '呪文によってこのクリーチャーを選べない' in c_clean:
                    ssx_spell_untargetable = True
                    ssx_matched = True
                if 'かわりにこれをタップしてもよい' in c_clean:
                    ssx_leave_tap_replace = True
                    ssx_matched = True
                if 'かわりにタップしてマナゾーンに置いてもよい' in c_clean:
                    ssx_leave_to_mana_replace = True
                    ssx_matched = True
                if 'かわりに自分のシールドを1つ手札に加えてもよい' in c_clean:
                    ssx_leave_shield_to_hand = True
                    ssx_matched = True
                if 'シールドゾーンにある' in c_clean and '「S・トリガー」を与える' in c_clean:
                    ssx_grant_shield_st = True
                    ssx_matched = True
                if '進化元になる時' in c_clean and 'マッハファイター' in c_clean:
                    ssx_on_evolve_mach_fighter = True
                    ssx_matched = True
                if '自分のシールドが離れる時' in c_clean and '下にあるカードをすべて墓地に置' in c_clean:
                    ssx_shield_leave_under_to_grave = True
                    ssx_matched = True
                if '相手がクリーチャーではないカードを実行する時' in c_clean and 'マナゾーンに置' in c_clean:
                    ssx_counter_non_creature_to_mana = True
                    ssx_matched = True
                trigs = _detect_triggers(c_clean, cur_s_type)
                ssx_found = _parse_actions_from_clause(c_clean, trigs)
                for act in ssx_found:
                    _collect_into(ssx_actions, seen_ssx_keys, act)
                if not ssx_matched and (not ssx_found) and (not _is_clause_covered_by_static_or_keyword(clause, c_clean, cur_s_type)):
                    unparsed_clauses.append(f'[超魂X] {c_clean.strip()}')
                continue
            if '▶' in clause and _RE_MODE_HEADER.search(clause):
                mc, mr, mp = _parse_mode_clause(clause)
                if mc > 0 and mode_count == 0:
                    mode_count, mode_allow_repeat, modes = (mc, mr, mp)
                    _m_hdr = _strip_parens(clause.split('▶')[0])
                    if '下を離れた時' in _m_hdr:
                        mode_trigger = 'ON_UNDER_LEAVE'
                    elif '攻撃する時' in _m_hdr:
                        mode_trigger = 'ON_ATTACK'
                    elif '攻撃の終わり' in _m_hdr:
                        mode_trigger = 'ON_ATTACK_END'
                    elif '破壊された時' in _m_hdr:
                        mode_trigger = 'ON_DESTROY'
                    elif 'ターンの終わり' in _m_hdr:
                        mode_trigger = 'ON_TURN_END'
                    elif cur_s_type == 'SPELL':
                        mode_trigger = 'SPELL_RESOLVE'
                    else:
                        mode_trigger = 'ON_PLAY'
                if mp:
                    for m_label, m_acts in mp:
                        total_clauses += 1
                        if not m_acts:
                            unparsed_clauses.append(f'[MODE] {m_label}')
                else:
                    total_clauses += 1
                    unparsed_clauses.append(_strip_parens(clause).strip())
                continue
            clause_clean = clause if '超魂レイド' in clause else _strip_parens(clause)
            if not clause_clean.strip():
                continue
            total_clauses += 1
            if clause_clean.startswith('シビルカウント'):
                cc_covered = cc_opp_enters_tapped or cc_opp_tapped_power_minus > 0 or cc_opp_tapped_breakers_minus > 0 or cc_on_draw_opp_discard or cc_on_shield_leave_break_opp or cc_mill_self_revive
                if not cc_covered:
                    unparsed_clauses.append(clause_clean.strip())
                continue
            if dimension_cell_part and name != '境界主クゥオーン・ゲルド' and ('境界主クゥオーン・ゲルド' in clause_clean or '自身のエレメントを1つと、手札とマナゾーン' in clause_clean or 'かわりに自分の墓地にあるカードを4枚' in clause_clean):
                continue
            if shield_trigger_plus and re.match('^(?:P[-−ー]|\\{x\\+\\})', clause_clean) or (super_shield_trigger and '{xB}' in clause_clean):
                p_body = re.sub('^(?:P[-−ー]|\\{x\\+\\}|\\{xB\\})\\s*', '', clause_clean)
                p_trigs = _detect_triggers(p_body, cur_s_type)
                p_found = _parse_actions_from_clause(p_body, p_trigs)
                for act in p_found:
                    _collect_into(st_plus_actions, seen_st_plus_keys, act)
                if not p_found and (not _is_clause_covered_by_static_or_keyword(clause, p_body, cur_s_type)):
                    unparsed_clauses.append(clause_clean.strip())
                continue
            if False and shield_trigger_plus and re.match('^P[-−ー]', clause_clean):
                p_body = re.sub('^P[-−ー]\\s*', '', clause_clean)
                p_trigs = _detect_triggers(p_body, cur_s_type)
                p_found = _parse_actions_from_clause(p_body, p_trigs)
                for act in p_found:
                    _collect_into(st_plus_actions, seen_st_plus_keys, act)
                if not p_found:
                    unparsed_clauses.append(clause_clean.strip())
                continue
            triggers = _detect_triggers(clause_clean, cur_s_type)
            clause_found = _parse_actions_from_clause(clause_clean, triggers)
            for act in clause_found:
                if is_hyper_side:
                    _collect_into(hyper_actions, seen_hyper_keys, act)
                else:
                    _collect_into(actions, seen_keys, act)
            if not clause_found and (not _is_clause_covered_by_static_or_keyword(clause, clause_clean, cur_s_type)):
                unparsed_clauses.append(clause_clean.strip())
    if hyper_mode and hyper_text and (not hyper_actions):
        m_h_disc = re.search('攻撃時.*?相手(\\d+)ハンデス', hyper_text)
        if m_h_disc:
            _collect_into(hyper_actions, seen_hyper_keys, EffectAction(trigger='ON_ATTACK', op='DISCARD_OPP', count=int(m_h_disc.group(1)), random_discard=False))
    if turbo_rush and '相手の手札をすべて捨てさせる' in combined_norm:
        _collect_into(actions, seen_keys, EffectAction(trigger='ON_ATTACK', op='TURBO_RUSH_DISCARD_ALL', count=99))
    if j_change > 0:
        _collect_into(actions, seen_keys, EffectAction(trigger='ON_ATTACK', op='J_CHANGE', max_cost=j_change, optional=True))
    return CardEffectSpec(name=name, card_type=card_type, blocker=blocker, speed_attacker=speed_attacker, mach_fighter=mach_fighter, slayer=slayer, shield_trigger=shield_trigger, super_shield_trigger=super_shield_trigger, guard_strike=guard_strike, just_diver=just_diver, neo_evolution=neo_evolution, g_neo=g_neo, star_evolution=star_evolution, cant_attack_players=cant_attack_players, untap_end_of_turn=untap_end_of_turn, ignore_cannot_attack=ignore_cannot_attack, breakers=breakers, powered_breaker=powered_breaker, world_breaker=world_breaker, hyper_mode=hyper_mode, ddd_cost=ddd_cost, ddd_civs=ddd_civs, ddd_alt_cost=ddd_alt_cost, ddd_requires_mana_civs=ddd_requires_mana_civs, ddd_cost_reduce_by_attacker_cost=ddd_cost_reduce_by_attacker_cost, ddd_from_grave=ddd_from_grave, ddd_from_mana=ddd_from_mana, ninja_strike_mana=ninja_strike_mana, ninja_strike_civ=ninja_strike_civ, has_rev_change=has_rev_change, rev_change_civs=rev_change_civs, rev_change_min_power=rev_change_min_power, final_revolution=final_revolution, opp_turn_end_free_cast_min_creatures=opp_turn_end_free_cast_min_creatures, mode_count=mode_count, mode_allow_repeat=mode_allow_repeat, mode_trigger=mode_trigger, modes=modes, actions=tuple(actions), escape=escape, grant_escape_others=grant_escape_others, guardman=guardman, super_guardman=super_guardman, s_max_evolution=s_max_evolution, z_rush=z_rush, turbo_rush=turbo_rush, ex_life=ex_life, abyss_rush=abyss_rush, extreme_final_revolution=extreme_final_revolution, opp_max_creatures_per_turn=opp_max_creatures_per_turn, opp_max_spells_per_turn=opp_max_spells_per_turn, opp_cant_win=opp_cant_win, lose_replacement=lose_replacement, cross_gear_grant_sa=cross_gear_grant_sa, cross_gear_free_cross_on_etb=cross_gear_free_cross_on_etb, cross_gear_recross_on_attack=cross_gear_recross_on_attack, is_twinpact=is_twinpact, spell_side_name=spell_side_name, spell_side_cost=spell_side_cost, spell_side_civs=spell_side_civs, spell_side_text=spell_side_text, hyper_power=hyper_power, hyper_breakers=hyper_breakers, hyper_text=hyper_text, hyper_actions=tuple(hyper_actions), ssx_actions=tuple(ssx_actions), ssx_blocker=ssx_blocker, ssx_slayer=ssx_slayer, ssx_speed_attacker=ssx_speed_attacker, ssx_neo_cost_minus_1=ssx_neo_cost_minus_1, ssx_cost_protection=ssx_cost_protection, night_rush_cost=night_rush_cost, night_rush_civs=night_rush_civs, grant_grave_abyss_night_rush_cost=grant_grave_abyss_night_rush_cost, grant_grave_abyss_night_rush_civs=grant_grave_abyss_night_rush_civs, stay_burst=stay_burst, counterattack_cost=counterattack_cost, counterattack_civs=counterattack_civs, shield_trigger_plus=shield_trigger_plus, st_plus_actions=tuple(st_plus_actions), battle_send_to_abyss=battle_send_to_abyss, abyss_leave_discard_2=abyss_leave_discard_2, on_break_revive_abyss_max_cost=on_break_revive_abyss_max_cost, grant_all_creatures_sa=grant_all_creatures_sa, hand_discard_immune=hand_discard_immune, cant_be_attacked=cant_be_attacked, power_bonus_per_empty_hand_player=power_bonus_per_empty_hand_player, cost_minus_per_creature=cost_minus_per_creature, cost_minus_per_distinct_grave_creature_cost=cost_minus_per_distinct_grave_creature_cost, sympathy_grave_and_mana=sympathy_grave_and_mana, can_attack_player_on_enter=can_attack_player_on_enter, memotta_copy_from_shield=memotta_copy_from_shield, crystal_soul=crystal_soul, eternal_k=eternal_k, opp_low_cost_cant_attack_by_face_down_mana=opp_low_cost_cant_attack_by_face_down_mana, ninja_change_cost=ninja_change_cost, power_bonus_per_grave_creature=power_bonus_per_grave_creature, civil_count_threshold=civil_count_threshold, civil_count_civ=civil_count_civ, cc_opp_enters_tapped=cc_opp_enters_tapped, cc_opp_tapped_power_minus=cc_opp_tapped_power_minus, cc_opp_tapped_breakers_minus=cc_opp_tapped_breakers_minus, cc_on_draw_opp_discard=cc_on_draw_opp_discard, cc_on_shield_leave_break_opp=cc_on_shield_leave_break_opp, cc_mill_self_revive=cc_mill_self_revive, other_creatures_power_plus=other_creatures_power_plus, other_creatures_powered_breaker=other_creatures_powered_breaker, dimension_cell_part=dimension_cell_part, kuon_geldo_attack_bottom_3=kuon_geldo_attack_bottom_3, leave_or_lose_replace_grave_to_deck_bottom=leave_or_lose_replace_grave_to_deck_bottom, grave_threshold_creature=grave_threshold_creature, self_mana_summon_min_grave=self_mana_summon_min_grave, self_mana_summon_cost=self_mana_summon_cost, self_mana_summon_civs=self_mana_summon_civs, grant_mana_summon_once_per_turn=grant_mana_summon_once_per_turn, leave_or_lose_replace_mana_to_grave=leave_or_lose_replace_mana_to_grave, meta_non_hand_opp_to_mana=meta_non_hand_opp_to_mana, once_per_turn_shield_to_grave_cost_minus=once_per_turn_shield_to_grave_cost_minus, sacrifice_for_abyss_cost_minus=sacrifice_for_abyss_cost_minus, sasageru=sasageru, chokon_raid=chokon_raid, j_climb=j_climb, j_big=j_big, j_change=j_change, joe_cost_minus=joe_cost_minus, smash_burst=smash_burst, recycle=recycle, charger=charger, saber_target=saber_target, shield_saber=shield_saber, sympathy_target=sympathy_target, sympathy_double=sympathy_double, alt_cast_grave_min=alt_cast_grave_min, alt_cast_cost=alt_cast_cost, alt_cast_civs=alt_cast_civs, kirifudash_cost=kirifudash_cost, kirifudash_civs=kirifudash_civs, null_breaker=null_breaker, power_attacker=power_attacker, powered_blocker=powered_blocker, battle_power_bonus=battle_power_bonus, cant_attack=cant_attack, unblockable=unblockable, untargetable=untargetable, must_attack=must_attack, must_be_attacked=must_be_attacked, may_enter_tapped=may_enter_tapped, summon_from_grave=summon_from_grave, summon_from_mana=summon_from_mana, neo_cost_minus=neo_cost_minus, power_bonus_per_under_card=power_bonus_per_under_card, static_power_bonus=static_power_bonus, cost_reduction_amount=cost_reduction_amount, cost_reduction_target=cost_reduction_target, leave_replacement_dest=leave_replacement_dest, meta_no_non_hand_enter=meta_no_non_hand_enter, meta_spell_lock_max_cost=meta_spell_lock_max_cost, peek_top_deck=peek_top_deck, rinne_infinity=rinne_infinity, space_charge_civs=space_charge_civs, mana_arms_threshold=mana_arms_threshold, mana_arms_civ=mana_arms_civ, all_mana_all_civs=all_mana_all_civs, ssx_unblockable=ssx_unblockable, ssx_power_bonus=ssx_power_bonus, ssx_leave_under_to_grave=ssx_leave_under_to_grave, fushigiverse_cost=fushigiverse_cost, fushigiverse_civs=fushigiverse_civs, galaxhield_cost=galaxhield_cost, galaxhield_civs=galaxhield_civs, vividraw_cost=vividraw_cost, vividraw_civs=vividraw_civs, buzzrender_cost=buzzrender_cost, buzzrender_civs=buzzrender_civs, mugen_climb=mugen_climb, majik_bomber=majik_bomber, bad_cost_minus=bad_cost_minus, attack_chance_cond=attack_chance_cond, rev_zero_trigger=rev_zero_trigger, shield_go=shield_go, eternal_omega=eternal_omega, soul_shift=soul_shift, kizuna=kizuna, shield_force=shield_force, conditional_shield_trigger=conditional_shield_trigger, cast_from_mana=cast_from_mana, win_all_battles=win_all_battles, must_be_chosen=must_be_chosen, opp_cant_attack_player=opp_cant_attack_player, summon_from_deck_top=summon_from_deck_top, opp_no_creature_on_attack=opp_no_creature_on_attack, conditional_leave_immunity=conditional_leave_immunity, grant_all_creatures_blocker=grant_all_creatures_blocker, grant_shield_st=grant_shield_st, ssx_grant_mana_summon=ssx_grant_mana_summon, ssx_grant_grave_summon=ssx_grant_grave_summon, ssx_spell_untargetable=ssx_spell_untargetable, ssx_leave_tap_replace=ssx_leave_tap_replace, ssx_leave_to_mana_replace=ssx_leave_to_mana_replace, ssx_leave_shield_to_hand=ssx_leave_shield_to_hand, ssx_grant_shield_st=ssx_grant_shield_st, ssx_on_evolve_mach_fighter=ssx_on_evolve_mach_fighter, ssx_shield_leave_under_to_grave=ssx_shield_leave_under_to_grave, ssx_counter_non_creature_to_mana=ssx_counter_non_creature_to_mana, g_zero_cond=g_zero_cond, alt_summon_cost=alt_summon_cost, alt_summon_civs=alt_summon_civs, opp_enters_tapped=opp_enters_tapped, opp_mana_enters_tapped=opp_mana_enters_tapped, opp_creature_enters_tapped=opp_creature_enters_tapped, opp_smaller_creature_enters_tapped=opp_smaller_creature_enters_tapped, hyper_opp_mana_enters_tapped=hyper_opp_mana_enters_tapped, hyper_opp_bz_enters_tapped=hyper_opp_bz_enters_tapped, hyper_self_revive_tapped=hyper_self_revive_tapped, enters_tapped=enters_tapped, can_attack_untapped=can_attack_untapped, opp_must_attack=opp_must_attack, indestructible_in_battle=indestructible_in_battle, opp_trigger_lock=opp_trigger_lock, opp_deck_lock=opp_deck_lock, opp_cost_tax=opp_cost_tax, opp_max_breakers=opp_max_breakers, opp_turn_power_bonus=opp_turn_power_bonus, shield_burn_on_break=shield_burn_on_break, mana_charge_from_grave=mana_charge_from_grave, grant_tapped_slayer=grant_tapped_slayer, grant_shield_saber_all=grant_shield_saber_all, evolve_any_civ=evolve_any_civ, double_mana_value=double_mana_value, draw_replacement=draw_replacement, discard_replacement_play=discard_replacement_play, opp_choice_steal=opp_choice_steal, battle_redirect_self=battle_redirect_self, summon_restriction=summon_restriction, shield_break_redirect=shield_break_redirect, opp_enter_replacement_dest=opp_enter_replacement_dest, power_mod_dynamic=power_mod_dynamic, ddd_cost_reduction=ddd_cost_reduction, evo_cost_reduction=evo_cost_reduction, total_clauses=total_clauses, unparsed_clauses=tuple(unparsed_clauses))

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
        defs[cid] = CardDef(card_id=cid, numeric_id=idx, name=str(entry.get('name', cid)), card_type=card_type, civs=civs, cost=int(entry.get('cost', 0) or 0), power=int(entry.get('power') or 0), breakers=spec.breakers, races=tuple(entry.get('races', []) or ()), is_neo=spec.neo_evolution and (not spec.g_neo), is_g_neo=spec.g_neo, is_s_neo_grave='S-NEO進化(墓地)' in _normalize(text), is_dream=is_dream, has_sinkarize=has_sinkarize, has_sa=spec.speed_attacker, has_mf=spec.mach_fighter, is_blocker=spec.blocker, evo_civs=_parse_jp_civs(m_evo.group(1)) or civs if (spec.neo_evolution or spec.g_neo or '進化' in card_type_ja) and (m_evo := re.search('(?:G-NEO|S-NEO|NEO|スター|S-MAX)?進化(?:\\([^)]*\\))?[:：]([^。\\n]+)', _normalize(text))) else civs if spec.neo_evolution or spec.g_neo else Civ.NONE, ddd_cost=spec.ddd_cost, ddd_civs=spec.ddd_civs if spec.ddd_cost is not None else Civ.NONE, super_soul_x_ids=tuple((tag for tag, cond in (('ssx_blocker', spec.ssx_blocker), ('ssx_slayer', spec.ssx_slayer), ('ssx_speed_attacker', spec.ssx_speed_attacker), ('ssx_neo_cost_minus_1', spec.ssx_neo_cost_minus_1), ('ssx_cost_protection', spec.ssx_cost_protection)) if cond)), is_boost_card=is_boost, text=text, spell_side_name=spec.spell_side_name, spell_side_cost=spec.spell_side_cost, spell_side_civs=spec.spell_side_civs, spell_side_text=spec.spell_side_text, hyper_power=spec.hyper_power, hyper_text=spec.hyper_text)
    return defs
