from __future__ import annotations
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
import numpy as np
CARD_FEAT_DIM = 48
_CIV_INDEX: dict[str, int] = {'L': 0, 'LIGHT': 0, '光': 0, 'W': 1, 'WATER': 1, '水': 1, 'D': 2, 'DARKNESS': 2, '闇': 2, 'F': 3, 'FIRE': 3, '火': 3, 'N': 4, 'NATURE': 4, '自然': 4}
FEATURE_NAMES: tuple[str, ...] = ('civ_light', 'civ_water', 'civ_darkness', 'civ_fire', 'civ_nature', 'civ_multicolor', 'cost_norm', 'power_norm', 'breakers_norm', 'is_twinpact', 'type_creature', 'type_neo_gneo', 'type_evolution', 'type_spell', 'type_tamaseed', 'type_other', 'kw_blocker', 'kw_speed_attacker', 'kw_mach_fighter', 'kw_slayer', 'kw_shield_trigger', 'kw_guard_strike', 'kw_just_diver', 'kw_neo_gneo', 'kw_hyper_mode', 'kw_ddd', 'kw_cant_attack_players', 'civ_colorless', 'eff_draw', 'eff_mana_boost', 'eff_mill', 'eff_add_shield', 'eff_discard_opp', 'eff_look_top_add_hand', 'eff_recover_grave', 'eff_recover_mana', 'eff_destroy_opp', 'eff_bounce_opp', 'eff_send_mana', 'eff_shieldize_opp', 'eff_power_minus', 'eff_tap_opp', 'eff_untap_self', 'eff_cost_reduce', 'eff_play_free', 'eff_grant_sa', 'eff_exwin', 'eff_evolution_synergy')
assert len(FEATURE_NAMES) == CARD_FEAT_DIM
_RE_SHIELD_TRIGGER = re.compile('[SＳ][・･]?トリガー|シールド[・･]?トリガー')
_RE_GUARD_STRIKE = re.compile('[GＧ][・･]?ストライク')
_RE_HYPER_MODE = re.compile('ハイパー化|ハイパーモード|ハイパーエナジー|Zラッシュ')
_RE_DDD = re.compile('[DＤ][・･][DＤ][・･][DＤ]|DDD')
_RE_CANT_ATTACK_CLAUSE = re.compile('プレイヤーを攻撃できない|攻撃できない')
_RE_OPP_ATTACK_LOCK_CTX = re.compile('相手|選んだクリーチャー|そのクリーチャー|次の相手のターン|[GＧ][・･]?ストライク')
_RE_DRAW = re.compile('カードを[0-9０-９一二三四五六七八九十]+枚引|カードを引く|ドロー|枚引いてもよい|枚引く')
_RE_MANA_BOOST = re.compile('山札の上から[^\\n。]*マナゾーンに置|マナゾーンに置く')
_RE_MILL = re.compile('山札の上から[^\\n。]*墓地に置')
_RE_ADD_SHIELD = re.compile('自分の[^\\n。]*シールドゾーンに置|新しいシールドとして|シールドを追加|山札の上から[^\\n。]*シールド')
_RE_DISCARD_OPP = re.compile('相手[^\\n。]*手札[^\\n。]*捨て|相手は自身の手札')
_RE_LOOK_TOP_ADD_HAND = re.compile('山札の上から[^\\n。]*(?:見て|表向きにし)[^\\n。]*手札に加え|山札を見て[^\\n。]*手札に加え')
_RE_RECOVER_GRAVE = re.compile('墓地から[^\\n。]*(?:手札に戻|手札に加え|バトルゾーンに出|出してもよい|出す|召喚)')
_RE_RECOVER_MANA = re.compile('マナゾーンから[^\\n。]*(?:手札に戻|手札に加え|バトルゾーンに出|出してもよい|出す|召喚)')
_RE_DESTROY_OPP = re.compile('相手[^\\n。]*破壊する|バトルゾーンにあるクリーチャーを[^\\n。]*破壊する')
_RE_BOUNCE_OPP = re.compile('相手[^\\n。]*(?:手札に戻|山札の下に置|山札の上に置)|持ち主の手札に戻')
_RE_SEND_MANA = re.compile('相手[^\\n。]*マナゾーンに置|持ち主のマナゾーンに置')
_RE_SHIELDIZE_OPP = re.compile('相手[^\\n。]*(?:シールド化|シールドゾーンに置)|持ち主のシールドゾーンに置')
_RE_POWER_MINUS = re.compile('パワーを[ー－-][0-9０-９]+|パワーを[0０]にする|パワーをマイナス')
_RE_TAP_OPP = re.compile('相手[^\\n。]*タップする|次の相手のターンのはじめにアンタップしない|フリーズ')
_RE_UNTAP_SELF = re.compile('このクリーチャーをアンタップ|自分の[^\\n。]*アンタップ')
_RE_COST_REDUCE = re.compile('コストを[^\\n。]*少なく|コストを[0-9０-９]+下げ|召喚コストを')
_RE_PLAY_FREE = re.compile('コストを支払わずに|バトルゾーンに出す|出してもよい|唱えてもよい')
_RE_GRANT_SA = re.compile('「?スピードアタッカー」?を与え')
_RE_EXWIN = re.compile('ゲームに勝つ|エクストラウィン')
_RE_EVO_SYNERGY = re.compile('進化|NEO|下に置|超魂|カードが下に')
_RE_BREAKER_5 = re.compile('ワールド[・･]?ブレイカー|マスター[・･]?G[・･]?ブレイカー|クルー[・･]?ブレイカー')
_RE_BREAKER_4 = re.compile('[QＱ][・･]?ブレイカー|クアトロ[・･]?ブレイカー')
_RE_BREAKER_3 = re.compile('[TＴ][・･]?ブレイカー|トリプル[・･]?ブレイカー')
_RE_BREAKER_2 = re.compile('[WＷ][・･]?ブレイカー|ダブル[・･]?ブレイカー|パワード[・･]?ブレイカー')

