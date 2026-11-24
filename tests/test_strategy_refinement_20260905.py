"""Causality and execution checks for the isolated September research layer."""
from datetime import date, timedelta
from types import SimpleNamespace
from pathlib import Path
import unittest

import numpy as np

# Existing research helpers prepend an archived package tree. Pin the actual
# application package before importing helpers so test collection cannot shadow
# sibling dashboard tests with the archived pa_rule_engine package.
import pa_rule_engine  # noqa: F401
pa_rule_engine.__path__.append(str(Path(__file__).resolve().parents[1] /
                                  "cache/backtest_restore_tmp/pa_rule_engine"))

from tools.research_strategy_refinement_20260905 import (
    BASELINE, Features, Proposal, make_portfolio, select,
)
from audit_dynamic_router_transaction_replay import KEYS
from validate_joint_return_expansion import build_callback, WINNER


def market_fixture():
    days = []
    day = date(2025, 3, 3)
    while len(days) < 45:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    close = np.full((len(days), 1), 10.0)
    close[26:, 0] = 9.8
    return SimpleNamespace(
        dates=tuple(days), date_index={day: i for i, day in enumerate(days)},
        symbol_index={"600001": 0}, close=close,
        open=close.copy(), high=close+.2, low=close-.2,
    )


class RefinementTest(unittest.TestCase):
    def test_shared_sizer_defaults_to_previous_close(self):
        days = (date(2025, 3, 3), date(2025, 3, 4))
        state = SimpleNamespace(bull_current=[False, True], bull_breadth=[False, False])
        common = dict(activity=SimpleNamespace(values=lambda *a: (0, 0, 999)),
                      peers=None, state=state, date_index={days[0]: 0, days[1]: 1},
                      density={(d, "trend"): 1 for d in days}, hot_mode="no_heat")
        causal = build_callback(WINNER, **common)
        legacy = build_callback(WINNER, **common, state_lag_sessions=0)
        self.assertAlmostEqual(causal("trend", days[1], "600001", .1), .175)
        self.assertAlmostEqual(legacy("trend", days[1], "600001", .1), .1925)
        self.assertAlmostEqual(causal("trend", days[0], "600001", .1), .175)

    def test_strong_bull_sizing_uses_previous_session(self):
        days = (date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5))
        state = SimpleNamespace(bull_current=np.array([False, True, False]),
                                bull_breadth=np.array([False, False, True]))
        callback = build_callback(
            WINNER, activity=SimpleNamespace(values=lambda *a: (0, 0, 999)),
            peers=None, state=state, date_index={d: i for i, d in enumerate(days)},
            density={(d, "trend"): 1 for d in days}, hot_mode="no_heat")
        before = callback("trend", days[2], "600001", .1)
        state.bull_current[2] = True
        state.bull_breadth[2] = False
        self.assertAlmostEqual(before, .1925)
        self.assertEqual(before, callback("trend", days[2], "600001", .1))

    def test_features_ignore_decision_day_and_future(self):
        m = market_fixture()
        day = m.dates[30]
        original = Features(m).at(day, "600001")
        for attr in ("open", "close", "high", "low"):
            getattr(m, attr)[30:] *= 20
        self.assertEqual(original, Features(m).at(day, "600001"))

    def test_missing_history_does_not_manufacture_signal(self):
        m = market_fixture()
        self.assertEqual(Features(m).at(m.dates[5], "600001")["atr"], 0)
        m.close[24, 0] = np.nan
        self.assertEqual(Features(m).at(m.dates[30], "600001")["atr"], 0)

    def _portfolio(self, proposal):
        m = market_fixture()
        p = make_portfolio(m, Features(m), proposal)(max_positions=18, switch_mode="strict", initial_cash=50000)
        p.buy("trend", "600001", "Synthetic", 10., 10000., m.dates[25], "test")
        weights = np.zeros(len(KEYS))
        weights[KEYS.index("trend")] = 1
        return m, p, weights

    def test_stalled_exit_next_session_not_signal_close(self):
        m, p, weights = self._portfolio(Proposal("test", "test", stalled_days=5))
        key = "trend", "600001"
        for i in range(25, 30):
            p.mark(m.dates[i], {"600001": float(m.close[i, 0])})
            self.assertNotIn(key, p.pending)
        p.mark(m.dates[30], {"600001": 9.8})
        self.assertIn(key, p.pending)
        self.assertEqual(len(p.transactions), 1)
        p.rebalance_down(weights, {"600001": 9.8}, {"600001": 9.8}, m.dates[30])
        self.assertIn(key, p.positions)
        p.rebalance_down(weights, {"600001": 9.8}, {"600001": 9.8}, m.dates[31])
        self.assertNotIn(key, p.positions)
        self.assertEqual(p.transactions[-1]["date"], m.dates[31].isoformat())
        self.assertAlmostEqual(p.transactions[-1]["price"], 9.8*.9995, places=6)
        p.buy("trend", "600001", "Synthetic", 9.8, 10000, m.dates[31], "same day")
        self.assertNotIn(key, p.positions)

    def test_limit_down_and_suspension_defer_exit(self):
        m, p, weights = self._portfolio(Proposal("test", "test", stalled_days=5))
        key = "trend", "600001"
        p.mark(m.dates[30], {"600001": 9.8})
        m.open[31, 0] = 8.7
        p.rebalance_down(weights, {"600001": 9.8}, {"600001": 8.7}, m.dates[31])
        self.assertIn(key, p.pending)
        self.assertIn(key, p.positions)
        m.open[32, 0] = np.nan
        p.rebalance_down(weights, {"600001": 9.8}, {}, m.dates[32])
        self.assertIn(key, p.positions)
        p.rebalance_down(weights, {"600001": 9.8}, {"600001": 9.8}, m.dates[33])
        self.assertNotIn(key, p.positions)

    def test_baseline_adds_no_exit(self):
        m, p, _ = self._portfolio(BASELINE)
        for i in range(26, 44):
            p.mark(m.dates[i], {"600001": 9.8})
        self.assertFalse(p.pending)
        self.assertEqual(len(p.transactions), 1)

    def test_selection_does_not_read_holdout(self):
        rows = []
        for p, ret in ((BASELINE, 100), (Proposal("a", "a"), 110), (Proposal("b", "b"), 105)):
            rows.append({"proposal": p.__dict__, "metrics": {"train_exact": {
                "return_pct": ret, "win_rate_pct": 55, "max_drawdown_pct": 10, "profit_factor": 2}}})
        self.assertEqual([p.name for p in select(rows)], ["a", "b"])
        rows[2]["metrics"]["holdout"] = {"return_pct": 1e12}
        self.assertEqual([p.name for p in select(rows)], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
