from __future__ import annotations
import copy
import json
import logging
import math
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
import numpy as np
from src.ai.weighted_agent import WeightedBattleAgent
from src.ai.weights import AIWeights
from src.engine.models import CardInstance, civ_count
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLAYBOOKS_DIR = PROJECT_ROOT / 'outputs' / 'playbooks'

def _mana_turn_bucket(turn: int) -> str:
    return 'early' if turn <= 3 else 'late'

def _play_turn_bucket(turn: int) -> str:
    if turn <= 3:
        return 'early'
    if turn <= 5:
        return 'mid'
    return 'late'

def _extract_action_card_id(engine: BattleEngine, act: dict[str, Any]) -> str | None:
    st = engine.state
    me = st.players[st.decision_player]
    kind = act.get('kind')
    idx = act.get('index')
    if kind in ('MANA_CHARGE', 'PLAY_CARD', 'PLAY_SPELL', 'RESOLVE_CHOICE'):
        if isinstance(idx, int) and 0 <= idx < len(me.hand):
            return me.hand[idx].card_id
        return None
    if kind in ('ATTACK', 'BLOCK', 'CROSS', 'HYPER', 'GUARDMAN'):
        if isinstance(idx, int) and 0 <= idx < len(me.battle_zone):
            return me.battle_zone[idx].top_card.card_id
        return None
    if kind == 'CHOOSE_CARD':
        pc = st.pending_choice
        if pc is not None and isinstance(idx, int) and (0 <= idx < len(pc.candidates)):
            return pc.candidates[idx].card_id
        return None
    return None

def _compute_smoothed_score(wins: int, count: int, baseline_wr: float, prior_strength: float=2.0) -> float:
    if count <= 0:
        return 0.0
    anchor = baseline_wr if 0.05 < baseline_wr < 0.95 else 0.5
    smoothed_wr = (wins + prior_strength * anchor) / (count + prior_strength)
    score = (smoothed_wr - anchor) * 2.0
    return float(max(-1.0, min(1.0, score)))

@dataclass
class DeckPlaybook:
    deck_id: str
    mana_charge_scores: dict[str, dict[str, float]] = field(default_factory=dict)
    play_priority_scores: dict[str, dict[str, float]] = field(default_factory=dict)
    action_kind_priors: dict[str, dict[str, float]] = field(default_factory=dict)
    episodes_learned: int = 0
    win_rate: float = 0.5
    wins: int = 0
    mana_charge_stats: dict[str, dict[str, list[int]]] = field(default_factory=dict)
    play_priority_stats: dict[str, dict[str, list[int]]] = field(default_factory=dict)
    action_kind_stats: dict[str, dict[str, list[int]]] = field(default_factory=dict)

    def score_action(self, engine: BattleEngine, act: dict[str, Any]) -> float:
        st = engine.state
        me = st.players[st.decision_player]
        turn = max(1, me.turn_count if me.turn_count > 0 else st.global_turn)
        phase = st.phase
        kind = str(act.get('kind', ''))
        card_id = _extract_action_card_id(engine, act)
        kind_bonus = float(self.action_kind_priors.get(phase, {}).get(kind, 0.0))
        if kind == 'MANA_CHARGE' and card_id is not None:
            bucket = _mana_turn_bucket(turn)
            card_bonus = float(self.mana_charge_scores.get(card_id, {}).get(bucket, 0.0))
            raw = 0.75 * card_bonus + 0.25 * kind_bonus
        elif kind in ('PLAY_CARD', 'PLAY_SPELL') and card_id is not None:
            bucket = _play_turn_bucket(turn)
            card_bonus = float(self.play_priority_scores.get(card_id, {}).get(bucket, 0.0))
            raw = 0.75 * card_bonus + 0.25 * kind_bonus
        elif kind == 'CHOOSE_CARD' and card_id is not None:
            bucket = _play_turn_bucket(turn)
            card_bonus = float(self.play_priority_scores.get(card_id, {}).get(bucket, 0.0))
            raw = 0.5 * card_bonus + 0.5 * kind_bonus
        else:
            raw = kind_bonus
        return float(max(-1.0, min(1.0, raw)))

    def to_dict(self) -> dict[str, Any]:
        return {'deck_id': self.deck_id, 'mana_charge_scores': self.mana_charge_scores, 'play_priority_scores': self.play_priority_scores, 'action_kind_priors': self.action_kind_priors, 'episodes_learned': self.episodes_learned, 'win_rate': round(self.win_rate, 6), 'wins': self.wins, 'stats': {'mana_charge': self.mana_charge_stats, 'play_priority': self.play_priority_stats, 'action_kind': self.action_kind_stats}}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeckPlaybook:
        stats = data.get('stats') or {}

        def _parse_nested(raw: Any, default_keys: tuple[str, ...]) -> dict[str, dict[str, float]]:
            out: dict[str, dict[str, float]] = {}
            if not isinstance(raw, dict):
                return out
            for k, v in raw.items():
                if isinstance(v, dict):
                    out[str(k)] = {str(b): float(val) for b, val in v.items()}
                else:
                    out[str(k)] = {dk: float(v) for dk in default_keys}
            return out
        return cls(deck_id=str(data.get('deck_id', 'unknown')), mana_charge_scores=_parse_nested(data.get('mana_charge_scores'), ('early', 'late')), play_priority_scores=_parse_nested(data.get('play_priority_scores'), ('early', 'mid', 'late')), action_kind_priors=_parse_nested(data.get('action_kind_priors'), ('MAIN',)), episodes_learned=int(data.get('episodes_learned', 0)), win_rate=float(data.get('win_rate', 0.5)), wins=int(data['wins']) if 'wins' in data and data['wins'] is not None else int(round(int(data.get('episodes_learned', 0)) * float(data.get('win_rate', 0.5)))), mana_charge_stats={str(cid): {str(b): [int(pair[0]), int(pair[1])] for b, pair in buckets.items()} for cid, buckets in (stats.get('mana_charge') or {}).items()}, play_priority_stats={str(cid): {str(b): [int(pair[0]), int(pair[1])] for b, pair in buckets.items()} for cid, buckets in (stats.get('play_priority') or {}).items()}, action_kind_stats={str(ph): {str(k): [int(pair[0]), int(pair[1])] for k, pair in kinds.items()} for ph, kinds in (stats.get('action_kind') or {}).items()})

    def save(self, path: Path | None=None) -> Path:
        target = path if path is not None else DEFAULT_PLAYBOOKS_DIR / f'{self.deck_id}_playbook.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding='utf-8')
        return target

    @classmethod
    def load(cls, path: Path) -> DeckPlaybook:
        data = json.loads(path.read_text(encoding='utf-8'))
        return cls.from_dict(data)

