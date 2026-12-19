from __future__ import annotations
import copy
import math
from dataclasses import dataclass
from typing import Any
import numpy as np
from src.ai.ppo_agent import build_battle_action_mask, encode_battle_observation_for_model, infer_model_action_dim
from src.battle.battle_engine import BattleEngine

@dataclass(frozen=True)
class MoveEvaluation:
    action_key: str
    action_id: int
    label: str
    kind: str
    policy_prob: float
    q_value: float
    win_rate: float
    delta_q: float
    delta_win_rate: float
    is_terminal: bool
    value_source: str

    def to_dict(self) -> dict[str, Any]:
        return {'action_key': self.action_key, 'action_id': int(self.action_id), 'label': self.label, 'kind': self.kind, 'policy_prob': round(float(self.policy_prob), 4), 'q_value': round(float(self.q_value), 4), 'win_rate': round(float(self.win_rate), 4), 'delta_q': round(float(self.delta_q), 4), 'delta_win_rate': round(float(self.delta_win_rate), 4), 'is_terminal': bool(self.is_terminal), 'value_source': self.value_source}

@dataclass(frozen=True)
class PositionEvaluation:
    decision_player: int
    phase: str
    turn: int
    baseline_value: float
    baseline_win_rate: float
    best_action_key: str
    best_q_value: float
    best_win_rate: float
    moves: list[MoveEvaluation]

    def to_dict(self) -> dict[str, Any]:
        return {'decision_player': int(self.decision_player), 'phase': self.phase, 'turn': int(self.turn), 'baseline_value': round(float(self.baseline_value), 4), 'baseline_win_rate': round(float(self.baseline_win_rate), 4), 'best_action_key': self.best_action_key, 'best_q_value': round(float(self.best_q_value), 4), 'best_win_rate': round(float(self.best_win_rate), 4), 'moves': [m.to_dict() for m in self.moves]}

def _value_to_win_rate(val: float) -> float:
    return float(np.clip(0.5 * (float(val) + 1.0), 0.0, 1.0))

def _is_numpy_agent(model: Any) -> bool:
    return hasattr(model, 'predict_probs') and hasattr(model, 'encode_engine_obs') and hasattr(model, 'predict_obs_value')

def _query_policy_and_value(engine: BattleEngine, model: Any, legal: list[dict[str, Any]], *, pool_card_ids: list[str] | None=None) -> tuple[np.ndarray, dict[int, list[dict[str, Any]]], float, str]:
    if _is_numpy_agent(model):
        obs_vec = model.encode_engine_obs(engine)
        num_actions = int(getattr(model, 'n_actions', getattr(model, 'action_dim', 76)))
        mask, action_map = build_battle_action_mask(legal, num_actions=num_actions)
        _, probs = model.predict_probs(obs_vec, mask)
        v_obs = model.predict_obs_value(obs_vec)
        if v_obs is not None and math.isfinite(float(v_obs)):
            return (probs, action_map, float(np.clip(v_obs, -1.0, 1.0)), 'obs_value_head')
        return (probs, action_map, 0.0, 'policy_fallback')
    num_actions = infer_model_action_dim(model)
    mask, action_map = build_battle_action_mask(legal, num_actions=num_actions)
    obs_vec = encode_battle_observation_for_model(engine, model, pool_card_ids=pool_card_ids)
    policy = getattr(model, 'policy', None)
    probs = np.zeros(num_actions, dtype=np.float32)
    val = 0.0
    v_source = 'policy_fallback'
    if policy is not None and hasattr(policy, 'get_distribution'):
        import torch
        obs_space = getattr(model, 'observation_space', None)
        if obs_space is not None and hasattr(obs_space, 'spaces') and ('obs' in obs_space.spaces):
            god_shape = obs_space.spaces['god'].shape if 'god' in obs_space.spaces else (48,)
            obs_input: Any = {'obs': obs_vec[None, :], 'god': np.zeros((1, *god_shape), dtype=np.float32)}
        else:
            obs_input = obs_vec[None, :]
        with torch.no_grad():
            obs_tensor, _ = policy.obs_to_tensor(obs_input)
            dist = policy.get_distribution(obs_tensor, action_masks=mask[None, :])
            p_tensor = dist.distribution.probs[0]
            probs = p_tensor.detach().cpu().numpy().astype(np.float32)
            mlp_ex = getattr(policy, 'mlp_extractor', None)
            if hasattr(policy, 'predict_obs_value'):
                raw_v = policy.predict_obs_value(obs_tensor)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    val = float(np.clip(v_num, -1.0, 1.0))
                    v_source = 'obs_value_head'
            elif mlp_ex is not None and getattr(mlp_ex, 'obs_value_head', None) is not None:
                feats = policy.extract_features(obs_tensor, policy.pi_features_extractor)
                lat_pi = mlp_ex.forward_actor(feats)
                raw_v = mlp_ex.obs_value_head(lat_pi)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    val = float(np.clip(v_num, -1.0, 1.0))
                    v_source = 'obs_value_head'
            elif hasattr(policy, 'predict_values'):
                raw_v = policy.predict_values(obs_tensor)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    val = float(np.clip(v_num, -1.0, 1.0))
                    v_source = 'critic_value'
    else:
        if hasattr(model, 'predict_obs_value'):
            raw_v = model.predict_obs_value(obs_vec)
            if raw_v is not None and math.isfinite(float(raw_v)):
                val = float(np.clip(float(raw_v), -1.0, 1.0))
                v_source = 'obs_value_head'
        valid_ids = np.flatnonzero(mask)
        if len(valid_ids) > 0:
            probs[valid_ids] = 1.0 / float(len(valid_ids))
    return (probs, action_map, val, v_source)

