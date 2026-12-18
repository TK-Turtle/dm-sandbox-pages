from __future__ import annotations
import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from src.engine.cost_solver import ManaProfileTable
from src.engine.models import CIV_ORDER, CardDef, CardInstance, CardType, Civ, ElementStack, IllegalStateError, ManaPayContext, ManaUntapContext, PendingChoice, Phase
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CARDS_PATH = PROJECT_ROOT / 'data' / 'cards.json'
DEFAULT_DECKS_PATH = PROJECT_ROOT / 'data' / 'decks.json'
MAX_HAND_SLOTS = 14
MAX_BZ_SLOTS = 8
OBS_MAX_BZ_SLOTS = MAX_BZ_SLOTS
ENGINE_MAX_BZ_SLOTS = 20
MAX_ACTIONS_PER_TURN = 50

def load_card_catalog(cards_path: Path=DEFAULT_CARDS_PATH) -> dict[str, CardDef]:
    with cards_path.open('r', encoding='utf-8') as f:
        raw = json.load(f)
    return {entry['card_id']: CardDef.from_dict(entry) for entry in raw['cards']}
LEGACY_DECK_ID_ALIASES: dict[str, str] = {'deari_ddd_v1': 'area26_deari_redzone', 'golgy_oger_v1': 'area26_golgy_oger', 'golphan_zenaku_v1': 'area26_4c_golphan'}

def resolve_deck_id(deck_id: str, decks: dict[str, dict[str, Any]]) -> str:
    if deck_id in decks:
        return deck_id
    alias = LEGACY_DECK_ID_ALIASES.get(deck_id)
    if alias and alias in decks:
        return alias
    raise ValueError(f'Unknown deck_id: {deck_id}')

def load_deck_configs(decks_path: Path=DEFAULT_DECKS_PATH) -> dict[str, dict[str, Any]]:
    with decks_path.open('r', encoding='utf-8') as f:
        raw = json.load(f)
    return raw['decks']

@dataclass
class PendingEvent:
    event_key: str
    source_uid: int = -1
    source_instance_id: int = -1
    payload: dict[str, Any] = field(default_factory=dict)

@dataclass
class AttackContext:
    attacker_instance_id: int
    attacker_uid: int
    start_mana_civs: Civ
    declared_ddd_uids: list[int] = field(default_factory=list)
    ddd_resolved: bool = False
    break_resolved: bool = False
    end_resolved: bool = False

