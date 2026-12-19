from __future__ import annotations
import importlib
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING, Any, Callable
from src.battle.battle_state import canonical_card_id
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine
    from src.battle.battle_state import PendingChoice, PlayerZoneState
    from src.battle.effect_dsl import CardEffectSpec
    from src.engine.models import CardDef, CardInstance, ElementStack
TriggerHandler = Callable[..., bool]
ChoiceHandler = Callable[..., bool]
StaticHook = Callable[..., Any]
ReplacementHook = Callable[..., bool]
SpecOverrideFn = Callable[['CardDef', 'CardEffectSpec'], 'CardEffectSpec']
_TRIGGER_HANDLERS: dict[tuple[str, str], TriggerHandler] = {}
_CHOICE_HANDLERS: dict[str, ChoiceHandler] = {}
_STATIC_HOOKS: dict[tuple[str, str], list[StaticHook]] = {}
_REPLACEMENT_HOOKS: dict[tuple[str, str], list[ReplacementHook]] = {}
_SPEC_OVERRIDES: dict[str, list[SpecOverrideFn]] = {}
_CARD_REGISTRY_META: dict[str, dict[str, Any]] = {}
_LOADED_MODULES: bool = False
WORKSTREAM_MODULE_NAMES: tuple[str, ...] = ('src.battle.cards.w01_non_creature_elements', 'src.battle.cards.w02_twinpact_and_hyper', 'src.battle.cards.w03_pure_spells', 'src.battle.cards.w04_ddd_and_chokon', 'src.battle.cards.w05_evo_neo_gneo', 'src.battle.cards.w06_creatures_multicolor', 'src.battle.cards.w07_creatures_light_water', 'src.battle.cards.w08_creatures_darkness', 'src.battle.cards.w09_creatures_fire', 'src.battle.cards.w10_creatures_nature_zero')

def _norm_ids(card_id: str) -> tuple[str, ...]:
    cid = str(card_id)
    canon = canonical_card_id(cid)
    return (cid,) if cid == canon else (cid, canon)

def ensure_card_handlers_loaded() -> None:
    global _LOADED_MODULES
    if _LOADED_MODULES:
        return
    _LOADED_MODULES = True
    for mod_name in WORKSTREAM_MODULE_NAMES:
        try:
            importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name == mod_name:
                continue
            raise

def register_card_meta(card_id: str, workstream: str, summary: str='') -> None:
    for key in _norm_ids(card_id):
        _CARD_REGISTRY_META[key] = {'card_id': card_id, 'workstream': workstream, 'summary': summary}

def register_trigger_handler(card_id: str, trigger_type: str, fn: TriggerHandler, *, workstream: str='') -> TriggerHandler:
    for key in _norm_ids(card_id):
        _TRIGGER_HANDLERS[key, trigger_type] = fn
    if workstream:
        register_card_meta(card_id, workstream)
    return fn

def register_choice_handler(effect_id: str, fn: ChoiceHandler) -> ChoiceHandler:
    _CHOICE_HANDLERS[effect_id] = fn
    return fn

def register_static_hook(card_id: str, hook_kind: str, fn: StaticHook, *, workstream: str='') -> StaticHook:
    for key in _norm_ids(card_id):
        hooks = _STATIC_HOOKS.setdefault((key, hook_kind), [])
        if fn not in hooks:
            hooks.append(fn)
    if workstream:
        register_card_meta(card_id, workstream)
    return fn

def register_replacement_hook(card_id: str, event_kind: str, fn: ReplacementHook, *, workstream: str='') -> ReplacementHook:
    for key in _norm_ids(card_id):
        hooks = _REPLACEMENT_HOOKS.setdefault((key, event_kind), [])
        if fn not in hooks:
            hooks.append(fn)
    if workstream:
        register_card_meta(card_id, workstream)
    return fn

def register_spec_override(card_id: str, patch_fn: SpecOverrideFn, *, workstream: str='') -> SpecOverrideFn:
    for key in _norm_ids(card_id):
        fns = _SPEC_OVERRIDES.setdefault(key, [])
        if patch_fn not in fns:
            fns.append(patch_fn)
    if workstream:
        register_card_meta(card_id, workstream)
    return patch_fn

