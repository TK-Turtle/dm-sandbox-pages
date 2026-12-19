from __future__ import annotations
import random
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any
from src.engine.cost_solver import ManaProfileTable
from src.engine.models import CardDef, CardInstance, Civ, ElementStack
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, load_card_catalog, load_deck_configs

@lru_cache(maxsize=4)
def _load_battle_card_catalog_cached(cards_path_str: str) -> dict[str, CardDef]:
    base = load_card_catalog(Path(cards_path_str))
    merged: dict[str, CardDef] = dict(base)
    try:
        from src.battle.effect_dsl import load_2block_card_defs
        two_block = load_2block_card_defs()
    except Exception:
        two_block = {}
    next_nid = max((cd.numeric_id for cd in merged.values()), default=0) + 1
    if next_nid < 64:
        next_nid = 64
    for cid, cd in two_block.items():
        if cid not in merged:
            merged[cid] = replace(cd, numeric_id=next_nid)
            next_nid += 1
    return merged

def load_battle_card_catalog(cards_path: Path=DEFAULT_CARDS_PATH) -> dict[str, CardDef]:
    return dict(_load_battle_card_catalog_cached(str(Path(cards_path).resolve())))
TWO_BLOCK_TO_CANONICAL_ID: dict[str, str] = {'dm25rp1_001': 'naishoel', 'dm25rp1_011': 'rrr_spell', 'dm25rp1_018': 'svelnir', 'dm25rp1_022': 'soul_scarlet_akane', 'dm25rp1_047': 'be_together', 'dm25rp1_055': 'gayardo_sky_a3', 'dm25rp1_s02': 'hydro_bismarck', 'dm25rp1_s06': 'ja_gantei', 'dm25rp1_s08': 'president_golphan', 'dm25rp1_s11': 'yamata_snake', 'dm25rp2_012': 'one_on_fairy', 'dm25rp2_013': 'soul_sunlight_kohaku', 'dm25rp2_020': 'matata_261', 'dm25rp2_024': 'hole_in_land_hercules', 'dm25rp2_029': 'goldham_sax', 'dm25rp2_033': 'time_changer', 'dm25rp2_046': 'ushi_waka_gogo8', 'dm25rp2_076': 'royal_bear5', 'dm25rp2_or1': 'jashin_vridgard', 'dm25rp2_s01': 'canzone', 'dm25rp2_s02': 'sixfall_partaki', 'dm25rp2_s06': 'ja_gantei_part2', 'dm25rp2_s07': 'golgy_oger', 'dm25rp3_005': 'atsuki_redzone_z', 'dm25rp3_006': 'pp_p', 'dm25rp3_011': 'perfect_ignition', 'dm25rp3_027': 'ja_red', 'dm25rp3_075': 'top_gija', 'dm25rp3_dm1': 'jado_redzone', 'dm25rp3_s06': 'saga_in_zenaku', 'dm25rp3_s11': 'dias_z', 'dm25rp4_003': 'maga_warudo_barom', 'dm25rp4_006': 'ankoku_maken', 'dm25rp4_012': 'golgy_next', 'dm25rp4_013': 'uru_jewel', 'dm25rp4_014': 'shinfu_daimakuma', 'dm25rp4_016': 'great_blue_vision', 'dm25rp4_030': 'gindan_fairy', 'dm25rp4_050': 'akane_asagi_kohaku', 'dm25rp4_dm1': 'dogiragon_oudo', 'dm25rp4_s01': 'genesis_golphan', 'dm25rp4_s07': 'drache_der_zen', 'dm26rp1_047': 'hustle_castle_7th', 'dm26rp1_dm001': 'bolmeteus_reverse', 'dm26rp1_s004': 'admiral_alegre', 'dm26rp1_s006': 'venom_rumble', 'dm26rp1_s007': 'bolshack_mebius', 'dm26rp1_s009': 'dagura_japanikan', 'dm26rp2_010': 'death_wermut', 'dm26rp2_021': 'sakusaku_utsubeshi_now', 'dm26rp2_s002': 'everlast_v', 'dm26rp2_s007': 'miradante_spear', 'promoy25_040': 'fairy_re_life'}

