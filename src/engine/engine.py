from __future__ import annotations
from pathlib import Path
from typing import Any
from src.engine.card_registry import CardEffectRegistry, build_default_registry
from src.engine.cost_solver import MAX_MANA_PROFILES, can_pay_cost, get_valid_next_taps, get_valid_next_untaps, should_auto_skip_mana_pay, should_auto_skip_mana_untap
from src.engine.models import CardInstance, CardType, ChoiceType, Civ, ElementStack, IllegalStateError, ManaPayContext, ManaUntapContext, PendingChoice, Phase, civ_count
from src.engine.state import DEFAULT_CARDS_PATH, DEFAULT_DECKS_PATH, MAX_ACTIONS_PER_TURN, MAX_BZ_SLOTS, MAX_HAND_SLOTS, AttackContext, GameState, PendingEvent
ACTION_MANA_CHARGE_START = 0
ACTION_PLAY_HAND_START = ACTION_MANA_CHARGE_START + MAX_HAND_SLOTS
ACTION_PLAY_MANA_START = ACTION_PLAY_HAND_START + MAX_HAND_SLOTS
ACTION_ATTACK_START = ACTION_PLAY_MANA_START + 8
ACTION_TRIGGER_START = ACTION_ATTACK_START + MAX_BZ_SLOTS
ACTION_CHOICE_START = ACTION_TRIGGER_START + MAX_HAND_SLOTS
ACTION_PASS = ACTION_CHOICE_START + 17
NUM_ACTIONS = ACTION_PASS + 1

