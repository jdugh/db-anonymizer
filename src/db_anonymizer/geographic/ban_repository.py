"""Local BAN index: SQLite + R*Tree, built by streaming the department CSV files.

The index is persistent, opened read-only at runtime and never loaded in memory
as a whole. Rows without coordinates are skipped.
"""

from __future__ import annotations

import contextlib
import csv
import gzip
import json
import math
import os
import re
import sqlite3
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from db_anonymizer.geographic.ban_downloader import (
    BAN_HEADER,
    BanManifest,
    load_manifest,
    sha256_file,
    validate_department,
)
from db_anonymizer.geographic.regions import department_from_insee, region_for_department
from db_anonymizer.geographic.spatial import BBox

SCHEMA_VERSION = "1"
_BATCH = 10_000
_IN_CHUNK = 500
_FILE_RE = re.compile(r"^adresses-([0-9AB]{2,3})\.csv\.gz$")

_ADDRESS_COLUMNS = (
    "rowid, ban_id, numero, rep, nom_voie, code_postal, code_insee, nom_commune, "
    "department, lon, lat, street_norm"
)

_SCHEMA = """
CREATE TABLE addresses (
    rowid INTEGER PRIMARY KEY,
    ban_id TEXT,
    numero TEXT,
    rep TEXT,
    nom_voie TEXT,
    code_postal TEXT,
    code_insee TEXT,
    nom_commune TEXT,
    department TEXT NOT NULL,
    lon REAL NOT NULL,
    lat REAL NOT NULL,
    street_norm TEXT NOT NULL
);
CREATE VIRTUAL TABLE addresses_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);
CREATE TABLE communes (
    code_insee TEXT PRIMARY KEY,
    nom_commune TEXT,
    department TEXT NOT NULL,
    centroid_lon REAL NOT NULL,
    centroid_lat REAL NOT NULL,
    n_addresses INTEGER NOT NULL,
    code_postal TEXT
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_POST_LOAD = """
CREATE INDEX idx_addresses_cp_street ON addresses(code_postal, street_norm, numero);
CREATE INDEX idx_addresses_insee_street ON addresses(code_insee, street_norm, numero);
CREATE INDEX idx_addresses_ban_id ON addresses(ban_id);
INSERT INTO communes (code_insee, nom_commune, department, centroid_lon, centroid_lat,
                      n_addresses, code_postal)
SELECT c.code_insee, min(c.nom_commune), min(c.department), avg(c.lon), avg(c.lat), count(*),
       (SELECT a2.code_postal FROM addresses a2 WHERE a2.code_insee = c.code_insee
        GROUP BY a2.code_postal ORDER BY count(*) DESC, a2.code_postal LIMIT 1)
