from __future__ import annotations
import re
from dataclasses import dataclass, field
from enum import Enum, IntFlag
from typing import Any

class IllegalStateError(RuntimeError):
    pass

class Civ(IntFlag):
    NONE = 0
    LIGHT = 1 << 0
    WATER = 1 << 1
    DARKNESS = 1 << 2
    FIRE = 1 << 3
    NATURE = 1 << 4
CIV_CODE_MAP: dict[str, Civ] = {'L': Civ.LIGHT, 'W': Civ.WATER, 'D': Civ.DARKNESS, 'F': Civ.FIRE, 'N': Civ.NATURE}
CIV_ORDER: tuple[Civ, ...] = (Civ.LIGHT, Civ.WATER, Civ.DARKNESS, Civ.FIRE, Civ.NATURE)
CIV_LABEL_JP: dict[Civ, str] = {Civ.LIGHT: '光', Civ.WATER: '水', Civ.DARKNESS: '闇', Civ.FIRE: '火', Civ.NATURE: '自然'}
CIV_LABEL_SHORT: dict[Civ, str] = {Civ.LIGHT: 'L', Civ.WATER: 'W', Civ.DARKNESS: 'D', Civ.FIRE: 'F', Civ.NATURE: 'N'}
_JP_CIV_MAP: dict[str, Civ] = {'光': Civ.LIGHT, '水': Civ.WATER, '闇': Civ.DARKNESS, '火': Civ.FIRE, '自然': Civ.NATURE}
_FULLWIDTH_DIGITS = str.maketrans('０１２３４５６７８９', '0123456789')
_EVO_CLAUSE_RE = re.compile('(?:^|\\n|■)\\s*(超無限|超|究極|G-NEO|S-NEO|NEO|スター|マナ|墓地|手札|デッキ|S-MAX)?進化(?:GV)?(?:\\([^)]*\\)|（[^）]*）)?[：:]([^\\n。]+)')
_EVO_ZONE_LOC_RE = re.compile('(?:自分の?)?(?:バトルゾーン|マナゾーン|墓地|手札|山札の上)にある')

def civs_from_codes(codes: list[str] | tuple[str, ...]) -> Civ:
    result = Civ.NONE
    for code in codes:
        result |= CIV_CODE_MAP[code]
    return result

def civ_count(civs: Civ) -> int:
    return int(civs).bit_count()

def format_civs(civs: Civ, japanese: bool=False) -> str:
    if civs == Civ.NONE:
        return '無色' if japanese else '-'
    table = CIV_LABEL_JP if japanese else CIV_LABEL_SHORT
    return '/'.join((table[c] for c in CIV_ORDER if civs & c))

class CardType(str, Enum):
    CREATURE = 'CREATURE'
    SPELL = 'SPELL'
    TAMASEED = 'TAMASEED'
    CROSS_GEAR = 'CROSS_GEAR'
    CASTLE = 'CASTLE'
    FIELD = 'FIELD'

class Phase(str, Enum):
    MANA_CHARGE = 'MANA_CHARGE'
    MAIN = 'MAIN'
    MANA_PAY = 'MANA_PAY'
    MANA_UNTAP = 'MANA_UNTAP'
    ATTACK_DECLARE = 'ATTACK_DECLARE'
    DDD_DECLARE = 'DDD_DECLARE'
    HAND_TRIGGER_DECLARE = 'HAND_TRIGGER_DECLARE'
    RESOLVE_CHOICE = 'RESOLVE_CHOICE'
    GAME_OVER = 'GAME_OVER'

class ChoiceType(str, Enum):
    SELECT_EVO_BASE = 'SELECT_EVO_BASE'
    SELECT_PUT_UNDER_TARGET = 'SELECT_PUT_UNDER_TARGET'
    SELECT_HAND_CARD = 'SELECT_HAND_CARD'
    SELECT_REVEALED_CARD = 'SELECT_REVEALED_CARD'
    SELECT_GRAVE_CARD = 'SELECT_GRAVE_CARD'
    SELECT_MANA_CARD = 'SELECT_MANA_CARD'
    SELECT_SPELL_MODE = 'SELECT_SPELL_MODE'
    SELECT_CREATURE = 'SELECT_CREATURE'
    SELECT_YES_NO = 'SELECT_YES_NO'
    SELECT_OTHER = 'SELECT_OTHER'
CHOICE_TYPE_LIST: tuple[ChoiceType, ...] = tuple(ChoiceType)

