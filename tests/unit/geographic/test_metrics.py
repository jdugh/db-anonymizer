from __future__ import annotations

import json

import pytest

from db_anonymizer.geographic.ban_repository import BanAddress
from db_anonymizer.geographic.donut import DonutResult, SyntheticAddress
from db_anonymizer.geographic.metrics import GeoMetrics, proximity_preservation


def _addr(rowid: int, insee: str, dep: str = "69") -> BanAddress:
    return BanAddress(
        rowid,
        f"id{rowid}",
        "1",
        None,
        "Rue Secrète",
        "69500",
        insee,
        "Ville",
        dep,
        4.85,
        45.75,
        "rue secrete",
    )


def test_summary() -> None:
    m = GeoMetrics()
    m.record(DonutResult("moved", _addr(1, "69901"), None, 600.0, 30, 0), "69", "69901", "a")
    m.record(DonutResult("moved", _addr(1, "69902"), None, 1000.0, 30, 0), "69", "69901", "b")
    m.record(DonutResult("moved", _addr(2, "01901", "01"), None, 4000.0, 30, 1), "69", "69901", "c")
    m.record(
        DonutResult("moved", _addr(2, "01901", "01"), None, 4000.0, 30, 1), "69", "69901", "c"
    )  # same original again: not a collision
    synthetic = SyntheticAddress(4.8, 45.7, "69903", "69520", "Ville", "69")
    m.record(DonutResult("city_centroid", None, synthetic, 1200.0, 3, 0), "69", "69990")
    m.record(DonutResult("nullified", None, None, None, 2, 0), "69", "69990")
    m.record_failure("no_candidate")
    m.record_failure("geocoded")
    m.record_failure("geocode_failed")
    with pytest.raises(ValueError):
        m.record_failure("other")  # type: ignore[arg-type]
    s = m.summary()
    assert s["moved"] == 4
    assert s["city_centroid"] == 1
    assert s["nullified"] == 1
    assert s["no_candidate"] == 1
    assert s["geocoded"] == 1
    assert s["geocode_failed"] == 1
    assert s["collisions"] == 1  # rowid 1 <- originals a and b
    assert s["city_changed"] == 4  # 69902, 01901 (x2), 69903
    assert s["department_changed"] == 2
    dist = s["distance_m"]
    assert dist["count"] == 5
    assert dist["min"] == 600.0
    assert dist["max"] == 4000.0
    assert dist["median"] == 1200.0
    assert dist["mean"] == pytest.approx((600 + 1000 + 4000 + 4000 + 1200) / 5)
    assert s["department_distribution"]["after"] == {"01": 2, "69": 3}
    dumped = json.dumps(s)
    assert "Secr" not in dumped
    assert "id1" not in dumped


def test_empty_summary() -> None:
    s = GeoMetrics().summary()
    assert s["distance_m"]["min"] is None
    assert s["collisions"] == 0


def test_proximity_preservation() -> None:
    before = [(4.85, 45.75, 4.85 + 0.01 * i, 45.75) for i in range(1, 11)]
    identical = proximity_preservation(before, before)
    assert identical["mean_abs_change_m"] == pytest.approx(0.0)
    assert identical["spearman"] == pytest.approx(1.0)
    reversed_after = [(4.85, 45.75, 4.85 + 0.01 * (11 - i), 45.75) for i in range(1, 11)]
    rev = GeoMetrics.proximity_preservation(before, reversed_after)
    assert rev["spearman"] == pytest.approx(-1.0)
    mean_abs = rev["mean_abs_change_m"]
    assert isinstance(mean_abs, float)
    assert mean_abs > 0
    assert proximity_preservation([], [])["pairs"] == 0
    with pytest.raises(ValueError):
        proximity_preservation(before, before[:2])
