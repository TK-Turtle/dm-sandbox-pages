from __future__ import annotations
import math
import random
from typing import TYPE_CHECKING, Any
from src.ai.weights import AIWeights
from src.engine.models import CardType
if TYPE_CHECKING:
    from src.battle.battle_engine import BattleEngine

class WeightedBattleAgent:

    def __init__(self, weights: AIWeights, seed: int=0) -> None:
        self.weights = weights
        self.rng = random.Random(seed)

    def update_weights(self, weights: AIWeights) -> None:
        self.weights = weights

    def select_action(self, engine: BattleEngine) -> tuple[str, list[dict[str, Any]]]:
        legal = engine.get_legal_actions()
        if not legal:
            raise RuntimeError('No legal actions available for AI')
        scored: list[dict[str, Any]] = []
        for act in legal:
            score, reason = self._score_action(engine, act)
            scored.append({'action': act['action'], 'label': act['label'], 'score': round(score, 3), 'reason': reason})
        scored.sort(key=lambda item: -item['score'])
        if self.weights.temperature <= 1e-06 or len(scored) == 1:
            chosen = scored[0]['action']
        else:
            temp = max(0.05, self.weights.temperature)
            max_s = scored[0]['score']
            exps = [math.exp((item['score'] - max_s) / temp) for item in scored]
            total = sum(exps)
            probs = [e / total for e in exps]
            chosen = self.rng.choices([item['action'] for item in scored], weights=probs, k=1)[0]
        return (chosen, scored[:5])

    def _score_action(self, engine: BattleEngine, act: dict[str, Any]) -> tuple[float, str]:
        w = self.weights
        st = engine.state
        me = st.players[st.decision_player]
        opp = st.players[1 - st.decision_player]
        kind = act['kind']
        if kind == 'MANA_CHARGE':
            card = me.hand[act['index']]
            cd = card.card_def
            score = w.w_mana_charge * (1.2 if len(me.mana_zone) < 6 else 0.4)
            missing_civ = cd.civs & ~me.mana_civs() != 0
            if missing_civ:
                score += w.w_mono_color_mana * 0.9
            if not cd.is_multicolor():
                score += w.w_mono_color_mana * 0.5
            if cd.is_key_card:
                score -= w.w_keep_key_card * 0.8
            return (score, f'マナ+{(1 if missing_civ else 0)}新色')
        if kind == 'PASS':
            if st.phase == 'MANA_CHARGE':
                return (0.5 if len(me.mana_zone) >= 6 else -0.3, 'マナ埋め温存')
            if st.phase == 'BLOCK_DECLARE':
                return (0.2 if len(me.shields) >= 3 else -w.w_block_defense * 0.6, 'ブロック見送り')
            if st.phase == 'EFFECT_CHOICE' and st.pending_choice is not None:
                pc = st.pending_choice
                itype = str(pc.meta.get('interrupt_type', ''))
                if itype == 'DDD':
                    return (-0.2, 'D・D・D見送り')
                if itype in ('SHIELD_TRIGGER', 'GUARD_STRIKE', 'NINJA_STRIKE', 'NINJA_CHANGE', 'COUNTERATTACK', 'REV_CHANGE', 'TURN_END_DECLARE', 'HAND_TRIGGER'):
                    return (-1.2, f'{itype}見送り')
                if itype == 'YES_NO':
                    return (-0.2, '任意効果見送り')
                if itype == 'NEO_EVO_TARGET':
                    card_to_play = pc.pool[0] if pc.pool else None
                    if card_to_play is not None and card_to_play.card_def.card_id == 'golgy_oger':
                        return (-2.0, 'ゴルギー進化優先')
                    untapped_atk = sum((1 for s in me.battle_zone if s.is_creature and (not s.tapped) and (not s.is_sealed)))
                    if untapped_atk >= max(2, len(opp.shields) + 1):
                        return (0.9, '打点増強のため非進化展開')
                    return (0.35, '非進化で横展開')
                if pc.choice_kind == 'TARGET_CREATURE':
                    all_immune = True
                    for tid in pc.target_instance_ids:
                        if tid is not None:
                            t = opp.find_stack(tid)
                            if t is not None and (not engine._has_leave_immunity(opp, t)):
                                all_immune = False
                                break
                    return (0.5 if all_immune else -0.8, '対象選択見送り')
                if pc.choice_kind == 'SELECT_MANA':
                    return (-5.0, 'マナ支払い継続')
                if pc.effect_id == 'GOLGY_OGER_MANA_RECOVER':
                    return (0.4 if len(me.mana_zone) <= 4 else -0.2, 'マナ温存')
                return (-0.5, 'カード回収見送り')
            return (0.0, 'フェイズ進行')
        if kind == 'PLAY_SPELL':
            card = me.hand[act['index']]
            cd = card.card_def
            sp_cost = cd.spell_side_cost if cd.spell_side_cost is not None else cd.cost
            return (w.w_play_creature * (0.9 + sp_cost * 0.16), 'ツインパクト呪文側')
        if kind == 'CROSS':
            return (w.w_evolve_stack * 0.8 + 0.4, 'クロスギア装着')
        if kind == 'HYPER':
            return (w.w_evolve_stack * 0.9 + 0.5, 'ハイパー化')
        if kind == 'STAY_BURST':
            return (w.w_play_creature * 0.95 + 0.4, 'ステイ・バースト')
        if kind == 'NIGHT_RUSH':
            card = me.graveyard[act['index']]
            return (w.w_play_creature * (1.1 + card.card_def.cost * 0.16), 'ナイトラッシュ')
        if kind == 'PLAY_MANA':
            card = me.mana_zone[act['index']]
            return (w.w_play_creature * (1.15 + card.card_def.cost * 0.17), 'マナ召喚')
        if kind == 'PLAY_GRAVE':
            card = me.graveyard[act['index']]
            return (w.w_play_creature * (1.1 + card.card_def.cost * 0.16), '墓地召喚')
        if kind == 'DIMENSION_COMBINE':
            return (w.w_lethal_bonus * 1.3 + w.w_play_creature * 2.0, 'ディメンジョン・セル合体召喚')
        if kind == 'GUARDMAN':
            guard = me.battle_zone[act['index']]
            return (w.w_block_defense * 1.1 - guard.top_card.card_def.power / 50000.0, 'ガードマン防御')
        if kind == 'PLAY_CARD':
            card = me.hand[act['index']]
            cd = card.card_def
            score = w.w_play_creature * (1.0 + cd.cost * 0.18)
            if act.get('evolve_target_id') is not None:
                score += w.w_evolve_stack * 1.1
            if cd.is_boost_card and len(me.mana_zone) <= 4:
                score += w.w_mana_charge * 0.9
            if cd.card_type == CardType.TAMASEED:
                score += w.w_evolve_stack * 0.4
            return (score, '展開/進化')
        if kind == 'ATTACK':
            stack = me.battle_zone[act['index']]
            cd = stack.top_card.card_def
            target_id = act.get('target_id')
            if cd.card_id == 'golgy_oger' and stack.total_cards >= 10:
                return (w.w_lethal_bonus * 2.0, '10枚EXWINリーサル')
            if target_id is not None:
                target = opp.find_stack(target_id)
                if target is None:
                    return (-1.0, '対象不在')
                t_cd = target.top_card.card_def
                atk_p = engine._stack_effective_power(me, stack)
                def_p = engine._stack_effective_power(opp, target)
                slayer = 'スレイヤー' in cd.text
                if atk_p > def_p:
                    score = w.w_aggression * 0.9 + (0.6 if t_cd.is_key_card else 0.2) + 0.15 * target.total_cards
                    return (score, f'盤面処理(勝ち P:{atk_p}>{def_p})')
                if atk_p == def_p or slayer:
                    score = w.w_aggression * 0.4 + (0.5 if t_cd.is_key_card else -0.2)
                    return (score, f'相打ち処理(P:{atk_p}vs{def_p})')
                return (-1.5, f'不利バトル回避(P:{atk_p}<{def_p})')
            if len(opp.shields) == 0:
                return (w.w_lethal_bonus * 1.5, 'ダイレクトアタック')
            brks = max(1, engine._stack_breakers_for(me, stack))
            score = w.w_aggression * (0.7 + 0.35 * brks)
            if stack.is_evolution:
                score += w.w_evolve_stack * 0.3
            return (score, f'打点{brks}')
        if kind == 'BLOCK':
            blocker = me.battle_zone[act['index']]
            score = w.w_block_defense * (1.4 if len(me.shields) <= 2 else 0.8)
            if len(me.shields) == 0:
                score += w.w_lethal_bonus
            score -= blocker.top_card.card_def.power / 40000.0
            return (score, 'ブロッカー防御')
        if kind in ('CHOOSE_CARD', 'TARGET_EFFECT'):
            pc = st.pending_choice
            if pc is not None and pc.choice_kind == 'SELECT_MANA':
                idx = act.get('index')
                cand = pc.candidates[idx] if isinstance(idx, int) and 0 <= idx < len(pc.candidates) else None
                if cand is None:
                    return (0.0, 'マナ選択')
                score = 1.0
                if not cand.card_def.is_multicolor():
                    score += 0.3
                if me.is_mana_face_down(cand):
                    score += 0.2
                return (score, f'マナ支払い({cand.name})')
            if pc is not None and str(pc.meta.get('interrupt_type', '')) == 'NEO_EVO_TARGET':
                idx = act.get('index')
                tid = act.get('target_instance_id')
                if tid is None and isinstance(idx, int) and (0 <= idx < len(pc.target_instance_ids)):
                    tid = pc.target_instance_ids[idx]
                tgt_stk = me.find_stack(tid) if isinstance(tid, int) else None
                evo_card = pc.pool[0] if pc.pool else None
                if tgt_stk is None or evo_card is None:
                    return (0.0, '進化元選択')
                evo_cd = evo_card.card_def
                tgt_cd = tgt_stk.top_card.card_def
                score = w.w_evolve_stack * 0.75
                if evo_cd.card_id == 'golgy_oger':
                    score += 2.0 + tgt_stk.total_cards * 0.6
                    return (score, f'ゴルギー進化({tgt_cd.name}:{tgt_stk.total_cards}枚)')
                if st.pending_attacker_id is not None and tgt_stk.instance_id == st.pending_attacker_id:
                    evo_brk = max(1, evo_cd.breakers)
                    tgt_brk = max(1, engine._stack_breakers_for(me, tgt_stk))
                    if evo_brk > tgt_brk:
                        score += (evo_brk - tgt_brk) * 0.7
                    if evo_cd.is_g_neo:
                        score += 0.55
                    if evo_cd.card_id in ('dias_z', 'jado_redzone', 'president_golphan'):
                        score += 0.65
                    return (score, f'攻撃中進化({evo_cd.name}→{tgt_cd.name})')
                if not tgt_stk.is_creature:
                    score += 1.0
                if tgt_stk.tapped:
                    score += 0.55
                if tgt_stk.entered_turn == me.turn_count and (not tgt_stk.is_evolution):
                    score += 0.45
                if evo_cd.is_g_neo:
                    score += 0.45
                if not evo_cd.has_sa:
                    score += 0.5
                tgt_p = engine._stack_effective_power(me, tgt_stk)
                if not tgt_stk.tapped and tgt_stk.is_creature and (tgt_p >= 6000):
                    score -= 0.7
                if tgt_cd.is_key_card and (not tgt_stk.tapped):
                    score -= 0.5
                score -= tgt_p / 30000.0
                return (score, f'NEO/G-NEO進化({tgt_cd.name}の上)')
        if kind == 'CHOOSE_CARD':
            pc = st.pending_choice
            idx = act.get('index')
            if pc is not None and isinstance(idx, int) and (0 <= idx < len(pc.candidates)):
                cd = pc.candidates[idx].card_def
                itype = str(pc.meta.get('interrupt_type', ''))
                if itype == 'DDD':
                    from src.battle.effect_executor import get_compiled_spec
                    from src.engine.cost_solver import can_pay_cost
                    from src.engine.models import Civ
                    spec = get_compiled_spec(cd)
                    ddd_c = cd.ddd_cost if cd.ddd_cost is not None else spec.ddd_cost
                    req_civs = cd.ddd_civs if cd.ddd_civs != Civ.NONE else spec.ddd_civs
                    has_untap_pending = any((t.owner_id == me.player_id and t.source_card.card_id == 'ja_red' for t in st.pending_triggers))
                    payable = has_untap_pending or (ddd_c is not None and can_pay_cost(me.mana_zone, me.mana_table, ddd_c, req_civs))
                    if not payable:
                        return (-2.5, f'D・D・D支払不可({cd.name})')
                    score = 1.8 + cd.cost * 0.15 + (0.6 if cd.is_key_card else 0.0)
                    return (score, f'D・D・D宣言({cd.name})')
                if itype == 'TRIGGER_ORDER':
                    lbl = pc.candidate_labels[idx] if idx < len(pc.candidate_labels) else ''
                    if '[攻撃時]' in lbl:
                        return (2.5, f'攻撃時優先({cd.name})')
                    if '[D・D・D解決]' in lbl:
                        return (1.0, f'D・D・D解決({cd.name})')
                    return (1.5, f'誘発解決({cd.name})')
                if itype in ('SHIELD_TRIGGER', 'GUARD_STRIKE', 'NINJA_STRIKE', 'NINJA_CHANGE', 'COUNTERATTACK', 'REV_CHANGE', 'TURN_END_DECLARE', 'HAND_TRIGGER'):
                    score = 1.8 + cd.cost * 0.15 + (0.6 if cd.is_key_card else 0.0)
                    return (score, f'割り込み発動({cd.name})')
                if itype == 'MODE_SELECT':
                    return (1.2 - idx * 0.05, f'モード選択({idx + 1})')
                if itype == 'YES_NO':
                    return (0.6 if len(me.deck) > 3 else -0.6, f'任意効果発動({cd.name})')
                if pc.effect_id == 'AKANE_ASAGI_KOHAKU_LOOK2':
                    dests = pc.meta.get('dests', [])
                    dest = dests[idx] if idx < len(dests) else 'hand'
                    score = 1.0 + (w.w_keep_key_card * 1.3 if cd.is_key_card else 0.0)
                    if dest == 'mana':
                        score -= 0.15 if cd.is_key_card else -0.05
                    return (score, f'アカネ選択({cd.name}->{dest})')
                if pc.choice_kind == 'SELECT_CARD':
                    score = 0.5
                    if cd.is_key_card:
                        score -= w.w_keep_key_card * 1.1
                    if cd.cost > len(me.mana_zone) + 2:
                        score += 0.6
                    if cd.is_boost_card and len(me.mana_zone) >= 6:
                        score += 0.5
                    return (score, f'山札上戻し({cd.name})')
                score = 1.0
                if cd.is_key_card:
                    score += w.w_keep_key_card * 1.3
                if cd.is_boost_card and len(me.mana_zone) <= 4:
                    score += w.w_mana_charge * 0.9
                if cd.is_neo_creature() and me.battle_zone:
                    score += w.w_evolve_stack * 0.7
                if cd.cost <= len(me.mana_zone) + 1:
                    score += w.w_play_creature * 0.45
                if cd.civs & ~me.mana_civs() != 0:
                    score += w.w_mono_color_mana * 0.4
                if pc.effect_id == 'PERFECT_IGNITION_COUNT_CHOICE':
                    return (2.0 if idx == 0 else 1.2, f'パーフェクトイグニッション回数({idx})')
                if pc.effect_id == 'PERFECT_IGNITION_MODE_PICK':
                    tapped_mana = sum((1 for c in me.mana_zone if c.tapped))
                    if idx == 0:
                        return (1.6 if me.battle_zone else 0.1, 'モード①(攻撃終了時アンタップ)')
                    if idx == 1:
                        return (0.4 + 0.35 * min(4, tapped_mana), 'モード②(マナ4アンタップ)')
                    return (1.3 if len(me.deck) >= 5 else -1.0, 'モード③(3枚墓地＆回収)')
                if pc.effect_id == 'HYPER_SELF_REVIVE_CHOICE':
                    return (2.2, 'ハイパー破壊時蘇生')
                if pc.effect_id == 'GOLGY_OGER_MANA_BOOST':
                    k = act['index']
                    safe_max = max(0, len(me.deck) - 2)
                    if k > safe_max:
                        return (-5.0, f'山札切れ回避({k}枚)')
                    return (0.5 + 0.4 * k, f'ゴルギー任意ブースト({k}枚)')
                if pc.effect_id == 'GOLGY_OGER_MANA_RECOVER' and (not cd.is_key_card):
                    score -= 0.7
                return (score, f'手札回収({cd.name})')
            return (0.5, 'カード選択')
        if kind == 'TARGET_EFFECT':
            tid = act.get('target_instance_id')
            target = opp.find_stack(tid) if isinstance(tid, int) else None
            if target is None:
                return (-1.0, '対象不在')
            if engine._has_leave_immunity(opp, target):
                return (-2.0, '耐性あり回避')
            t_cd = target.top_card.card_def
            score = 1.0 + t_cd.power / 5000.0 + 0.4 * target.total_cards
            if t_cd.is_key_card:
                score += 1.4
            if target.has_blocker():
                score += 0.5
            if t_cd.is_g_neo and target.is_evolution:
                score -= 0.3
            return (score, f'除去対象({t_cd.name})')
        if kind == 'RESOLVE_CHOICE':
            act_key = act.get('action', '')
            if act_key == 'CHOICE:YAMATA_BREAK':
                return (w.w_aggression * 1.1 + (2.0 if len(opp.shields) <= 2 else 0.0), '八叉ノ蛇神(1ブレイク)')
            if act_key == 'CHOICE:YAMATA_HANDES':
                return (w.w_play_creature * 0.9 + (1.2 if len(opp.hand) >= 3 else 0.3), '八叉ノ蛇神(ハンデス)')
            idx = act.get('index')
            if isinstance(idx, int) and 0 <= idx < len(me.hand):
                cd = me.hand[idx].card_def
                score = w.w_mana_charge * 1.1
                if cd.is_neo_creature():
                    score += 1.4
                if cd.is_key_card:
                    score -= w.w_keep_key_card * 0.7
                return (score, '効果選択(NEO1ドロー)' if cd.is_neo_creature() else '効果選択(マナ加速)')
            return (0.5, '効果選択')
        return (0.0, '通常手')
