from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from db_anonymizer.geographic.ban_downloader import BanFileRecord, BanManifest, sha256_file
from db_anonymizer.geographic.ban_repository import (
    BanIndexError,
    BanRepository,
    IndexStats,
    build_index,
)
from db_anonymizer.geographic.spatial import bbox_for_radius, geodesic_distance_m

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "ban"
CENTER = (4.85, 45.75)


def test_build_stats(built_index: IndexStats) -> None:
    assert built_index.departments == ("01", "69")
    assert built_index.rows_skipped == 2  # rows without coordinates
    assert built_index.rows_indexed == built_index.rows_read - 2
    assert built_index.rows_indexed > 3000
    assert built_index.communes == 11
    assert not list(built_index.index_path.parent.glob(".*building"))


def test_metadata(repo: BanRepository) -> None:
    meta = repo.metadata()
    assert meta["schema_version"] == "1"
    assert meta["departments"] == "01,69"
    sources = json.loads(meta["source_sha256"])
    assert sources["69"] == sha256_file(FIXTURE_DIR / "adresses-69.csv.gz")
    assert "built_at" in meta


def test_bbox_query_and_department_filter(repo: BanRepository) -> None:
    bbox = bbox_for_radius(*CENTER, 2000)
    rows = repo.addresses_in_bbox(bbox)
    assert rows
    min_lon, min_lat, max_lon, max_lat = bbox
    for a in rows:
        assert min_lon - 1e-4 <= a.lon <= max_lon + 1e-4
        assert min_lat - 1e-4 <= a.lat <= max_lat + 1e-4
    assert [a.rowid for a in rows] == sorted(a.rowid for a in rows)
    ids = repo.ids_in_bbox(bbox)
    assert ids == [a.rowid for a in rows]
    only69 = repo.addresses_in_bbox(bbox, department="69")
    assert all(a.department == "69" for a in only69)
    assert repo.addresses_in_bbox(bbox, department="2A") == []


def test_bbox_query_is_complete(repo: BanRepository) -> None:
    """Every address within the radius is returned by the bbox query."""
    radius = 3000.0
    inside_bbox = {a.rowid for a in repo.addresses_in_bbox(bbox_for_radius(*CENTER, radius))}
    wide = repo.addresses_in_bbox(bbox_for_radius(*CENTER, radius * 3))
    within = {a.rowid for a in wide if geodesic_distance_m(*CENTER, a.lon, a.lat) <= radius}
    assert within
    assert within <= inside_bbox


def test_get_commune_and_region(repo: BanRepository) -> None:
    first = repo.get(1)
    assert first is not None
    assert repo.get_many([first.rowid]) == [first]
    assert repo.get(10**9) is None
    assert first.region == ("84", "Auvergne-Rhône-Alpes")
    commune = repo.commune(first.code_insee or "")
    assert commune is not None
    assert commune.n_addresses > 0
    assert commune.code_postal
    assert repo.commune("99999") is None


def test_repository_is_read_only(repo: BanRepository) -> None:
    with pytest.raises(sqlite3.OperationalError):
        repo._conn.execute("DELETE FROM addresses")


def test_missing_or_invalid_index(tmp_path: Path) -> None:
    with pytest.raises(BanIndexError):
        BanRepository(tmp_path / "missing.sqlite")
    bogus = tmp_path / "bogus.sqlite"
    bogus.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(BanIndexError):
        BanRepository(bogus)


def test_build_selected_department_and_manifest_check(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    shutil.copy(FIXTURE_DIR / "adresses-01.csv.gz", raw / "adresses-01.csv.gz")
    stats = build_index(raw, tmp_path / "idx.sqlite", departments=["01"])
    assert stats.departments == ("01",)

    record = BanFileRecord("01", "https://x", "0" * 64, 1, None, None, "now", 1)
    manifest = BanManifest(base_url="https://x", updated_at="now", files={"01": record})
    (raw / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    target = tmp_path / "idx2.sqlite"
    with pytest.raises(BanIndexError):
        build_index(raw, target)
    assert not target.exists()


def test_build_errors(tmp_path: Path) -> None:
    with pytest.raises(BanIndexError):
        build_index(tmp_path, tmp_path / "x.sqlite")
    with pytest.raises(BanIndexError):
        build_index(tmp_path, tmp_path / "x.sqlite", departments=["69"])
    with pytest.raises(ValueError):
        build_index(tmp_path, tmp_path / "x.sqlite", departments=["../69"])
    (tmp_path / "adresses-69.csv.gz").write_bytes(b"garbage")
    with pytest.raises(BanIndexError):
        build_index(tmp_path, tmp_path / "x.sqlite")
    assert not (tmp_path / "x.sqlite").exists()
