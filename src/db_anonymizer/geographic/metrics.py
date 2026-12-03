"""Geographic masking quality indicators. Outputs never contain address values."""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Sequence
from typing import Any, Literal

from db_anonymizer.geographic.donut import DonutResult
from db_anonymizer.geographic.spatial import geodesic_distance_m

FailureKind = Literal["no_candidate", "geocode_failed", "geocoded"]
PointPair = tuple[float, float, float, float]  # lon1, lat1, lon2, lat2


def _ranks(values: Sequence[float]) -> list[float]:
    """Average ranks (ties share the mean rank), 1-based."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        mean_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = mean_rank
        i = j + 1
    return ranks


def _pearson(x: Sequence[float], y: Sequence[float]) -> float | None:
    n = len(x)
    if n < 2:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx == 0 or syy == 0:
        return None
    return float(sxy / (sxx * syy) ** 0.5)


def proximity_preservation(
    pairs_before: Sequence[PointPair], pairs_after: Sequence[PointPair]
) -> dict[str, float | int | None]:
    """Compare pairwise distances of sampled point pairs before/after masking.

    Returns the mean absolute change of the pairwise distance (meters), the mean
    relative change, and the Spearman rank correlation of pairwise distances.
    """
    if len(pairs_before) != len(pairs_after):
        raise ValueError("pairs_before and pairs_after must have the same length")
    before = [geodesic_distance_m(*p) for p in pairs_before]
    after = [geodesic_distance_m(*p) for p in pairs_after]
    n = len(before)
    if n == 0:
        return {
            "pairs": 0,
            "mean_abs_change_m": None,
            "mean_rel_change": None,
            "spearman": None,
        }
    abs_changes = [abs(a - b) for a, b in zip(after, before, strict=True)]
    rel = [abs(a - b) / b for a, b in zip(after, before, strict=True) if b > 0]
    return {
        "pairs": n,
        "mean_abs_change_m": sum(abs_changes) / n,
        "mean_rel_change": (sum(rel) / len(rel)) if rel else None,
        "spearman": _pearson(_ranks(before), _ranks(after)),
    }


class GeoMetrics:
    """Accumulator of donut masking results (aggregates only)."""

    def __init__(self) -> None:
        self._distances: list[float] = []
        self._counts: Counter[str] = Counter()
        self._targets: dict[int, set[str]] = {}
        self._dept_before: Counter[str] = Counter()
        self._dept_after: Counter[str] = Counter()
        self._anonymous_seq = 0

    def record(
        self,
        result: DonutResult,
        original_dept: str | None,
        original_insee: str | None,
        original_key: str | None = None,
    ) -> None:
        """Record one masking result.

        ``original_key`` should be an opaque fingerprint (e.g. HMAC) of the
        original address, used to count collisions (distinct originals mapped to
        the same target). Without it each record counts as a distinct original.
        """
        self._counts[result.status] += 1
        if original_dept:
            self._dept_before[original_dept] += 1
        new_dept: str | None = None
        new_insee: str | None = None
        if result.address is not None:
            new_dept, new_insee = result.address.department, result.address.code_insee
            if original_key is None:
                self._anonymous_seq += 1
                original_key = f"#{self._anonymous_seq}"
            self._targets.setdefault(result.address.rowid, set()).add(original_key)
        elif result.synthetic is not None:
            new_dept, new_insee = result.synthetic.department, result.synthetic.code_insee
        if result.distance_m is not None:
            self._distances.append(result.distance_m)
        if new_dept is not None:
            self._dept_after[new_dept] += 1
            if original_dept is not None and new_dept != original_dept:
                self._counts["department_changed"] += 1
        if new_insee is not None and original_insee is not None and new_insee != original_insee:
            self._counts["city_changed"] += 1

    def record_failure(self, kind: FailureKind) -> None:
        """Count a non-masking event: ``no_candidate``, ``geocode_failed`` or ``geocoded``."""
        if kind not in ("no_candidate", "geocode_failed", "geocoded"):
            raise ValueError("unknown failure kind")
        self._counts[kind] += 1

    proximity_preservation = staticmethod(proximity_preservation)

    def summary(self) -> dict[str, Any]:
        d = self._distances
        collisions = sum(len(origins) - 1 for origins in self._targets.values())
        return {
            "moved": self._counts["moved"],
            "city_centroid": self._counts["city_centroid"],
            "nullified": self._counts["nullified"],
            "no_candidate": self._counts["no_candidate"],
            "geocoded": self._counts["geocoded"],
            "geocode_failed": self._counts["geocode_failed"],
            "city_changed": self._counts["city_changed"],
            "department_changed": self._counts["department_changed"],
            "collisions": collisions,
            "distance_m": {
                "count": len(d),
                "min": min(d) if d else None,
                "max": max(d) if d else None,
                "mean": statistics.fmean(d) if d else None,
                "median": statistics.median(d) if d else None,
            },
            "department_distribution": {
                "before": dict(sorted(self._dept_before.items())),
                "after": dict(sorted(self._dept_after.items())),
            },
        }
