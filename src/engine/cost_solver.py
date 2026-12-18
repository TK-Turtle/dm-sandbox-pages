from __future__ import annotations
from dataclasses import dataclass, field
from src.engine.models import CIV_ORDER, CardDef, CardInstance, CardType, Civ, format_civs
MAX_MANA_PROFILES = 12
MAX_MANA_PROFILE_KEYS = 64
ALL_5_CIVS_MASK = int(Civ.LIGHT | Civ.WATER | Civ.DARKNESS | Civ.FIRE | Civ.NATURE)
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
            table.register(key)
        return table

    def register(self, key: ManaProfileKey) -> int:
        existing = self.key_to_idx.get(key)
        if existing is not None:
            return existing
        idx = len(self.keys)
        self.keys.append(key)
        self.key_to_idx[key] = idx
        return idx

    def index_of(self, card: CardInstance) -> int:
        key = profile_key_for_card(card)
        existing = self.key_to_idx.get(key)
        if existing is not None:
            return existing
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

def can_complete_payment(tapped_civ_masks: list[int], untapped_profile_counts: dict[int, int], table: ManaProfileTable, remaining_cost: int, required_civs: Civ, *, all_mana_all_civs: bool=False) -> bool:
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
    avail_by_mask: dict[int, int] = {}
    for p_idx, cnt in untapped_profile_counts.items():
        if cnt <= 0:
            continue
        mask = ALL_5_CIVS_MASK if all_mana_all_civs else table.civ_mask_of(p_idx)
        if mask:
            avail_by_mask[mask] = avail_by_mask.get(mask, 0) + cnt
    effective_tapped = [ALL_5_CIVS_MASK if m != 0 else 0 for m in tapped_civ_masks] if all_mana_all_civs else tapped_civ_masks
    scored_bits: list[tuple[int, int]] = []
    for civ_bit in req_bits:
        supply = sum((1 for m in effective_tapped if m & civ_bit)) + sum((cnt for m, cnt in avail_by_mask.items() if m & civ_bit))
        if supply == 0:
            return False
        scored_bits.append((supply, civ_bit))
    scored_bits.sort(key=lambda pair: pair[0])
    ordered_req_bits = [civ_bit for _, civ_bit in scored_bits]
    used_tapped = [False] * len(effective_tapped)
    mask_keys = list(avail_by_mask.keys())

    def backtrack(bit_idx: int, rem_cost: int) -> bool:
        if bit_idx == len(ordered_req_bits):
            return True
        civ_bit = ordered_req_bits[bit_idx]
        tried_masks: set[int] = set()
        for i, mask in enumerate(effective_tapped):
            if not used_tapped[i] and mask & civ_bit and (mask not in tried_masks):
                tried_masks.add(mask)
                used_tapped[i] = True
                if backtrack(bit_idx + 1, rem_cost):
                    return True
                used_tapped[i] = False
        if rem_cost > 0:
            for mask in mask_keys:
                cnt = avail_by_mask[mask]
                if cnt > 0 and mask & civ_bit:
                    avail_by_mask[mask] = cnt - 1
                    if backtrack(bit_idx + 1, rem_cost - 1):
                        return True
                    avail_by_mask[mask] = cnt
        return False
    return backtrack(0, remaining_cost)

def can_pay_cost(mana_zone: list[CardInstance], table: ManaProfileTable, cost: int, required_civs: Civ, *, all_mana_all_civs: bool=False) -> bool:
    if cost == 0:
        return required_civs == Civ.NONE
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    return can_complete_payment([], untapped_counts, table, cost, required_civs, all_mana_all_civs=all_mana_all_civs)

def get_valid_next_taps(mana_zone: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ, *, all_mana_all_civs: bool=False) -> list[int]:
    if remaining_cost <= 0:
        return []
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    valid: list[int] = []
    for p_idx in sorted(untapped_counts.keys()):
        if untapped_counts[p_idx] <= 0:
            continue
        next_counts = dict(untapped_counts)
        next_counts[p_idx] -= 1
        next_mask = ALL_5_CIVS_MASK if all_mana_all_civs else table.civ_mask_of(p_idx)
        next_tapped = [*tapped_civ_masks, next_mask]
        if can_complete_payment(next_tapped, next_counts, table, remaining_cost - 1, required_civs, all_mana_all_civs=all_mana_all_civs):
            valid.append(p_idx)
    return valid

def should_auto_skip_mana_pay(mana_zone: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ, *, all_mana_all_civs: bool=False) -> bool:
    if remaining_cost <= 0:
        return True
    untapped_counts = count_mana_profiles(mana_zone, table, tapped=False)
    total_untapped = sum(untapped_counts.values())
    if total_untapped == remaining_cost:
        return True
    valid = get_valid_next_taps(mana_zone, table, tapped_civ_masks, remaining_cost, required_civs, all_mana_all_civs=all_mana_all_civs)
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

