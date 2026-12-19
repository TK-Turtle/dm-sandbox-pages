from __future__ import annotations
import io
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
import numpy as np
from src.ai.ppo_agent import BATTLE_OBS_V3_DIM, BATTLE_OBS_V4B_DIM, BATTLE_OBS_V4_DIM, BATTLE_OBS_V5_DIM, LEGACY_288_OBS_DIM, OBS_VERSION_LEGACY_288, OBS_VERSION_V1, OBS_VERSION_V2, OBS_VERSION_V3, OBS_VERSION_V4, OBS_VERSION_V4B, OBS_VERSION_V5, build_battle_action_mask, build_battle_action_mask_legacy_64, encode_battle_observation, encode_battle_observation_legacy_288, encode_battle_observation_v2, encode_battle_observation_v3, encode_battle_observation_v4, encode_battle_observation_v4b, encode_battle_observation_v5
from src.env.observation import OBS_DIM
from src.env.opponent_belief import BATTLE_OBS_V2_DIM, BATTLE_OBS_V3_EXT_DIM, encode_opponent_belief_extension_v3
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
MASK_NEG_INF: float = -100000000.0
OBS_VERSION_V3_EXT: str = 'v3_ext'

def _apply_activation(x: np.ndarray, name: str) -> np.ndarray:
    if name == 'tanh':
        return np.tanh(x)
    if name == 'relu':
        return np.maximum(x, 0.0)
    if name == 'sigmoid':
        clipped = np.clip(x, -60.0, 60.0)
        return 1.0 / (1.0 + np.exp(-clipped))
    if name == 'silu':
        clipped = np.clip(x, -60.0, 60.0)
        return x / (1.0 + np.exp(-clipped))
    if name == 'gelu':
        return 0.5 * x * (1.0 + np.tanh(np.sqrt(2.0 / np.pi) * (x + 0.044715 * np.power(x, 3))))
    if name == 'elu':
        return np.where(x > 0.0, x, np.expm1(np.minimum(x, 0.0)))
    if name == 'leaky_relu':
        return np.where(x > 0.0, x, 0.01 * x)
    if name == 'identity':
        return x
    raise ValueError(f'Unsupported activation in NumPy PPO inference: {name!r}')

@dataclass(frozen=True)
class _LinearOp:
    weight: np.ndarray
    bias: np.ndarray | None

    def __call__(self, x: np.ndarray) -> np.ndarray:
        out = x @ self.weight.T
        if self.bias is not None:
            out = out + self.bias
        return out

@dataclass(frozen=True)
class _LayerNormOp:
    weight: np.ndarray | None
    bias: np.ndarray | None
    eps: float = 1e-05

    def __call__(self, x: np.ndarray) -> np.ndarray:
        x64 = np.asarray(x, dtype=np.float64)
        mean = np.mean(x64, axis=-1, keepdims=True)
        var = np.maximum(np.var(x64, axis=-1, keepdims=True), 0.0)
        out = ((x64 - mean) / np.sqrt(var + self.eps)).astype(np.float32)
        if self.weight is not None:
            out = out * self.weight
        if self.bias is not None:
            out = out + self.bias
        return out

@dataclass(frozen=True)
class _ActivationOp:
    name: str

    def __call__(self, x: np.ndarray) -> np.ndarray:
        return _apply_activation(x, self.name)

def _compile_layer_ops(layers_meta: list[dict[str, Any]] | None, arrays: dict[str, np.ndarray]) -> tuple[Any, ...]:
    if not layers_meta:
        return ()
    ops: list[Any] = []
    for spec in layers_meta:
        ltype = spec['type']
        if ltype == 'linear':
            w = np.asarray(arrays[spec['weight']], dtype=np.float32)
            b_key = spec.get('bias') or ''
            b = np.asarray(arrays[b_key], dtype=np.float32) if b_key else None
            ops.append(_LinearOp(weight=w, bias=b))
        elif ltype == 'layernorm':
            w_key = spec.get('weight') or ''
            b_key = spec.get('bias') or ''
            w = np.asarray(arrays[w_key], dtype=np.float32) if w_key else None
            b = np.asarray(arrays[b_key], dtype=np.float32) if b_key else None
            ops.append(_LayerNormOp(weight=w, bias=b, eps=float(spec.get('eps', 1e-05))))
        elif ltype == 'activation':
            ops.append(_ActivationOp(name=str(spec['name'])))
        else:
            raise ValueError(f'Unsupported layer type in .npz metadata: {ltype!r}')
    return tuple(ops)