@dataclass(frozen=True)
class CardDef:
    card_id: str
    numeric_id: int
    name: str
    card_type: CardType
    civs: Civ
    cost: int
    power: int = 0
    breakers: int = 0
    races: tuple[str, ...] = ()
    is_neo: bool = False
    is_g_neo: bool = False
    is_s_neo_grave: bool = False
    is_dream: bool = False
    has_sinkarize: bool = False
    has_sa: bool = False
    has_mf: bool = False
    is_blocker: bool = False
    evo_civs: Civ = Civ.NONE
    ddd_cost: int | None = None
    ddd_civs: Civ = Civ.NONE
    super_soul_x_ids: tuple[str, ...] = ()
    super_soul_x_icons: tuple[str, ...] = ()
    base_soul_icons: tuple[str, ...] = ()
    is_boost_card: bool = False
    is_key_card: bool = False
    text: str = ''
    spell_side_name: str = ''
    spell_side_cost: int | None = None
    spell_side_civs: Civ = Civ.NONE
    spell_side_text: str = ''
    hyper_power: int | None = None
    hyper_text: str = ''

    def is_neo_creature(self) -> bool:
        return self.is_neo or self.is_g_neo or self.is_s_neo_grave

    def is_pure_evolution(self) -> bool:
        if self.card_type != CardType.CREATURE or self.is_neo_creature():
            return False
        if self.evo_civs != Civ.NONE:
            return True
        return bool('■進化：' in self.text or self.text.startswith('進化：') or '\n進化：' in self.text)

    def is_multicolor(self) -> bool:
        return civ_count(self.civs) >= 2

    def has_ddd(self) -> bool:
        return self.ddd_cost is not None

    def is_fusioner(self) -> bool:
        return 'フュージョナー' in self.races

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CardDef:
        return cls(card_id=data['card_id'], numeric_id=int(data['numeric_id']), name=data['name'], card_type=CardType(data['card_type']), civs=civs_from_codes(data.get('civs', [])), cost=int(data['cost']), power=int(data.get('power', 0)), breakers=int(data.get('breakers', 0)), races=tuple(data.get('races', [])), is_neo=bool(data.get('is_neo', False)), is_g_neo=bool(data.get('is_g_neo', False)), is_s_neo_grave=bool(data.get('is_s_neo_grave', False)), is_dream=bool(data.get('is_dream', False)), has_sinkarize=bool(data.get('has_sinkarize', False)), has_sa=bool(data.get('has_sa', False)), has_mf=bool(data.get('has_mf', False)), is_blocker=bool(data.get('is_blocker', False)), evo_civs=civs_from_codes(data.get('evo_civs', [])), ddd_cost=int(data['ddd_cost']) if data.get('ddd_cost') is not None else None, ddd_civs=civs_from_codes(data.get('ddd_civs', [])), super_soul_x_ids=tuple(data.get('super_soul_x_ids', [])), super_soul_x_icons=tuple(data.get('super_soul_x_icons', [])), base_soul_icons=tuple(data.get('base_soul_icons', [])), is_boost_card=bool(data.get('is_boost_card', False)), is_key_card=bool(data.get('is_key_card', False)), text=str(data.get('text', '')), spell_side_name=str(data.get('spell_side_name', '')), spell_side_cost=int(data['spell_side_cost']) if data.get('spell_side_cost') is not None else None, spell_side_civs=civs_from_codes(data.get('spell_side_civs', [])), spell_side_text=str(data.get('spell_side_text', '')), hyper_power=int(data['hyper_power']) if data.get('hyper_power') is not None else None, hyper_text=str(data.get('hyper_text', '')))

@dataclass
class CardInstance:
    uid: int
    card_def: CardDef
    tapped: bool = False
    known_to_owner: bool = False
    known_to_opponent: bool = False

    @property
    def card_id(self) -> str:
        return self.card_def.card_id

    @property
    def name(self) -> str:
        return self.card_def.name

