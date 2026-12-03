"""Donut geomasking: replace an address by a real BAN address in a ring around it.

Selection is uniform among valid candidates (never "the nearest"), and
deterministic for a given ``(key, consistency_key)`` thanks to an
HMAC-SHA256-seeded PRNG, so identical originals get identical replacements
within a run (same key) and different ones across keys.

Fail-closed: when fewer than ``min_candidates`` candidates exist the
``on_failure`` policy applies; the original address is never kept silently.

Performance: the R*Tree bbox query first returns row ids only. When a bbox
holds more than ``MAX_BBOX_ROWS`` rows (dense cities with large radii), a
deterministic uniform random subset of ``MAX_BBOX_ROWS`` ids is drawn before
loading rows and filtering by exact geodesic distance. A uniformly chosen
element of a uniform random subset is uniformly distributed over the full set,
so the uniformity of the selection is preserved; only the candidate count
becomes an estimate (it is then necessarily large).
"""

from __future__ import annotations

import hashlib
import hmac
import random
from dataclasses import dataclass
from typing import Literal

from db_anonymizer.geographic.ban_repository import BanAddress, BanRepository
from db_anonymizer.geographic.regions import department_from_insee, region_for_department
from db_anonymizer.geographic.spatial import bbox_for_radius, distances_m, geodesic_distance_m

MAX_BBOX_ROWS = 20_000
_SEED_CONTEXT = b"db-anonymizer/donut/v1\x00"

OnFailure = Literal["abort", "expand_radius", "city_centroid", "nullify"]
_ON_FAILURE_VALUES = ("abort", "expand_radius", "city_centroid", "nullify")


class NoCandidateError(Exception):
    """No safe replacement could be found. Messages never contain address values."""


@dataclass(frozen=True)
class DonutParams:
    min_distance_m: float = 500
    max_distance_m: float = 5000
    same_department: bool = True
    same_city: bool = False
    same_postcode: bool = False
    min_candidates: int = 20
    on_failure: OnFailure = "abort"
    max_expansions: int = 2
    expansion_factor: float = 2.0
    # Never pick an address whose street name equals the original one (whatever the commune):
    # keeping the street name while moving the number leaks part of the original address.
    exclude_same_street: bool = True

    def __post_init__(self) -> None:
        if self.min_distance_m < 0:
            raise ValueError("min_distance_m must be >= 0")
        if self.max_distance_m <= self.min_distance_m:
            raise ValueError("max_distance_m must be greater than min_distance_m")
        if self.min_candidates < 1:
            raise ValueError("min_candidates must be >= 1")
        if self.on_failure not in _ON_FAILURE_VALUES:
            raise ValueError("invalid on_failure policy")
        if self.max_expansions < 0:
            raise ValueError("max_expansions must be >= 0")
        if self.expansion_factor <= 1.0:
            raise ValueError("expansion_factor must be > 1")


@dataclass(frozen=True)
class OriginalAddress:
    lon: float | None
    lat: float | None
    department: str | None
    code_insee: str | None
    code_postal: str | None
    ban_id: str | None
    numero: str | None
    nom_voie_norm: str | None


@dataclass(frozen=True)
class SyntheticAddress:
    """Commune-level synthetic address (centroid, no house number, no street)."""

    lon: float
    lat: float
    code_insee: str
    code_postal: str | None
    nom_commune: str | None
    department: str
    numero: None = None
    rep: None = None
    nom_voie: None = None

    @property
    def region(self) -> tuple[str, str] | None:
        return region_for_department(self.department)


@dataclass(frozen=True)
class DonutResult:
    status: Literal["moved", "city_centroid", "nullified"]
    address: BanAddress | None
    synthetic: SyntheticAddress | None
    distance_m: float | None
    candidates: int
    expansions: int