def _run_ops(x: np.ndarray, ops: tuple[Any, ...]) -> np.ndarray:
    cur = x
    for op in ops:
        cur = op(cur)
    return cur

def _sanitize_logits(logits: np.ndarray) -> np.ndarray:
    arr = np.asarray(logits, dtype=np.float32).reshape(-1)
    if not bool(np.all(np.isfinite(arr))):
        arr = np.nan_to_num(arr, nan=0.0, posinf=50.0, neginf=-50.0).astype(np.float32, copy=False)
    return arr

class NumpyMaskablePPOAgent:

    def __init__(self, meta: dict[str, Any], arrays: dict[str, np.ndarray], *, seed: int=0) -> None:
        self.meta: dict[str, Any] = dict(meta)
        self.rng = np.random.default_rng(seed)
        self._tie_breaker: Any | None = None
        self._policy_ops = _compile_layer_ops(meta.get('policy_layers'), arrays)
        if not self._policy_ops:
            raise ValueError('Exported PPO .npz has empty policy_layers.')
        act_meta = meta['action_head']
        act_w = np.asarray(arrays[act_meta['weight']], dtype=np.float32)
        act_b_key = act_meta.get('bias') or ''
        act_b = np.asarray(arrays[act_b_key], dtype=np.float32) if act_b_key else None
        self._action_head = _LinearOp(weight=act_w, bias=act_b)
        self._belief_ops = _compile_layer_ops(meta.get('belief_head'), arrays)
        self._obs_value_ops = _compile_layer_ops(meta.get('obs_value_head'), arrays)
        first_lin = next((op for op in self._policy_ops if isinstance(op, _LinearOp)))
        self.obs_dim: int = int(first_lin.weight.shape[1])
        self.n_actions: int = int(self._action_head.weight.shape[0])
        self.obs_version: str = self._infer_obs_version(self.obs_dim)
        self.policy_type: str = str(meta.get('policy_type', 'asymmetric'))
        self.use_layer_norm: bool = any((isinstance(op, _LayerNormOp) for op in self._policy_ops))
        self.has_belief_head: bool = bool(self._belief_ops)
        self.has_obs_value_head: bool = bool(self._obs_value_ops)

    @staticmethod
    def _infer_obs_version(obs_dim: int) -> str:
        if obs_dim == BATTLE_OBS_V5_DIM:
            return OBS_VERSION_V5
        if obs_dim == BATTLE_OBS_V4B_DIM:
            return OBS_VERSION_V4B
        if obs_dim == BATTLE_OBS_V4_DIM:
            return OBS_VERSION_V4
        if obs_dim == BATTLE_OBS_V3_DIM:
            return OBS_VERSION_V3
        if obs_dim == BATTLE_OBS_V3_EXT_DIM:
            return OBS_VERSION_V3_EXT
        if obs_dim == BATTLE_OBS_V2_DIM:
            return OBS_VERSION_V2
        if obs_dim == OBS_DIM:
            return OBS_VERSION_V1
        if obs_dim == LEGACY_288_OBS_DIM:
            return OBS_VERSION_LEGACY_288
        raise ValueError(f'Unsupported PPO observation dimension: {obs_dim}')

    def _get_tie_breaker(self) -> Any:
        if self._tie_breaker is None:
            from src.ai.weighted_agent import WeightedBattleAgent
            from src.ai.weights import AIWeights
            self._tie_breaker = WeightedBattleAgent(weights=AIWeights(temperature=0.0), seed=0)
        return self._tie_breaker

    def _select_best_candidate(self, engine: BattleEngine, cands: list[dict[str, Any]]) -> dict[str, Any]:
        if len(cands) <= 1:
            return cands[0]
        tb = self._get_tie_breaker()
        best_act = cands[0]
        best_score = -1e+18
        for act in cands:
            try:
                sc, _ = tb._score_action(engine, act)
            except Exception:
                sc = 0.0
            if sc > best_score:
                best_score = sc
                best_act = act
        return best_act

    @classmethod
    def from_npz(cls, source: str | Path | bytes | bytearray | memoryview | IO[bytes], *, seed: int=0) -> NumpyMaskablePPOAgent:
        if isinstance(source, (bytes, bytearray, memoryview)):
            bio: Any = io.BytesIO(bytes(source))
            close_after = True
        elif isinstance(source, (str, Path)):
            bio = Path(source)
            close_after = False
        else:
            bio = source
            close_after = False
        try:
            with np.load(bio, allow_pickle=False) as npz:
                if 'meta_json' not in npz.files:
                    raise ValueError("Invalid PPO .npz archive: missing 'meta_json'.")
                raw_meta = npz['meta_json']
                meta_str = str(raw_meta.item()) if raw_meta.ndim == 0 else str(raw_meta)
                meta = json.loads(meta_str)
                arrays = {k: npz[k] for k in npz.files if k != 'meta_json'}
        finally:
            if close_after and isinstance(bio, io.BytesIO):
                bio.close()
        return cls(meta=meta, arrays=arrays, seed=seed)

    def info(self) -> dict[str, Any]:
        return {'model_id': self.meta.get('model_id', ''), 'deck_id': self.meta.get('deck_id', ''), 'deck_name': self.meta.get('deck_name', ''), 'policy_type': self.policy_type, 'obs_dim': self.obs_dim, 'obs_version': self.obs_version, 'n_actions': self.n_actions, 'use_layer_norm': self.use_layer_norm, 'has_belief_head': self.has_belief_head, 'has_obs_value_head': self.has_obs_value_head, 'dtype': self.meta.get('dtype', 'float16')}

    def _prepare_obs(self, obs: np.ndarray) -> np.ndarray:
        arr = np.asarray(obs, dtype=np.float32)
        if not bool(np.all(np.isfinite(arr))):
            arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=0.0).astype(np.float32, copy=False)
        if arr.ndim == 1:
            if arr.shape[0] < self.obs_dim:
                raise ValueError(f'Expected obs length >= {self.obs_dim}, got {arr.shape[0]}.')
            return arr[:self.obs_dim]
        if arr.ndim == 2:
            if arr.shape[1] < self.obs_dim:
                raise ValueError(f'Expected obs dim >= {self.obs_dim}, got {arr.shape[1]}.')
            return arr[:, :self.obs_dim]
        raise ValueError(f'Expected 1D or 2D observation array, got shape {arr.shape}.')

    def forward_latent(self, obs: np.ndarray) -> np.ndarray:
        x = self._prepare_obs(obs)
        return _run_ops(x, self._policy_ops).astype(np.float32, copy=False)

    def forward_logits(self, obs: np.ndarray) -> np.ndarray:
        latent = self.forward_latent(obs)
        return self._action_head(latent).astype(np.float32, copy=False)

    def predict_belief(self, obs: np.ndarray) -> np.ndarray | None:
        if not self._belief_ops:
            return None
        latent = self.forward_latent(obs)
        return _run_ops(latent, self._belief_ops).astype(np.float32, copy=False)

    def predict_obs_value(self, obs: np.ndarray) -> float | None:
        if not self._obs_value_ops:
            return None
        latent = self.forward_latent(obs)
        val = _run_ops(latent, self._obs_value_ops)
        v = float(np.asarray(val, dtype=np.float32).reshape(-1)[0])
        return v if math.isfinite(v) else 0.0

    def estimate_win_prob(self, obs: np.ndarray) -> float | None:
        val = self.predict_obs_value(obs)
        if val is None:
            return None
        return float(np.clip(0.5 * (val + 1.0), 0.0, 1.0))

    def predict_probs(self, obs: np.ndarray, action_mask: np.ndarray, *, temperature: float=1.0) -> tuple[np.ndarray, np.ndarray]:
        logits = _sanitize_logits(self.forward_logits(obs))
        mask = np.asarray(action_mask, dtype=bool).reshape(-1)
        if mask.shape[0] != self.n_actions:
            raise ValueError(f'Expected action_mask length {self.n_actions}, got {mask.shape[0]}.')
        if not bool(mask.any()):
            raise ValueError('action_mask has no valid actions.')
        masked_logits = np.where(mask, logits, np.float32(MASK_NEG_INF))
        temp_f = float(temperature)
        temp = max(temp_f, 1e-06) if math.isfinite(temp_f) else 1.0
        valid_logits = logits[mask].astype(np.float64) / temp
        max_v = float(np.max(valid_logits))
        exps = np.exp(np.clip(valid_logits - max_v, -60.0, 0.0))
        z = float(np.sum(exps))
        probs = np.zeros(self.n_actions, dtype=np.float32)
        if z > 0.0 and math.isfinite(z):
            probs[mask] = (exps / z).astype(np.float32)
        else:
            probs[mask] = np.float32(1.0 / int(mask.sum()))
        return (masked_logits, probs)

    def predict_action_id(self, obs: np.ndarray, action_mask: np.ndarray, *, deterministic: bool=True, temperature: float=1.0) -> tuple[int, np.ndarray]:
        temp_f = float(temperature) if math.isfinite(float(temperature)) else 1.0
        masked_logits, probs = self.predict_probs(obs, action_mask, temperature=1.0 if deterministic or temp_f <= 0.0 else max(temp_f, 1e-06))
        mask = np.asarray(action_mask, dtype=bool).reshape(-1)
        if deterministic or temp_f <= 0.0:
            action_id = int(np.argmax(masked_logits))
            if not bool(mask[action_id]):
                valid_ids = np.flatnonzero(mask)
                action_id = int(valid_ids[0])
            return (action_id, probs)
        valid_ids = np.flatnonzero(mask)
        valid_probs = probs[valid_ids].astype(np.float64)
        total = float(valid_probs.sum())
        if total <= 0.0 or not math.isfinite(total):
            valid_probs = np.full(len(valid_ids), 1.0 / len(valid_ids), dtype=np.float64)
        else:
            valid_probs /= total
        action_id = int(self.rng.choice(valid_ids, p=valid_probs))
        return (action_id, probs)

    def encode_engine_obs(self, engine: BattleEngine) -> np.ndarray:
        if self.obs_version == OBS_VERSION_V5:
            pool_ids = self.meta.get('pool_card_ids') if isinstance(self.meta, dict) else None
            return encode_battle_observation_v5(engine, pool_card_ids=pool_ids)
        if self.obs_version == OBS_VERSION_V4B:
            return encode_battle_observation_v4b(engine)
        if self.obs_version == OBS_VERSION_V4:
            return encode_battle_observation_v4(engine)
        if self.obs_version == OBS_VERSION_V3:
            return encode_battle_observation_v3(engine)
        if self.obs_version == OBS_VERSION_V3_EXT:
            v1 = encode_battle_observation(engine, obs_version=OBS_VERSION_V1)
            ext_v3 = encode_opponent_belief_extension_v3(engine)
            return np.concatenate([v1, ext_v3], axis=0).astype(np.float32, copy=False)
        if self.obs_version == OBS_VERSION_V2:
            return encode_battle_observation_v2(engine)
        if self.obs_version == OBS_VERSION_LEGACY_288:
            return encode_battle_observation_legacy_288(engine)
        return encode_battle_observation(engine, obs_version=OBS_VERSION_V1)

    def build_engine_mask(self, legal_actions: list[dict[str, Any]]) -> tuple[np.ndarray, dict[int, list[dict[str, Any]]]]:
        if self.n_actions == 64:
            return build_battle_action_mask_legacy_64(legal_actions)
        return build_battle_action_mask(legal_actions, num_actions=self.n_actions)

    def evaluate_state(self, engine: BattleEngine, player_idx: int | None=None, *, deterministic: bool=True, temperature: float=1.0, top_k: int=5) -> dict[str, Any]:
        dp = int(engine.state.decision_player)
        if player_idx is not None and int(player_idx) != dp:
            raise ValueError(f'Decision player mismatch: expected player_idx={player_idx}, but engine.state.decision_player={dp}.')
        legal = engine.get_legal_actions()
        if not legal:
            raise RuntimeError('No legal actions available in BattleEngine.')
        obs = self.encode_engine_obs(engine)
        mask, action_map = self.build_engine_mask(legal)
        latent = self.forward_latent(obs)
        logits = _sanitize_logits(self._action_head(latent))
        obs_value: float | None = None
        win_prob: float | None = None
        if self._obs_value_ops:
            raw_v = _run_ops(latent, self._obs_value_ops)
            v_num = float(np.asarray(raw_v, dtype=np.float32).reshape(-1)[0])
            obs_value = v_num if math.isfinite(v_num) else 0.0
            win_prob = float(np.clip(0.5 * (obs_value + 1.0), 0.0, 1.0))
        belief_vec: list[float] | None = None
        if self._belief_ops:
            b_arr = _run_ops(latent, self._belief_ops).astype(np.float32, copy=False).reshape(-1)
            b_arr = np.nan_to_num(b_arr, nan=0.0, posinf=1.0, neginf=0.0)
            belief_vec = [round(float(np.clip(x, 0.0, 1.0)), 4) for x in b_arr]
        if not bool(mask.any()):
            fallback = self._select_best_candidate(engine, legal)
            return {'action': fallback['action'], 'action_id': -1, 'label': fallback.get('label', fallback['action']), 'top_actions': [{'action': fallback['action'], 'label': fallback.get('label', fallback['action']), 'prob': 1.0, 'score': 100.0, 'reason': 'PPOフォールバック（マスク外合法手）'}], 'obs_value': round(obs_value, 4) if obs_value is not None else None, 'win_prob': round(win_prob, 4) if win_prob is not None else None, 'belief': belief_vec, 'obs_version': self.obs_version}
        masked_logits = np.where(mask, logits, np.float32(MASK_NEG_INF))
        temp_in = float(temperature) if math.isfinite(float(temperature)) else 1.0
        temp = 1.0 if deterministic or temp_in <= 0.0 else max(temp_in, 1e-06)
        valid_logits = logits[mask].astype(np.float64) / temp
        max_v = float(np.max(valid_logits))
        exps = np.exp(np.clip(valid_logits - max_v, -60.0, 0.0))
        z = float(np.sum(exps))
        probs = np.zeros(self.n_actions, dtype=np.float32)
        if z > 0.0 and math.isfinite(z):
            probs[mask] = (exps / z).astype(np.float32)
        else:
            probs[mask] = np.float32(1.0 / int(mask.sum()))
        if deterministic or temp_in <= 0.0:
            chosen_aid = int(np.argmax(masked_logits))
            if not bool(mask[chosen_aid]):
                chosen_aid = int(np.flatnonzero(mask)[0])
        else:
            valid_ids = np.flatnonzero(mask)
            valid_probs = probs[valid_ids].astype(np.float64)
            s = float(valid_probs.sum())
            valid_probs = valid_probs / s if s > 0.0 and math.isfinite(s) else np.full(len(valid_ids), 1.0 / len(valid_ids))
            chosen_aid = int(self.rng.choice(valid_ids, p=valid_probs))
        cands = action_map[chosen_aid]
        chosen_act = self._select_best_candidate(engine, cands)
        scored: list[tuple[float, int, dict[str, Any]]] = []
        for aid, act_list in action_map.items():
            p_slot = float(probs[aid]) if 0 <= aid < len(probs) else 0.0
            rep_act = chosen_act if aid == chosen_aid else self._select_best_candidate(engine, act_list)
            scored.append((p_slot, 1 if aid == chosen_aid else 0, rep_act))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        top_actions = [{'action': act['action'], 'label': act.get('label', act['action']), 'prob': round(prob, 4), 'score': round(prob * 100.0, 2), 'reason': f'NumPy PPO推論 {prob * 100.0:.1f}%'} for prob, _is_chosen, act in scored[:max(1, int(top_k))]]
        return {'action': chosen_act['action'], 'action_id': chosen_aid, 'label': chosen_act.get('label', chosen_act['action']), 'top_actions': top_actions, 'obs_value': round(obs_value, 4) if obs_value is not None else None, 'win_prob': round(win_prob, 4) if win_prob is not None else None, 'belief': belief_vec, 'obs_version': self.obs_version}

    def choose_action(self, engine: BattleEngine, player_idx: int | None=None, *, deterministic: bool=True, temperature: float=1.0) -> str:
        res = self.evaluate_state(engine, player_idx=player_idx, deterministic=deterministic, temperature=temperature)
        return str(res['action'])

    def select_action(self, engine: BattleEngine, *, deterministic: bool=True, temperature: float=1.0) -> tuple[str, list[dict[str, Any]]]:
        res = self.evaluate_state(engine, deterministic=deterministic, temperature=temperature)
        return (str(res['action']), list(res['top_actions']))