@dataclass
class ElementStack:
    instance_id: int
    top_card: CardInstance
    under_cards: list[CardInstance] = field(default_factory=list)
    tapped: bool = False
    entered_turn: int = 1
    entered_global_turn: int = 0
    entered_seq: int = 0
    temp_sa_turn: int = -1
    cant_leave_until_turn: int = -1
    untap_on_first_attack_end: bool = False
    first_attack_done_turn: int = -1
    attacks_this_turn: int = 0
    last_card_count_snapshot: int = 1
    used_mana_summon_turn: int = -1
    power_mod_turn: int = 0
    cannot_attack_until_global_turn: int = -1
    cannot_attack_by_opp_until_global_turn: int = -1
    cannot_block_until_global_turn: int = -1
    can_attack_player_this_turn: bool = False
    just_diver_until_global_turn: int = -1
    powered_breaker_until_turn: int = -1
    extra_breakers_until_turn: int = -1
    extra_breakers_until_global_turn: int = -1
    extra_breakers_value: int = 0
    freeze_until_global_turn: int = -1
    cannot_untap_until_global_turn: int = -1
    skip_next_untap_step: bool = False
    seals: list[CardInstance] = field(default_factory=list)
    crossed_to_id: int | None = None
    hyper_mode_until_turn: int = -1
    z_rush_global_turn: int = 0
    attack_end_untap_global_turn: int = 0
    used_once_per_turn: dict[str, int] = field(default_factory=dict)
    ex_life_shield_uid: int | None = None
    d_switch_used: bool = False
    original_card_def: CardDef | None = None
    memotta_linked_shield_uid: int | None = None
    granted_blocker: bool = False
    granted_blocker_until_global_turn: int = -1
    granted_mf_until_turn: int = -1
    granted_slayer_until_turn: int = -1
    granted_unblockable_until_turn: int = -1
    granted_win_all_battles_until_turn: int = -1
    spell_untargetable_until_turn: int = -1
    w03_eot_mana_turn: int = -1
    granted_untap_eot: bool = False
    used_shield_leave_turn: int = -1

    @property
    def is_evolution(self) -> bool:
        cd = self.top_card.card_def
        if cd.is_pure_evolution():
            return True
        if cd.is_neo_creature():
            return len(self.under_cards) > 0
        return False

    @property
    def total_cards(self) -> int:
        return 1 + len(self.under_cards)

    @property
    def is_creature(self) -> bool:
        return self.top_card.card_def.card_type == CardType.CREATURE

    @property
    def is_tamaseed(self) -> bool:
        return self.top_card.card_def.card_type == CardType.TAMASEED

    @property
    def is_cross_gear(self) -> bool:
        return self.top_card.card_def.card_type == CardType.CROSS_GEAR

    @property
    def is_field(self) -> bool:
        return self.top_card.card_def.card_type == CardType.FIELD

    @property
    def is_castle(self) -> bool:
        return self.top_card.card_def.card_type == CardType.CASTLE

    @property
    def is_sealed(self) -> bool:
        return len(self.seals) > 0

    def is_hyper_active(self, current_owner_turn: int, current_global_turn: int=0) -> bool:
        return current_owner_turn < self.hyper_mode_until_turn

    def all_cards(self) -> list[CardInstance]:
        return [self.top_card, *self.under_cards]

    def effective_super_soul_x(self) -> list[str]:
        abilities: list[str] = list(self.top_card.card_def.super_soul_x_ids)
        for card in self.under_cards:
            abilities.extend(card.card_def.super_soul_x_ids)
        return abilities

    def effective_soul_icons(self) -> set[str]:
        icons: set[str] = set(self.top_card.card_def.base_soul_icons) | set(self.top_card.card_def.super_soul_x_icons)
        for card in self.under_cards:
            icons.update(card.card_def.super_soul_x_icons)
        return icons

    def has_blocker(self, global_turn: int | None=None) -> bool:
        if self.top_card.card_def.is_blocker or self.granted_blocker or 'ssx_blocker' in self.effective_super_soul_x():
            return True
        if global_turn is not None and global_turn <= self.granted_blocker_until_global_turn:
            return True
        return False

    def can_be_evolved_on(self, evo_card: CardDef, *, is_creature_override: bool | None=None, effective_civs: Civ | None=None, effective_races: tuple[str, ...] | list[str] | None=None, effective_cost: int | None=None) -> bool:
        if self.is_sealed:
            return False
        base_is_creature = self.is_creature if is_creature_override is None else bool(is_creature_override)
        base_civs = self.top_card.card_def.civs if effective_civs is None else effective_civs
        base_races = self.top_card.card_def.races if effective_races is None else tuple(effective_races)
        base_cost = self.top_card.card_def.cost if effective_cost is None else int(effective_cost)
        clause = ''
        for m in _EVO_CLAUSE_RE.finditer(evo_card.text or ''):
            prefix_kind = m.group(1) or ''
            if prefix_kind == 'S-MAX':
                continue
            clause = m.group(2).strip()
            break
        cond_prefix = clause
        if cond_prefix:
            cond_prefix = re.split('の上に|1体|１体|1つ|１つ', cond_prefix, maxsplit=1)[0].strip()
            cond_prefix = _EVO_ZONE_LOC_RE.sub('、', cond_prefix).strip(' 、')
        if 'エレメント' in cond_prefix:
            pass
        elif 'タマシード' in cond_prefix and 'クリーチャー' in cond_prefix:
            if not (base_is_creature or self.is_tamaseed or self.top_card.card_def.has_sinkarize):
                return False
        elif 'タマシード' in cond_prefix:
            if not self.is_tamaseed:
                return False
        elif not (base_is_creature or self.top_card.card_def.has_sinkarize):
            return False
        if evo_card.evo_civs != Civ.NONE:
            if not bool(base_civs & evo_card.evo_civs):
                return False
        elif cond_prefix:
            parsed_civs = Civ.NONE
            for jp_civ, civ_flag in _JP_CIV_MAP.items():
                if re.search(f'(?:^|[、・の\\s]|または){jp_civ}(?:[、・の\\s]|または|$)', cond_prefix):
                    parsed_civs |= civ_flag
            if parsed_civs != Civ.NONE and (not bool(base_civs & parsed_civs)):
                return False
        if not cond_prefix:
            return True
        norm_prefix = cond_prefix.translate(_FULLWIDTH_DIGITS)
        if '多色' in norm_prefix and civ_count(base_civs) < 2:
            return False
        if '単色' in norm_prefix and civ_count(base_civs) != 1:
            return False
        m_cost_ge = re.search('コスト(\\d+)以上', norm_prefix)
        if m_cost_ge and base_cost < int(m_cost_ge.group(1)):
            return False
        m_cost_le = re.search('コスト(\\d+)以下', norm_prefix)
        if m_cost_le and base_cost > int(m_cost_le.group(1)):
            return False
        if not m_cost_ge and (not m_cost_le):
            m_cost_eq = re.search('コスト(\\d+)(?:の|・|$)', norm_prefix)
            if m_cost_eq and base_cost != int(m_cost_eq.group(1)):
                return False
        race_text = norm_prefix
        boilerplate_patterns = ('バトルゾーンまたは墓地の?', '(?:自分の?)?(?:バトルゾーン|マナゾーン|墓地|手札|山札の上)にある', '自分の?バトルゾーンの?', '自分の?墓地の?', '自分の?手札の?', '自分の?マナゾーンの?', 'バトルゾーンの?', '墓地の?', '手札の?', 'マナゾーンの?', '自分の?', '相手の?', 'コスト\\d+(?:以上|以下)?の?', '多色の?', '単色の?', '無色の?', '進化の?', 'クリーチャー', 'タマシード', 'エレメント')
        for pat in boilerplate_patterns:
            race_text = re.sub(pat, '、', race_text)
        raw_parts = [p.strip(' 、・の') for p in re.split('または|、', race_text)]
        race_tokens: list[str] = []
        for part in raw_parts:
            if not part or part in _JP_CIV_MAP:
                continue
            race_tokens.append(part)
        if race_tokens:
            if not any((tok in r for r in base_races for tok in race_tokens)):
                return False
        return True

    def raw_power(self) -> int:
        return self.top_card.card_def.power + self.power_mod_turn

    def effective_power(self) -> int:
        return max(0, self.raw_power())

    def has_just_diver(self, global_turn: int) -> bool:
        return global_turn <= self.just_diver_until_global_turn

    def can_attack(self, current_turn: int, *, allow_first_turn_attack: bool=False, global_turn: int | None=None, ignore_cannot_attack: bool=False) -> bool:
        if not self.is_creature or self.tapped:
            return False
        if not allow_first_turn_attack and current_turn <= 1:
            return False
        if not ignore_cannot_attack and global_turn is not None:
            if global_turn <= self.cannot_attack_until_global_turn:
                return False
            if global_turn <= self.cannot_attack_by_opp_until_global_turn:
                return False
        if self.entered_turn < current_turn:
            return True
        if self.is_evolution:
            return True
        return bool(self.top_card.card_def.has_sa or self.temp_sa_turn == current_turn)

    def evolve_with(self, new_top: CardInstance) -> None:
        if self.original_card_def is not None:
            self.top_card = CardInstance(uid=self.top_card.uid, card_def=self.original_card_def, tapped=self.top_card.tapped)
            self.original_card_def = None
            self.memotta_linked_shield_uid = None
            self.granted_blocker = False
            self.granted_untap_eot = False
        self.under_cards.insert(0, self.top_card)
        self.top_card = new_top
        self.last_card_count_snapshot = self.total_cards

    def add_under_cards(self, cards: list[CardInstance]) -> None:
        self.under_cards.extend(cards)
        self.last_card_count_snapshot = self.total_cards

@dataclass
class PendingChoice:
    choice_type: ChoiceType
    source_uid: int
    candidates: list[int]
    min_select: int
    max_select: int
    callback_key: str
    candidate_labels: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)

@dataclass
class ManaPayContext:
    total_cost: int
    remaining_cost: int
    required_civs: Civ
    tapped_civ_masks: list[int] = field(default_factory=list)
    on_complete_key: str = ''
    context: dict[str, Any] = field(default_factory=dict)

@dataclass
class ManaUntapContext:
    remaining_untap: int
    on_complete_key: str = ''
    context: dict[str, Any] = field(default_factory=dict)
