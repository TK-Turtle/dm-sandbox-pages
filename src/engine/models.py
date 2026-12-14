from __future__ import annotations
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
    temp_sa_turn: int = -1
    cant_leave_until_turn: int = -1
    untap_on_first_attack_end: bool = False
    first_attack_done_turn: int = -1
    last_card_count_snapshot: int = 1
    used_mana_summon_turn: int = -1
    power_mod_turn: int = 0
    cannot_attack_until_global_turn: int = -1
    just_diver_until_global_turn: int = -1
    powered_breaker_until_turn: int = -1
    extra_breakers_until_turn: int = -1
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
    granted_mf_until_turn: int = -1
    granted_slayer_until_turn: int = -1
    granted_unblockable_until_turn: int = -1
    granted_win_all_battles_until_turn: int = -1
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

    def has_blocker(self) -> bool:
        return self.top_card.card_def.is_blocker or self.granted_blocker or 'ssx_blocker' in self.effective_super_soul_x()

    def can_be_evolved_on(self, evo_card: CardDef) -> bool:
        if not (self.is_creature or self.top_card.card_def.has_sinkarize):
            return False
        if evo_card.evo_civs != Civ.NONE and (not bool(self.top_card.card_def.civs & evo_card.evo_civs)):
            return False
        import re as _re
        m_race = _re.search('(?:G-NEO|S-NEO|NEO)?進化：([^。\\n（）()]+?)(?:・)?クリーチャー', evo_card.text)
        if m_race:
            cond = m_race.group(1)
            stripped = _re.sub('[光水闇火自然、・またはの]', '', cond).strip()
            if stripped and '自分' not in stripped and ('相手' not in stripped) and ('コスト' not in stripped):
                tokens = [t.strip() for t in _re.split('[、・]|または', stripped) if t.strip()]
                if tokens and (not any((tok in r for r in self.top_card.card_def.races for tok in tokens))):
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
        if not ignore_cannot_attack and global_turn is not None and (global_turn <= self.cannot_attack_until_global_turn):
            return False
        if self.entered_turn < current_turn:
            return True
        if self.is_evolution:
            return True
        return bool(self.top_card.card_def.has_sa or self.temp_sa_turn == current_turn)

    def evolve_with(self, new_top: CardInstance) -> None:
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