def _min_extra_cards_for_civs(tapped_civ_masks: list[int], required_civs: Civ) -> int:
    if required_civs == Civ.NONE:
        return 0
    req_list = [int(c) for c in CIV_ORDER if required_civs & c]
    n_req = len(req_list)
    n_tap = len(tapped_civ_masks)
    if n_tap == 0:
        return n_req
    match_req = [-1] * n_req

    def dfs(u: int, visited: list[bool]) -> bool:
        m = tapped_civ_masks[u]
        for v in range(n_req):
            if not visited[v] and m & req_list[v]:
                visited[v] = True
                if match_req[v] == -1 or dfs(match_req[v], visited):
                    match_req[v] = u
                    return True
        return False
    matched = 0
    for u in range(n_tap):
        if dfs(u, [False] * n_req):
            matched += 1
            if matched == n_req:
                return 0
    return n_req - matched

def is_mana_payment_satisfied(tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ) -> bool:
    if remaining_cost > 0:
        return False
    return _min_extra_cards_for_civs(tapped_civ_masks, required_civs) == 0

def can_complete_mana_payment_exact(untapped_cards: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ, *, face_down_uids: set[int] | None=None, crystal_soul: int=0, face_down_only: bool=False, all_mana_all_civs: bool=False) -> bool:
    fd_uids = face_down_uids or set()
    if face_down_only:
        fd_cnt = sum((1 for c in untapped_cards if c.uid in fd_uids))
        return fd_cnt >= max(0, remaining_cost)
    eff_tapped = [ALL_5_CIVS_MASK if m != 0 else 0 for m in tapped_civ_masks] if all_mana_all_civs else tapped_civ_masks
    if is_mana_payment_satisfied(eff_tapped, remaining_cost, required_civs):
        return True
    val_fd = max(1, crystal_soul)
    fd_cards = [c for c in untapped_cards if c.uid in fd_uids]
    fu_cards = [c for c in untapped_cards if c.uid not in fd_uids]
    min_extra = _min_extra_cards_for_civs(eff_tapped, required_civs)
    rem_pos = max(0, remaining_cost)
    if not fd_cards:
        if min_extra > rem_pos or len(fu_cards) < rem_pos:
            return False
        fu_counts = count_mana_profiles(fu_cards, table, tapped=False)
        return can_complete_payment(eff_tapped, fu_counts, table, rem_pos, required_civs, all_mana_all_civs=all_mana_all_civs)
    fu_counts = count_mana_profiles(fu_cards, table, tapped=False)
    max_fd = len(fd_cards)
    if remaining_cost > 0:
        max_fd = min(max_fd, (remaining_cost + val_fd - 1) // val_fd)
    else:
        max_fd = 0
    for n_fd in range(max_fd + 1):
        rem_after_fd = max(0, remaining_cost - n_fd * val_fd)
        if (val_fd <= 1 or n_fd == 0) and min_extra > rem_after_fd:
            continue
        need_fu = max(rem_after_fd, min_extra)
        if len(fu_cards) < need_fu:
            continue
        if need_fu == 0 and min_extra == 0:
            return True
        if can_complete_payment(eff_tapped, fu_counts, table, need_fu, required_civs, all_mana_all_civs=all_mana_all_civs):
            return True
    return False

def get_valid_next_mana_cards(untapped_cards: list[CardInstance], table: ManaProfileTable, tapped_civ_masks: list[int], remaining_cost: int, required_civs: Civ, *, face_down_uids: set[int] | None=None, crystal_soul: int=0, face_down_only: bool=False, all_mana_all_civs: bool=False) -> list[CardInstance]:
    eff_tapped = [ALL_5_CIVS_MASK if m != 0 else 0 for m in tapped_civ_masks] if all_mana_all_civs else tapped_civ_masks
    if is_mana_payment_satisfied(eff_tapped, remaining_cost, required_civs) and (not face_down_only):
        return []
    if face_down_only and remaining_cost <= 0:
        return []
    fd_uids = face_down_uids or set()
    val_fd = max(1, crystal_soul)
    valid: list[CardInstance] = []
    memo: dict[tuple[int, bool], bool] = {}
    for idx, card in enumerate(untapped_cards):
        is_fd = card.uid in fd_uids
        if face_down_only and (not is_fd):
            continue
        if is_fd and remaining_cost <= 0:
            continue
        card_mask = 0 if is_fd else ALL_5_CIVS_MASK if all_mana_all_civs else int(card.card_def.civs)
        key = (card_mask, is_fd)
        if key not in memo:
            rest = untapped_cards[:idx] + untapped_cards[idx + 1:]
            if is_fd:
                next_rem = max(0, remaining_cost - (1 if face_down_only else val_fd))
                next_masks = tapped_civ_masks
            else:
                next_rem = max(0, remaining_cost - 1)
                next_masks = [*tapped_civ_masks, card_mask]
            memo[key] = can_complete_mana_payment_exact(rest, table, next_masks, next_rem, required_civs, face_down_uids=fd_uids, crystal_soul=crystal_soul, face_down_only=face_down_only, all_mana_all_civs=all_mana_all_civs)
        if memo[key]:
            valid.append(card)
    return valid
