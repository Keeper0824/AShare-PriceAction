import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from perturb_archive_20261118 import bootstrap
from perturb_route_placebo_20261118 import permute_years


def test_stationary_bootstrap_constant_path_has_known_return():
    capital = 50000
    path = [{"equity": capital * 1.001 ** (index+1)} for index in range(60)]
    result = bootstrap(path, capital, 20, runs=64)
    assert result["dd_p05_p50_p95"] == [0,0,0]
    np.testing.assert_allclose(result["return_p05_p50_p95"], (1.001**60-1)*100, atol=.00051)


def test_monotone_drawdown_measured_from_initial_capital():
    result = bootstrap([{"equity": 49}, {"equity": 48.02}], 50, 10, runs=64)
    np.testing.assert_allclose(result["dd_p05_p50_p95"], 3.96, atol=.001)


def test_route_placebo_preserves_complete_rows_within_each_year():
    dates = tuple(date(year,1,1)+timedelta(days=index) for year in (2024,2025) for index in range(90))
    weights = np.arange(360, dtype=float).reshape(180,2)
    shuffled,offsets = permute_years(dates, weights, 41)
    second,second_offsets = permute_years(dates, weights, 41)
    np.testing.assert_array_equal(second,shuffled)
    assert offsets == second_offsets
    for start in (0,90):
        assert set(map(tuple, shuffled[start:start+90])) == set(map(tuple, weights[start:start+90]))
        assert not np.any(shuffled[start:start+90,0] == weights[start:start+90,0])
