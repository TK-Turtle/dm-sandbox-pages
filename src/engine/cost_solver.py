from __future__ import annotations
from dataclasses import dataclass, field
from src.engine.models import CIV_ORDER, CardDef, CardInstance, CardType, Civ, format_civs
MAX_MANA_PROFILES = 12
ManaProfileKey = tuple[int, bool]

def profile_key_for_card_def(card_def: CardDef) -> ManaProfileKey:
    return (int(card_def.civs), card_def.card_type == CardType.TAMASEED)

def profile_key_for_card(card: CardInstance) -> ManaProfileKey:
    return profile_key_for_card_def(card.card_def)

@dataclass
class ManaProfileTable:
    keys: list[ManaProfileKey] = field(default_factory=list)
    key_to_idx: dict[ManaProfileKey, int] = field(default_factory=dict)

    @classmethod
    def from_deck_defs(cls, deck_defs: list[CardDef]) -> ManaProfileTable:
        table = cls()
        for civ in CIV_ORDER:
            table.register((int(civ), False))
        extra_keys = sorted({profile_key_for_card_def(cd) for cd in deck_defs} - set(table.keys))
        for key in extra_keys:
            if len(table.keys) < MAX_MANA_PROFILES:
                table.register(key)
        return table

    def register(self, key: ManaProfileKey) -> int:
        if key in self.key_to_idx:
            return self.key_to_idx[key]
        if len(self.keys) >= MAX_MANA_PROFILES:
            fallback = (key[0], False)
            if fallback in self.key_to_idx:
                return self.key_to_idx[fallback]
            return 0
        idx = len(self.keys)
        self.keys.append(key)
        self.key_to_idx[key] = idx
        return idx

    def index_of(self, card: CardInstance) -> int:
        key = profile_key_for_card(card)
        if key in self.key_to_idx:
            return self.key_to_idx[key]
        return self.register(key)

    def civ_mask_of(self, profile_idx: int) -> int:
        return self.keys[profile_idx][0]

    def label_of(self, profile_idx: int) -> str:
        civ_bits, is_tama = self.keys[profile_idx]
        civ_str = format_civs(Civ(civ_bits), japanese=True)
        return f'{civ_str}(タマシード)' if is_tama else civ_str

def count_mana_profiles(mana_zone: list[CardInstance], table: ManaProfileTable, *, tapped: bool) -> dict[int, int]:
    counts: dict[int, int] = {}
    for card in mana_zone:
        if card.tapped == tapped:
            idx = table.index_of(card)
            counts[idx] = counts.get(idx, 0) + 1
    return counts

def _civ_bits_list(civs: Civ) -> list[int]:
    return [int(c) for c in CIV_ORDER if civs & c]

def can_complete_payment(tapped_civ_masks: list[int], untapped_profile_counts: dict[int, int], table: ManaProfileTable, remaining_cost: int, required_civs: Civ) -> bool:
    if remaining_cost < 0:
        return False
    total_untapped = sum(untapped_profile_counts.values())
    if total_untapped < remaining_cost:
        return False
    req_bits = _civ_bits_list(required_civs)
    if not req_bits:
        return True
    if len(tapped_civ_masks) + remaining_cost < len(req_bits):
        return False
    used_tapped = [False] * len(tapped_civ_masks)
    avail = dict(untapped_profile_counts)

    def backtrack(bit_idx: int, rem_cost: int) -> bool:
        if bit_idx == len(req_bits):
            return True
        civ_bit = req_bits[bit_idx]
        tried_masks: set[int] = set()
        for i, mask in enumerate(tapped_civ_masks):
            if not used_tapped[i] and mask & civ_bit and (mask not in tried_masks):
                tried_masks.add(mask)
                used_tapped[i] = True
                if backtrack(bit_idx + 1, rem_cost):
                    return True
                used_tapped[i] = False
        if rem_cost > 0:
            for p_idx, cnt in list(avail.items()):
                if cnt > 0 and table.civ_mask_of(p_idx) & civ_bit:
                    avail[p_idx] = cnt - 1
                    if backtrack(bit_idx + 1, rem_cost - 1):
                        return True
                    avail[p_idx] = cnt
        return False
    return backtrack(0, remaining_cost)

def can_pay_cost(mana_zone: list[CardInstance], table: ManaProfileTable, cost: int, required_civs: Civ) -> bool:
    if cost == 0:
        return required_civs == Civ.NONE
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    return can_complete_payment([], untapped_counts, table, cost, required_civs)

def get_valid_next_taps(mana_zone: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ) -> list[int]:
    if remaining_cost <= 0:
        return []
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    valid: list[int] = []
    for p_idx in sorted(untapped_counts.keys()):
        if untapped_counts[p_idx] <= 0:
            continue
        next_counts = dict(untapped_counts)
        next_counts[p_idx] -= 1
        next_tapped = [*tapped_civ_masks, table.civ_mask_of(p_idx)]
        if can_complete_payment(next_tapped, next_counts, table, remaining_cost - 1, required_civs):
            valid.append(p_idx)
    return valid

def should_auto_skip_mana_pay(mana_zone: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ) -> bool:
    if remaining_cost <= 0:
        return True
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    total_untapped = sum(untapped_counts.values())
    if total_untapped == remaining_cost:
        return True
    valid = get_valid_next_taps(mana_zone, table, tapped_civ_masks, remaining_cost, required_civs)
    return len(valid) <= 1

def get_valid_next_untaps(mana_zone: list[CardInstance], table: ManaProfileTable, remaining_untap: int) -> list[int]:
    if remaining_untap <= 0:
        return []
    tapped_counts = count_mana_profiles(mana_zone, table, tapped=True)
    return sorted((p_idx for p_idx, cnt in tapped_counts.items() if cnt > 0))

def should_auto_skip_mana_untap(mana_zone: list[CardInstance], table: ManaProfileTable, remaining_untap: int) -> bool:
    if remaining_untap <= 0:
        return True
    tapped_counts = count_mana_profiles(mana_zone, table, tapped=True)
    total_tapped = sum(tapped_counts.values())
    if total_tapped <= remaining_untap:
        return True
    return len([cnt for cnt in tapped_counts.values() if cnt > 0]) <= 1

def compute_remaining_civs(required_civs: Civ, tapped_civ_masks: list[int]) -> Civ:
    rem = required_civs
    if rem == Civ.NONE:
        return Civ.NONE
    sorted_masks = sorted(tapped_civ_masks, key=lambda m: m.bit_count())
    for mask in sorted_masks:
        for c in CIV_ORDER:
            if rem & c and mask & int(c):
                rem &= ~c
                break
    return rem
