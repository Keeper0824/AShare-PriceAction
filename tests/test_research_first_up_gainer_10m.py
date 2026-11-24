from __future__ import annotations

from datetime import date, datetime, time, timedelta

from tools.research_first_up_gainer_10m import (
    Bar5,
    close_at,
    ma5_turns_up,
    morning_exit_price,
    next_bar,
    to_ten_minute,
)


def bar(stamp: str, value: float, *, high: float | None = None) -> Bar5:
    return Bar5(
        at=datetime.fromisoformat(stamp),
        open=value,
        high=value if high is None else high,
        low=value,
        close=value,
        volume=1.0,
        amount=value,
    )


def test_signal_bar_is_not_used_as_fill_bar() -> None:
    rows = [
        bar("2026-08-03T14:30", 10.0),
        bar("2026-08-03T14:35", 10.2),
    ]
    signal_at = datetime.combine(date(2026, 8, 3), time(14, 30))
    assert close_at(rows, time(14, 30)) == 10.0
    assert next_bar(rows, signal_at) == rows[1]


def test_two_completed_five_minute_bars_form_one_ten_minute_bar() -> None:
    rows = [
        bar("2026-08-03T14:25", 10.0, high=10.3),
        bar("2026-08-03T14:30", 10.2, high=10.4),
    ]
    grouped = to_ten_minute(rows)
    assert len(grouped) == 1
    assert grouped[0].at.time() == time(14, 30)
    assert grouped[0].open == 10.0
    assert grouped[0].close == 10.2
    assert grouped[0].high == 10.4


def test_ma5_turn_requires_previous_slope_to_be_non_positive() -> None:
    closes = [10.0, 10.0, 10.0, 9.9, 9.8, 9.7, 10.2]
    rows5: list[Bar5] = []
    stamp = datetime.fromisoformat("2026-08-03T13:05")
    for value in closes:
        rows5.append(bar(stamp.isoformat(timespec="minutes"), value))
        stamp += timedelta(minutes=5)
        rows5.append(bar(stamp.isoformat(timespec="minutes"), value))
        stamp += timedelta(minutes=5)
    rows10 = to_ten_minute(rows5)
    checkpoint = rows10[-1].at.time()
    turned, current, previous, previous2 = ma5_turns_up(rows10, checkpoint)
    assert turned
    assert current > previous
    assert previous <= previous2


def test_running_high_exit_fills_on_next_bar_open() -> None:
    rows = [
        bar("2026-08-04T09:35", 10.0, high=10.2),
        bar("2026-08-04T09:40", 10.0, high=10.1),
        bar("2026-08-04T09:45", 9.9),
        bar("2026-08-04T09:50", 9.8),
    ]
    price, stamp, reason = morning_exit_price(rows, mode="trailing", retrace=0.01)
    assert price == 9.9
    assert stamp.endswith("09:45")
    assert reason == "peak_retrace_0.010"


def test_morning_ma_uses_previous_afternoon_bars_without_overnight_pairing() -> None:
    prior: list[Bar5] = []
    stamp = datetime.fromisoformat("2026-08-03T14:05")
    for value in (9.6, 9.7, 9.8, 9.9, 10.0, 10.1):
        prior.append(bar(stamp.isoformat(timespec="minutes"), value))
        stamp += timedelta(minutes=5)
        prior.append(bar(stamp.isoformat(timespec="minutes"), value))
        stamp += timedelta(minutes=5)
    morning = [
        bar("2026-08-04T09:35", 10.2),
        bar("2026-08-04T09:40", 9.2),
        bar("2026-08-04T09:45", 9.1),
        bar("2026-08-04T09:50", 9.0),
    ]
    price, stamp_text, reason = morning_exit_price(
        morning, mode="ma5_down", prior_rows=prior
    )
    assert price == 9.1
    assert stamp_text.endswith("09:45")
    assert reason == "ma5_turn_down"