class DeckPlaybookLearner:

    def __init__(self, deck_id: str, playbook: DeckPlaybook | None=None) -> None:
        self.playbook = playbook if playbook is not None else DeckPlaybook(deck_id=deck_id)

    def record_episode(self, trajectory: list[tuple[int, str, str, str | None]], won: bool) -> None:
        pb = self.playbook
        pb.episodes_learned += 1
        win_inc = 1 if won else 0
        pb.wins += win_inc
        pb.win_rate = pb.wins / max(1, pb.episodes_learned)
        for turn, phase, action_kind, card_id in trajectory:
            ph_map = pb.action_kind_stats.setdefault(phase, {})
            pair = ph_map.setdefault(action_kind, [0, 0])
            pair[0] += win_inc
            pair[1] += 1
            if action_kind == 'MANA_CHARGE' and card_id:
                bucket = _mana_turn_bucket(turn)
                c_map = pb.mana_charge_stats.setdefault(card_id, {})
                c_pair = c_map.setdefault(bucket, [0, 0])
                c_pair[0] += win_inc
                c_pair[1] += 1
            elif action_kind in ('PLAY_CARD', 'PLAY_SPELL') and card_id:
                bucket = _play_turn_bucket(turn)
                p_map = pb.play_priority_stats.setdefault(card_id, {})
                p_pair = p_map.setdefault(bucket, [0, 0])
                p_pair[0] += win_inc
                p_pair[1] += 1
        self._recompute_scores()

    def _recompute_scores(self) -> None:
        pb = self.playbook
        base_wr = pb.win_rate if pb.episodes_learned >= 2 else 0.5
        pb.mana_charge_scores = {cid: {bucket: round(_compute_smoothed_score(pair[0], pair[1], base_wr), 4) for bucket, pair in buckets.items()} for cid, buckets in pb.mana_charge_stats.items()}
        pb.play_priority_scores = {cid: {bucket: round(_compute_smoothed_score(pair[0], pair[1], base_wr), 4) for bucket, pair in buckets.items()} for cid, buckets in pb.play_priority_stats.items()}
        pb.action_kind_priors = {phase: {kind: round(_compute_smoothed_score(pair[0], pair[1], base_wr), 4) for kind, pair in kinds.items()} for phase, kinds in pb.action_kind_stats.items()}

    def record_search_decision(self, engine: BattleEngine, best_action: dict[str, Any], search_value: float) -> None:
        if search_value < 0.15:
            return
        st = engine.state
        turn = st.global_turn
        phase = st.phase
        kind = str(best_action.get('kind', ''))
        card_id = _extract_action_card_id(engine, best_action)
        self.record_episode([(turn, phase, kind, card_id)], won=True)

    def save(self, path: Path | None=None) -> Path:
        return self.playbook.save(path)

    @classmethod
    def load(cls, path: Path) -> DeckPlaybookLearner:
        pb = DeckPlaybook.load(path)
        return cls(deck_id=pb.deck_id, playbook=pb)