def patch_spec(spec: 'CardEffectSpec', **changes: Any) -> 'CardEffectSpec':
    return dc_replace(spec, **changes)

def apply_spec_overrides(card_def: 'CardDef', spec: 'CardEffectSpec') -> 'CardEffectSpec':
    ensure_card_handlers_loaded()
    seen: set[int] = set()
    cur = spec
    for key in _norm_ids(card_def.card_id):
        for fn in _SPEC_OVERRIDES.get(key, ()):
            if id(fn) in seen:
                continue
            seen.add(id(fn))
            cur = fn(card_def, cur)
    return cur

def get_trigger_handler(card_id: str, trigger_type: str) -> TriggerHandler | None:
    ensure_card_handlers_loaded()
    for key in _norm_ids(card_id):
        fn = _TRIGGER_HANDLERS.get((key, trigger_type))
        if fn is not None:
            return fn
    return None

def dispatch_trigger_handler(engine: 'BattleEngine', player_id: int, card_def: 'CardDef', trigger_type: str, source_stack: 'ElementStack | None', source_card: 'CardInstance | None', ctx: dict[str, Any] | None=None) -> bool:
    fn = get_trigger_handler(card_def.card_id, trigger_type)
    if fn is None:
        return False
    owner = engine.state.players[player_id]
    ctx_dict = dict(ctx) if ctx else {}
    ctx_dict.setdefault('trigger', trigger_type)
    return bool(fn(engine, owner, source_card, source_stack, ctx_dict))

def dispatch_choice_handler(engine: 'BattleEngine', me: 'PlayerZoneState', opp: 'PlayerZoneState', pc: 'PendingChoice', act: dict[str, Any]) -> bool:
    ensure_card_handlers_loaded()
    fn = _CHOICE_HANDLERS.get(pc.effect_id)
    if fn is None:
        return False
    fn(engine, me, opp, pc, act)
    return True

def get_static_hooks(card_id: str, hook_kind: str) -> list[StaticHook]:
    ensure_card_handlers_loaded()
    out: list[StaticHook] = []
    seen: set[int] = set()
    for key in _norm_ids(card_id):
        for fn in _STATIC_HOOKS.get((key, hook_kind), ()):
            if id(fn) not in seen:
                seen.add(id(fn))
                out.append(fn)
    return out

def get_replacement_hooks(card_id: str, event_kind: str) -> list[ReplacementHook]:
    ensure_card_handlers_loaded()
    out: list[ReplacementHook] = []
    seen: set[int] = set()
    for key in _norm_ids(card_id):
        for fn in _REPLACEMENT_HOOKS.get((key, event_kind), ()):
            if id(fn) not in seen:
                seen.add(id(fn))
                out.append(fn)
    return out

def registered_card_ids() -> set[str]:
    ensure_card_handlers_loaded()
    ids: set[str] = set(_CARD_REGISTRY_META.keys())
    for cid, _ in _TRIGGER_HANDLERS.keys():
        ids.add(cid)
    for cid, _ in _STATIC_HOOKS.keys():
        ids.add(cid)
    for cid, _ in _REPLACEMENT_HOOKS.keys():
        ids.add(cid)
    ids.update(_SPEC_OVERRIDES.keys())
    return ids

def has_registered_handler(card_id: str) -> bool:
    ensure_card_handlers_loaded()
    all_ids = registered_card_ids()
    return any((k in all_ids for k in _norm_ids(card_id)))

def mark_once_per_turn(engine: 'BattleEngine', stack: 'ElementStack | None', player_id: int, key: str) -> bool:
    gturn = engine.state.global_turn
    if stack is not None:
        if stack.used_once_per_turn.get(key) == gturn:
            return False
        stack.used_once_per_turn[key] = gturn
        return True
    p = engine.state.players[player_id]
    p_map = getattr(p, 'used_once_per_turn', None)
    if p_map is None:
        p_map = {}
        setattr(p, 'used_once_per_turn', p_map)
    if p_map.get(key) == gturn:
        return False
    p_map[key] = gturn
    return True
