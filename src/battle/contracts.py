from __future__ import annotations

class WinReason:
    DIRECT_ATTACK: str = 'DIRECT_ATTACK'
    DECK_OUT: str = 'DECK_OUT'
    EX_WIN: str = 'EX_WIN'
    LOSE_DECLINED: str = 'LOSE_DECLINED'
    TIMEOUT: str = 'TIMEOUT'
CANONICAL_WIN_REASONS: frozenset[str] = frozenset({WinReason.DIRECT_ATTACK, WinReason.DECK_OUT, WinReason.EX_WIN, WinReason.LOSE_DECLINED, WinReason.TIMEOUT})
CANONICAL_PHASES: frozenset[str] = frozenset({'MANA_CHARGE', 'MAIN', 'ATTACK_DECLARE', 'BLOCK_DECLARE', 'RESOLVE_CHOICE', 'EFFECT_CHOICE', 'GAME_OVER'})

def is_ex_win(reason: str | None) -> bool:
    if not reason:
        return False
    upper = str(reason).strip().upper()
    return upper in (WinReason.EX_WIN, 'EXWIN', 'EXTRA_WIN', 'EXTRAWIN', 'GOLGY_EXWIN') or 'EX_WIN' in upper or 'EXWIN' in upper or ('EXTRA_WIN' in upper)

def normalize_win_reason(raw: str | None, *, truncated: bool=False, rust_style: bool=False) -> str:
    if truncated:
        return 'Truncated' if rust_style else WinReason.TIMEOUT
    if not raw:
        return 'Other' if rust_style else ''
    s = str(raw).strip()
    upper = s.upper()
    if upper in ('DIRECT_ATTACK', 'DIRECTATTACK'):
        return 'DirectAttack' if rust_style else WinReason.DIRECT_ATTACK
    if is_ex_win(upper):
        return 'ExtraWin' if rust_style else WinReason.EX_WIN
    if upper in ('DECK_OUT', 'DECKOUT', 'LO'):
        return 'DeckOut' if rust_style else WinReason.DECK_OUT
    if upper in ('LOSE_DECLINED', 'LOSEDECLINED'):
        return 'LoseDeclined' if rust_style else WinReason.LOSE_DECLINED
    if upper == 'CONCEDE':
        return 'Concede' if rust_style else 'CONCEDE'
    if upper in ('TURN_LIMIT', 'TURNLIMIT', 'TIMEOUT', 'DRAW_TIMEOUT'):
        return 'TurnLimit' if rust_style else WinReason.TIMEOUT
    if upper == 'TRUNCATED':
        return 'Truncated' if rust_style else WinReason.TIMEOUT
    return s
