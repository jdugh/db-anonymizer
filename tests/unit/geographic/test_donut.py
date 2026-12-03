from __future__ import annotations

from collections import Counter

import pytest

from db_anonymizer.geographic import donut as donut_module
from db_anonymizer.geographic.ban_repository import BanAddress, BanRepository
from db_anonymizer.geographic.donut import (
    DonutMasker,
    DonutParams,
    NoCandidateError,
    OriginalAddress,
)
from db_anonymizer.geographic.spatial import bbox_for_radius, distances_m, geodesic_distance_m

KEY = b"0123456789abcdef-test-key"
OTHER_KEY = b"fedcba9876543210-other-key"


def _orig(a: BanAddress) -> OriginalAddress:
    return OriginalAddress(
        lon=a.lon,
        lat=a.lat,
        department=a.department,
        code_insee=a.code_insee,
        code_postal=a.code_postal,
        ban_id=a.ban_id,
        numero=a.numero,
        nom_voie_norm=a.street_norm,
    )


def _sample_origins(repo: BanRepository, n: int) -> list[BanAddress]:
    rows = repo.addresses_in_bbox(bbox_for_radius(4.85, 45.75, 4000), department="69")
    step = max(1, len(rows) // n)
    return rows[::step][:n]


def test_distance_within_ring_and_original_excluded(repo: BanRepository) -> None:
    params = DonutParams()
    masker = DonutMasker(repo, params, KEY)
    for i, a in enumerate(_sample_origins(repo, 60)):
        result = masker.mask(_orig(a), f"k{i}".encode())
        assert result.status == "moved"
        assert result.address is not None
        assert result.distance_m is not None
        real = geodesic_distance_m(a.lon, a.lat, result.address.lon, result.address.lat)
        assert real == pytest.approx(result.distance_m)
        assert params.min_distance_m <= real <= params.max_distance_m
        assert result.address.rowid != a.rowid
        assert result.address.ban_id != a.ban_id
        assert result.address.department == "69"
        assert result.candidates >= params.min_candidates
        assert result.expansions == 0


def test_not_nearest_and_spread(repo: BanRepository, central_address: BanAddress) -> None:
    masker = DonutMasker(repo, DonutParams(), KEY)
    original = _orig(central_address)
    results = [masker.mask(original, f"draw-{i}".encode()) for i in range(200)]
    chosen = [r.address.rowid for r in results if r.address is not None]
    distances = [r.distance_m for r in results if r.distance_m is not None]
    # Find the nearest valid candidate.
    pool = repo.addresses_in_bbox(bbox_for_radius(central_address.lon, central_address.lat, 5000))
    d = distances_m(
        central_address.lon, central_address.lat, [p.lon for p in pool], [p.lat for p in pool]
    )
    nearest = min(
        (dist, p.rowid)
        for p, dist in zip(pool, d, strict=True)
        if 500 <= dist <= 5000 and p.department == "69"
    )[1]
    assert Counter(chosen)[nearest] < 10
    assert len(set(chosen)) > 150
    # Uniform over the ring area => median distance well above the minimum.
    distances.sort()
    assert distances[len(distances) // 2] > 2000


def test_determinism(repo: BanRepository, central_address: BanAddress) -> None:
    original = _orig(central_address)
    first = DonutMasker(repo, DonutParams(), KEY).mask(original, b"same")
    second = DonutMasker(repo, DonutParams(), KEY).mask(original, b"same")
    assert first == second
    other_keys = [
        DonutMasker(repo, DonutParams(), k).mask(original, b"same").address
        for k in (OTHER_KEY, b"another-key-0000000", b"yet-another-key-12345")
    ]
    assert any(addr != first.address for addr in other_keys)
    other_ck = [
        DonutMasker(repo, DonutParams(), KEY).mask(original, f"c{i}".encode()) for i in range(5)
    ]
    assert any(r.address != first.address for r in other_ck)


def test_same_department_constraint(repo: BanRepository) -> None:
    rows01 = repo.addresses_in_bbox(bbox_for_radius(4.85, 45.835, 3000), department="01")
    assert rows01
    origin = rows01[0]
    strict = DonutMasker(repo, DonutParams(min_candidates=5), KEY)
    loose = DonutMasker(repo, DonutParams(same_department=False), KEY)
    strict_deps = set()
    loose_deps = set()
    for i in range(40):
        ck = f"x{i}".encode()
        r1 = strict.mask(_orig(origin), ck)
        assert r1.address is not None
        strict_deps.add(r1.address.department)
        r2 = loose.mask(_orig(origin), ck)
        assert r2.address is not None
        loose_deps.add(r2.address.department)
    assert strict_deps == {"01"}
    assert "69" in loose_deps


def test_same_city_and_postcode(repo: BanRepository, central_address: BanAddress) -> None:
    city = DonutMasker(repo, DonutParams(same_city=True, min_candidates=5), KEY)
    cp = DonutMasker(repo, DonutParams(same_postcode=True, min_candidates=5), KEY)
    for i in range(20):
        r = city.mask(_orig(central_address), f"{i}".encode())
        assert r.address is not None
        assert r.address.code_insee == central_address.code_insee
        r = cp.mask(_orig(central_address), f"{i}".encode())
        assert r.address is not None
        assert r.address.code_postal == central_address.code_postal


def test_missing_coordinates(repo: BanRepository, central_address: BanAddress) -> None:
    masker = DonutMasker(repo, DonutParams(on_failure="nullify"), KEY)
    original = _orig(central_address)
    for missing in (
        OriginalAddress(None, original.lat, "69", None, None, None, None, None),
        OriginalAddress(original.lon, None, "69", None, None, None, None, None),
    ):
        with pytest.raises(NoCandidateError) as exc:
            masker.mask(missing, b"k")
        assert str(central_address.lon) not in str(exc.value)


def test_unknown_department_fails_closed(repo: BanRepository, central_address: BanAddress) -> None:
    original = OriginalAddress(
        central_address.lon, central_address.lat, None, None, None, None, None, None
    )
    with pytest.raises(NoCandidateError):
        DonutMasker(repo, DonutParams(), KEY).mask(original, b"k")
    with pytest.raises(NoCandidateError):
        DonutMasker(repo, DonutParams(same_city=True, same_department=False), KEY).mask(
            original, b"k"
        )


def test_abort(repo: BanRepository, rural_address: BanAddress) -> None:
    with pytest.raises(NoCandidateError) as exc:
        DonutMasker(repo, DonutParams(), KEY).mask(_orig(rural_address), b"k")
    message = str(exc.value)
    assert rural_address.nom_voie is not None
    assert rural_address.nom_voie not in message
    assert "69990" not in message


def test_expand_radius(repo: BanRepository, rural_address: BanAddress) -> None:
    # The rural commune is ~45 km from the dense area: 5 km * 2^4 = 80 km reaches it.
    params = DonutParams(on_failure="expand_radius", max_expansions=4)
    result = DonutMasker(repo, params, KEY).mask(_orig(rural_address), b"k")
    assert result.status == "moved"
    assert result.expansions >= 1
    assert result.distance_m is not None
    assert result.distance_m <= 5000 * 2**result.expansions
    # Not enough expansions: abort.
    with pytest.raises(NoCandidateError):
        DonutMasker(repo, DonutParams(on_failure="expand_radius", max_expansions=1), KEY).mask(
            _orig(rural_address), b"k"
        )


def test_city_centroid(repo: BanRepository, rural_address: BanAddress) -> None:
    result = DonutMasker(repo, DonutParams(on_failure="city_centroid"), KEY).mask(
        _orig(rural_address), b"k"
    )
    assert result.status == "city_centroid"
    assert result.address is None
    assert result.synthetic is not None
    assert result.synthetic.code_insee == "69990"
    assert result.synthetic.numero is None
    assert result.synthetic.nom_voie is None
    assert result.synthetic.region == ("84", "Auvergne-Rhône-Alpes")
    # Unknown commune: fail closed.
    orig = _orig(rural_address)
    unknown = OriginalAddress(orig.lon, orig.lat, "69", "69999", None, None, None, None)
    with pytest.raises(NoCandidateError):
        DonutMasker(repo, DonutParams(on_failure="city_centroid"), KEY).mask(unknown, b"k")


def test_nullify(repo: BanRepository, rural_address: BanAddress) -> None:
    result = DonutMasker(repo, DonutParams(on_failure="nullify"), KEY).mask(
        _orig(rural_address), b"k"
    )
    assert result.status == "nullified"
    assert result.address is None
    assert result.synthetic is None
    assert result.distance_m is None


def test_bbox_sampling_cap(
    repo: BanRepository, central_address: BanAddress, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(donut_module, "MAX_BBOX_ROWS", 300)
    masker = DonutMasker(repo, DonutParams(), KEY)
    first = masker.mask(_orig(central_address), b"cap")
    assert first == masker.mask(_orig(central_address), b"cap")
    assert first.status == "moved"
    assert first.candidates <= 300


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_distance_m": -1},
        {"min_distance_m": 5000, "max_distance_m": 500},
        {"min_candidates": 0},
        {"on_failure": "keep"},
        {"max_expansions": -1},
        {"expansion_factor": 1.0},
    ],
)
def test_invalid_params(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        DonutParams(**kwargs)  # type: ignore[arg-type]


def test_short_key_rejected(repo: BanRepository) -> None:
    with pytest.raises(ValueError):
        DonutMasker(repo, DonutParams(), b"short")