class PolicyValueEstimator:

    def __init__(self, weighted_agent: WeightedBattleAgent, *, ppo_model: Any | None=None, playbook: DeckPlaybook | None=None, w_policy: float=1.4, w_playbook: float=0.8, w_heur: float=0.7, use_belief_attack_eval: bool=True, w_belief: float=0.45, w_v_ppo: float=0.7) -> None:
        self.weighted_agent = weighted_agent
        self.ppo_model = ppo_model
        self.playbook = playbook
        self.w_policy = w_policy
        self.w_playbook = w_playbook
        self.w_heur = w_heur
        self.use_belief_attack_eval = bool(use_belief_attack_eval)
        self.w_belief = float(w_belief)
        self.w_v_ppo = max(0.0, min(1.0, float(w_v_ppo)))

    def _is_legacy_288_model(self) -> bool:
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        act_space = getattr(self.ppo_model, 'action_space', None)
        return getattr(obs_space, 'shape', None) == (288,) and getattr(act_space, 'n', None) == 64

    def _is_asymmetric_dict_model(self) -> bool:
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        spaces = getattr(obs_space, 'spaces', None)
        return isinstance(spaces, dict) and 'obs' in spaces and ('god' in spaces)

    def _wrap_obs_for_model(self, obs_vec: np.ndarray) -> Any:
        if not self._is_asymmetric_dict_model():
            return obs_vec
        obs_space = getattr(self.ppo_model, 'observation_space', None)
        god_shape = obs_space.spaces['god'].shape
        return {'obs': obs_vec, 'god': np.zeros(god_shape, dtype=np.float32)}

    def predict_belief(self, engine: BattleEngine) -> np.ndarray | None:
        if self.ppo_model is None or not hasattr(self.ppo_model, 'predict_belief'):
            return None
        try:
            from src.ai.ppo_agent import encode_battle_observation_for_model
            obs_vec = encode_battle_observation_for_model(engine, self.ppo_model)
            pred = self.ppo_model.predict_belief(obs_vec)
            if pred is None:
                return None
            arr = np.asarray(pred, dtype=np.float32).reshape(-1)
            return arr if arr.size >= 6 else None
        except Exception:
            return None

    def _query_ppo(self, engine: BattleEngine, legal: list[dict[str, Any]], *, allow_predict_fallback: bool) -> tuple[dict[str, float], float | None] | None:
        if self.ppo_model is None:
            return None
        from src.ai.ppo_agent import build_battle_action_mask, build_battle_action_mask_legacy_64, encode_battle_observation_for_model, encode_battle_observation_legacy_288
        use_legacy = self._is_legacy_288_model()
        mask, action_map = build_battle_action_mask_legacy_64(legal) if use_legacy else build_battle_action_mask(legal)
        if not bool(mask.any()):
            return None
        obs_vec = encode_battle_observation_legacy_288(engine) if use_legacy else encode_battle_observation_for_model(engine, self.ppo_model)
        is_asym = self._is_asymmetric_dict_model()
        obs = self._wrap_obs_for_model(obs_vec)
        policy = getattr(self.ppo_model, 'policy', None)
        if policy is not None and hasattr(policy, 'get_distribution') and hasattr(policy, 'predict_values'):
            try:
                import torch
                with torch.no_grad():
                    if hasattr(policy, 'obs_to_tensor'):
                        obs_tensor, _ = policy.obs_to_tensor(obs)
                    else:
                        obs_tensor = torch.as_tensor(obs, dtype=torch.float32).unsqueeze(0)
                    try:
                        dist = policy.get_distribution(obs_tensor, action_masks=mask)
                    except Exception:
                        dist = policy.get_distribution(obs_tensor, action_masks=mask[None, :])
                    inner_dist = getattr(dist, 'distribution', dist)
                    if hasattr(inner_dist, 'probs'):
                        probs_np = inner_dist.probs.detach().cpu().numpy().reshape(-1)
                    else:
                        logits = inner_dist.logits.detach().cpu().numpy().reshape(-1)
                        logits = logits - float(np.max(logits))
                        exps = np.exp(logits)
                        probs_np = exps / max(float(np.sum(exps)), 1e-12)
                    if is_asym:
                        raw_obs_v = self.ppo_model.predict_obs_value(obs_vec) if hasattr(self.ppo_model, 'predict_obs_value') else None
                        v_ppo = float(np.clip(raw_obs_v, -1.0, 1.0)) if raw_obs_v is not None else None
                    else:
                        val_tensor = policy.predict_values(obs_tensor)
                        raw_v = float(val_tensor.detach().cpu().numpy().reshape(-1)[0])
                        v_ppo = float(np.clip(raw_v, -1.0, 1.0))
                action_probs: dict[str, float] = {}
                for aid, cands in action_map.items():
                    p_slot = float(probs_np[aid]) if 0 <= aid < len(probs_np) else 0.0
                    per_cand = max(p_slot, 1e-06) / len(cands)
                    for act in cands:
                        action_probs[act['action']] = per_cand
                for act in legal:
                    action_probs.setdefault(act['action'], 0.0001)
                total_p = sum(action_probs.values())
                if total_p > 0.0:
                    action_probs = {k: v / total_p for k, v in action_probs.items()}
                return (action_probs, v_ppo)
            except Exception as exc:
                logger.warning('PPO policy distribution/value failed; trying predict fallback: %s', exc)
        if not allow_predict_fallback:
            return None
        try:
            raw_action, _ = self.ppo_model.predict(obs, action_masks=mask, deterministic=True)
            action_id = int(np.asarray(raw_action).item())
        except Exception as exc:
            logger.warning('PPO predict failed; falling back to heuristic/playbook: %s', exc)
            return None
        preferred = {act['action'] for act in action_map.get(action_id, [])}
        if not preferred:
            return None
        n_legal = len(legal)
        n_pref = len(preferred)
        n_other = n_legal - n_pref
        action_probs = {}
        if n_other == 0:
            for act in legal:
                action_probs[act['action']] = 1.0 / max(1, n_legal)
        else:
            pref_mass = 0.75 / n_pref
            other_mass = 0.25 / n_other
            for act in legal:
                action_probs[act['action']] = pref_mass if act['action'] in preferred else other_mass
        return (action_probs, None)

    def evaluate_state(self, engine: BattleEngine, perspective_player: int) -> float:
        st = engine.state
        if st.phase == 'GAME_OVER':
            if st.winner == perspective_player:
                return 1.0
            if st.winner is not None:
                return -1.0
            return 0.0
        me = st.players[perspective_player]
        opp = st.players[1 - perspective_player]
        score = (len(me.shields) - len(opp.shields)) * 0.45
        if len(opp.shields) == 0:
            score += 0.65
        if len(me.shields) == 0:
            score -= 0.65

        def _board_value(player: Any, allow_attack: bool) -> tuple[float, int, int, int, bool, list[int]]:
            val = 0.0
            ready_attackers = 0
            ready_breakers = 0
            untapped_blockers = 0
            golgy_exwin_ready = False
            breaker_list: list[int] = []
            for s in player.battle_zone:
                cd = s.top_card.card_def
                val += 0.22 + cd.power / 12000.0 * 0.25 + max(1, cd.breakers) * 0.14
                if s.total_cards > 1:
                    val += 0.18 * (s.total_cards - 1)
                if cd.card_id == 'golgy_oger':
                    val += 0.12 * s.total_cards
                if s.has_blocker():
                    val += 0.16
                    if not s.tapped:
                        untapped_blockers += 1
                if allow_attack and s.is_creature and (not s.tapped):
                    can_atk = s.can_attack(player.turn_count) or s.instance_id in player.sa_granted_ids
                    if can_atk:
                        brk = max(1, cd.breakers)
                        ready_attackers += 1
                        ready_breakers += brk
                        breaker_list.append(brk)
                        if cd.card_id == 'golgy_oger' and s.total_cards >= 10:
                            golgy_exwin_ready = True
            return (val, ready_attackers, ready_breakers, untapped_blockers, golgy_exwin_ready, breaker_list)
        my_bv, my_atk, my_brk, my_blk, my_exwin, my_brk_list = _board_value(me, st.global_turn > 1)
        opp_bv, _opp_atk, _opp_brk, opp_blk, opp_exwin, opp_brk_list = _board_value(opp, True)
        score += my_bv - opp_bv
        score += (len(me.mana_zone) - len(opp.mana_zone)) * 0.12
        score += (me.untapped_mana_count() - opp.untapped_mana_count()) * 0.05
        score += (civ_count(me.mana_civs()) - civ_count(opp.mana_civs())) * 0.05
        score += (len(me.hand) - len(opp.hand)) * 0.1
        for c in me.hand:
            if c.card_def.is_key_card:
                score += 0.35
            elif c.card_def.is_boost_card and len(me.mana_zone) <= 4:
                score += 0.08
        if my_exwin:
            score += 1.2
        if opp_exwin:
            score -= 1.2
        from src.ai.ppo_agent import _has_confirmed_lethal
        if _has_confirmed_lethal(my_brk_list, opp_blk, len(opp.shields)):
            score += 1.5 if len(opp.shields) == 0 else 1.05
        elif my_atk > opp_blk and my_brk >= len(opp.shields) and (len(opp.shields) > 0):
            score += 0.4
        if _has_confirmed_lethal(opp_brk_list, my_blk, len(me.shields)):
            score -= 1.5 if len(me.shields) == 0 else 1.05
        return float(math.tanh(score / 3.5))

    def predict_priors_and_value(self, engine: BattleEngine, legal: list[dict[str, Any]], perspective_player: int, *, is_root: bool=False, allow_ppo: bool=True) -> tuple[dict[str, float], float, bool]:
        ppo_result = self._query_ppo(engine, legal, allow_predict_fallback=is_root) if allow_ppo else None
        ppo_probs: dict[str, float] | None = None
        v_ppo: float | None = None
        ppo_used = False
        if ppo_result is not None:
            ppo_probs, v_ppo = ppo_result
            ppo_used = True
        heur_scores: list[float] = []
        for act in legal:
            h_score, _ = self.weighted_agent._score_action(engine, act)
            heur_scores.append(h_score)
        if len(heur_scores) > 1:
            h_mean = sum(heur_scores) / len(heur_scores)
            h_std = math.sqrt(sum(((x - h_mean) ** 2 for x in heur_scores)) / len(heur_scores))
            h_norm = [(x - h_mean) / max(h_std, 0.5) for x in heur_scores]
        else:
            h_norm = [0.0 for _ in heur_scores]
        belief_vec: np.ndarray | None = None
        st = engine.state
        if self.use_belief_attack_eval and st.phase in ('ATTACK', 'ATTACK_DECLARE'):
            belief_vec = self.predict_belief(engine)
        belief_attack_delta = 0.0
        if belief_vec is not None:
            opp = st.players[1 - st.decision_player]
            me = st.players[st.decision_player]
            opp_sh_def_ratio = float(belief_vec[3])
            opp_ns_prob = float(belief_vec[5])
            ready_atks = sum((1 for s in me.battle_zone if s.is_creature and (not s.is_sealed) and engine._can_stack_attack_normal(me, s)))
            if len(opp.shields) > 0:
                surplus = ready_atks - (len(opp.shields) + 1)
                risk = opp_sh_def_ratio + 0.35 * opp_ns_prob
                if surplus <= 0 and risk >= 0.45:
                    belief_attack_delta = -self.w_belief * min(1.0, (risk - 0.35) * 1.5)
                elif surplus >= 2 or risk <= 0.2:
                    belief_attack_delta = self.w_belief * 0.4
        logits: list[float] = []
        for act, hn in zip(legal, h_norm, strict=True):
            a_key = act['action']
            logit = self.w_heur * max(-3.0, min(3.0, hn))
            if self.playbook is not None:
                pb_score = self.playbook.score_action(engine, act)
                logit += self.w_playbook * pb_score
            if ppo_probs is not None:
                p_i = max(ppo_probs.get(a_key, 1e-06), 1e-06)
                logit += self.w_policy * math.log(p_i)
            if belief_attack_delta != 0.0:
                if act.get('kind') == 'ATTACK' and act.get('target_instance_id') is None:
                    logit += belief_attack_delta
                elif act.get('kind') == 'PASS':
                    logit -= belief_attack_delta * 0.5
            logits.append(logit)
        max_logit = max(logits)
        exps = [math.exp(x - max_logit) for x in logits]
        total_exp = sum(exps)
        priors = {act['action']: e / total_exp for act, e in zip(legal, exps, strict=True)}
        heur_val = self.evaluate_state(engine, perspective_player)
        if v_ppo is not None and engine.state.phase != 'GAME_OVER':
            v_persp = v_ppo if engine.state.decision_player == perspective_player else -v_ppo
            w_p = self.w_v_ppo
            val = float(max(-1.0, min(1.0, w_p * v_persp + (1.0 - w_p) * heur_val)))
        else:
            val = heur_val
        return (priors, val, ppo_used)