def _query_state_value(engine: BattleEngine, model: Any, *, pool_card_ids: list[str] | None=None) -> tuple[float, str]:
    if _is_numpy_agent(model):
        obs_vec = model.encode_engine_obs(engine)
        v_obs = model.predict_obs_value(obs_vec)
        if v_obs is not None and math.isfinite(float(v_obs)):
            return (float(np.clip(v_obs, -1.0, 1.0)), 'obs_value_head')
        return (0.0, 'policy_fallback')
    obs_vec = encode_battle_observation_for_model(engine, model, pool_card_ids=pool_card_ids)
    policy = getattr(model, 'policy', None)
    if policy is not None:
        import torch
        obs_space = getattr(model, 'observation_space', None)
        if obs_space is not None and hasattr(obs_space, 'spaces') and ('obs' in obs_space.spaces):
            god_shape = obs_space.spaces['god'].shape if 'god' in obs_space.spaces else (48,)
            obs_input: Any = {'obs': obs_vec[None, :], 'god': np.zeros((1, *god_shape), dtype=np.float32)}
        else:
            obs_input = obs_vec[None, :]
        with torch.no_grad():
            obs_tensor, _ = policy.obs_to_tensor(obs_input)
            mlp_ex = getattr(policy, 'mlp_extractor', None)
            if hasattr(policy, 'predict_obs_value'):
                raw_v = policy.predict_obs_value(obs_tensor)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    return (float(np.clip(v_num, -1.0, 1.0)), 'obs_value_head')
            if mlp_ex is not None and getattr(mlp_ex, 'obs_value_head', None) is not None:
                feats = policy.extract_features(obs_tensor, policy.pi_features_extractor)
                lat_pi = mlp_ex.forward_actor(feats)
                raw_v = mlp_ex.obs_value_head(lat_pi)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    return (float(np.clip(v_num, -1.0, 1.0)), 'obs_value_head')
            if hasattr(policy, 'predict_values'):
                raw_v = policy.predict_values(obs_tensor)
                v_num = float(raw_v.detach().cpu().numpy().reshape(-1)[0])
                if math.isfinite(v_num):
                    return (float(np.clip(v_num, -1.0, 1.0)), 'critic_value')
    if hasattr(model, 'predict_obs_value'):
        raw_v = model.predict_obs_value(obs_vec)
        if raw_v is not None and math.isfinite(float(raw_v)):
            return (float(np.clip(float(raw_v), -1.0, 1.0)), 'obs_value_head')
    return (0.0, 'policy_fallback')

