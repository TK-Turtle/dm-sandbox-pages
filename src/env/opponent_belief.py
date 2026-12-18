from __future__ import annotations
import math
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
import numpy as np
from src.engine.models import CIV_ORDER, CardDef, CardInstance, CardType
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, load_deck_configs
CARD_FEAT_DIM = 48
from src.env.god_observation import _card_flags
from src.env.observation import CARD_ID_BITS, OBS_DIM
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PlayerZoneState
OPP_PUBLIC_SUMMARY_DIM = 28
OPP_PUBLIC_BAG_DIM = 64
OPP_BZ_PERSISTENT_SLOTS = 8
OPP_BZ_PERSISTENT_FEAT_DIM = 12
OPP_BZ_PERSISTENT_DIM = OPP_BZ_PERSISTENT_SLOTS * OPP_BZ_PERSISTENT_FEAT_DIM
CARD_ID_BITS_V3 = 10
OPP_PUBLIC_DENSE_DIM = CARD_FEAT_DIM * 2
OPP_BZ_PERSISTENT_V3_FEAT_DIM = 1 + CARD_ID_BITS_V3 + 5
OPP_BZ_PERSISTENT_V3_DIM = OPP_BZ_PERSISTENT_SLOTS * OPP_BZ_PERSISTENT_V3_FEAT_DIM
MAX_TRACKED_DECKS = 12
MAX_TRACKED_ARCHETYPES = 6
BAYESIAN_POSTERIOR_DIM = MAX_TRACKED_DECKS + MAX_TRACKED_ARCHETYPES + 2
REMAINING_CATEGORY_NAMES: tuple[str, ...] = ('shield_trigger', 'guard_strike', 'defense_trigger', 'any_shield_defense', 'blocker', 'sa_or_mf', 'ambush_ddd_rev_ns', 'finisher_key')
NUM_REMAINING_CATEGORIES = len(REMAINING_CATEGORY_NAMES)
TRACKED_KEY_CARD_IDS: tuple[str, ...] = ('uru_jewel', 'rrr_spell', 'sakusaku_utsubeshi_now', 'gindan_fairy', 'soul_scarlet_akane', 'one_on_fairy', 'be_together', 'fairy_re_life', 'jado_redzone', 'dias_z', 'atsuki_redzone_z', 'perfect_ignition', 'golgy_oger', 'president_golphan', 'saga_in_zenaku', 'miradante_spear')
NUM_TRACKED_KEY_CARDS = len(TRACKED_KEY_CARD_IDS)
REMAINING_PROB_DIM = NUM_REMAINING_CATEGORIES * 3 + NUM_TRACKED_KEY_CARDS
OPP_BELIEF_OBS_DIM = OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM + OPP_BZ_PERSISTENT_DIM + BAYESIAN_POSTERIOR_DIM + REMAINING_PROB_DIM
OPP_BELIEF_V3_OBS_DIM = OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_DENSE_DIM + OPP_BZ_PERSISTENT_V3_DIM + BAYESIAN_POSTERIOR_DIM + REMAINING_PROB_DIM
BATTLE_OBS_V2_DIM = OBS_DIM + OPP_BELIEF_OBS_DIM
BATTLE_OBS_V3_EXT_DIM = OBS_DIM + OPP_BELIEF_V3_OBS_DIM
_LOG_COMB_TABLE: dict[tuple[int, int], float] = {(m, c): math.log(math.comb(m, c)) for m in range(9) for c in range(m + 1)}

def _log_comb(n: int, k: int) -> float:
    if k < 0 or k > n:
        return float('-inf')
    val = _LOG_COMB_TABLE.get((n, k))
    if val is not None:
        return val
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)

def hypergeom_at_least_one_prob(population: int, successes: int, draws: int) -> float:
    if draws <= 0 or successes <= 0 or population <= 0:
        return 0.0
    if successes >= population:
        return 1.0
    draws_clamped = min(draws, population)
    failures = population - successes
    if failures < draws_clamped:
        return 1.0
    log_p_zero = _log_comb(failures, draws_clamped) - _log_comb(population, draws_clamped)
    p_zero = math.exp(log_p_zero)
    return float(max(0.0, min(1.0, 1.0 - p_zero)))

@dataclass(frozen=True)
class DeckHypothesis:
    deck_id: str
    archetype: str
    total_cards: int
    card_counts: dict[str, int]
    category_totals: tuple[int, ...]
    tracked_key_totals: tuple[int, ...]