def determinize_engine(engine: BattleEngine, perspective_player: int, rng: random.Random) -> BattleEngine:
    from src.env.opponent_belief import sample_opponent_hidden_cards
    cloned = copy.deepcopy(engine)
    st = cloned.state
    st.event_log.clear()
    me = st.players[perspective_player]
    opp = st.players[1 - perspective_player]
    my_face_up_uids = set(getattr(me, 'face_up_shield_uids', set()) or set())
    my_face_down_indices: list[int] = []
    my_hidden: list[CardInstance] = []
    for idx_sh, c in enumerate(me.shields):
        if c.uid not in my_face_up_uids:
            my_face_down_indices.append(idx_sh)
            my_hidden.append(c)
    my_hidden.extend(me.deck)
    for c in my_hidden:
        c.tapped = False
    my_hidden.sort(key=lambda c: (c.card_id, c.uid))
    rng.shuffle(my_hidden)
    for pos, sh_idx in enumerate(my_face_down_indices):
        me.shields[sh_idx] = my_hidden[pos]
    me.deck = my_hidden[len(my_face_down_indices):]
    opp_face_up_uids = set(getattr(opp, 'face_up_shield_uids', set()) or set())
    opp_face_down_indices = [idx_sh for idx_sh, c in enumerate(opp.shields) if c.uid not in opp_face_up_uids]
    n_opp_hand = len(opp.hand)
    n_opp_fd_shields = len(opp_face_down_indices)
    sampled_deck_id, opp_hidden = sample_opponent_hidden_cards(cloned, perspective_player=perspective_player, rng=rng)
    opp.hand = opp_hidden[:n_opp_hand]
    for pos, sh_idx in enumerate(opp_face_down_indices):
        opp.shields[sh_idx] = opp_hidden[n_opp_hand + pos]
    opp.deck = opp_hidden[n_opp_hand + n_opp_fd_shields:]
    opp.deck_id = sampled_deck_id
    opp.mana_table = None
    return cloned

