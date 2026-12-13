from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from src.engine.engine import SolitaireEngine
    from src.engine.models import CardInstance, ElementStack, PendingChoice
OnPlayHook = Callable[['SolitaireEngine', 'CardInstance', 'ElementStack | None', bool], None]
OnAttackHook = Callable[['SolitaireEngine', 'ElementStack'], None]
OnAttackEndHook = Callable[['SolitaireEngine', 'ElementStack'], None]
OnTurnEndHook = Callable[['SolitaireEngine', 'ElementStack'], None]
ChoiceCallback = Callable[['SolitaireEngine', 'PendingChoice', int | None], None]
CostAdjustHook = Callable[['SolitaireEngine', 'CardInstance', 'ElementStack | None', bool], int]

@dataclass
class CardHooks:
    on_play: OnPlayHook | None = None
    on_attack: OnAttackHook | None = None
    on_attack_end: OnAttackEndHook | None = None
    on_turn_end: OnTurnEndHook | None = None
    adjust_cost: CostAdjustHook | None = None

class CardEffectRegistry:

    def __init__(self) -> None:
        self._card_hooks: dict[str, CardHooks] = {}
        self._choice_callbacks: dict[str, ChoiceCallback] = {}

    def register_card(self, card_id: str, *, on_play: OnPlayHook | None=None, on_attack: OnAttackHook | None=None, on_attack_end: OnAttackEndHook | None=None, on_turn_end: OnTurnEndHook | None=None, adjust_cost: CostAdjustHook | None=None) -> None:
        self._card_hooks[card_id] = CardHooks(on_play=on_play, on_attack=on_attack, on_attack_end=on_attack_end, on_turn_end=on_turn_end, adjust_cost=adjust_cost)

    def register_choice(self, callback_key: str, fn: ChoiceCallback) -> None:
        self._choice_callbacks[callback_key] = fn

    def get_hooks(self, card_id: str) -> CardHooks | None:
        return self._card_hooks.get(card_id)

    def get_choice_callback(self, callback_key: str) -> ChoiceCallback | None:
        return self._choice_callbacks.get(callback_key)

def build_default_registry() -> CardEffectRegistry:
    registry = CardEffectRegistry()
    from src.engine.cards_deari_ddd import register_deari_ddd_cards
    from src.engine.cards_golgy import register_golgy_cards
    from src.engine.cards_golphan import register_golphan_cards
    register_deari_ddd_cards(registry)
    register_golgy_cards(registry)
    register_golphan_cards(registry)
    return registry
