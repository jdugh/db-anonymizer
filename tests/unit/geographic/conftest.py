from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from db_anonymizer.geographic.ban_repository import (
    BanAddress,
    BanRepository,
    IndexStats,
    build_index,
)
from db_anonymizer.geographic.spatial import bbox_for_radius

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "ban"
CENTER = (4.85, 45.75)
TEST_KEY = b"0123456789abcdef-test-key"


@pytest.fixture(scope="session")
def fixture_dir() -> Path:
    return FIXTURE_DIR


@pytest.fixture(scope="session")
def raw_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("ban_raw")
    for name in ("adresses-69.csv.gz", "adresses-01.csv.gz"):
        shutil.copy(FIXTURE_DIR / name, target / name)
    return target


@pytest.fixture(scope="session")
def built_index(raw_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> IndexStats:
    index_path = tmp_path_factory.mktemp("ban_index") / "ban.sqlite"
    return build_index(raw_dir, index_path)


@pytest.fixture
def repo(built_index: IndexStats) -> Iterator[BanRepository]:
    with BanRepository(built_index.index_path) as repository:
        yield repository


@pytest.fixture
def central_address(repo: BanRepository) -> BanAddress:
    """The indexed department-69 address closest to the dense-area center."""
    rows = repo.addresses_in_bbox(bbox_for_radius(*CENTER, 600), department="69")
    assert rows
    return min(rows, key=lambda a: (a.lon - CENTER[0]) ** 2 + (a.lat - CENTER[1]) ** 2)


@pytest.fixture
def rural_address(repo: BanRepository) -> BanAddress:
    commune = repo.commune("69990")
    assert commune is not None
    rows = repo.addresses_in_bbox(bbox_for_radius(commune.centroid_lon, commune.centroid_lat, 3000))
    rural = [a for a in rows if a.code_insee == "69990"]
    assert rural
    return rural[0]