@dataclass
class _SearchNode:
    priors: dict[str, float]
    legal_actions: list[dict[str, Any]]
    visit_count: int = 0
    value_sum: float = 0.0
    child_visits: dict[str, int] = field(default_factory=dict)
    child_value_sum: dict[str, float] = field(default_factory=dict)
    children: dict[str, _SearchNode] = field(default_factory=dict)

    def mean_value(self) -> float:
        return self.value_sum / self.visit_count if self.visit_count > 0 else 0.0

    def select_action(self, c_puct: float) -> str:
        parent_q = self.mean_value()
        fpu_q = parent_q - 0.15
        total_n = max(1, sum(self.child_visits.values()))
        sqrt_total = math.sqrt(total_n)
        best_key = self.legal_actions[0]['action']
        best_ucb = -1000000000.0
        for act in self.legal_actions:
            a_key = act['action']
            n = self.child_visits.get(a_key, 0)
            q = self.child_value_sum[a_key] / n if n > 0 else fpu_q
            p = self.priors.get(a_key, 0.0)
            ucb = q + c_puct * p * (sqrt_total / (1.0 + n))
            if ucb > best_ucb:
                best_ucb = ucb
                best_key = a_key
        return best_key

class IntraTurnSearch:

    def __init__(self, estimator: PolicyValueEstimator, *, time_budget_ms: float=200.0, max_simulations: int=48, depth_limit: int=12, c_puct: float=1.4, num_determinizations: int=4) -> None:
        self.estimator = estimator
        self.time_budget_ms = max(1.0, float(time_budget_ms))
        self.max_simulations = max(1, int(max_simulations))
        self.depth_limit = max(1, int(depth_limit))
        self.c_puct = float(c_puct)
        self.num_determinizations = max(1, int(num_determinizations))

    def _choose_opponent_response(self, sim_engine: BattleEngine) -> str:
        legal = sim_engine.get_legal_actions()
        best_act = legal[0]['action']
        best_score = -1000000000.0
        for act in legal:
            sc, _ = self.estimator.weighted_agent._score_action(sim_engine, act)
            if sc > best_score:
                best_score = sc
                best_act = act['action']
        return best_act

    @staticmethod
    def _compute_state_key(engine: BattleEngine, perspective_player: int) -> tuple[Any, ...]:
        st = engine.state
        me = st.players[perspective_player]
        opp = st.players[1 - perspective_player]
        my_hand_sig = tuple(sorted((c.card_id for c in me.hand)))
        my_mana_sig = tuple(sorted(((c.card_id, c.tapped) for c in me.mana_zone)))
        opp_mana_sig = tuple(sorted(((c.card_id, c.tapped) for c in opp.mana_zone)))
        my_grave_sig = tuple(sorted((c.card_id for c in me.graveyard)))
        opp_grave_sig = tuple(sorted((c.card_id for c in opp.graveyard)))
        my_bz_sig = tuple(sorted(((s.top_card.card_id, s.tapped, s.total_cards, s.can_attack(me.turn_count, allow_first_turn_attack=st.global_turn > 1, global_turn=st.global_turn), s.instance_id in me.sa_granted_ids, s.untap_on_first_attack_end, me.cannot_leave_until.get(s.instance_id, -1), s.power_mod_turn, s.cannot_attack_until_global_turn >= st.global_turn, s.has_just_diver(st.global_turn), s.instance_id in me.return_to_deck_bottom_eot_ids) for s in me.battle_zone)))
        opp_bz_sig = tuple(sorted(((s.top_card.card_id, s.tapped, s.total_cards, s.can_attack(opp.turn_count, allow_first_turn_attack=st.global_turn > 1, global_turn=st.global_turn), opp.cannot_leave_until.get(s.instance_id, -1), s.power_mod_turn, s.cannot_attack_until_global_turn >= st.global_turn, s.has_just_diver(st.global_turn), s.instance_id in opp.return_to_deck_bottom_eot_ids) for s in opp.battle_zone)))
        raw_pc = st.pending_choice
        pc = raw_pc if raw_pc is not None and raw_pc.owner_id == perspective_player else None
        if pc is not None:
            cand_ids = tuple((c.card_id for c in pc.candidates))
            tgt_sigs: list[tuple[str, bool] | None] = []
            for tid in pc.target_instance_ids:
                if tid is None:
                    tgt_sigs.append(None)
                else:
                    st_tgt = opp.find_stack(tid) or me.find_stack(tid)
                    tgt_sigs.append((st_tgt.top_card.card_id, st_tgt.tapped) if st_tgt is not None else None)
            mode_ctx = pc.meta.get('mode_ctx') or {}
            pend_act = pc.meta.get('pending_action')
            pc_sig: Any = (pc.effect_id, pc.choice_kind, pc.allow_pass, pc.meta.get('interrupt_type'), pc.meta.get('step'), tuple(pc.meta.get('dests') or ()), tuple(pc.meta.get('item_kinds') or ()), tuple(pc.meta.get('src_zones') or ()), tuple(pc.meta.get('avail_mode_indices') or ()), pc.meta.get('remaining_picks'), getattr(pend_act, 'op', None), tuple(mode_ctx.get('selected_indices', ())), cand_ids, tuple(tgt_sigs))
        else:
            pc_sig = None
        atk_sig: Any = None
        if st.pending_attacker_id is not None:
            atk_st = opp.find_stack(st.pending_attacker_id) or me.find_stack(st.pending_attacker_id)
            if atk_st is not None:
                atk_sig = (atk_st.top_card.card_id, atk_st.effective_power(), atk_st.top_card.card_def.breakers)
        trig_sig = tuple(((t.owner_id, t.trigger_type, t.source_card.card_id) for t in st.pending_triggers))
        cont = st.post_triggers_continuation
        cont_sig = (cont.get('resume_stage'), cont.get('resume_eot_stage'), cont.get('attacker_id')) if isinstance(cont, dict) else None
        return (st.global_turn, st.turn_player, st.decision_player, st.phase, st.pending_effect, st.creatures_entered_this_turn, tuple(st.elements_entered_this_turn), st.ninja_strike_used_this_attack, st.final_revolution_used_this_turn, trig_sig, cont_sig, len(me.deck), len(opp.deck), len(me.shields), len(opp.shields), len(opp.hand), my_hand_sig, my_mana_sig, opp_mana_sig, my_grave_sig, opp_grave_sig, my_bz_sig, opp_bz_sig, pc_sig, atk_sig)

    def _build_reason(self, visits: int, q_value: float, *, ppo_used: bool, has_playbook: bool) -> str:
        parts = ['探索']
        if ppo_used:
            parts.append('PPO推論')
        if has_playbook:
            parts.append('学習方針')
        if len(parts) == 1:
            parts.append('評価')
        return f"{'+'.join(parts)} (N={visits}, V={q_value:+.2f})"

    def search(self, engine: BattleEngine, *, seed: int=0) -> tuple[str, list[dict[str, Any]]]:
        start_time = time.perf_counter()
        deadline = start_time + self.time_budget_ms / 1000.0
        legal_root = engine.get_legal_actions()
        if not legal_root:
            raise RuntimeError('No legal actions available for AI')
        perspective_player = engine.state.decision_player
        root_turn = engine.state.global_turn
        is_own_turn = perspective_player == engine.state.turn_player
        has_playbook = self.estimator.playbook is not None and self.estimator.playbook.episodes_learned > 0
        root_priors, root_val, ppo_used = self.estimator.predict_priors_and_value(engine, legal_root, perspective_player, is_root=True, allow_ppo=True)
        if len(legal_root) == 1:
            only = legal_root[0]
            return (only['action'], [{'action': only['action'], 'label': only['label'], 'score': round(root_val, 3), 'reason': self._build_reason(1, root_val, ppo_used=ppo_used, has_playbook=has_playbook)}])
        root = _SearchNode(priors=root_priors, legal_actions=legal_root, visit_count=1, value_sum=root_val)
        local_rng = random.Random(seed)
        det_count = min(self.num_determinizations, self.max_simulations)
        det_roots: list[BattleEngine] = []
        for _ in range(det_count):
            det_roots.append(determinize_engine(engine, perspective_player, local_rng))
            if time.perf_counter() >= deadline:
                break
        transposition_table: dict[tuple[Any, ...], tuple[dict[str, float], float]] = {}
        for sim_idx in range(self.max_simulations):
            if sim_idx > 0 and time.perf_counter() >= deadline:
                break
            sim_engine = copy.deepcopy(det_roots[sim_idx % len(det_roots)])
            node = root
            path: list[tuple[_SearchNode, str]] = []
            depth = 0
            leaf_val: float | None = None
            while depth < self.depth_limit:
                st = sim_engine.state
                if st.phase == 'GAME_OVER':
                    leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                    break
                if st.global_turn != root_turn:
                    leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                    break
                if st.decision_player != perspective_player:
                    if not is_own_turn:
                        leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                        break
                    opp_act = self._choose_opponent_response(sim_engine)
                    sim_engine.step(opp_act)
                    depth += 1
                    continue
                act_key = node.select_action(self.c_puct)
                cur_legal = sim_engine.get_legal_actions()
                if act_key not in {a['action'] for a in cur_legal}:
                    leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                    break
                path.append((node, act_key))
                sim_engine.step(act_key)
                depth += 1
                if is_own_turn:
                    while depth < self.depth_limit and sim_engine.state.phase != 'GAME_OVER' and (sim_engine.state.global_turn == root_turn) and (sim_engine.state.decision_player != perspective_player):
                        opp_act = self._choose_opponent_response(sim_engine)
                        sim_engine.step(opp_act)
                        depth += 1
                nxt_st = sim_engine.state
                if nxt_st.phase == 'GAME_OVER' or nxt_st.global_turn != root_turn or nxt_st.decision_player != perspective_player:
                    leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                    break
                if act_key not in node.children:
                    nxt_legal = sim_engine.get_legal_actions()
                    if not nxt_legal:
                        leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
                        break
                    tt_key = self._compute_state_key(sim_engine, perspective_player)
                    cached = transposition_table.get(tt_key)
                    nxt_keys = {a['action'] for a in nxt_legal}
                    if cached is not None and set(cached[0].keys()) == nxt_keys:
                        c_priors, c_val = cached
                    else:
                        c_priors, c_val, _ = self.estimator.predict_priors_and_value(sim_engine, nxt_legal, perspective_player, is_root=False, allow_ppo=ppo_used)
                        transposition_table[tt_key] = (c_priors, c_val)
                    node.children[act_key] = _SearchNode(priors=c_priors, legal_actions=nxt_legal, visit_count=1, value_sum=c_val)
                    leaf_val = c_val
                    break
                node = node.children[act_key]
            if leaf_val is None:
                leaf_val = self.estimator.evaluate_state(sim_engine, perspective_player)
            for visited_node, taken_action in path:
                visited_node.visit_count += 1
                visited_node.value_sum += leaf_val
                visited_node.child_visits[taken_action] = visited_node.child_visits.get(taken_action, 0) + 1
                visited_node.child_value_sum[taken_action] = visited_node.child_value_sum.get(taken_action, 0.0) + leaf_val
        scored: list[dict[str, Any]] = []
        fpu_base = root.mean_value() - 0.15
        for act in legal_root:
            a_key = act['action']
            visits = root.child_visits.get(a_key, 0)
            prior = root_priors.get(a_key, 0.0)
            q_val = root.child_value_sum[a_key] / visits if visits > 0 else fpu_base + 0.1 * prior
            scored.append({'action': a_key, 'label': act['label'], 'score': round(q_val, 3), 'reason': self._build_reason(visits, q_val, ppo_used=ppo_used, has_playbook=has_playbook), '_visits': visits, '_prior': prior})
        scored.sort(key=lambda item: (-item['score'], -item['_visits'], -item['_prior']))
        top_scored = [{'action': item['action'], 'label': item['label'], 'score': item['score'], 'reason': item['reason']} for item in scored[:5]]
        return (top_scored[0]['action'], top_scored)

