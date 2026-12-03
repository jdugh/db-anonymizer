"""Download and verify per-department BAN CSV files (Licence Ouverte 2.0).

Each file is streamed to a temporary file, verified (gzip integrity, exact
header, ``Content-Length`` when present), hashed (SHA-256) and atomically
renamed. A ``manifest.json`` tracks the dataset version (ETag, Last-Modified,
download date, hash, row count) of every department.
"""

from __future__ import annotations

import contextlib
import csv
import gzip
import hashlib
import json
import os
import re
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

DEFAULT_BASE_URL = "https://adresse.data.gouv.fr/data/ban/adresses/latest/csv"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
LICENSE = "Licence Ouverte 2.0"
DEFAULT_MAX_BYTES = 2 * 1024**3
_CHUNK = 1024 * 1024

BAN_HEADER: tuple[str, ...] = (
    "id",
    "id_fantoir",
    "numero",
    "rep",
    "nom_voie",
    "code_postal",
    "code_insee",
    "nom_commune",
    "code_insee_ancienne_commune",
    "nom_ancienne_commune",
    "x",
    "y",
    "lon",
    "lat",
    "type_position",
    "alias",
    "nom_ld",
    "libelle_acheminement",
    "nom_afnor",
    "source_position",
    "source_nom_voie",
    "certification_commune",
    "cad_parcelles",
)

# Metropolitan 01-95 (no "20", Corsica is 2A/2B) and overseas 971-978.
_DEPARTMENT_RE = re.compile(r"^(?:0[1-9]|1\d|2[1-9AB]|[3-8]\d|9[0-5]|97[1-8])$")


class BanDownloadError(Exception):
    """A BAN file could not be downloaded or failed verification."""


class ResponseLike(Protocol):
    """Subset of ``http.client.HTTPResponse`` used by the downloader."""

    @property
    def headers(self) -> Any: ...

    def read(self, amt: int | None = None, /) -> bytes: ...

    def close(self) -> None: ...


Opener = Callable[[urllib.request.Request, float], ResponseLike]


def validate_department(dep: str) -> str:
    """Return the normalized department code or raise ``ValueError``.

    Strict whitelist: prevents path traversal and URL injection.
    """
    if not isinstance(dep, str):
        raise ValueError("department code must be a string")
    code = dep.upper()
    if not _DEPARTMENT_RE.fullmatch(code):
        raise ValueError(f"invalid department code: {dep!r}")
    return code


def ban_filename(dep: str) -> str:
    return f"adresses-{validate_department(dep)}.csv.gz"


@dataclass
class BanFileRecord:
    department: str
    url: str
    sha256: str
    size: int
    etag: str | None
    last_modified: str | None
    downloaded_at: str
    rows: int


