from __future__ import annotations
import json
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from src.battle.battle_state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, load_battle_card_catalog, load_deck_configs
from src.engine.models import Civ
MAX_V5_POOL_SIZE = 40
DEFAULT_DECK_SIZE = 40
DEFAULT_MAX_COPIES = 4

@dataclass
class DeckPoolSpec:
    deck_id: str
    pool_card_ids: list[str]
    core_counts: dict[str, int]
    flex_candidates: list[str]
    min_copies: dict[str, int] = field(default_factory=dict)
    max_copies: dict[str, int] = field(default_factory=dict)
    default_max_copies: int = DEFAULT_MAX_COPIES
    deck_size: int = DEFAULT_DECK_SIZE

    def __post_init__(self) -> None:
        seen: set[str] = set()
        ordered_pool: list[str] = []
        for cid in list(self.pool_card_ids) + list(self.core_counts.keys()) + list(self.flex_candidates):
            s = str(cid)
            if s not in seen:
                seen.add(s)
                ordered_pool.append(s)
        if len(ordered_pool) > MAX_V5_POOL_SIZE:
            ordered_pool = ordered_pool[:MAX_V5_POOL_SIZE]
        self.pool_card_ids = ordered_pool
        pool_set = set(self.pool_card_ids)
        self.core_counts = {str(k): int(v) for k, v in self.core_counts.items() if int(v) > 0 and str(k) in pool_set}
        self.flex_candidates = [str(c) for c in self.flex_candidates if str(c) in pool_set]
        self.min_copies = {str(k): int(v) for k, v in self.min_copies.items() if int(v) > 0 and str(k) in pool_set}
        self.max_copies = {str(k): int(v) for k, v in self.max_copies.items() if int(v) >= 0 and str(k) in pool_set}

    @property
    def core_total(self) -> int:
        return sum(self.core_counts.values())

    @property
    def flex_slots(self) -> int:
        return max(0, int(self.deck_size) - self.core_total)

    def _cap_for(self, card_id: str) -> int:
        return int(self.max_copies.get(card_id, self.default_max_copies))

    def sample_counts(self, rng: random.Random) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for cid, cnt in self.core_counts.items():
            counts[cid] = max(counts[cid], min(int(cnt), self._cap_for(cid)))
        for cid, mn in self.min_copies.items():
            counts[cid] = max(counts[cid], min(int(mn), self._cap_for(cid)))
        total = sum(counts.values())
        if total > self.deck_size:
            raise ValueError(f'DeckPoolSpec({self.deck_id}) core/min counts sum to {total} > deck_size={self.deck_size}')
        remaining = self.deck_size - total
        if remaining == 0:
            return dict(counts)
        candidates = list(dict.fromkeys(self.flex_candidates or self.pool_card_ids))
        for _ in range(remaining):
            eligible = [cid for cid in candidates if counts[cid] < self._cap_for(cid)]
            if not eligible:
                eligible = [cid for cid in self.pool_card_ids if counts[cid] < self._cap_for(cid)]
            if not eligible:
                raise ValueError(f'DeckPoolSpec({self.deck_id}) cannot fill {remaining} flex slots within max_copies constraints')
            chosen = rng.choice(eligible)
            counts[chosen] += 1
        return {cid: int(cnt) for cid, cnt in counts.items() if cnt > 0}

    def sample_deck(self, rng: random.Random) -> list[str]:
        counts = self.sample_counts(rng)
        cards: list[str] = []
        for cid in self.pool_card_ids:
            cnt = counts.get(cid, 0)
            if cnt > 0:
                cards.extend([cid] * cnt)
        return cards

    def to_dict(self) -> dict[str, Any]:
        return {'deck_id': self.deck_id, 'pool_card_ids': list(self.pool_card_ids), 'core_counts': dict(self.core_counts), 'flex_candidates': list(self.flex_candidates), 'min_copies': dict(self.min_copies), 'max_copies': dict(self.max_copies), 'default_max_copies': int(self.default_max_copies), 'deck_size': int(self.deck_size)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeckPoolSpec:
        return cls(deck_id=str(data['deck_id']), pool_card_ids=[str(c) for c in data.get('pool_card_ids', [])], core_counts={str(k): int(v) for k, v in data.get('core_counts', {}).items()}, flex_candidates=[str(c) for c in data.get('flex_candidates', [])], min_copies={str(k): int(v) for k, v in data.get('min_copies', {}).items()}, max_copies={str(k): int(v) for k, v in data.get('max_copies', {}).items()}, default_max_copies=int(data.get('default_max_copies', DEFAULT_MAX_COPIES)), deck_size=int(data.get('deck_size', DEFAULT_DECK_SIZE)))

    @classmethod
    def from_base_deck(cls, deck_id: str, *, decks_path: Path=DEFAULT_DECKS_PATH, cards_path: Path=DEFAULT_CARDS_PATH, flex_slots: int=8, max_pool_size: int=MAX_V5_POOL_SIZE) -> DeckPoolSpec:
        decks = load_deck_configs(decks_path)
        if deck_id not in decks:
            raise ValueError(f'Unknown deck_id: {deck_id}')
        catalog = load_battle_card_catalog(cards_path)
        base_cards: dict[str, int] = {str(cid): int(cnt) for cid, cnt in decks[deck_id]['cards'].items()}
        target_flex = max(0, min(int(flex_slots), DEFAULT_DECK_SIZE))
        target_core = DEFAULT_DECK_SIZE - target_flex
        sorted_base = sorted(base_cards.items(), key=lambda kv: (-kv[1], kv[0]))
        core_counts: dict[str, int] = {}
        flex_candidates: list[str] = []
        core_so_far = 0
        for cid, cnt in sorted_base:
            if core_so_far < target_core:
                take = min(cnt, target_core - core_so_far)
                core_counts[cid] = take
                core_so_far += take
                if take < cnt:
                    flex_candidates.append(cid)
            else:
                flex_candidates.append(cid)

        def _civ_names(cd: Any) -> set[str]:
            mask = int(getattr(cd, 'civs', 0))
            return {c.name for c in Civ if c != Civ.NONE and mask & int(c)}
        deck_civs: set[str] = set()
        for cid in base_cards:
            cd = catalog.get(cid)
            if cd is not None:
                deck_civs.update(_civ_names(cd))
        pool_card_ids: list[str] = [cid for cid, _ in sorted_base]
        seen = set(pool_card_ids)
        extra_candidates: list[str] = []
        for cid in sorted(catalog.keys()):
            if cid in seen:
                continue
            cd = catalog[cid]
            cd_civs = _civ_names(cd)
            if deck_civs and cd_civs and cd_civs.issubset(deck_civs):
                extra_candidates.append(cid)
            if len(pool_card_ids) + len(extra_candidates) >= min(max_pool_size, MAX_V5_POOL_SIZE):
                break
        pool_card_ids.extend(extra_candidates)
        for cid in extra_candidates:
            if cid not in flex_candidates:
                flex_candidates.append(cid)
        return cls(deck_id=deck_id, pool_card_ids=pool_card_ids[:min(max_pool_size, MAX_V5_POOL_SIZE)], core_counts=core_counts, flex_candidates=flex_candidates)

def load_deck_pool_specs(path: Path | str) -> dict[str, DeckPoolSpec]:
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if isinstance(raw, dict) and 'deck_id' in raw:
        spec = DeckPoolSpec.from_dict(raw)
        return {spec.deck_id: spec}
    if isinstance(raw, dict) and 'pools' in raw:
        items = raw['pools']
    elif isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = list(raw.values())
    else:
        raise ValueError(f'Unsupported deck pool JSON structure in {path}')
    specs: dict[str, DeckPoolSpec] = {}
    for item in items:
        spec = DeckPoolSpec.from_dict(item)
        specs[spec.deck_id] = spec
    return specs
