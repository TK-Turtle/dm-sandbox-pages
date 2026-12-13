from __future__ import annotations
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WEIGHTS_DIR = PROJECT_ROOT / 'config' / 'ai_weights'

@dataclass
class AIWeights:
    preset_id: str = 'custom'
    name: str = 'カスタム重み'
    description: str = ''
    w_mana_charge: float = 1.8
    w_keep_key_card: float = 2.0
    w_mono_color_mana: float = 1.6
    w_play_creature: float = 2.5
    w_evolve_stack: float = 2.5
    w_aggression: float = 2.2
    w_lethal_bonus: float = 10.0
    w_block_defense: float = 2.5
    w_rl_policy_blend: float = 0.0
    temperature: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AIWeights:
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)

def load_weight_preset(preset_id: str, weights_dir: Path=DEFAULT_WEIGHTS_DIR) -> AIWeights:
    path = weights_dir / f'{preset_id}.json'
    if not path.exists():
        raise FileNotFoundError(f'Weight preset not found: {path}')
    with path.open('r', encoding='utf-8') as f:
        return AIWeights.from_dict(json.load(f))

def list_weight_presets(weights_dir: Path=DEFAULT_WEIGHTS_DIR) -> list[dict[str, Any]]:
    if not weights_dir.exists():
        return []
    presets: list[dict[str, Any]] = []
    for path in sorted(weights_dir.glob('*.json')):
        with path.open('r', encoding='utf-8') as f:
            presets.append(json.load(f))
    return presets