@dataclass(frozen=True)
class OpponentDeckCatalog:
    decks: tuple[DeckHypothesis, ...]
    deck_ids: tuple[str, ...]
    archetypes: tuple[str, ...]
    deck_to_archetype_idx: tuple[int, ...]
    card_categories: dict[str, tuple[int, ...]]
    tracked_key_index: dict[str, int]
    dynamic_key_card_ids: tuple[str, ...] = ()

def _card_category_indices(card_def: CardDef) -> tuple[int, ...]:
    is_st, is_gs, is_def_t, is_ns, is_ddd, is_rev, is_blk, is_sa_mf = _card_flags(card_def)
    cats: list[int] = []
    if is_st:
        cats.append(0)
    if is_gs:
        cats.append(1)
    if is_def_t:
        cats.append(2)
    if is_st or is_gs:
        cats.append(3)
    if is_blk:
        cats.append(4)
    if is_sa_mf:
        cats.append(5)
    if is_ddd or is_rev or is_ns:
        cats.append(6)
    if card_def.is_key_card:
        cats.append(7)
    return tuple(cats)

def _discover_dynamic_key_cards(hypotheses: list[DeckHypothesis], card_categories: dict[str, tuple[int, ...]], limit: int=NUM_TRACKED_KEY_CARDS) -> tuple[str, ...]:
    scores: dict[str, float] = {}
    for hyp in hypotheses:
        for cid, cnt in hyp.card_counts.items():
            cats = card_categories.get(cid, ())
            weight = 0.0
            if 7 in cats:
                weight += 3.0
            if 2 in cats:
                weight += 2.5
            if 0 in cats or 1 in cats:
                weight += 1.5
            if 6 in cats:
                weight += 2.0
            if weight > 0.0:
                scores[cid] = scores.get(cid, 0.0) + weight * cnt
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return tuple((cid for cid, _ in ranked[:limit]))

@lru_cache(maxsize=8)
def load_opponent_deck_catalog(cards_path: str=str(DEFAULT_CARDS_PATH), decks_path: str=str(DEFAULT_DECKS_PATH)) -> OpponentDeckCatalog:
    from src.battle.battle_state import load_battle_card_catalog
    catalog = load_battle_card_catalog(Path(cards_path))
    raw_decks = load_deck_configs(Path(decks_path))
    card_categories: dict[str, tuple[int, ...]] = {cid: _card_category_indices(cd) for cid, cd in catalog.items()}
    tracked_key_index: dict[str, int] = {cid: idx for idx, cid in enumerate(TRACKED_KEY_CARD_IDS)}
    archetype_order: list[str] = []
    hypotheses: list[DeckHypothesis] = []
    for deck_id, cfg in raw_decks.items():
        arch = str(cfg.get('archetype', deck_id))
        if arch not in archetype_order:
            archetype_order.append(arch)
        card_counts: dict[str, int] = {str(cid): int(cnt) for cid, cnt in cfg.get('cards', {}).items() if int(cnt) > 0}
        total_cards = sum(card_counts.values())
        cat_totals = [0] * NUM_REMAINING_CATEGORIES
        for cid, cnt in card_counts.items():
            for cat_idx in card_categories.get(cid, ()):
                cat_totals[cat_idx] += cnt
        tracked_totals = tuple((card_counts.get(cid, 0) for cid in TRACKED_KEY_CARD_IDS))
        hypotheses.append(DeckHypothesis(deck_id=str(deck_id), archetype=arch, total_cards=max(1, total_cards), card_counts=card_counts, category_totals=tuple(cat_totals), tracked_key_totals=tracked_totals))
    arch_to_idx = {arch: idx for idx, arch in enumerate(archetype_order)}
    deck_to_arch_idx = tuple((arch_to_idx[h.archetype] for h in hypotheses))
    dynamic_keys = _discover_dynamic_key_cards(hypotheses, card_categories)
    return OpponentDeckCatalog(decks=tuple(hypotheses), deck_ids=tuple((h.deck_id for h in hypotheses)), archetypes=tuple(archetype_order), deck_to_archetype_idx=deck_to_arch_idx, card_categories=card_categories, tracked_key_index=tracked_key_index, dynamic_key_card_ids=dynamic_keys)