def canonical_card_id(card_id: str) -> str:
    return TWO_BLOCK_TO_CANONICAL_ID.get(card_id, card_id)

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
    extra: dict[str, Any] = field(default_factory=dict)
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
    non_creatures_played_this_turn: int = 0
    spells_cast_this_turn: int = 0
    turbo_rush_active: bool = False
    broke_shield_this_turn: bool = False
    broke_shield_this_attack: bool = False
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
    abyss_or_evo_tapped_turn: int = -1
    final_rev_used_turn: int = -1
    extreme_final_rev_used: bool = False
    shield_under_cards: dict[int, list[CardInstance]] = field(default_factory=dict)
    used_once_per_turn: dict[str, int] = field(default_factory=dict)
    extra_turns_queued: int = 0
    known_deck_uids: set[int] = field(default_factory=set)
    mana_charge_history: list[tuple[int, int]] = field(default_factory=list)
    public_card_slots: list[int] = field(default_factory=list)
    prev_turn_plays: int = 0
    prev_turn_charged_mana: bool = False
    prev_turn_attacked: bool = False
    this_turn_charged_mana: bool = False
    this_turn_attacked: bool = False

    def mark_card_public(self, card: CardInstance) -> None:
        card.known_to_owner = True
        card.known_to_opponent = True
        if card.uid not in self.public_card_slots and len(self.public_card_slots) < 40:
            self.public_card_slots.append(card.uid)

    def mark_card_known_to_owner(self, card: CardInstance, *, in_deck: bool=False) -> None:
        card.known_to_owner = True
        if in_deck:
            self.known_deck_uids.add(card.uid)

    def clear_deck_knowledge(self) -> None:
        self.known_deck_uids.clear()
        for c in self.deck:
            c.known_to_owner = False
            c.known_to_opponent = False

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
            if s.is_sealed or not s.is_creature:
                continue
            total += s.effective_super_soul_x().count('ssx_neo_cost_minus_1')
        return total

    def drache_tamaseed_discount(self) -> int:
        return 2 * sum((1 for s in self.battle_zone if not s.is_sealed and s.is_creature and (canonical_card_id(s.top_card.card_id) == 'drache_der_zen')))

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
    shield_break_stack: list[dict[str, Any]] = field(default_factory=list)
    resolving_zone: list[CardInstance] = field(default_factory=list)
    resolving_spell_meta: dict[int, dict[str, Any]] = field(default_factory=dict)
    next_enter_seq: int = 1
    current_break_count: int = 0
    shield_left_global_turn: int = 0
    action_history: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def create(cls, human_deck_id: str='area26_deari_redzone', ai_deck_id: str='area26_golgy_oger', seed: int=42, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH, first_player: int=0, human_deck_cards: list[str] | None=None, ai_deck_cards: list[str] | None=None) -> BattleState:
        catalog = load_battle_card_catalog(cards_path)
        decks = load_deck_configs(decks_path)
        fp = 1 if int(first_player) == 1 else 0
        p0_label = 'あなた (先攻)' if fp == 0 else 'あなた (後攻)'
        p1_label = 'AI (後攻)' if fp == 0 else 'AI (先攻)'
        players: list[PlayerZoneState] = []
        for pid, (label, deck_id, custom_cards) in enumerate([(p0_label, human_deck_id, human_deck_cards), (p1_label, ai_deck_id, ai_deck_cards)]):
            deck_defs: list[CardDef] = []
            if custom_cards is not None:
                for cid in custom_cards:
                    if cid not in catalog:
                        raise ValueError(f'Unknown card_id in custom deck: {cid}')
                    deck_defs.append(catalog[cid])
            else:
                if deck_id not in decks:
                    raise ValueError(f'Unknown deck_id: {deck_id}')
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