@dataclass
class GameState:
    deck_id: str
    archetype: str
    max_turns: int
    seed: int
    known_deck_defs: list[CardDef]
    mana_table: ManaProfileTable
    deck: list[CardInstance] = field(default_factory=list)
    shields: list[CardInstance] = field(default_factory=list)
    shield_under_cards: dict[int, list[CardInstance]] = field(default_factory=dict)
    hand: list[CardInstance] = field(default_factory=list)
    mana_zone: list[CardInstance] = field(default_factory=list)
    battle_zone: list[ElementStack] = field(default_factory=list)
    graveyard: list[CardInstance] = field(default_factory=list)
    revealed_cards: list[CardInstance] = field(default_factory=list)
    turn: int = 1
    phase: Phase = Phase.MANA_CHARGE
    return_phase_stack: list[Phase] = field(default_factory=list)
    virtual_opponent_shields: int = 5
    opponent_has_valhalla: bool = False
    next_instance_id: int = 1
    next_enter_seq: int = 1
    actions_this_turn: int = 0
    mana_charged_this_turn: bool = False
    elements_entered_this_turn: int = 0
    broke_shield_this_turn: bool = False
    drache_mana_tamaseed_used_turn: int = -1
    spells_cast_this_turn: int = 0
    creatures_entered_this_turn: int = 0
    boost_on_turn2: bool = False
    total_shields_broken: int = 0
    pending_choice: PendingChoice | None = None
    mana_pay_ctx: ManaPayContext | None = None
    mana_untap_ctx: ManaUntapContext | None = None
    attack_ctx: AttackContext | None = None
    pending_events: list[PendingEvent] = field(default_factory=list)
    hand_trigger_candidates: list[int] = field(default_factory=list)
    declared_hand_trigger_uids: list[int] = field(default_factory=list)
    done: bool = False
    won: bool = False
    win_reason: str = ''
    action_history: list[int] = field(default_factory=list)
    event_log: list[str] = field(default_factory=list)
    t1_mana_charge_card: str | None = None
    under_snapshots: dict[int, int] = field(default_factory=dict)

    @classmethod
    def create(cls, deck_id: str='area26_deari_redzone', seed: int=0, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH) -> GameState:
        catalog = load_card_catalog(cards_path)
        decks = load_deck_configs(decks_path)
        deck_id = resolve_deck_id(deck_id, decks)
        deck_cfg = decks[deck_id]
        deck_defs: list[CardDef] = []
        for card_id, count in deck_cfg['cards'].items():
            if card_id not in catalog:
                raise ValueError(f"Card '{card_id}' in deck '{deck_id}' not found in catalog")
            for _ in range(int(count)):
                deck_defs.append(catalog[card_id])
        if len(deck_defs) != 40:
            raise IllegalStateError(f"Deck '{deck_id}' must have 40 cards, got {len(deck_defs)}")
        rng = random.Random(seed)
        instances = [CardInstance(uid=i, card_def=cd) for i, cd in enumerate(deck_defs)]
        rng.shuffle(instances)
        shields = instances[:5]
        hand = instances[5:10]
        deck = instances[10:]
        mana_table = ManaProfileTable.from_deck_defs(deck_defs)
        state = cls(deck_id=deck_id, archetype=deck_cfg['archetype'], max_turns=int(deck_cfg['max_turns']), seed=seed, known_deck_defs=deck_defs, mana_table=mana_table, deck=deck, shields=shields, hand=hand, turn=1, phase=Phase.MANA_CHARGE)
        state.log(f'[Turn 1] Start (Seed={seed}, Deck={deck_id})')
        state.verify_40_card_invariant()
        return state

    def log(self, msg: str) -> None:
        self.event_log.append(msg)

    def all_card_uids(self) -> list[int]:
        uids: list[int] = []
        for zone in (self.deck, self.shields, self.hand, self.mana_zone, self.graveyard, self.revealed_cards):
            for c in zone:
                uids.append(c.uid)
        for under_list in self.shield_under_cards.values():
            for c in under_list:
                uids.append(c.uid)
        for stack in self.battle_zone:
            for c in stack.all_cards():
                uids.append(c.uid)
            for c in stack.seals:
                uids.append(c.uid)
        return uids

    def verify_40_card_invariant(self) -> None:
        uids = self.all_card_uids()
        if len(uids) != 40 or len(set(uids)) != 40:
            raise IllegalStateError(f'40-card invariant violated: count={len(uids)}, unique={len(set(uids))}')

    def find_stack(self, instance_id: int) -> ElementStack | None:
        for stack in self.battle_zone:
            if stack.instance_id == instance_id:
                return stack
        return None

    def find_hand_card(self, uid: int) -> CardInstance | None:
        for card in self.hand:
            if card.uid == uid:
                return card
        return None

    def find_mana_card(self, uid: int) -> CardInstance | None:
        for card in self.mana_zone:
            if card.uid == uid:
                return card
        return None

    def find_grave_card(self, uid: int) -> CardInstance | None:
        for card in self.graveyard:
            if card.uid == uid:
                return card
        return None

    def has_dream_on_board(self, card_id: str) -> bool:
        return any((stack.top_card.card_id == card_id for stack in self.battle_zone))

    def mana_civs(self) -> Civ:
        civs = Civ.NONE
        for card in self.mana_zone:
            civs |= card.card_def.civs
        return civs

    def untapped_mana_count(self) -> int:
        return sum((1 for c in self.mana_zone if not c.tapped))

    def tapped_mana_count(self) -> int:
        return sum((1 for c in self.mana_zone if c.tapped))

    def has_drache_der_zen(self) -> bool:
        return any((s.top_card.card_id == 'drache_der_zen' for s in self.battle_zone))

    def drache_tamaseed_discount(self) -> int:
        count = sum((1 for s in self.battle_zone if s.top_card.card_id == 'drache_der_zen'))
        return 2 * count

    def neo_cost_reduction(self) -> int:
        total = 0
        for stack in self.battle_zone:
            total += stack.effective_super_soul_x().count('ssx_neo_cost_minus_1')
        return total

    def total_board_breakers(self) -> int:
        return sum((s.top_card.card_def.breakers for s in self.battle_zone if s.is_creature))

    def draw_card(self) -> CardInstance | None:
        if not self.deck:
            self.done = True
            self.won = False
            self.win_reason = 'DECK_OUT'
            self.phase = Phase.GAME_OVER
            return None
        card = self.deck.pop(0)
        card.tapped = False
        self.hand.append(card)
        return card

    def boost_from_deck(self, *, tapped: bool=False) -> CardInstance | None:
        if not self.deck:
            return None
        card = self.deck.pop(0)
        card.tapped = tapped or card.card_def.is_multicolor()
        self.mana_zone.append(card)
        if self.turn == 2:
            self.boost_on_turn2 = True
        return card

    def mill_from_deck(self, count: int) -> list[CardInstance]:
        milled: list[CardInstance] = []
        for _ in range(count):
            if not self.deck:
                break
            card = self.deck.pop(0)
            card.tapped = False
            self.graveyard.append(card)
            milled.append(card)
        return milled

    def create_element_on_board(self, card: CardInstance, *, evolve_target: ElementStack | None=None, grant_temp_sa: bool=False) -> ElementStack:
        card.tapped = False
        if evolve_target is not None:
            evolve_target.evolve_with(card)
            if grant_temp_sa:
                evolve_target.temp_sa_turn = self.turn
            stack = evolve_target
        else:
            stack = ElementStack(instance_id=self.next_instance_id, top_card=card, entered_turn=self.turn, entered_seq=self.next_enter_seq, temp_sa_turn=self.turn if grant_temp_sa else -1, last_card_count_snapshot=1)
            self.next_instance_id += 1
            self.next_enter_seq += 1
            self.battle_zone.append(stack)
        self.elements_entered_this_turn += 1
        if card.card_def.card_type == CardType.CREATURE:
            self.creatures_entered_this_turn += 1
        return stack

    def leave_battle_zone(self, stack: ElementStack, destination: str='graveyard') -> bool:
        if stack.cant_leave_until_turn >= self.turn:
            return False
        if stack.top_card.card_def.is_g_neo and stack.is_evolution:
            leaving_cards = list(stack.under_cards)
            stack.under_cards.clear()
            stack.last_card_count_snapshot = stack.total_cards
            self._send_cards_to(leaving_cards, destination)
            return False
        if stack in self.battle_zone:
            self.battle_zone.remove(stack)
        self._send_cards_to(stack.all_cards(), destination)
        return True

    def put_stack_under(self, source_stack: ElementStack, target_stack: ElementStack) -> None:
        if source_stack.instance_id == target_stack.instance_id:
            raise IllegalStateError('Cannot put a stack under itself')
        self.under_snapshots[source_stack.top_card.uid] = source_stack.total_cards
        cards = source_stack.all_cards()
        if source_stack in self.battle_zone:
            self.battle_zone.remove(source_stack)
        target_stack.add_under_cards(cards)

    def _send_cards_to(self, cards: list[CardInstance], destination: str) -> None:
        for c in cards:
            c.tapped = False
            if destination == 'graveyard':
                self.graveyard.append(c)
            elif destination == 'hand':
                self.hand.append(c)
            elif destination == 'mana':
                c.tapped = c.card_def.is_multicolor()
                self.mana_zone.append(c)
            elif destination == 'deck_bottom':
                self.deck.append(c)
            else:
                self.graveyard.append(c)

    def compute_hidden_zone_counting(self) -> dict[str, float]:
        visible_defs: list[CardDef] = []
        for zone in (self.hand, self.mana_zone, self.graveyard, self.revealed_cards):
            visible_defs.extend((c.card_def for c in zone))
        for stack in self.battle_zone:
            visible_defs.extend((c.card_def for c in stack.all_cards()))
        total_by_id: dict[str, int] = {}
        def_by_id: dict[str, CardDef] = {}
        for cd in self.known_deck_defs:
            total_by_id[cd.card_id] = total_by_id.get(cd.card_id, 0) + 1
            def_by_id[cd.card_id] = cd
        for cd in visible_defs:
            total_by_id[cd.card_id] = max(0, total_by_id.get(cd.card_id, 0) - 1)
        rem_total = sum(total_by_id.values())
        civ_counts = {c: 0 for c in CIV_ORDER}
        mono_count = 0
        multi_count = 0
        boost_or_key_count = 0
        for cid, cnt in total_by_id.items():
            if cnt <= 0:
                continue
            cd = def_by_id[cid]
            for c in CIV_ORDER:
                if cd.civs & c:
                    civ_counts[c] += cnt
            if cd.is_multicolor():
                multi_count += cnt
            else:
                mono_count += cnt
            if cd.is_boost_card or cd.is_key_card:
                boost_or_key_count += cnt
        denom = max(1, rem_total)
        return {'remaining_total': float(rem_total), 'civ_L': civ_counts[Civ.LIGHT] / 40.0, 'civ_W': civ_counts[Civ.WATER] / 40.0, 'civ_D': civ_counts[Civ.DARKNESS] / 40.0, 'civ_F': civ_counts[Civ.FIRE] / 40.0, 'civ_N': civ_counts[Civ.NATURE] / 40.0, 'mono_ratio': mono_count / denom, 'multi_ratio': multi_count / denom, 'boost_key_ratio': boost_or_key_count / denom}