FROM addresses c WHERE c.code_insee IS NOT NULL AND c.code_insee <> ''
GROUP BY c.code_insee;
"""


class BanIndexError(Exception):
    """The BAN index could not be built or opened."""


@dataclass(frozen=True)
class BanAddress:
    rowid: int
    ban_id: str | None
    numero: str | None
    rep: str | None
    nom_voie: str | None
    code_postal: str | None
    code_insee: str | None
    nom_commune: str | None
    department: str
    lon: float
    lat: float
    street_norm: str = ""

    @property
    def region(self) -> tuple[str, str] | None:
        return region_for_department(self.department)


@dataclass(frozen=True)
class Commune:
    code_insee: str
    nom_commune: str | None
    department: str
    centroid_lon: float
    centroid_lat: float
    n_addresses: int
    code_postal: str | None = None

    @property
    def region(self) -> tuple[str, str] | None:
        return region_for_department(self.department)


@dataclass(frozen=True)
class IndexStats:
    index_path: Path
    departments: tuple[str, ...]
    rows_read: int
    rows_indexed: int
    rows_skipped: int
    communes: int
    built_at: str


def _none_if_empty(value: str) -> str | None:
    value = value.strip()
    return value or None


def _parse_coord(value: str, low: float, high: float) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number) or not low <= number <= high:
        return None
    return number


def _discover_departments(raw_dir: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(raw_dir.iterdir()):
        match = _FILE_RE.fullmatch(path.name)
        if match:
            with contextlib.suppress(ValueError):
                found.append(validate_department(match.group(1)))
    return found


def _iter_rows(path: Path, dep: str) -> Iterator[tuple[object, ...] | None]:
    """Yield row tuples ready for insertion (without rowid), ``None`` for skipped rows."""
    # Local import: geocoder imports this module.
    from db_anonymizer.geographic.geocoder import normalize_street

    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh, delimiter=";")
        header = next(reader, None)
        if header and header[0].startswith("﻿"):
            header[0] = header[0][1:]
        if header is None or tuple(header) != BAN_HEADER:
            raise BanIndexError(f"unexpected header in BAN file of department {dep}")
        idx = {name: i for i, name in enumerate(BAN_HEADER)}
        width = len(BAN_HEADER)
        for row in reader:
            if len(row) != width:
                yield None
                continue
            lon = _parse_coord(row[idx["lon"]], -180.0, 180.0)
            lat = _parse_coord(row[idx["lat"]], -90.0, 90.0)
            if lon is None or lat is None:
                yield None
                continue
            insee = _none_if_empty(row[idx["code_insee"]])
            department = dep
            if insee is not None:
                with contextlib.suppress(ValueError):
                    department = department_from_insee(insee)
            nom_voie = _none_if_empty(row[idx["nom_voie"]])
            yield (
                _none_if_empty(row[idx["id"]]),
                _none_if_empty(row[idx["numero"]]),
                _none_if_empty(row[idx["rep"]]),
                nom_voie,
                _none_if_empty(row[idx["code_postal"]]),
                insee,
                _none_if_empty(row[idx["nom_commune"]]),
                department,
                lon,
                lat,
                normalize_street(nom_voie or ""),
            )


def build_index(
    raw_dir: Path, index_path: Path, departments: list[str] | None = None
) -> IndexStats:
    """Build the SQLite/R*Tree index from ``raw_dir`` atomically (temp file + rename)."""
    raw_dir = Path(raw_dir)
    index_path = Path(index_path)
    deps = (
        [validate_department(d) for d in departments]
        if departments is not None
        else _discover_departments(raw_dir)
    )
    deps = list(dict.fromkeys(deps))
    if not deps:
        raise BanIndexError("no BAN department file to index")
    manifest = load_manifest(raw_dir)
    sources = _verify_sources(raw_dir, deps, manifest)

    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = index_path.with_name(f".{index_path.name}.building")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    try:
        conn = sqlite3.connect(tmp)
        try:
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA synchronous=OFF")
            conn.executescript(_SCHEMA)
            rows_read, rows_indexed = _load_rows(conn, raw_dir, deps)
            conn.executescript(_POST_LOAD)
            built_at = datetime.now(UTC).isoformat(timespec="seconds")
            communes = int(conn.execute("SELECT count(*) FROM communes").fetchone()[0])
            meta = {
                "schema_version": SCHEMA_VERSION,
                "built_at": built_at,
                "departments": ",".join(deps),
                "source_sha256": json.dumps(sources, sort_keys=True),
                "rows": str(rows_indexed),
                "license": "Licence Ouverte 2.0",
            }
            if manifest is not None:
                dataset = {d: manifest.files[d].last_modified for d in deps if d in manifest.files}
                meta["source_last_modified"] = json.dumps(dataset, sort_keys=True)
            conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", meta.items())
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp, index_path)
    except _BUILD_ERRORS as exc:
        raise BanIndexError("failed to build the BAN index") from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return IndexStats(
        index_path=index_path,
        departments=tuple(deps),
        rows_read=rows_read,
        rows_indexed=rows_indexed,
        rows_skipped=rows_read - rows_indexed,
        communes=communes,
        built_at=built_at,
    )


_BUILD_ERRORS = (
    OSError,
    EOFError,
    zlib.error,
    gzip.BadGzipFile,
    UnicodeDecodeError,
    csv.Error,
    sqlite3.Error,
)


def _verify_sources(raw_dir: Path, deps: list[str], manifest: BanManifest | None) -> dict[str, str]:
    """Return ``{department: sha256}``; refuse files that differ from the manifest."""
    sources: dict[str, str] = {}
    for dep in deps:
        path = raw_dir / f"adresses-{dep}.csv.gz"
        if not path.is_file():
            raise BanIndexError(f"missing BAN file for department {dep}")
        sha = sha256_file(path)
        if manifest is not None and dep in manifest.files and manifest.files[dep].sha256 != sha:
            raise BanIndexError(f"SHA-256 mismatch with manifest for department {dep}")
        sources[dep] = sha
    return sources


def _load_rows(conn: sqlite3.Connection, raw_dir: Path, deps: list[str]) -> tuple[int, int]:
    """Stream every department file into the database; return (rows_read, rows_indexed)."""
    rows_read = rows_indexed = rowid = 0
    for dep in deps:
        batch: list[tuple[object, ...]] = []
        for item in _iter_rows(raw_dir / f"adresses-{dep}.csv.gz", dep):
            rows_read += 1
            if item is None:
                continue
            rowid += 1
            batch.append((rowid, *item))
            if len(batch) >= _BATCH:
                _flush(conn, batch)
                rows_indexed += len(batch)
                batch = []
        if batch:
            _flush(conn, batch)
            rows_indexed += len(batch)
    return rows_read, rows_indexed


def _flush(conn: sqlite3.Connection, batch: list[tuple[object, ...]]) -> None:
    marks = ",".join("?" * 12)
    conn.executemany(f"INSERT INTO addresses({_ADDRESS_COLUMNS}) VALUES ({marks})", batch)
    conn.executemany(
        "INSERT INTO addresses_rtree(id, min_lon, max_lon, min_lat, max_lat) VALUES (?,?,?,?,?)",
        [(r[0], r[9], r[9], r[10], r[10]) for r in batch],
    )


def _to_address(row: Any) -> BanAddress:
    return BanAddress(
        rowid=int(row[0]),
        ban_id=row[1],
        numero=row[2],
        rep=row[3],
        nom_voie=row[4],
        code_postal=row[5],
        code_insee=row[6],
        nom_commune=row[7],
        department=str(row[8]),
        lon=float(row[9]),
        lat=float(row[10]),
        street_norm=str(row[11]),
    )


class BanRepository:
    """Read-only access to a BAN index built by :func:`build_index`."""

    def __init__(self, index_path: Path) -> None:
        path = Path(index_path)
        if not path.is_file():
            raise BanIndexError("BAN index not found; build it first")
        self._conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            meta = self.metadata()
        except sqlite3.DatabaseError as exc:
            self._conn.close()
            raise BanIndexError("invalid BAN index file") from exc
        if meta.get("schema_version") != SCHEMA_VERSION:
            self._conn.close()
            raise BanIndexError("unsupported BAN index schema version; rebuild it")

    def metadata(self) -> dict[str, str]:
        return {str(k): str(v) for k, v in self._conn.execute("SELECT key, value FROM meta")}

    def addresses_in_bbox(self, bbox: BBox, department: str | None = None) -> list[BanAddress]:
        min_lon, min_lat, max_lon, max_lat = bbox
        sql = (
            f"SELECT {', '.join('a.' + c.strip() for c in _ADDRESS_COLUMNS.split(','))} "
            "FROM addresses_rtree r JOIN addresses a ON a.rowid = r.id "
            "WHERE r.max_lon >= ? AND r.min_lon <= ? AND r.max_lat >= ? AND r.min_lat <= ?"
        )
        params: list[object] = [min_lon, max_lon, min_lat, max_lat]
        if department is not None:
            sql += " AND a.department = ?"
            params.append(department)
        sql += " ORDER BY a.rowid"
        return [_to_address(row) for row in self._conn.execute(sql, params)]

    def ids_in_bbox(self, bbox: BBox) -> list[int]:
        """Row ids in the bbox (cheap: R*Tree only), sorted ascending."""
        min_lon, min_lat, max_lon, max_lat = bbox
        cur = self._conn.execute(
            "SELECT id FROM addresses_rtree "
            "WHERE max_lon >= ? AND min_lon <= ? AND max_lat >= ? AND min_lat <= ? ORDER BY id",
            (min_lon, max_lon, min_lat, max_lat),
        )
        return [int(r[0]) for r in cur]

    def get_many(self, rowids: Sequence[int]) -> list[BanAddress]:
        """Fetch addresses by row id, returned in ascending row id order."""
        result: list[BanAddress] = []
        ids = sorted(set(rowids))
        for start in range(0, len(ids), _IN_CHUNK):
            chunk = ids[start : start + _IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            cur = self._conn.execute(
                f"SELECT {_ADDRESS_COLUMNS} FROM addresses WHERE rowid IN ({marks})", chunk
            )
            result.extend(_to_address(row) for row in cur)
        result.sort(key=lambda a: a.rowid)
        return result

    def get(self, rowid: int) -> BanAddress | None:
        row = self._conn.execute(
            f"SELECT {_ADDRESS_COLUMNS} FROM addresses WHERE rowid = ?", (rowid,)
        ).fetchone()
        return _to_address(row) if row else None

    def find_street(
        self,
        street_norm: str,
        *,
        code_insee: str | None = None,
        code_postal: str | None = None,
    ) -> list[BanAddress]:
        """Addresses of a normalized street within a commune (INSEE) or postcode."""
        if code_insee:
            where, key = "code_insee = ?", code_insee
        elif code_postal:
            where, key = "code_postal = ?", code_postal
        else:
            raise ValueError("code_insee or code_postal is required")
        cur = self._conn.execute(
            f"SELECT {_ADDRESS_COLUMNS} FROM addresses WHERE {where} AND street_norm = ? "
            "ORDER BY rowid",
            (key, street_norm),
        )
        return [_to_address(row) for row in cur]

    def commune(self, code_insee: str) -> Commune | None:
        row = self._conn.execute(
            "SELECT code_insee, nom_commune, department, centroid_lon, centroid_lat, "
            "n_addresses, code_postal FROM communes WHERE code_insee = ?",
            (code_insee,),
        ).fetchone()
        if row is None:
            return None
        return Commune(
            code_insee=str(row[0]),
            nom_commune=row[1],
            department=str(row[2]),
            centroid_lon=float(row[3]),
            centroid_lat=float(row[4]),
            n_addresses=int(row[5]),
            code_postal=row[6],
        )

    def communes(self) -> list[Commune]:
        codes = [str(r[0]) for r in self._conn.execute("SELECT code_insee FROM communes")]
        return [c for c in (self.commune(code) for code in codes) if c is not None]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