class DonutMasker:
    def __init__(self, repo: BanRepository, params: DonutParams, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("donut key must be at least 16 bytes")
        self._repo = repo
        self._params = params
        self._key = key

    @property
    def params(self) -> DonutParams:
        return self._params

    def _rng(self, consistency_key: bytes) -> random.Random:
        digest = hmac.new(self._key, _SEED_CONTEXT + consistency_key, hashlib.sha256).digest()
        return random.Random(int.from_bytes(digest, "big"))  # noqa: S311 - keyed, not crypto

    def _required_department(self, original: OriginalAddress) -> str | None:
        if not self._params.same_department:
            return None
        if original.department:
            return original.department.strip().upper()
        if original.code_insee:
            try:
                return department_from_insee(original.code_insee)
            except ValueError:
                pass
        raise NoCandidateError("same_department requested but the department is unknown")

    def _same_street(self, cand: BanAddress, original: OriginalAddress) -> bool:
        if not self._params.exclude_same_street or not original.nom_voie_norm:
            return False
        # Same street name anywhere in the ring (even in a neighbouring commune) is excluded.
        return cand.street_norm == original.nom_voie_norm

    def _is_original(self, cand: BanAddress, original: OriginalAddress) -> bool:
        if original.ban_id and cand.ban_id and cand.ban_id == original.ban_id:
            return True
        return bool(
            original.numero is not None
            and original.nom_voie_norm
            and original.code_insee
            and cand.numero == original.numero
            and cand.street_norm == original.nom_voie_norm
            and cand.code_insee == original.code_insee
        )

    def _candidates(
        self,
        original: OriginalAddress,
        *,
        lon: float,
        lat: float,
        radius_m: float,
        department: str | None,
        rng: random.Random,
    ) -> list[tuple[BanAddress, float]]:
        params = self._params
        ids = self._repo.ids_in_bbox(bbox_for_radius(lon, lat, radius_m))
        if len(ids) > MAX_BBOX_ROWS:
            ids = sorted(rng.sample(ids, MAX_BBOX_ROWS))
        rows = self._repo.get_many(ids)
        insee = original.code_insee.strip().upper() if original.code_insee else None
        postcode = original.code_postal.strip() if original.code_postal else None
        filtered = [
            row
            for row in rows
            if (department is None or row.department == department)
            and (not params.same_city or row.code_insee == insee)
            and (not params.same_postcode or row.code_postal == postcode)
            and not self._is_original(row, original)
            and not self._same_street(row, original)
        ]
        dists = distances_m(lon, lat, [r.lon for r in filtered], [r.lat for r in filtered])
        return [
            (row, dist)
            for row, dist in zip(filtered, dists, strict=True)
            if params.min_distance_m <= dist <= radius_m
        ]

    def mask(self, original: OriginalAddress, consistency_key: bytes) -> DonutResult:
        """Return the replacement for ``original`` (see module docstring)."""
        params = self._params
        if original.lon is None or original.lat is None:
            raise NoCandidateError("original address has no coordinates (geocode it first)")
        lon, lat = float(original.lon), float(original.lat)
        if params.same_city and not original.code_insee:
            raise NoCandidateError("same_city requested but the INSEE code is unknown")
        if params.same_postcode and not original.code_postal:
            raise NoCandidateError("same_postcode requested but the postcode is unknown")
        department = self._required_department(original)
        rng = self._rng(consistency_key)
        max_expansions = params.max_expansions if params.on_failure == "expand_radius" else 0
        radius = float(params.max_distance_m)
        count = 0
        for expansion in range(max_expansions + 1):
            candidates = self._candidates(
                original, lon=lon, lat=lat, radius_m=radius, department=department, rng=rng
            )
            count = len(candidates)
            if count >= params.min_candidates:
                chosen, dist = candidates[rng.randrange(count)]
                return DonutResult(
                    status="moved",
                    address=chosen,
                    synthetic=None,
                    distance_m=dist,
                    candidates=count,
                    expansions=expansion,
                )
            radius *= params.expansion_factor
        return self._fallback(original, lon, lat, count, max_expansions)

    def _fallback(
        self, original: OriginalAddress, lon: float, lat: float, count: int, expansions: int
    ) -> DonutResult:
        policy = self._params.on_failure
        if policy == "nullify":
            return DonutResult("nullified", None, None, None, count, expansions)
        if policy == "city_centroid" and original.code_insee:
            commune = self._repo.commune(original.code_insee.strip().upper())
            if commune is not None:
                synthetic = SyntheticAddress(
                    lon=commune.centroid_lon,
                    lat=commune.centroid_lat,
                    code_insee=commune.code_insee,
                    code_postal=commune.code_postal,
                    nom_commune=commune.nom_commune,
                    department=commune.department,
                )
                dist = geodesic_distance_m(lon, lat, synthetic.lon, synthetic.lat)
                return DonutResult("city_centroid", None, synthetic, dist, count, expansions)
        raise NoCandidateError(
            f"not enough donut candidates ({count} < {self._params.min_candidates}, "
            f"policy={policy}, expansions={expansions})"
        )
