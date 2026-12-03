from __future__ import annotations

import pytest
from pyproj import Geod

from db_anonymizer.geographic.regions import department_from_insee, region_for_department
from db_anonymizer.geographic.spatial import bbox_for_radius, distances_m, geodesic_distance_m

PARIS = (2.3522, 48.8566)
LYON = (4.8357, 45.7640)


def test_paris_lyon_distance() -> None:
    dist = geodesic_distance_m(*PARIS, *LYON)
    assert dist == pytest.approx(392_000, rel=0.01)


def test_zero_distance() -> None:
    assert geodesic_distance_m(*PARIS, *PARIS) == pytest.approx(0.0, abs=1e-6)


def test_distances_vectorized_matches_scalar() -> None:
    lons = [LYON[0], 2.0, 7.26]
    lats = [LYON[1], 47.0, 43.70]
    result = distances_m(*PARIS, lons, lats)
    expected = [geodesic_distance_m(*PARIS, lo, la) for lo, la in zip(lons, lats, strict=True)]
    assert result == pytest.approx(expected)
    assert distances_m(*PARIS, [], []) == []
    with pytest.raises(ValueError):
        distances_m(*PARIS, [1.0], [])


@pytest.mark.parametrize(
    ("lon", "lat", "radius"),
    [
        (4.85, 45.75, 5000),
        (2.35, 48.85, 50_000),
        (55.45, -21.0, 10_000),  # La Réunion
        (-61.5, 16.2, 5000),  # Guadeloupe
        (0.0, 0.0, 20_000),
        (10.0, 80.0, 100_000),
        (25.0, -85.0, 50_000),
    ],
)
def test_bbox_contains_circle(lon: float, lat: float, radius: float) -> None:
    geod = Geod(ellps="WGS84")
    min_lon, min_lat, max_lon, max_lat = bbox_for_radius(lon, lat, radius)
    for az in range(0, 360, 5):
        plon, plat, _ = geod.fwd(lon, lat, az, radius)
        assert min_lon <= plon <= max_lon
        assert min_lat <= plat <= max_lat


def test_bbox_polar_and_antimeridian() -> None:
    assert bbox_for_radius(0.0, 89.5, 1000)[0] == -180.0
    box = bbox_for_radius(179.99, 0.0, 5000)
    assert box[0] == -180.0
    assert box[2] == 180.0
    with pytest.raises(ValueError):
        bbox_for_radius(0.0, 0.0, -1)


@pytest.mark.parametrize(
    ("insee", "dep"),
    [
        ("69123", "69"),
        ("2A004", "2A"),
        ("2b033", "2B"),
        ("97105", "971"),
        ("97611", "976"),
        ("75056", "75"),
        ("01053", "01"),
    ],
)
def test_department_from_insee(insee: str, dep: str) -> None:
    assert department_from_insee(insee) == dep


@pytest.mark.parametrize("bad", ["", "6912", "691234", "2C004", "../x1", "ABCDE"])
def test_department_from_insee_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        department_from_insee(bad)


def test_regions() -> None:
    assert region_for_department("75") == ("11", "Île-de-France")
    assert region_for_department("2A") == ("94", "Corse")
    assert region_for_department("971") == ("01", "Guadeloupe")
    assert region_for_department("69") == ("84", "Auvergne-Rhône-Alpes")
    assert region_for_department("975") is None
    metro = [f"{i:02d}" for i in range(1, 96) if i != 20] + ["2A", "2B"]
    overseas = ["971", "972", "973", "974", "976"]
    for dep in metro + overseas:
        assert region_for_department(dep) is not None, dep