def evaluate_legal_moves_1ply(engine: BattleEngine, model: Any, *, top_k: int | None=None, pool_card_ids: list[str] | None=None) -> PositionEvaluation:
    st = engine.state
    my_pid = int(st.decision_player)
    legal = engine.get_legal_actions()
    if st.phase == 'GAME_OVER' or not legal:
        term_v = 0.0
        if st.winner == my_pid:
            term_v = 1.0
        elif st.winner is not None:
            term_v = -1.0
        return PositionEvaluation(decision_player=my_pid, phase=str(st.phase), turn=int(st.global_turn), baseline_value=term_v, baseline_win_rate=_value_to_win_rate(term_v), best_action_key='', best_q_value=term_v, best_win_rate=_value_to_win_rate(term_v), moves=[])
    probs, action_map, baseline_v, _ = _query_policy_and_value(engine, model, legal, pool_card_ids=pool_card_ids)
    candidates: list[tuple[str, int, float, dict[str, Any]]] = []
    seen_keys: set[str] = set()
    for act_id, acts in action_map.items():
        slot_prob = float(probs[act_id]) if 0 <= act_id < len(probs) else 0.0
        per_act_prob = slot_prob / float(max(1, len(acts)))
        for act in acts:
            key = str(act['action'])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append((key, int(act_id), per_act_prob, act))
    candidates.sort(key=lambda item: (-item[2], item[0]))
    if top_k is not None and int(top_k) > 0:
        candidates = candidates[:int(top_k)]
    raw_evals: list[tuple[str, int, str, str, float, float, bool, str]] = []
    for key, act_id, p_prob, act in candidates:
        sim = copy.deepcopy(engine)
        sim.step(key)
        sim_st = sim.state
        if sim_st.phase == 'GAME_OVER':
            from src.battle.contracts import WinReason, is_ex_win
            if sim_st.winner == my_pid:
                q_val = 1.05 if is_ex_win(sim_st.win_reason) else 1.0
            elif sim_st.winner is None:
                q_val = 0.0
            else:
                q_val = -1.05 if sim_st.win_reason == WinReason.DECK_OUT else -1.0
            is_term = True
            v_src = 'terminal'
        else:
            v_next, v_src = _query_state_value(sim, model, pool_card_ids=pool_card_ids)
            q_val = v_next if int(sim_st.decision_player) == my_pid else -v_next
            is_term = False
        raw_evals.append((key, act_id, str(act.get('label', key)), str(act.get('kind', '')), p_prob, float(q_val) if is_term else float(np.clip(q_val, -1.0, 1.0)), is_term, v_src))
    raw_evals.sort(key=lambda r: (-r[5], -r[4], r[0]))
    best_q = raw_evals[0][5] if raw_evals else baseline_v
    best_wr = _value_to_win_rate(best_q)
    best_key = raw_evals[0][0] if raw_evals else ''
    moves = [MoveEvaluation(action_key=key, action_id=act_id, label=label, kind=kind, policy_prob=p_prob, q_value=q_val, win_rate=_value_to_win_rate(q_val), delta_q=q_val - best_q, delta_win_rate=_value_to_win_rate(q_val) - best_wr, is_terminal=is_term, value_source=v_src) for key, act_id, label, kind, p_prob, q_val, is_term, v_src in raw_evals]
    return PositionEvaluation(decision_player=my_pid, phase=str(st.phase), turn=int(st.global_turn), baseline_value=baseline_v, baseline_win_rate=_value_to_win_rate(baseline_v), best_action_key=best_key, best_q_value=best_q, best_win_rate=best_wr, moves=moves)

def format_move_evaluation_table(pos_eval: PositionEvaluation, *, top_n: int=10) -> str:
    lines = [f'Turn {pos_eval.turn} | Phase: {pos_eval.phase} | Player {pos_eval.decision_player} | Baseline V(s)={pos_eval.baseline_value:+.3f} (WinRate {pos_eval.baseline_win_rate * 100:.1f}%)', '', '| Rank | Action | Policy | Q(s,a) | Est. WinRate | ΔWinRate |', '|---:|---|---:|---:|---:|---:|']
    for rank, mv in enumerate(pos_eval.moves[:max(1, int(top_n))], start=1):
        lines.append(f'| {rank} | {mv.label} (`{mv.action_key}`) | {mv.policy_prob * 100:.1f}% | {mv.q_value:+.3f} | {mv.win_rate * 100:.1f}% | {mv.delta_win_rate * 100:+.1f}% |')
    return '\n'.join(lines)