def _has_self_cant_attack(text: str) -> bool:
    if not text or not _RE_CANT_ATTACK_CLAUSE.search(text):
        return False
    for raw_line in text.splitlines():
        for clause in raw_line.split('。'):
            c = clause.strip()
            if not c or not _RE_CANT_ATTACK_CLAUSE.search(c):
                continue
            if _RE_OPP_ATTACK_LOCK_CTX.search(c):
                continue
            return True
    return False

def _combined_text(card_dict: dict[str, Any]) -> str:
    parts: list[str] = []
    main_text = card_dict.get('text')
    if isinstance(main_text, str) and main_text:
        parts.append(main_text)
    spell_text = card_dict.get('spell_side_text')
    if isinstance(spell_text, str) and spell_text and (spell_text not in parts):
        parts.append(spell_text)
    hyper_text = card_dict.get('hyper_text')
    if isinstance(hyper_text, str) and hyper_text and (hyper_text not in parts):
        parts.append(hyper_text)
    sides = card_dict.get('sides')
    if isinstance(sides, list):
        for side in sides:
            if isinstance(side, dict):
                stext = side.get('text')
                if isinstance(stext, str) and stext and (stext not in parts):
                    parts.append(stext)
    return '\n'.join(parts)

def _infer_breakers(card_dict: dict[str, Any], text: str, card_type_upper: str, power: int) -> int:
    explicit = card_dict.get('breakers')
    if isinstance(explicit, (int, float)):
        return max(0, int(explicit))
    if _RE_BREAKER_5.search(text):
        return 5
    if _RE_BREAKER_4.search(text):
        return 4
    if _RE_BREAKER_3.search(text):
        return 3
    if _RE_BREAKER_2.search(text):
        if 'パワード' in text and power > 0:
            return min(5, max(1, power // 6000 + 1))
        return 2
    if card_type_upper == 'CREATURE':
        return 1
    return 0

def encode_card_dict(card_dict: dict[str, Any]) -> np.ndarray:
    vec = np.zeros(CARD_FEAT_DIM, dtype=np.float32)
    text = _combined_text(card_dict)
    card_type_raw = str(card_dict.get('card_type') or '').upper()
    card_type_ja = str(card_dict.get('card_type_ja') or '')
    raw_civs = card_dict.get('civs') or card_dict.get('civilizations') or []
    active_civ_indices: set[int] = set()
    is_explicit_colorless = False
    for cv in raw_civs:
        key = str(cv).strip().upper()
        if key in ('C', 'ZERO', 'COLORLESS', 'ゼロ', '無色'):
            is_explicit_colorless = True
        elif key in _CIV_INDEX:
            active_civ_indices.add(_CIV_INDEX[key])
        elif str(cv).strip() in _CIV_INDEX:
            active_civ_indices.add(_CIV_INDEX[str(cv).strip()])
    for idx in active_civ_indices:
        vec[idx] = 1.0
    is_multicolor = len(active_civ_indices) >= 2
    is_colorless = (is_explicit_colorless or len(active_civ_indices) == 0) and (not active_civ_indices)
    vec[5] = 1.0 if is_multicolor else 0.0
    raw_cost = card_dict.get('cost')
    cost = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0
    vec[6] = float(np.clip(cost / 15.0, 0.0, 1.0))
    raw_power = card_dict.get('power')
    power_int = int(raw_power) if isinstance(raw_power, (int, float)) else 0
    vec[7] = float(np.clip(power_int / 20000.0, 0.0, 1.0))
    breakers = _infer_breakers(card_dict, text, card_type_raw, power_int)
    vec[8] = float(np.clip(breakers / 5.0, 0.0, 1.0))
    sides = card_dict.get('sides')
    is_twinpact = bool(card_dict.get('is_twinpact', False)) or card_dict.get('spell_side_cost') is not None
    vec[9] = 1.0 if is_twinpact else 0.0
    is_neo_gneo = bool(card_dict.get('is_neo', False)) or bool(card_dict.get('is_g_neo', False)) or bool(card_dict.get('is_s_neo_grave', False)) or ('NEO' in card_type_ja.upper())
    is_evolution = '進化' in card_type_ja or bool(card_dict.get('evo_civs')) or 'EVOLUTION' in card_type_raw
    if card_type_raw == 'SPELL' or (not card_type_raw and '呪文' in card_type_ja):
        vec[13] = 1.0
    elif card_type_raw == 'TAMASEED' or 'タマシード' in card_type_ja:
        vec[14] = 1.0
    elif card_type_raw == 'CREATURE' or 'クリーチャー' in card_type_ja:
        if is_neo_gneo:
            vec[11] = 1.0
        elif is_evolution:
            vec[12] = 1.0
        else:
            vec[10] = 1.0
    else:
        vec[15] = 1.0
    has_hyper = bool(_RE_HYPER_MODE.search(text) or card_dict.get('hyper_text') or card_dict.get('hyper_power') is not None or (not is_twinpact and isinstance(sides, list) and (len(sides) >= 2)))
    vec[16] = 1.0 if card_dict.get('is_blocker') or 'ブロッカー' in text else 0.0
    vec[17] = 1.0 if card_dict.get('has_sa') or 'スピードアタッカー' in text else 0.0
    vec[18] = 1.0 if card_dict.get('has_mf') or 'マッハファイター' in text else 0.0
    vec[19] = 1.0 if 'スレイヤー' in text else 0.0
    vec[20] = 1.0 if _RE_SHIELD_TRIGGER.search(text) else 0.0
    vec[21] = 1.0 if _RE_GUARD_STRIKE.search(text) else 0.0
    vec[22] = 1.0 if 'ジャストダイバー' in text else 0.0
    vec[23] = 1.0 if is_neo_gneo or 'NEO進化' in text or 'G-NEO進化' in text else 0.0
    vec[24] = 1.0 if has_hyper else 0.0
    vec[25] = 1.0 if card_dict.get('ddd_cost') is not None or _RE_DDD.search(text) else 0.0
    vec[26] = 1.0 if _has_self_cant_attack(text) else 0.0
    vec[27] = 1.0 if is_colorless else 0.0
    vec[28] = 1.0 if _RE_DRAW.search(text) else 0.0
    vec[29] = 1.0 if card_dict.get('is_boost_card') or _RE_MANA_BOOST.search(text) else 0.0
    vec[30] = 1.0 if _RE_MILL.search(text) else 0.0
    vec[31] = 1.0 if _RE_ADD_SHIELD.search(text) else 0.0
    vec[32] = 1.0 if _RE_DISCARD_OPP.search(text) else 0.0
    vec[33] = 1.0 if _RE_LOOK_TOP_ADD_HAND.search(text) else 0.0
    vec[34] = 1.0 if _RE_RECOVER_GRAVE.search(text) else 0.0
    vec[35] = 1.0 if _RE_RECOVER_MANA.search(text) else 0.0
    vec[36] = 1.0 if _RE_DESTROY_OPP.search(text) else 0.0
    vec[37] = 1.0 if _RE_BOUNCE_OPP.search(text) else 0.0
    vec[38] = 1.0 if _RE_SEND_MANA.search(text) else 0.0
    vec[39] = 1.0 if _RE_SHIELDIZE_OPP.search(text) else 0.0
    vec[40] = 1.0 if _RE_POWER_MINUS.search(text) else 0.0
    vec[41] = 1.0 if _RE_TAP_OPP.search(text) else 0.0
    vec[42] = 1.0 if _RE_UNTAP_SELF.search(text) else 0.0
    vec[43] = 1.0 if _RE_COST_REDUCE.search(text) else 0.0
    vec[44] = 1.0 if _RE_PLAY_FREE.search(text) else 0.0
    vec[45] = 1.0 if _RE_GRANT_SA.search(text) else 0.0
    vec[46] = 1.0 if _RE_EXWIN.search(text) else 0.0
    vec[47] = 1.0 if _RE_EVO_SYNERGY.search(text) else 0.0
    return vec

def encode_card_def(card_def: Any) -> np.ndarray:
    from src.engine.models import CIV_ORDER
    civ_labels = ('L', 'W', 'D', 'F', 'N')
    civs = [lbl for lbl, bit in zip(civ_labels, CIV_ORDER, strict=True) if int(card_def.civs) & int(bit)]
    card_dict: dict[str, Any] = {'card_id': card_def.card_id, 'name': card_def.name, 'card_type': card_def.card_type.value if hasattr(card_def.card_type, 'value') else str(card_def.card_type), 'civs': civs, 'cost': card_def.cost, 'power': card_def.power, 'breakers': card_def.breakers, 'is_neo': bool(getattr(card_def, 'is_neo', False)), 'is_g_neo': bool(getattr(card_def, 'is_g_neo', False)), 'is_s_neo_grave': bool(getattr(card_def, 'is_s_neo_grave', False)), 'has_sa': bool(getattr(card_def, 'has_sa', False)), 'has_mf': bool(getattr(card_def, 'has_mf', False)), 'is_blocker': bool(getattr(card_def, 'is_blocker', False)), 'evo_civs': getattr(card_def, 'evo_civs', None), 'ddd_cost': getattr(card_def, 'ddd_cost', None), 'is_boost_card': bool(getattr(card_def, 'is_boost_card', False)), 'is_twinpact': getattr(card_def, 'spell_side_cost', None) is not None, 'spell_side_cost': getattr(card_def, 'spell_side_cost', None), 'spell_side_text': getattr(card_def, 'spell_side_text', ''), 'hyper_power': getattr(card_def, 'hyper_power', None), 'hyper_text': getattr(card_def, 'hyper_text', ''), 'text': getattr(card_def, 'text', '') or ''}
    return encode_card_dict(card_dict)

class CardFeatureTable:

    def __init__(self, card_ids: list[str], features: np.ndarray, name_to_id: dict[str, str] | None=None) -> None:
        if features.ndim != 2 or features.shape[1] != CARD_FEAT_DIM:
            raise ValueError(f'Expected features shape (N, {CARD_FEAT_DIM}), got {features.shape}')
        if len(card_ids) != features.shape[0]:
            raise ValueError(f'card_ids length ({len(card_ids)}) != features rows ({features.shape[0]})')
        self.card_ids: list[str] = list(card_ids)
        self._matrix: np.ndarray = np.ascontiguousarray(features, dtype=np.float32)
        self._id_to_row: dict[str, int] = {cid: i for i, cid in enumerate(self.card_ids)}
        self._name_to_id: dict[str, str] = dict(name_to_id or {})
        self._zero: np.ndarray = np.zeros(CARD_FEAT_DIM, dtype=np.float32)

    @property
    def matrix(self) -> np.ndarray:
        return self._matrix

    def __len__(self) -> int:
        return len(self.card_ids)

    def __contains__(self, card_id: str) -> bool:
        return card_id in self._id_to_row

    def get(self, card_id: str) -> np.ndarray:
        row = self._id_to_row.get(card_id)
        if row is None:
            return self._zero.copy()
        return self._matrix[row]

    def get_by_name(self, name: str) -> np.ndarray:
        cid = self._name_to_id.get(name)
        if cid is None:
            return self._zero.copy()
        return self.get(cid)

    def get_for_card_def(self, card_def: Any) -> np.ndarray:
        row = self._id_to_row.get(card_def.card_id)
        if row is not None:
            return self._matrix[row]
        cid = self._name_to_id.get(card_def.name)
        if cid is not None:
            return self._matrix[self._id_to_row[cid]]
        return encode_card_def(card_def)

    @classmethod
    def from_card_dicts(cls, cards: list[dict[str, Any]]) -> CardFeatureTable:
        card_ids: list[str] = []
        rows: list[np.ndarray] = []
        name_to_id: dict[str, str] = {}
        for idx, card in enumerate(cards):
            cid = str(card.get('card_id') or card.get('official_id') or f'card_{idx}')
            card_ids.append(cid)
            rows.append(encode_card_dict(card))
            name = card.get('name')
            if isinstance(name, str) and name:
                name_to_id.setdefault(name, cid)
        if rows:
            mat = np.stack(rows, axis=0).astype(np.float32, copy=False)
        else:
            mat = np.zeros((0, CARD_FEAT_DIM), dtype=np.float32)
        return cls(card_ids=card_ids, features=mat, name_to_id=name_to_id)

    @classmethod
    def from_2block_json(cls, path: str | Path=Path('data/cards_2block.json')) -> CardFeatureTable:
        p = Path(path)
        with p.open('r', encoding='utf-8') as f:
            payload = json.load(f)
        if isinstance(payload, dict):
            cards = payload.get('cards', [])
        elif isinstance(payload, list):
            cards = payload
        else:
            raise TypeError(f'Unsupported card JSON format in {p}')
        return cls.from_card_dicts(cards)

    @classmethod
    def from_cards_json(cls, path: str | Path=Path('data/cards.json')) -> CardFeatureTable:
        return cls.from_2block_json(path)

@lru_cache(maxsize=2)
def get_default_card_feature_table(cards_2block_path: str | None=None) -> CardFeatureTable:
    project_root = Path(__file__).resolve().parents[2]
    p2b = Path(cards_2block_path) if cards_2block_path else project_root / 'data' / 'cards_2block.json'
    if p2b.is_file():
        return CardFeatureTable.from_2block_json(p2b)
    pleg = project_root / 'data' / 'cards.json'
    if pleg.is_file():
        return CardFeatureTable.from_cards_json(pleg)
    return CardFeatureTable(card_ids=[], features=np.zeros((0, CARD_FEAT_DIM), dtype=np.float32))
