from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import numpy as np

from tools.research_volume_surge_selection_overlay import VolumeSpec, VolumeSurgeFeatures


def _market(volumes: list[float], execution_date: date) -> SimpleNamespace:
    return SimpleNamespace(
        volume=np.asarray(volumes, dtype=float).reshape(-1, 1),
        date_index={execution_date: 20},
        symbol_index={"600000": 0},
    )


def test_execution_day_volume_is_not_visible() -> None:
    execution_date = date(2026, 2, 2)
    volumes = [100.0] * 22
    volumes[19] = 200.0
    volumes[20] = 10_000.0
    feature = VolumeSurgeFeatures(_market(volumes, execution_date), (execution_date,))
    spec = VolumeSpec(15, 1, 2.0, 1, "prior")

    before = feature.values(spec, execution_date, "600000")
    volumes[20] = 1.0
    independent = VolumeSurgeFeatures(_market(volumes, execution_date), (execution_date,))
    after = independent.values(spec, execution_date, "600000")

    assert before == after
    assert before[0] is True


def test_inclusive_month_average_and_minimum_event_count() -> None:
    execution_date = date(2026, 2, 2)
    volumes = [100.0] * 22
    volumes[17] = 180.0
    volumes[19] = 200.0
    feature = VolumeSurgeFeatures(_market(volumes, execution_date), (execution_date,))

    one_event = VolumeSpec(20, 3, 1.75, 1, "inclusive")
    two_events = VolumeSpec(20, 3, 1.75, 2, "inclusive")

    assert feature.values(one_event, execution_date, "600000")[0] is True
    assert feature.values(two_events, execution_date, "600000")[0] is False
