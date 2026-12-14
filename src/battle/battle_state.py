from __future__ import annotations
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from src.engine.cost_solver import ManaProfileTable
from src.engine.models import CardDef, CardInstance, Civ, ElementStack
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, load_card_catalog, load_deck_configs

@dataclass
class TriggerEvent:
    trigger_id: int
    owner_id: int
    trigger_type: str
    source_card: CardInstance
    source_stack_id: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)

@dataclass
class PendingChoice:
    effect_id: str
    choice_kind: str
    source_card_name: str
    prompt: str
    candidates: list[CardInstance] = field(default_factory=list)
    target_instance_ids: list[int | None] = field(default_factory=list)
    candidate_labels: list[str] = field(default_factory=list)
    allow_pass: bool = False
    pass_label: str = '選ばない（スキップ）'
    return_phase: str = 'MAIN'
    pool: list[CardInstance] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    owner_id: int | None = None
    return_decision_player: int | None = None

@dataclass
class PlayerZoneState:
    player_id: int
    name: str
    deck_id: str
    mana_table: ManaProfileTable
    deck: list[CardInstance] = field(default_factory=list)
    shields: list[CardInstance] = field(default_factory=list)
    hand: list[CardInstance] = field(default_factory=list)
    mana_zone: list[CardInstance] = field(default_factory=list)
    battle_zone: list[ElementStack] = field(default_factory=list)
    graveyard: list[CardInstance] = field(default_factory=list)
    next_instance_id: int = 1
    turn_count: int = 0
    cannot_leave_until: dict[int, int] = field(default_factory=dict)
    sa_granted_ids: set[int] = field(default_factory=set)
    return_to_deck_bottom_eot_ids: list[int] = field(default_factory=list)
    abyss_zone: list[CardInstance] = field(default_factory=list)
    creatures_played_this_turn: int = 0
    spells_cast_this_turn: int = 0
    turbo_rush_active: bool = False
    broke_shield_this_turn: bool = False
    shields_broken_this_turn: int = 0
    spell_locked_until_global_turn: int = -1
    used_ssx_turn: dict[tuple[int, str], int] = field(default_factory=dict)
    face_up_shield_uids: set[int] = field(default_factory=set)
    face_down_mana_uids: set[int] = field(default_factory=set)
    drache_mana_tamaseed_used_turn: int = -1
    mana_summon_used_turn: int = -1
    temp_summonable_uids: set[int] = field(default_factory=set)
    next_creature_cost_discount: int = 0
    gamma_discount_used_turn: int = -1
    final_rev_used_turn: int = -1
    extreme_final_rev_used: bool = False

    def __post_init__(self) -> None:
        if self.next_instance_id == 1 and self.player_id != 0:
            self.next_instance_id = 1 + self.player_id * 10000

    def is_mana_face_down(self, card: CardInstance) -> bool:
        return card.uid in self.face_down_mana_uids

    def face_down_mana_count(self) -> int:
        return sum((1 for c in self.mana_zone if c.uid in self.face_down_mana_uids))

    def untapped_face_down_mana_count(self) -> int:
        return sum((1 for c in self.mana_zone if not c.tapped and c.uid in self.face_down_mana_uids))

    def civil_count(self, civ: Civ) -> int:
        if civ == Civ.NONE:
            return 0
        return sum((1 for s in self.battle_zone if not s.is_sealed and (s.is_creature or s.is_tamaseed) and bool(s.top_card.card_def.civs & civ)))

    def darkness_civil_count(self) -> int:
        return self.civil_count(Civ.DARKNESS)

    def mana_civs(self) -> Civ:
        civs = Civ.NONE
        for c in self.mana_zone:
            if c.uid in self.face_down_mana_uids:
                continue
            civs |= c.card_def.civs
        return civs

    def untapped_mana_count(self) -> int:
        return sum((1 for c in self.mana_zone if not c.tapped))

    def neo_cost_reduction(self) -> int:
        total = 0
        for s in self.battle_zone:
            total += s.effective_super_soul_x().count('ssx_neo_cost_minus_1')
        return total

    def drache_tamaseed_discount(self) -> int:
        return 2 * sum((1 for s in self.battle_zone if s.top_card.card_id == 'drache_der_zen'))

    def find_stack(self, instance_id: int) -> ElementStack | None:
        for s in self.battle_zone:
            if s.instance_id == instance_id:
                return s
        return None

@dataclass
class BattleState:
    players: list[PlayerZoneState]
    turn_player: int = 0
    decision_player: int = 0
    global_turn: int = 1
    phase: str = 'MANA_CHARGE'
    pending_attacker_id: int | None = None
    pending_attack_target_id: int | None = None
    pending_effect: str | None = None
    pending_effect_ctx: dict[str, int] = field(default_factory=dict)
    pending_choice: PendingChoice | None = None
    return_phase: str = 'MAIN'
    winner: int | None = None
    win_reason: str = ''
    seed: int = 0
    event_log: list[str] = field(default_factory=list)
    creatures_entered_this_turn: int = 0
    elements_entered_this_turn: list[int] = field(default_factory=lambda: [0, 0])
    elements_destroyed_this_turn: int = 0
    ninja_strike_used_this_attack: bool = False
    counterattack_used_this_turn: bool = False
    final_revolution_used_this_turn: bool = False
    pending_attack_end_untap: bool = False
    pending_triggers: list[TriggerEvent] = field(default_factory=list)
    pending_slayer_destroys: list[tuple[int, int, str]] = field(default_factory=list)
    next_trigger_id: int = 1
    post_triggers_continuation: dict[str, Any] | None = None
    resolving_zone: list[CardInstance] = field(default_factory=list)
    shield_left_global_turn: int = 0

    @classmethod
    def create(cls, human_deck_id: str='deari_ddd_v1', ai_deck_id: str='golgy_oger_v1', seed: int=42, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH, first_player: int=0) -> BattleState:
        catalog = load_card_catalog(cards_path)
        decks = load_deck_configs(decks_path)
        fp = 1 if int(first_player) == 1 else 0
        p0_label = 'あなた (先攻)' if fp == 0 else 'あなた (後攻)'
        p1_label = 'AI (後攻)' if fp == 0 else 'AI (先攻)'
        players: list[PlayerZoneState] = []
        for pid, (label, deck_id) in enumerate([(p0_label, human_deck_id), (p1_label, ai_deck_id)]):
            if deck_id not in decks:
                raise ValueError(f'Unknown deck_id: {deck_id}')
            deck_defs: list[CardDef] = []
            for cid, cnt in decks[deck_id]['cards'].items():
                for _ in range(int(cnt)):
                    deck_defs.append(catalog[cid])
            rng = random.Random(seed + pid * 10007)
            instances = [CardInstance(uid=pid * 100 + i, card_def=cd) for i, cd in enumerate(deck_defs)]
            rng.shuffle(instances)
            players.append(PlayerZoneState(player_id=pid, name=label, deck_id=deck_id, mana_table=ManaProfileTable.from_deck_defs(deck_defs), shields=instances[:5], hand=instances[5:10], deck=instances[10:], turn_count=1 if pid == fp else 0))
        st = cls(players=players, turn_player=fp, decision_player=fp, global_turn=1, phase='MANA_CHARGE', seed=seed)
        first_str = 'あなた先攻' if fp == 0 else 'AI先攻'
        st.event_log.append(f'[Turn 1] 対戦開始 ({first_str} / あなた: {human_deck_id} vs AI: {ai_deck_id} / Seed={seed})')
        return st