def collect_opponent_public_cards(opp: PlayerZoneState) -> list[CardInstance]:
    public_cards: list[CardInstance] = []
    for stack in opp.battle_zone:
        public_cards.append(stack.top_card)
        if stack.under_cards:
            public_cards.extend(stack.under_cards)
    if opp.mana_zone:
        public_cards.extend(opp.mana_zone)
    if opp.graveyard:
        public_cards.extend(opp.graveyard)
    if opp.abyss_zone:
        public_cards.extend(opp.abyss_zone)
    if opp.face_up_shield_uids and opp.shields:
        for sh in opp.shields:
            if sh.uid in opp.face_up_shield_uids:
                public_cards.append(sh)
    return public_cards

def count_public_cards_by_id(public_cards: list[CardInstance]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for card in public_cards:
        cid = card.card_def.card_id
        counts[cid] = counts.get(cid, 0) + 1
    return counts

@dataclass(frozen=True)
class OpponentBeliefSummary:
    deck_ids: tuple[str, ...]
    deck_posterior: tuple[float, ...]
    archetypes: tuple[str, ...]
    archetype_posterior: tuple[float, ...]
    normalized_entropy: float
    contradiction_fallback: bool
    category_remaining_ratio: tuple[float, ...]
    category_shield_hit_prob: tuple[float, ...]
    category_remaining_count_norm: tuple[float, ...]
    tracked_key_remaining_norm: tuple[float, ...]

def compute_opponent_belief(public_card_counts: dict[str, int], *, hidden_shield_count: int, hidden_total_count: int, catalog: OpponentDeckCatalog | None=None) -> OpponentBeliefSummary:
    cat = catalog or load_opponent_deck_catalog()
    n_decks = len(cat.decks)
    if n_decks == 0:
        return OpponentBeliefSummary(deck_ids=(), deck_posterior=(), archetypes=(), archetype_posterior=(), normalized_entropy=1.0, contradiction_fallback=True, category_remaining_ratio=(0.0,) * NUM_REMAINING_CATEGORIES, category_shield_hit_prob=(0.0,) * NUM_REMAINING_CATEGORIES, category_remaining_count_norm=(0.0,) * NUM_REMAINING_CATEGORIES, tracked_key_remaining_norm=(0.0,) * NUM_TRACKED_KEY_CARDS)
    n_obs = sum(public_card_counts.values())
    log_likes: list[float] = []
    consistent_mask: list[bool] = []
    for hyp in cat.decks:
        if n_obs == 0:
            log_likes.append(0.0)
            consistent_mask.append(True)
            continue
        if n_obs > hyp.total_cards:
            log_likes.append(float('-inf'))
            consistent_mask.append(False)
            continue
        log_l = 0.0
        ok = True
        for cid, obs_cnt in public_card_counts.items():
            deck_cnt = hyp.card_counts.get(cid, 0)
            if obs_cnt > deck_cnt:
                ok = False
                break
            log_l += _log_comb(deck_cnt, obs_cnt)
        if ok:
            log_l -= _log_comb(hyp.total_cards, n_obs)
            log_likes.append(log_l)
            consistent_mask.append(True)
        else:
            log_likes.append(float('-inf'))
            consistent_mask.append(False)
    contradiction_fallback = not any(consistent_mask)
    if contradiction_fallback:
        overlap_scores = [float(sum((min(obs_cnt, hyp.card_counts.get(cid, 0)) for cid, obs_cnt in public_card_counts.items()))) for hyp in cat.decks]
        max_sc = max(overlap_scores)
        exps = [math.exp(sc - max_sc) for sc in overlap_scores]
        z = sum(exps)
        deck_probs = [e / z for e in exps]
    else:
        max_ll = max((ll for ll, ok in zip(log_likes, consistent_mask, strict=True) if ok))
        exps = [math.exp(ll - max_ll) if ok else 0.0 for ll, ok in zip(log_likes, consistent_mask, strict=True)]
        z = sum(exps)
        if z <= 0.0:
            deck_probs = [1.0 / n_decks] * n_decks
        else:
            deck_probs = [e / z for e in exps]
    n_arch = len(cat.archetypes)
    arch_probs = [0.0] * n_arch
    for d_idx, prob in enumerate(deck_probs):
        arch_probs[cat.deck_to_archetype_idx[d_idx]] += prob
    if n_decks > 1:
        entropy = -sum((p * math.log(p) for p in deck_probs if p > 1e-12))
        norm_entropy = max(0.0, min(1.0, entropy / math.log(n_decks)))
    else:
        norm_entropy = 0.0
    obs_cat_counts = [0] * NUM_REMAINING_CATEGORIES
    obs_tracked_counts = [0] * NUM_TRACKED_KEY_CARDS
    for cid, obs_cnt in public_card_counts.items():
        for cat_idx in cat.card_categories.get(cid, ()):
            obs_cat_counts[cat_idx] += obs_cnt
        tk_idx = cat.tracked_key_index.get(cid)
        if tk_idx is not None:
            obs_tracked_counts[tk_idx] += obs_cnt
    cat_ratio = [0.0] * NUM_REMAINING_CATEGORIES
    cat_shield_hit = [0.0] * NUM_REMAINING_CATEGORIES
    cat_count_norm = [0.0] * NUM_REMAINING_CATEGORIES
    tracked_rem_norm = [0.0] * NUM_TRACKED_KEY_CARDS
    eff_hidden_sh = max(0, int(hidden_shield_count))
    for d_idx, prob in enumerate(deck_probs):
        if prob <= 1e-12:
            continue
        hyp = cat.decks[d_idx]
        pop_u = max(hidden_total_count, max(0, hyp.total_cards - n_obs))
        if pop_u <= 0:
            continue
        for c_idx in range(NUM_REMAINING_CATEGORIES):
            rem = max(0, hyp.category_totals[c_idx] - obs_cat_counts[c_idx])
            if rem <= 0:
                continue
            cat_ratio[c_idx] += prob * min(1.0, rem / float(pop_u))
            cat_shield_hit[c_idx] += prob * hypergeom_at_least_one_prob(pop_u, rem, eff_hidden_sh)
            cat_count_norm[c_idx] += prob * min(1.0, rem / 12.0)
        for tk_idx in range(NUM_TRACKED_KEY_CARDS):
            rem_k = max(0, hyp.tracked_key_totals[tk_idx] - obs_tracked_counts[tk_idx])
            if rem_k > 0:
                tracked_rem_norm[tk_idx] += prob * min(1.0, rem_k / 4.0)
    return OpponentBeliefSummary(deck_ids=cat.deck_ids, deck_posterior=tuple(deck_probs), archetypes=cat.archetypes, archetype_posterior=tuple(arch_probs), normalized_entropy=float(norm_entropy), contradiction_fallback=contradiction_fallback, category_remaining_ratio=tuple(cat_ratio), category_shield_hit_prob=tuple(cat_shield_hit), category_remaining_count_norm=tuple(cat_count_norm), tracked_key_remaining_norm=tuple(tracked_rem_norm))

def compute_opponent_belief_from_engine(engine: BattleEngine, *, catalog: OpponentDeckCatalog | None=None, perspective_player: int | None=None) -> OpponentBeliefSummary:
    st = engine.state
    pid = st.decision_player if perspective_player is None else int(perspective_player)
    opp = st.players[1 - pid]
    public_cards = collect_opponent_public_cards(opp)
    public_counts = count_public_cards_by_id(public_cards)
    face_up_sh_count = sum((1 for sh in opp.shields if sh.uid in opp.face_up_shield_uids))
    hidden_sh_count = max(0, len(opp.shields) - face_up_sh_count)
    hidden_total = hidden_sh_count + len(opp.deck) + len(opp.hand)
    return compute_opponent_belief(public_counts, hidden_shield_count=hidden_sh_count, hidden_total_count=hidden_total, catalog=catalog)

def sample_opponent_hidden_cards(engine: BattleEngine, perspective_player: int, rng: random.Random, *, catalog: OpponentDeckCatalog | None=None, uid_base: int=900000) -> tuple[str, list[CardInstance]]:
    from src.battle.battle_state import load_battle_card_catalog
    cat = catalog or load_opponent_deck_catalog()
    st = engine.state
    opp = st.players[1 - int(perspective_player)]
    public_cards = collect_opponent_public_cards(opp)
    public_counts = count_public_cards_by_id(public_cards)
    face_up_sh_count = sum((1 for sh in opp.shields if sh.uid in opp.face_up_shield_uids))
    hidden_sh_count = max(0, len(opp.shields) - face_up_sh_count)
    needed = len(opp.hand) + hidden_sh_count + len(opp.deck)
    if needed <= 0 or not cat.decks:
        return ('unknown', [])
    belief = compute_opponent_belief(public_counts, hidden_shield_count=hidden_sh_count, hidden_total_count=needed, catalog=cat)
    r = rng.random()
    acc = 0.0
    chosen_idx = len(cat.decks) - 1
    for idx, prob in enumerate(belief.deck_posterior):
        acc += prob
        if r <= acc:
            chosen_idx = idx
            break
    hyp = cat.decks[chosen_idx]
    card_catalog = load_battle_card_catalog()
    remaining_cids: list[str] = []
    for cid in sorted(hyp.card_counts.keys()):
        rem = max(0, hyp.card_counts[cid] - public_counts.get(cid, 0))
        if rem > 0 and cid in card_catalog:
            remaining_cids.extend([cid] * rem)
    if len(remaining_cids) < needed:
        fallback_pool = [cid for cid in sorted(hyp.card_counts.keys()) if cid in card_catalog]
        if not fallback_pool:
            fallback_pool = sorted(card_catalog.keys())
        pad_idx = 0
        while len(remaining_cids) < needed and fallback_pool:
            remaining_cids.append(fallback_pool[pad_idx % len(fallback_pool)])
            pad_idx += 1
    rng.shuffle(remaining_cids)
    selected_cids = remaining_cids[:needed]
    sampled: list[CardInstance] = [CardInstance(uid=uid_base + i, card_def=card_catalog[cid], tapped=False) for i, cid in enumerate(selected_cids)]
    return (hyp.deck_id, sampled)

def _write_card_id_bits(arr: np.ndarray, offset: int, numeric_id: int, num_bits: int=CARD_ID_BITS) -> None:
    val = max(0, int(numeric_id))
    for b in range(num_bits):
        arr[offset + b] = 1.0 if val >> b & 1 else 0.0

def _encode_public_summary(ext: np.ndarray, idx: int, opp: PlayerZoneState, public_cards: list[CardInstance], face_up_sh_count: int, hidden_total: int) -> int:
    n_opp_mana = len(opp.mana_zone)
    for c_i, civ in enumerate(CIV_ORDER):
        cnt = sum((1 for c in opp.mana_zone if c.card_def.civs & civ))
        ext[idx + c_i] = min(cnt / 10.0, 1.0)
    if n_opp_mana > 0:
        ext[idx + 5] = sum((1 for c in opp.mana_zone if c.card_def.is_multicolor())) / float(n_opp_mana)
    ext[idx + 6] = min(n_opp_mana / 15.0, 1.0)
    idx += 7
    opp_bz_public: list[CardInstance] = []
    for stack in opp.battle_zone:
        opp_bz_public.append(stack.top_card)
        if stack.under_cards:
            opp_bz_public.extend(stack.under_cards)
    for c_i, civ in enumerate(CIV_ORDER):
        cnt = sum((1 for c in opp_bz_public if c.card_def.civs & civ))
        ext[idx + c_i] = min(cnt / 8.0, 1.0)
    idx += 5
    n_opp_grave = len(opp.graveyard)
    for c_i, civ in enumerate(CIV_ORDER):
        cnt = sum((1 for c in opp.graveyard if c.card_def.civs & civ))
        ext[idx + c_i] = min(cnt / 15.0, 1.0)
    if n_opp_grave > 0:
        ext[idx + 5] = sum((1 for c in opp.graveyard if c.card_def.card_type == CardType.CREATURE)) / float(n_opp_grave)
    ext[idx + 6] = min(sum((1 for c in opp.graveyard if c.card_def.is_key_card)) / 10.0, 1.0)
    idx += 7
    ext[idx] = min(len(opp.abyss_zone) / 10.0, 1.0)
    for c_i, civ in enumerate(CIV_ORDER):
        ext[idx + 1 + c_i] = 1.0 if any((c.card_def.civs & civ for c in opp.abyss_zone)) else 0.0
    idx += 6
    ext[idx] = min(face_up_sh_count / 5.0, 1.0)
    ext[idx + 1] = min(len(public_cards) / 40.0, 1.0)
    ext[idx + 2] = min(hidden_total / 40.0, 1.0)
    idx += 3
    return idx

def _encode_posterior_and_remaining(ext: np.ndarray, idx: int, belief: OpponentBeliefSummary) -> int:
    for d_i, p in enumerate(belief.deck_posterior[:MAX_TRACKED_DECKS]):
        ext[idx + d_i] = float(p)
    idx += MAX_TRACKED_DECKS
    for a_i, p in enumerate(belief.archetype_posterior[:MAX_TRACKED_ARCHETYPES]):
        ext[idx + a_i] = float(p)
    idx += MAX_TRACKED_ARCHETYPES
    ext[idx] = belief.normalized_entropy
    ext[idx + 1] = 1.0 - belief.normalized_entropy
    idx += 2
    for c_i in range(NUM_REMAINING_CATEGORIES):
        ext[idx + c_i * 3 + 0] = belief.category_remaining_ratio[c_i]
        ext[idx + c_i * 3 + 1] = belief.category_shield_hit_prob[c_i]
        ext[idx + c_i * 3 + 2] = belief.category_remaining_count_norm[c_i]
    idx += NUM_REMAINING_CATEGORIES * 3
    for tk_i in range(NUM_TRACKED_KEY_CARDS):
        ext[idx + tk_i] = belief.tracked_key_remaining_norm[tk_i]
    idx += NUM_TRACKED_KEY_CARDS
    return idx

def encode_opponent_belief_extension(engine: BattleEngine, *, catalog: OpponentDeckCatalog | None=None) -> np.ndarray:
    ext = np.zeros(OPP_BELIEF_OBS_DIM, dtype=np.float32)
    st = engine.state
    opp = st.players[1 - st.decision_player]
    public_cards = collect_opponent_public_cards(opp)
    public_counts = count_public_cards_by_id(public_cards)
    face_up_sh_count = sum((1 for sh in opp.shields if sh.uid in opp.face_up_shield_uids))
    hidden_sh_count = max(0, len(opp.shields) - face_up_sh_count)
    hidden_total = hidden_sh_count + len(opp.deck) + len(opp.hand)
    belief = compute_opponent_belief(public_counts, hidden_shield_count=hidden_sh_count, hidden_total_count=hidden_total, catalog=catalog)
    idx = _encode_public_summary(ext, 0, opp, public_cards, face_up_sh_count, hidden_total)
    for card in public_cards:
        nid = int(card.card_def.numeric_id)
        if nid >= 0:
            ext[idx + nid % OPP_PUBLIC_BAG_DIM] += 0.25
    idx += OPP_PUBLIC_BAG_DIM
    for slot, stack in enumerate(opp.battle_zone[:OPP_BZ_PERSISTENT_SLOTS]):
        base = idx + slot * OPP_BZ_PERSISTENT_FEAT_DIM
        cd = stack.top_card.card_def
        ext[base] = 1.0
        _write_card_id_bits(ext, base + 1, cd.numeric_id, num_bits=CARD_ID_BITS)
        ext[base + 7] = min(cd.cost / 12.0, 1.0)
        ext[base + 8] = min(stack.effective_power() / 20000.0, 1.0)
        ext[base + 9] = 1.0 if stack.tapped else 0.0
        ext[base + 10] = 1.0 if stack.has_blocker() else 0.0
        ext[base + 11] = min(stack.total_cards / 10.0, 1.0)
    idx += OPP_BZ_PERSISTENT_DIM
    idx = _encode_posterior_and_remaining(ext, idx, belief)
    assert idx == OPP_BELIEF_OBS_DIM
    np.clip(ext, 0.0, 1.0, out=ext)
    return ext

def encode_opponent_belief_extension_v3(engine: BattleEngine, *, catalog: OpponentDeckCatalog | None=None) -> np.ndarray:
    ext = np.zeros(OPP_BELIEF_V3_OBS_DIM, dtype=np.float32)
    st = engine.state
    opp = st.players[1 - st.decision_player]
    public_cards = collect_opponent_public_cards(opp)
    public_counts = count_public_cards_by_id(public_cards)
    face_up_sh_count = sum((1 for sh in opp.shields if sh.uid in opp.face_up_shield_uids))
    hidden_sh_count = max(0, len(opp.shields) - face_up_sh_count)
    hidden_total = hidden_sh_count + len(opp.deck) + len(opp.hand)
    belief = compute_opponent_belief(public_counts, hidden_shield_count=hidden_sh_count, hidden_total_count=hidden_total, catalog=catalog)
    idx = _encode_public_summary(ext, 0, opp, public_cards, face_up_sh_count, hidden_total)
    if public_cards:
        from src.env.card_features import get_default_card_feature_table
        feat_table = get_default_card_feature_table()
        feats = np.stack([feat_table.get_for_card_def(c.card_def) for c in public_cards], axis=0)
        ext[idx:idx + CARD_FEAT_DIM] = np.mean(feats, axis=0)
        ext[idx + CARD_FEAT_DIM:idx + OPP_PUBLIC_DENSE_DIM] = np.max(feats, axis=0)
    idx += OPP_PUBLIC_DENSE_DIM
    for slot, stack in enumerate(opp.battle_zone[:OPP_BZ_PERSISTENT_SLOTS]):
        base = idx + slot * OPP_BZ_PERSISTENT_V3_FEAT_DIM
        cd = stack.top_card.card_def
        ext[base] = 1.0
        _write_card_id_bits(ext, base + 1, cd.numeric_id, num_bits=CARD_ID_BITS_V3)
        ext[base + 11] = min(cd.cost / 12.0, 1.0)
        ext[base + 12] = min(stack.effective_power() / 20000.0, 1.0)
        ext[base + 13] = 1.0 if stack.tapped else 0.0
        ext[base + 14] = 1.0 if stack.has_blocker() else 0.0
        ext[base + 15] = min(stack.total_cards / 10.0, 1.0)
    idx += OPP_BZ_PERSISTENT_V3_DIM
    idx = _encode_posterior_and_remaining(ext, idx, belief)
    assert idx == OPP_BELIEF_V3_OBS_DIM
    np.clip(ext, 0.0, 1.0, out=ext)
    return ext

def describe_v2_observation_layout() -> list[dict[str, Any]]:
    return [{'name': 'v1_base_observation', 'start': 0, 'end': OBS_DIM, 'dims': OBS_DIM}, {'name': 'opp_public_zone_civ_and_summary', 'start': OBS_DIM, 'end': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM, 'dims': OPP_PUBLIC_SUMMARY_DIM}, {'name': 'opp_public_bag_of_cards', 'start': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM, 'end': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM, 'dims': OPP_PUBLIC_BAG_DIM}, {'name': 'opp_battle_zone_persistent_slots', 'start': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM, 'end': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM + OPP_BZ_PERSISTENT_DIM, 'dims': OPP_BZ_PERSISTENT_DIM}, {'name': 'bayesian_deck_and_archetype_posterior', 'start': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM + OPP_BZ_PERSISTENT_DIM, 'end': OBS_DIM + OPP_PUBLIC_SUMMARY_DIM + OPP_PUBLIC_BAG_DIM + OPP_BZ_PERSISTENT_DIM + BAYESIAN_POSTERIOR_DIM, 'dims': BAYESIAN_POSTERIOR_DIM}, {'name': 'remaining_hidden_key_card_probabilities', 'start': BATTLE_OBS_V2_DIM - REMAINING_PROB_DIM, 'end': BATTLE_OBS_V2_DIM, 'dims': REMAINING_PROB_DIM}]
OPP_BELIEF_V5_COMPACT_DIM = OPP_PUBLIC_SUMMARY_DIM + BAYESIAN_POSTERIOR_DIM + REMAINING_PROB_DIM

def encode_opponent_belief_v5_compact(engine: BattleEngine, *, catalog: OpponentDeckCatalog | None=None) -> np.ndarray:
    ext = np.zeros(OPP_BELIEF_V5_COMPACT_DIM, dtype=np.float32)
    st = engine.state
    opp = st.players[1 - st.decision_player]
    public_cards = collect_opponent_public_cards(opp)
    public_counts = count_public_cards_by_id(public_cards)
    face_up_sh_count = sum((1 for sh in opp.shields if sh.uid in opp.face_up_shield_uids))
    hidden_sh_count = max(0, len(opp.shields) - face_up_sh_count)
    hidden_total = hidden_sh_count + len(opp.deck) + len(opp.hand)
    belief = compute_opponent_belief(public_counts, hidden_shield_count=hidden_sh_count, hidden_total_count=hidden_total, catalog=catalog)
    idx = _encode_public_summary(ext, 0, opp, public_cards, face_up_sh_count, hidden_total)
    idx = _encode_posterior_and_remaining(ext, idx, belief)
    assert idx == OPP_BELIEF_V5_COMPACT_DIM
    np.clip(ext, 0.0, 1.0, out=ext)
    return ext