class SolitaireEngine:

    def __init__(self, deck_id: str='deari_ddd_v1', seed: int=0, *, cards_path: Path=DEFAULT_CARDS_PATH, decks_path: Path=DEFAULT_DECKS_PATH, registry: CardEffectRegistry | None=None) -> None:
        self.deck_id = deck_id
        self.cards_path = cards_path
        self.decks_path = decks_path
        self.registry = registry or build_default_registry()
        self.state = GameState.create(deck_id=deck_id, seed=seed, cards_path=cards_path, decks_path=decks_path)

    def reset(self, seed: int=0, deck_id: str | None=None) -> GameState:
        if deck_id is not None:
            self.deck_id = deck_id
        self.state = GameState.create(deck_id=self.deck_id, seed=seed, cards_path=self.cards_path, decks_path=self.decks_path)
        return self.state

    def compute_cost_and_civs(self, card: CardInstance, *, evolve_target: ElementStack | None=None, is_ddd: bool=False) -> tuple[int, Civ]:
        cd = card.card_def
        if is_ddd and cd.ddd_cost is not None:
            base_cost = cd.ddd_cost
            req_civs = cd.ddd_civs
            min_cost = 1
        else:
            base_cost = cd.cost
            req_civs = cd.civs
            min_cost = 1
        cost = base_cost
        if not is_ddd:
            if cd.card_type == CardType.TAMASEED:
                cost = max(min_cost, cost - self.state.drache_tamaseed_discount())
            if cd.is_neo_creature():
                cost = max(min_cost, cost - self.state.neo_cost_reduction())
        hooks = self.registry.get_hooks(cd.card_id)
        if hooks and hooks.adjust_cost is not None:
            cost = hooks.adjust_cost(self, card, evolve_target, is_ddd)
            if cd.card_id == 'akane_asagi_kohaku' and cost == 2 and (not is_ddd):
                req_civs = Civ.NONE
        if req_civs != Civ.NONE:
            cost = max(cost, civ_count(req_civs))
        return (cost, req_civs)

    def get_valid_evo_targets(self, card: CardInstance) -> list[ElementStack]:
        if not card.card_def.is_neo_creature():
            return []
        return [s for s in self.state.battle_zone if s.can_be_evolved_on(card.card_def)]

    def can_play_hand_card(self, card: CardInstance) -> bool:
        cd = card.card_def
        if cd.is_dream and self.state.has_dream_on_board(cd.card_id):
            return False
        can_play_base = False
        if cd.card_type == CardType.SPELL or len(self.state.battle_zone) < MAX_BZ_SLOTS:
            cost, civs = self.compute_cost_and_civs(card, evolve_target=None, is_ddd=False)
            if can_pay_cost(self.state.mana_zone, self.state.mana_table, cost, civs):
                can_play_base = True
        if can_play_base:
            return True
        for target in self.get_valid_evo_targets(card):
            cost, civs = self.compute_cost_and_civs(card, evolve_target=target, is_ddd=False)
            if can_pay_cost(self.state.mana_zone, self.state.mana_table, cost, civs):
                return True
        return False

    def get_playable_mana_tamaseeds(self) -> list[CardInstance]:
        if not self.state.has_drache_der_zen():
            return []
        if self.state.drache_mana_tamaseed_used_turn == self.state.turn:
            return []
        if len(self.state.battle_zone) >= MAX_BZ_SLOTS:
            return []
        result: list[CardInstance] = []
        for card in self.state.mana_zone:
            if card.card_def.card_type != CardType.TAMASEED:
                continue
            remaining_mana = [c for c in self.state.mana_zone if c.uid != card.uid]
            cost, civs = self.compute_cost_and_civs(card, evolve_target=None, is_ddd=False)
            if can_pay_cost(remaining_mana, self.state.mana_table, cost, civs):
                result.append(card)
            if len(result) >= 8:
                break
        return result

    def can_declare_ddd(self, card: CardInstance) -> bool:
        ctx = self.state.attack_ctx
        if ctx is None or not card.card_def.has_ddd():
            return False
        if card.uid in ctx.declared_ddd_uids:
            return False
        return ctx.start_mana_civs & card.card_def.ddd_civs == card.card_def.ddd_civs

    def action_masks(self) -> list[bool]:
        mask = [False] * NUM_ACTIONS
        st = self.state
        if st.done or st.phase == Phase.GAME_OVER:
            mask[ACTION_PASS] = True
            return mask
        if st.phase == Phase.MANA_CHARGE:
            for i in range(min(len(st.hand), MAX_HAND_SLOTS)):
                mask[ACTION_MANA_CHARGE_START + i] = True
            mask[ACTION_PASS] = True
        elif st.phase == Phase.MAIN:
            for i, card in enumerate(st.hand[:MAX_HAND_SLOTS]):
                if self.can_play_hand_card(card):
                    mask[ACTION_PLAY_HAND_START + i] = True
            playable_mana = self.get_playable_mana_tamaseeds()
            for m in range(min(len(playable_mana), 8)):
                mask[ACTION_PLAY_MANA_START + m] = True
            mask[ACTION_PASS] = True
        elif st.phase == Phase.MANA_PAY:
            ctx = st.mana_pay_ctx
            if ctx is None:
                raise IllegalStateError('MANA_PAY phase without mana_pay_ctx')
            valid_profiles = get_valid_next_taps(st.mana_zone, st.mana_table, ctx.tapped_civ_masks, ctx.remaining_cost, ctx.required_civs)
            for p_idx in valid_profiles:
                if p_idx < MAX_MANA_PROFILES:
                    mask[ACTION_CHOICE_START + p_idx] = True
        elif st.phase == Phase.MANA_UNTAP:
            ctx = st.mana_untap_ctx
            if ctx is None:
                raise IllegalStateError('MANA_UNTAP phase without mana_untap_ctx')
            valid_profiles = get_valid_next_untaps(st.mana_zone, st.mana_table, ctx.remaining_untap)
            for p_idx in valid_profiles:
                if p_idx < MAX_MANA_PROFILES:
                    mask[ACTION_CHOICE_START + p_idx] = True
        elif st.phase == Phase.ATTACK_DECLARE:
            for j, stack in enumerate(st.battle_zone[:MAX_BZ_SLOTS]):
                if stack.can_attack(st.turn):
                    mask[ACTION_ATTACK_START + j] = True
            mask[ACTION_PASS] = True
        elif st.phase == Phase.DDD_DECLARE:
            for i, card in enumerate(st.hand[:MAX_HAND_SLOTS]):
                if self.can_declare_ddd(card):
                    mask[ACTION_TRIGGER_START + i] = True
            mask[ACTION_PASS] = True
        elif st.phase == Phase.HAND_TRIGGER_DECLARE:
            for i, card in enumerate(st.hand[:MAX_HAND_SLOTS]):
                if card.uid in st.hand_trigger_candidates and card.uid not in st.declared_hand_trigger_uids:
                    mask[ACTION_TRIGGER_START + i] = True
            mask[ACTION_PASS] = True
        elif st.phase == Phase.RESOLVE_CHOICE:
            pc = st.pending_choice
            if pc is None:
                raise IllegalStateError('RESOLVE_CHOICE phase without pending_choice')
            for k in range(min(len(pc.candidates), 17)):
                mask[ACTION_CHOICE_START + k] = True
            if pc.min_select == 0:
                mask[ACTION_PASS] = True
        if not any(mask):
            raise IllegalStateError(f'Action-mask deadlock at turn={st.turn}, phase={st.phase}')
        return mask

    def step(self, action_id: int) -> GameState:
        st = self.state
        if st.done or st.phase == Phase.GAME_OVER:
            return st
        masks = self.action_masks()
        if not 0 <= action_id < NUM_ACTIONS or not masks[action_id]:
            raise IllegalStateError(f'Illegal action {action_id} in phase {st.phase} (turn {st.turn})')
        st.action_history.append(action_id)
        st.actions_this_turn += 1
        if st.phase == Phase.MANA_CHARGE:
            self._handle_mana_charge(action_id)
        elif st.phase == Phase.MAIN:
            self._handle_main(action_id)
        elif st.phase == Phase.MANA_PAY:
            self._handle_mana_pay(action_id)
        elif st.phase == Phase.MANA_UNTAP:
            self._handle_mana_untap(action_id)
        elif st.phase == Phase.ATTACK_DECLARE:
            self._handle_attack_declare(action_id)
        elif st.phase == Phase.DDD_DECLARE:
            self._handle_ddd_declare(action_id)
        elif st.phase == Phase.HAND_TRIGGER_DECLARE:
            self._handle_hand_trigger_declare(action_id)
        elif st.phase == Phase.RESOLVE_CHOICE:
            self._handle_resolve_choice(action_id)
        if not st.done:
            self._check_goal_achieved()
        if not st.done and st.actions_this_turn >= MAX_ACTIONS_PER_TURN and (st.phase in (Phase.MAIN, Phase.ATTACK_DECLARE)):
            st.log(f'[Turn {st.turn}] Action limit ({MAX_ACTIONS_PER_TURN}) reached -> end turn')
            self._end_turn()
        st.verify_40_card_invariant()
        return st

    def _handle_mana_charge(self, action_id: int) -> None:
        st = self.state
        if action_id == ACTION_PASS:
            st.log(f'[Turn {st.turn}] ManaCharge: PASS')
        else:
            idx = action_id - ACTION_MANA_CHARGE_START
            card = st.hand.pop(idx)
            card.tapped = card.card_def.is_multicolor()
            st.mana_zone.append(card)
            st.mana_charged_this_turn = True
            if st.turn == 1:
                st.t1_mana_charge_card = card.name
            tap_str = 'Tapped' if card.tapped else 'Untapped'
            st.log(f'[Turn {st.turn}] ManaCharge: {card.name} ({tap_str})')
        st.phase = Phase.MAIN

    def _handle_main(self, action_id: int) -> None:
        st = self.state
        if action_id == ACTION_PASS:
            if st.turn <= 1:
                self._end_turn()
            else:
                st.phase = Phase.ATTACK_DECLARE
            return
        if ACTION_PLAY_HAND_START <= action_id < ACTION_PLAY_HAND_START + MAX_HAND_SLOTS:
            idx = action_id - ACTION_PLAY_HAND_START
            card = st.hand[idx]
            self._begin_play_card(card, source_zone='hand', is_ddd=False, free=False)
            return
        if ACTION_PLAY_MANA_START <= action_id < ACTION_PLAY_MANA_START + 8:
            m_idx = action_id - ACTION_PLAY_MANA_START
            playable = self.get_playable_mana_tamaseeds()
            card = playable[m_idx]
            self._begin_play_card(card, source_zone='mana', is_ddd=False, free=False)
            return

    def _begin_play_card(self, card: CardInstance, *, source_zone: str, is_ddd: bool, free: bool, forced_evo_target_id: int | None=None, grant_temp_sa: bool=False) -> None:
        st = self.state
        if card.card_def.is_neo_creature() and forced_evo_target_id is None:
            available_mana = [c for c in st.mana_zone if c.uid != card.uid] if source_zone == 'mana' else st.mana_zone
            valid_targets: list[ElementStack] = []
            for stack in self.get_valid_evo_targets(card):
                if free:
                    valid_targets.append(stack)
                else:
                    cost, civs = self.compute_cost_and_civs(card, evolve_target=stack, is_ddd=is_ddd)
                    if can_pay_cost(available_mana, st.mana_table, cost, civs):
                        valid_targets.append(stack)
            can_play_base = False
            if len(st.battle_zone) < MAX_BZ_SLOTS:
                if free:
                    can_play_base = True
                else:
                    cost, civs = self.compute_cost_and_civs(card, evolve_target=None, is_ddd=is_ddd)
                    can_play_base = can_pay_cost(available_mana, st.mana_table, cost, civs)
            if valid_targets:
                self.request_choice(PendingChoice(choice_type=ChoiceType.SELECT_EVO_BASE, source_uid=card.uid, candidates=[s.instance_id for s in valid_targets], min_select=0 if can_play_base else 1, max_select=1, callback_key='ENGINE_EVO_BASE_SELECTED', candidate_labels=[f'{s.top_card.name} (枚数:{s.total_cards})' for s in valid_targets], context={'card_uid': card.uid, 'source_zone': source_zone, 'is_ddd': is_ddd, 'free': free, 'grant_temp_sa': grant_temp_sa}))
                return
        self._proceed_to_payment_or_resolve(card=card, source_zone=source_zone, is_ddd=is_ddd, free=free, evo_target_id=forced_evo_target_id, grant_temp_sa=grant_temp_sa)

    def _proceed_to_payment_or_resolve(self, *, card: CardInstance, source_zone: str, is_ddd: bool, free: bool, evo_target_id: int | None, grant_temp_sa: bool) -> None:
        st = self.state
        evo_target = st.find_stack(evo_target_id) if evo_target_id is not None else None
        if free:
            self._finalize_play_card(card_uid=card.uid, source_zone=source_zone, is_ddd=is_ddd, evo_target_id=evo_target_id, grant_temp_sa=grant_temp_sa)
            return
        if source_zone == 'mana':
            st.mana_zone.remove(card)
            st.revealed_cards.append(card)
        cost, civs = self.compute_cost_and_civs(card, evolve_target=evo_target, is_ddd=is_ddd)
        if not can_pay_cost(st.mana_zone, st.mana_table, cost, civs):
            if source_zone == 'mana' and card in st.revealed_cards:
                st.revealed_cards.remove(card)
                st.mana_zone.append(card)
            self._continue_resolution()
            return
        self.start_mana_pay(cost=cost, required_civs=civs, on_complete_key='ENGINE_FINALIZE_PLAY', context={'card_uid': card.uid, 'source_zone': source_zone, 'is_ddd': is_ddd, 'evo_target_id': evo_target_id, 'grant_temp_sa': grant_temp_sa})

    def start_mana_pay(self, *, cost: int, required_civs: Civ, on_complete_key: str, context: dict[str, Any]) -> None:
        st = self.state
        if cost <= 0:
            self._complete_mana_pay(on_complete_key, context)
            return
        st.return_phase_stack.append(st.phase)
        st.mana_pay_ctx = ManaPayContext(total_cost=cost, remaining_cost=cost, required_civs=required_civs, tapped_civ_masks=[], on_complete_key=on_complete_key, context=context)
        st.phase = Phase.MANA_PAY
        self._auto_advance_mana_pay()

    def _auto_advance_mana_pay(self) -> None:
        st = self.state
        while st.phase == Phase.MANA_PAY and st.mana_pay_ctx is not None:
            ctx = st.mana_pay_ctx
            if ctx.remaining_cost <= 0:
                on_key = ctx.on_complete_key
                cb_ctx = ctx.context
                st.mana_pay_ctx = None
                st.phase = st.return_phase_stack.pop() if st.return_phase_stack else Phase.MAIN
                self._complete_mana_pay(on_key, cb_ctx)
                return
            if should_auto_skip_mana_pay(st.mana_zone, st.mana_table, ctx.tapped_civ_masks, ctx.remaining_cost, ctx.required_civs):
                valid = get_valid_next_taps(st.mana_zone, st.mana_table, ctx.tapped_civ_masks, ctx.remaining_cost, ctx.required_civs)
                if not valid:
                    raise IllegalStateError('No valid mana tap during auto-skip MANA_PAY')
                self._tap_one_mana_by_profile(valid[0])
            else:
                return

    def _handle_mana_pay(self, action_id: int) -> None:
        profile_idx = action_id - ACTION_CHOICE_START
        self._tap_one_mana_by_profile(profile_idx)
        self._auto_advance_mana_pay()

    def _tap_one_mana_by_profile(self, profile_idx: int) -> None:
        st = self.state
        ctx = st.mana_pay_ctx
        assert ctx is not None
        for card in st.mana_zone:
            if not card.tapped and st.mana_table.index_of(card) == profile_idx:
                card.tapped = True
                ctx.tapped_civ_masks.append(st.mana_table.civ_mask_of(profile_idx))
                ctx.remaining_cost -= 1
                return
        raise IllegalStateError(f'No untapped mana card for profile {profile_idx}')

    def _complete_mana_pay(self, on_complete_key: str, context: dict[str, Any]) -> None:
        if on_complete_key == 'ENGINE_FINALIZE_PLAY':
            self._finalize_play_card(**context)
        else:
            self._continue_resolution()

    def start_mana_untap(self, count: int, *, on_complete_key: str='CONTINUE', context: dict[str, Any] | None=None) -> None:
        st = self.state
        tapped_cnt = st.tapped_mana_count()
        actual = min(count, tapped_cnt)
        if actual <= 0:
            self._continue_resolution()
            return
        st.return_phase_stack.append(st.phase)
        st.mana_untap_ctx = ManaUntapContext(remaining_untap=actual, on_complete_key=on_complete_key, context=context or {})
        st.phase = Phase.MANA_UNTAP
        self._auto_advance_mana_untap()

    def _auto_advance_mana_untap(self) -> None:
        st = self.state
        while st.phase == Phase.MANA_UNTAP and st.mana_untap_ctx is not None:
            ctx = st.mana_untap_ctx
            if ctx.remaining_untap <= 0 or st.tapped_mana_count() == 0:
                st.mana_untap_ctx = None
                st.phase = st.return_phase_stack.pop() if st.return_phase_stack else Phase.MAIN
                self._continue_resolution()
                return
            if should_auto_skip_mana_untap(st.mana_zone, st.mana_table, ctx.remaining_untap):
                valid = get_valid_next_untaps(st.mana_zone, st.mana_table, ctx.remaining_untap)
                if not valid:
                    ctx.remaining_untap = 0
                    continue
                self._untap_one_mana_by_profile(valid[0])
            else:
                return

    def _handle_mana_untap(self, action_id: int) -> None:
        profile_idx = action_id - ACTION_CHOICE_START
        self._untap_one_mana_by_profile(profile_idx)
        self._auto_advance_mana_untap()

    def _untap_one_mana_by_profile(self, profile_idx: int) -> None:
        st = self.state
        ctx = st.mana_untap_ctx
        assert ctx is not None
        for card in st.mana_zone:
            if card.tapped and st.mana_table.index_of(card) == profile_idx:
                card.tapped = False
                ctx.remaining_untap -= 1
                return
        raise IllegalStateError(f'No tapped mana card for profile {profile_idx}')

    def _finalize_play_card(self, *, card_uid: int, source_zone: str, is_ddd: bool, evo_target_id: int | None, grant_temp_sa: bool) -> None:
        st = self.state
        card = self._extract_card_from_zone(card_uid, source_zone)
        if card is None:
            self._continue_resolution()
            return
        cd = card.card_def
        tag = 'D・D・D' if is_ddd else 'ManaPlay' if source_zone == 'mana' else 'Play'
        st.log(f'[Turn {st.turn}] {tag}: {cd.name}')
        if cd.card_type == CardType.SPELL:
            st.graveyard.append(card)
            st.spells_cast_this_turn += 1
            hooks = self.registry.get_hooks(cd.card_id)
            if hooks and hooks.on_play is not None:
                hooks.on_play(self, card, None, is_ddd)
            self._continue_resolution()
            return
        if cd.is_dream and st.has_dream_on_board(cd.card_id):
            st.hand.append(card)
            st.log(f'  -> Dream duplicate fizzle: {cd.name} stays in hand')
            self._continue_resolution()
            return
        evo_target = st.find_stack(evo_target_id) if evo_target_id is not None else None
        stack = st.create_element_on_board(card, evolve_target=evo_target, grant_temp_sa=grant_temp_sa)
        if source_zone == 'mana' and cd.card_type == CardType.TAMASEED:
            st.drache_mana_tamaseed_used_turn = st.turn
            boosted = st.boost_from_deck(tapped=True)
            if boosted:
                st.log(f"  -> Drache der'Zen boost: {boosted.name} (Tapped)")
        st.pending_events.append(PendingEvent(event_key='CARD_ON_PLAY', source_uid=card.uid, source_instance_id=stack.instance_id, payload={'card_id': cd.card_id, 'is_ddd': is_ddd}))
        if cd.card_type == CardType.TAMASEED and st.has_drache_der_zen():
            st.pending_events.append(PendingEvent(event_key='DRACHE_PUT_UNDER', source_uid=card.uid, source_instance_id=stack.instance_id, payload={}))
        hand_triggers = self._find_hand_trigger_candidates()
        if hand_triggers:
            st.return_phase_stack.append(st.phase)
            st.hand_trigger_candidates = hand_triggers
            st.declared_hand_trigger_uids = []
            st.phase = Phase.HAND_TRIGGER_DECLARE
            return
        self._continue_resolution()

    def _extract_card_from_zone(self, uid: int, source_zone: str) -> CardInstance | None:
        st = self.state
        zones = {'hand': st.hand, 'mana': st.revealed_cards, 'graveyard': st.graveyard, 'revealed': st.revealed_cards}
        zone = zones.get(source_zone, st.hand)
        for i, c in enumerate(zone):
            if c.uid == uid:
                return zone.pop(i)
        if source_zone == 'mana':
            for i, c in enumerate(st.mana_zone):
                if c.uid == uid:
                    return st.mana_zone.pop(i)
        return None

    def _find_hand_trigger_candidates(self) -> list[int]:
        st = self.state
        if st.elements_entered_this_turn < 4:
            return []
        return [c.uid for c in st.hand if c.card_id == 'genesis_golphan' and (len(st.battle_zone) < MAX_BZ_SLOTS or bool(self.get_valid_evo_targets(c)))]

    def _handle_hand_trigger_declare(self, action_id: int) -> None:
        st = self.state
        if action_id == ACTION_PASS:
            for uid in st.declared_hand_trigger_uids:
                st.pending_events.append(PendingEvent(event_key='RESOLVE_HAND_TRIGGER', source_uid=uid))
            st.hand_trigger_candidates = []
            st.declared_hand_trigger_uids = []
            st.phase = st.return_phase_stack.pop() if st.return_phase_stack else Phase.MAIN
            self._continue_resolution()
            return
        idx = action_id - ACTION_TRIGGER_START
        card = st.hand[idx]
        st.declared_hand_trigger_uids.append(card.uid)
        st.log(f'[Turn {st.turn}] HandTriggerDeclare: {card.name}')
        remaining = [uid for uid in st.hand_trigger_candidates if uid not in st.declared_hand_trigger_uids]
        if not remaining:
            self._handle_hand_trigger_declare(ACTION_PASS)

    def _handle_attack_declare(self, action_id: int) -> None:
        st = self.state
        if action_id == ACTION_PASS:
            self._end_turn()
            return
        slot_idx = action_id - ACTION_ATTACK_START
        attacker = st.battle_zone[slot_idx]
        attacker.tapped = True
        st.log(f'[Turn {st.turn}] Attack: {attacker.top_card.name} (cards={attacker.total_cards})')
        st.attack_ctx = AttackContext(attacker_instance_id=attacker.instance_id, attacker_uid=attacker.top_card.uid, start_mana_civs=st.mana_civs())
        has_ddd = any((self.can_declare_ddd(c) for c in st.hand[:MAX_HAND_SLOTS]))
        if has_ddd:
            st.phase = Phase.DDD_DECLARE
            return
        self._queue_attack_triggers_and_continue()

    def _handle_ddd_declare(self, action_id: int) -> None:
        st = self.state
        ctx = st.attack_ctx
        assert ctx is not None
        if action_id == ACTION_PASS:
            st.phase = Phase.ATTACK_DECLARE
            self._queue_attack_triggers_and_continue()
            return
        idx = action_id - ACTION_TRIGGER_START
        card = st.hand[idx]
        ctx.declared_ddd_uids.append(card.uid)
        st.log(f'[Turn {st.turn}] DDD Declare: {card.name}')
        if not any((self.can_declare_ddd(c) for c in st.hand[:MAX_HAND_SLOTS])):
            st.phase = Phase.ATTACK_DECLARE
            self._queue_attack_triggers_and_continue()

    def _queue_attack_triggers_and_continue(self) -> None:
        st = self.state
        ctx = st.attack_ctx
        if ctx is None:
            return
        st.pending_events.append(PendingEvent(event_key='ATTACK_ON_TRIGGER', source_uid=ctx.attacker_uid, source_instance_id=ctx.attacker_instance_id))
        self._continue_resolution()

    def request_choice(self, choice: PendingChoice) -> None:
        st = self.state
        st.return_phase_stack.append(st.phase)
        st.pending_choice = choice
        st.phase = Phase.RESOLVE_CHOICE

    def _handle_resolve_choice(self, action_id: int) -> None:
        st = self.state
        pc = st.pending_choice
        assert pc is not None
        selected: int | None = None
        if action_id != ACTION_PASS:
            cand_idx = action_id - ACTION_CHOICE_START
            selected = pc.candidates[cand_idx]
        st.pending_choice = None
        st.phase = st.return_phase_stack.pop() if st.return_phase_stack else Phase.MAIN
        if pc.callback_key == 'ENGINE_EVO_BASE_SELECTED':
            self._cb_evo_base_selected(pc, selected)
        elif pc.callback_key == 'DRACHE_PUT_UNDER_SELECT':
            self._cb_drache_put_under(pc, selected)
        else:
            cb = self.registry.get_choice_callback(pc.callback_key)
            if cb is None:
                raise IllegalStateError(f'Unknown choice callback: {pc.callback_key}')
            cb(self, pc, selected)
        if st.phase not in (Phase.RESOLVE_CHOICE, Phase.MANA_PAY, Phase.MANA_UNTAP, Phase.HAND_TRIGGER_DECLARE, Phase.GAME_OVER):
            self._continue_resolution()

    def _cb_evo_base_selected(self, pc: PendingChoice, selected_stack_id: int | None) -> None:
        ctx = pc.context
        card_uid = int(ctx['card_uid'])
        source_zone = str(ctx['source_zone'])
        card = self._peek_card_in_zone(card_uid, source_zone)
        if card is None:
            self._continue_resolution()
            return
        self._proceed_to_payment_or_resolve(card=card, source_zone=source_zone, is_ddd=bool(ctx['is_ddd']), free=bool(ctx['free']), evo_target_id=selected_stack_id, grant_temp_sa=bool(ctx['grant_temp_sa']))

    def _peek_card_in_zone(self, uid: int, source_zone: str) -> CardInstance | None:
        st = self.state
        zone = {'hand': st.hand, 'mana': st.mana_zone, 'graveyard': st.graveyard, 'revealed': st.revealed_cards}.get(source_zone, st.hand)
        for c in zone:
            if c.uid == uid:
                return c
        return None

    def _cb_drache_put_under(self, pc: PendingChoice, target_stack_id: int | None) -> None:
        if target_stack_id is None:
            return
        st = self.state
        source_id = int(pc.context['source_instance_id'])
        source_stack = st.find_stack(source_id)
        target_stack = st.find_stack(target_stack_id)
        if source_stack is None or target_stack is None:
            return
        st.put_stack_under(source_stack, target_stack)
        st.log(f"  -> Drache der'Zen: {source_stack.top_card.name} placed under {target_stack.top_card.name}")

    def _continue_resolution(self) -> None:
        st = self.state
        while not st.done:
            if st.phase in (Phase.RESOLVE_CHOICE, Phase.MANA_PAY, Phase.MANA_UNTAP, Phase.HAND_TRIGGER_DECLARE, Phase.GAME_OVER):
                return
            if st.pending_events:
                ev = st.pending_events.pop(0)
                self._dispatch_event(ev)
                continue
            if st.attack_ctx is not None:
                if not st.attack_ctx.ddd_resolved:
                    if st.attack_ctx.declared_ddd_uids:
                        ddd_uid = st.attack_ctx.declared_ddd_uids.pop(0)
                        self._resolve_one_ddd(ddd_uid)
                        continue
                    st.attack_ctx.ddd_resolved = True
                if not st.attack_ctx.break_resolved:
                    st.attack_ctx.break_resolved = True
                    self._resolve_attack_break()
                    if st.done:
                        return
                    continue
                if not st.attack_ctx.end_resolved:
                    st.attack_ctx.end_resolved = True
                    self._resolve_attack_end()
                    continue
                st.attack_ctx = None
                st.phase = Phase.ATTACK_DECLARE
            return

    def _dispatch_event(self, ev: PendingEvent) -> None:
        st = self.state
        if ev.event_key == 'CARD_ON_PLAY':
            card_id = ev.payload['card_id']
            is_ddd = bool(ev.payload.get('is_ddd', False))
            stack = st.find_stack(ev.source_instance_id)
            hooks = self.registry.get_hooks(card_id)
            if hooks and hooks.on_play is not None:
                dummy_card = stack.top_card if stack is not None else self._find_card_anywhere(ev.source_uid)
                if dummy_card is not None:
                    hooks.on_play(self, dummy_card, stack, is_ddd)
        elif ev.event_key == 'DRACHE_PUT_UNDER':
            src_stack = st.find_stack(ev.source_instance_id)
            if src_stack is None:
                return
            targets = [s for s in st.battle_zone if s.instance_id != src_stack.instance_id and (s.top_card.card_def.is_neo_creature() or s.is_evolution)]
            if not targets:
                return
            self.request_choice(PendingChoice(choice_type=ChoiceType.SELECT_PUT_UNDER_TARGET, source_uid=ev.source_uid, candidates=[s.instance_id for s in targets], min_select=0, max_select=1, callback_key='DRACHE_PUT_UNDER_SELECT', candidate_labels=[f'{s.top_card.name} (枚数:{s.total_cards})' for s in targets], context={'source_instance_id': src_stack.instance_id}))
        elif ev.event_key == 'RESOLVE_HAND_TRIGGER':
            card = st.find_hand_card(ev.source_uid)
            if card is None:
                return
            if st.elements_entered_this_turn >= 4 and bool(st.mana_civs() & Civ.LIGHT):
                self._begin_play_card(card, source_zone='hand', is_ddd=False, free=True)
            else:
                st.log(f'  -> HandTrigger fizzled: {card.name} (Light not in mana)')
        elif ev.event_key == 'ATTACK_ON_TRIGGER':
            attacker = st.find_stack(ev.source_instance_id)
            if attacker is None:
                return
            hooks = self.registry.get_hooks(attacker.top_card.card_id)
            if hooks and hooks.on_attack is not None:
                hooks.on_attack(self, attacker)
            ssx = attacker.effective_super_soul_x()
            if 'ssx_grave_return_on_attack' in ssx and st.graveyard:
                st.pending_events.append(PendingEvent(event_key='SSX_GRAVE_RETURN', source_uid=attacker.top_card.uid, source_instance_id=attacker.instance_id))
            if 'ssx_exec_noncreature_4' in ssx:
                st.pending_events.append(PendingEvent(event_key='SSX_EXEC_NONCREATURE_4', source_uid=attacker.top_card.uid, source_instance_id=attacker.instance_id))
        elif ev.event_key == 'SSX_GRAVE_RETURN':
            if not st.graveyard:
                return
            cands = st.graveyard[:17]
            self.request_choice(PendingChoice(choice_type=ChoiceType.SELECT_GRAVE_CARD, source_uid=ev.source_uid, candidates=[c.uid for c in cands], min_select=0, max_select=1, callback_key='SSX_GRAVE_RETURN_CB', candidate_labels=[c.name for c in cands]))
        elif ev.event_key == 'SSX_EXEC_NONCREATURE_4':
            cands = [c for c in st.hand if c.card_def.card_type != CardType.CREATURE and c.card_def.cost <= 4 and (c.card_def.card_type == CardType.SPELL or len(st.battle_zone) < MAX_BZ_SLOTS)][:17]
            if not cands:
                return
            self.request_choice(PendingChoice(choice_type=ChoiceType.SELECT_HAND_CARD, source_uid=ev.source_uid, candidates=[c.uid for c in cands], min_select=0, max_select=1, callback_key='SSX_EXEC_NONCREATURE_4_CB', candidate_labels=[c.name for c in cands]))

    def _find_card_anywhere(self, uid: int) -> CardInstance | None:
        st = self.state
        for zone in (st.hand, st.mana_zone, st.graveyard, st.revealed_cards, st.deck, st.shields):
            for c in zone:
                if c.uid == uid:
                    return c
        for stack in st.battle_zone:
            for c in stack.all_cards():
                if c.uid == uid:
                    return c
        return None

    def _resolve_one_ddd(self, ddd_uid: int) -> None:
        st = self.state
        card = st.find_hand_card(ddd_uid)
        if card is None or not card.card_def.has_ddd():
            return
        if st.mana_civs() & card.card_def.ddd_civs != card.card_def.ddd_civs:
            st.log(f'  -> D・D・D fizzled (missing civs): {card.name}')
            return
        if card.card_def.is_dream and st.has_dream_on_board(card.card_id):
            st.log(f'  -> D・D・D fizzled (Dream duplicate): {card.name}')
            return
        can_play_base = False
        if card.card_def.card_type == CardType.SPELL or len(st.battle_zone) < MAX_BZ_SLOTS:
            cost, civs = self.compute_cost_and_civs(card, evolve_target=None, is_ddd=True)
            can_play_base = can_pay_cost(st.mana_zone, st.mana_table, cost, civs)
        can_play_evo = False
        if not can_play_base:
            for target in self.get_valid_evo_targets(card):
                cost, civs = self.compute_cost_and_civs(card, evolve_target=target, is_ddd=True)
                if can_pay_cost(st.mana_zone, st.mana_table, cost, civs):
                    can_play_evo = True
                    break
        if not (can_play_base or can_play_evo):
            st.log(f'  -> D・D・D fizzled (insufficient mana or board full): {card.name}')
            return
        self._begin_play_card(card, source_zone='hand', is_ddd=True, free=False)

    def _resolve_attack_break(self) -> None:
        st = self.state
        ctx = st.attack_ctx
        if ctx is None:
            return
        attacker = st.find_stack(ctx.attacker_instance_id)
        if attacker is None or not attacker.is_creature:
            return
        if st.virtual_opponent_shields <= 0:
            st.done = True
            st.won = True
            st.win_reason = 'DIRECT_ATTACK'
            st.phase = Phase.GAME_OVER
            st.log(f'[Turn {st.turn}] DIRECT ATTACK WIN!')
            return
        breakers = max(1, attacker.top_card.card_def.breakers)
        self.break_opponent_shields(breakers)

    def break_opponent_shields(self, count: int, *, source_label: str='') -> int:
        st = self.state
        broken = min(st.virtual_opponent_shields, max(0, count))
        if broken <= 0:
            return 0
        st.virtual_opponent_shields -= broken
        st.total_shields_broken += broken
        st.broke_shield_this_turn = True
        if source_label:
            st.log(f'  -> {source_label} (remaining: {st.virtual_opponent_shields})')
        else:
            st.log(f'  -> Broke {broken} shield(s) (remaining: {st.virtual_opponent_shields})')
        rz_z_count = sum((1 for s in st.battle_zone if s.top_card.card_id == 'atsuki_redzone_z'))
        for _ in range(rz_z_count * broken):
            drawn = st.draw_card()
            if st.done:
                return broken
            if drawn:
                st.log(f'  -> 熱き邪道 レッドゾーンZ shield-leave draw: {drawn.name}')
        return broken

    def _resolve_attack_end(self) -> None:
        st = self.state
        ctx = st.attack_ctx
        if ctx is None:
            return
        attacker = st.find_stack(ctx.attacker_instance_id)
        if attacker is None:
            return
        if attacker.untap_on_first_attack_end and attacker.first_attack_done_turn != st.turn:
            attacker.tapped = False
            attacker.untap_on_first_attack_end = False
            attacker.first_attack_done_turn = st.turn
            st.log(f'  -> AttackEnd Untap: {attacker.top_card.name}')
        hooks = self.registry.get_hooks(attacker.top_card.card_id)
        if hooks and hooks.on_attack_end is not None:
            hooks.on_attack_end(self, attacker)

    def _end_turn(self) -> None:
        st = self.state
        for stack in list(st.battle_zone):
            hooks = self.registry.get_hooks(stack.top_card.card_id)
            if hooks and hooks.on_turn_end is not None:
                hooks.on_turn_end(self, stack)
        if self._check_goal_achieved():
            return
        if st.turn >= st.max_turns:
            st.done = True
            st.won = False
            st.win_reason = 'TURN_LIMIT'
            st.phase = Phase.GAME_OVER
            st.log(f'[Turn {st.turn}] Turn limit reached -> FAIL')
            return
        st.turn += 1
        st.actions_this_turn = 0
        st.mana_charged_this_turn = False
        st.elements_entered_this_turn = 0
        st.broke_shield_this_turn = False
        st.spells_cast_this_turn = 0
        st.creatures_entered_this_turn = 0
        for c in st.mana_zone:
            c.tapped = False
        for s in st.battle_zone:
            s.tapped = False
            s.untap_on_first_attack_end = False
        drawn = st.draw_card()
        if st.done:
            return
        st.phase = Phase.MANA_CHARGE
        drawn_name = drawn.name if drawn else 'None'
        st.log(f'[Turn {st.turn}] Draw: {drawn_name}')

    def _check_goal_achieved(self) -> bool:
        st = self.state
        if st.done:
            return st.won
        if st.archetype == 'golphan_zenaku':
            has_evolved_boss = any((s.is_evolution and s.top_card.card_id in ('president_golphan', 'saga_in_zenaku', 'drache_der_zen') for s in st.battle_zone))
            if has_evolved_boss and st.total_board_breakers() >= 6:
                st.done = True
                st.won = True
                st.win_reason = 'GOLPHAN_BOARD_LOCK'
                st.phase = Phase.GAME_OVER
                st.log(f'[Turn {st.turn}] 4c Golphan GOAL ACHIEVED!')
                return True
        return False
