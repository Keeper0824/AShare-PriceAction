from __future__ import annotations


def is_profit_taking_exit(strategy: str, reason: str) -> bool:
    """Return whether a frozen source exit is a profit-taking instruction."""

    del strategy  # Reserved for future strategy-specific rules.
    normalized = str(reason or "").upper()
    return any(token in normalized for token in ("TP1", "TP2", "止盈"))


def ma_partial_quantity(symbol: str, quantity: int, fraction: float) -> int:
    """Calculate an exchange-valid partial sell without liquidating the rest."""

    fraction = min(0.95, max(0.0, float(fraction)))
    quantity = max(0, int(quantity))
    if symbol.startswith(("688", "689")):
        requested = int(quantity * fraction)
        if requested < 200 or quantity - requested <= 0:
            return 0
        return requested
    requested = int(quantity * fraction / 100) * 100
    if requested < 100 or quantity - requested < 100:
        return 0
    return requested


def ma_reentry_expiry_index(exit_index: int, window_days: int) -> int:
    """Return the last close index allowed to emit an X-session reclaim."""

    return int(exit_index) + max(0, int(window_days)) - 1


def ma_reentry_day_number(
    exit_index: int, current_index: int, window_days: int
) -> int | None:
    """Return the 1-based trading-session count, or None outside the window."""

    day_number = int(current_index) - int(exit_index) + 1
    if day_number < 1 or day_number > max(0, int(window_days)):
        return None
    return day_number