class SearchInferenceBattleAgent:

    def __init__(self, weights: AIWeights, seed: int=0, *, ppo_model: Any | None=None, playbook: DeckPlaybook | None=None, time_budget_ms: float=200.0, max_simulations: int=48, depth_limit: int=12, c_puct: float=1.4, use_belief_attack_eval: bool=True) -> None:
        self._seed = int(seed)
        self._step_counter = 0
        self._weighted = WeightedBattleAgent(weights=weights, seed=seed)
        self.ppo_model = ppo_model
        self.playbook = playbook
        self.estimator = PolicyValueEstimator(self._weighted, ppo_model=ppo_model, playbook=playbook, use_belief_attack_eval=use_belief_attack_eval)
        self.searcher = IntraTurnSearch(self.estimator, time_budget_ms=time_budget_ms, max_simulations=max_simulations, depth_limit=depth_limit, c_puct=c_puct)

    @property
    def weights(self) -> AIWeights:
        return self._weighted.weights

    def update_weights(self, weights: AIWeights) -> None:
        self._weighted.update_weights(weights)

    def select_action(self, engine: BattleEngine) -> tuple[str, list[dict[str, Any]]]:
        self._step_counter += 1
        search_seed = self._seed + self._step_counter * 1009
        return self.searcher.search(engine, seed=search_seed)