@dataclass
class BanManifest:
    base_url: str
    updated_at: str
    files: dict[str, BanFileRecord] = field(default_factory=dict)
    version: int = MANIFEST_VERSION
    license: str = LICENSE

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "source": "Base Adresse Nationale",
            "license": self.license,
            "base_url": self.base_url,
            "updated_at": self.updated_at,
            "files": {dep: asdict(rec) for dep, rec in sorted(self.files.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BanManifest:
        files_raw = data.get("files", {})
        if not isinstance(files_raw, dict):
            raise BanDownloadError("manifest 'files' must be an object")
        files = {validate_department(dep): BanFileRecord(**rec) for dep, rec in files_raw.items()}
        return cls(
            base_url=str(data.get("base_url", DEFAULT_BASE_URL)),
            updated_at=str(data.get("updated_at", "")),
            files=files,
            version=int(data.get("version", MANIFEST_VERSION)),
            license=str(data.get("license", LICENSE)),
        )


def load_manifest(raw_dir: Path) -> BanManifest | None:
    """Load ``manifest.json`` from ``raw_dir``; ``None`` when absent."""
    path = Path(raw_dir) / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BanDownloadError("unreadable BAN manifest") from exc
    if not isinstance(data, dict):
        raise BanDownloadError("BAN manifest must be a JSON object")
    try:
        return BanManifest.from_dict(data)
    except (TypeError, ValueError) as exc:
        raise BanDownloadError("invalid BAN manifest") from exc


def _write_manifest(raw_dir: Path, manifest: BanManifest) -> None:
    path = raw_dir / MANIFEST_NAME
    tmp = raw_dir / f".{MANIFEST_NAME}.part"
    tmp.write_text(json.dumps(manifest.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _default_opener(request: urllib.request.Request, timeout: float) -> ResponseLike:
    response: ResponseLike = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310
    return response


def verify_ban_gzip(path: Path) -> int:
    """Check gzip integrity (full decompression + CRC) and the exact header.

    Returns the number of data rows.
    """
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh, delimiter=";")
            header = next(reader, None)
            if header is None:
                raise BanDownloadError("empty BAN file")
            if header and header[0].startswith("﻿"):
                header[0] = header[0][1:]
            if tuple(header) != BAN_HEADER:
                raise BanDownloadError("unexpected BAN CSV header")
            rows = 0
            for _ in reader:
                rows += 1
            return rows
    except (gzip.BadGzipFile, EOFError, zlib.error, UnicodeDecodeError, csv.Error) as exc:
        raise BanDownloadError("corrupted BAN file (gzip/CSV)") from exc


def _parse_content_length(value: Any) -> int | None:
    if value is None:
        return None
    try:
        length = int(str(value).strip())
    except ValueError as exc:
        raise BanDownloadError("invalid Content-Length header") from exc
    if length < 0:
        raise BanDownloadError("invalid Content-Length header")
    return length


def _download_one(
    dep: str,
    raw_dir: Path,
    *,
    base_url: str,
    timeout_s: int,
    opener: Opener,
    max_bytes: int,
) -> BanFileRecord:
    filename = ban_filename(dep)
    url = f"{base_url.rstrip('/')}/{filename}"
    final = raw_dir / filename
    tmp = raw_dir / f".{filename}.part"
    request = urllib.request.Request(url, headers={"User-Agent": "db-anonymizer"})  # noqa: S310
    digest = hashlib.sha256()
    size = 0
    try:
        try:
            response = opener(request, float(timeout_s))
        except OSError as exc:
            raise BanDownloadError(f"download failed for department {dep}") from exc
        try:
            status = getattr(response, "status", 200)
            if isinstance(status, int) and status != 200:
                raise BanDownloadError(f"unexpected HTTP status {status} for department {dep}")
            headers = response.headers
            expected = _parse_content_length(headers.get("Content-Length"))
            etag = headers.get("ETag")
            last_modified = headers.get("Last-Modified")
            with open(tmp, "wb") as out:
                while True:
                    chunk = response.read(_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise BanDownloadError(f"file too large for department {dep}")
                    digest.update(chunk)
                    out.write(chunk)
        except OSError as exc:
            raise BanDownloadError(f"download interrupted for department {dep}") from exc
        finally:
            response.close()
        if expected is not None and expected != size:
            raise BanDownloadError(f"size mismatch for department {dep}")
        rows = verify_ban_gzip(tmp)
        os.replace(tmp, final)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return BanFileRecord(
        department=dep,
        url=url,
        sha256=digest.hexdigest(),
        size=size,
        etag=str(etag) if etag is not None else None,
        last_modified=str(last_modified) if last_modified is not None else None,
        downloaded_at=datetime.now(UTC).isoformat(timespec="seconds"),
        rows=rows,
    )


def download_departments(
    departments: list[str],
    raw_dir: Path,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: int = 120,
    opener: Opener | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> BanManifest:
    """Download, verify and register the given departments; return the manifest.

    All department codes are validated before any network access. The manifest
    is rewritten (atomically) after each successful department.
    """
    deps = [validate_department(d) for d in departments]
    if not deps:
        raise ValueError("at least one department is required")
    if not base_url.startswith("https://"):
        raise ValueError("BAN base URL must use https")
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(raw_dir) or BanManifest(base_url=base_url, updated_at="")
    manifest.base_url = base_url
    use_opener: Opener = opener if opener is not None else _default_opener
    for dep in dict.fromkeys(deps):
        record = _download_one(
            dep,
            raw_dir,
            base_url=base_url,
            timeout_s=timeout_s,
            opener=use_opener,
            max_bytes=max_bytes,
        )
        manifest.files[dep] = record
        manifest.updated_at = record.downloaded_at
        _write_manifest(raw_dir, manifest)
    return manifest


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "BAN_HEADER",
    "DEFAULT_BASE_URL",
    "BanDownloadError",
    "BanFileRecord",
    "BanManifest",
    "Opener",
    "ResponseLike",
    "ban_filename",
    "download_departments",
    "load_manifest",
    "sha256_file",
    "validate_department",
    "verify_ban_gzip",
]
