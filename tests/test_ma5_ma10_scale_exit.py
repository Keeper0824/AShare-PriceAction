from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "tools",):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from ma_scale_exit_helpers import (  # noqa: E402
    is_profit_taking_exit,
    ma_partial_quantity,
    ma_reentry_day_number,
    ma_reentry_expiry_index,
)


def test_profit_exit_classifier_keeps_stops_and_rotation() -> None:
    assert is_profit_taking_exit("fast", "TP1")
    assert is_profit_taking_exit("range", "TP2")
    assert is_profit_taking_exit("trend", "TP1后14:45跌破MA5")
    assert is_profit_taking_exit("small", "放量滞涨止盈")
    assert not is_profit_taking_exit("trend", "3ATR硬止损")
    assert not is_profit_taking_exit("fast", "时间止损")
    assert not is_profit_taking_exit("small", "高频轮换")


def test_partial_quantity_obeys_board_lots_and_leaves_a_remainder() -> None:
    assert ma_partial_quantity("600000", 1_000, 0.5) == 500
    assert ma_partial_quantity("300001", 300, 0.5) == 100
    assert ma_partial_quantity("600000", 100, 0.5) == 0
    assert ma_partial_quantity("688001", 600, 0.5) == 300
    assert ma_partial_quantity("688001", 200, 0.5) == 0


def test_reentry_window_counts_trading_indexes_not_repeated_scans() -> None:
    assert ma_reentry_expiry_index(100, 3) == 102
    assert ma_reentry_day_number(100, 100, 3) == 1
    assert ma_reentry_day_number(100, 101, 3) == 2
    assert ma_reentry_day_number(100, 102, 3) == 3
    assert ma_reentry_day_number(100, 103, 3) is None
