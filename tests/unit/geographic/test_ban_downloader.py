from __future__ import annotations

import gzip
import hashlib
import io
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from db_anonymizer.geographic.ban_downloader import (
    BAN_HEADER,
    BanDownloadError,
    ResponseLike,
    download_departments,
    load_manifest,
    validate_department,
)


class FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str], status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.headers = headers
        self.status = status
        self.closed = False

    def read(self, amt: int | None = None, /) -> bytes:
        return self._buf.read(amt)

    def close(self) -> None:
        self.closed = True


class FakeOpener:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None, status: int = 200):
        self.body = body
        self.headers = (
            headers
            if headers is not None
            else {
                "Content-Length": str(len(body)),
                "ETag": '"abc"',
                "Last-Modified": "Mon, 01 Dec 2026 00:00:00 GMT",
            }
        )
        self.status = status
        self.urls: list[str] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> ResponseLike:
        self.urls.append(request.full_url)
        return FakeResponse(self.body, self.headers, self.status)


def _gz(text: str) -> bytes:
    return gzip.compress(text.encode("utf-8"), mtime=0)


def _valid_body(rows: int = 3) -> bytes:
    lines = [";".join(BAN_HEADER)]
    for i in range(rows):
        cols: list[str] = [""] * len(BAN_HEADER)
        cols[0] = f"69901_0001_{i:05d}"
        cols[12], cols[13] = "4.85", "45.75"
        lines.append(";".join(cols))
    return _gz("\n".join(lines) + "\n")


def test_download_success(tmp_path: Path) -> None:
    body = _valid_body(3)
    opener = FakeOpener(body)
    manifest = download_departments(["69"], tmp_path, opener=opener)
    assert opener.urls == [
        "https://adresse.data.gouv.fr/data/ban/adresses/latest/csv/adresses-69.csv.gz"
    ]
    record = manifest.files["69"]
    assert record.sha256 == hashlib.sha256(body).hexdigest()
    assert record.size == len(body)
    assert record.rows == 3
    assert record.etag == '"abc"'
    assert record.last_modified is not None
    assert (tmp_path / "adresses-69.csv.gz").read_bytes() == body
    assert not list(tmp_path.glob(".*part"))
    loaded = load_manifest(tmp_path)
    assert loaded is not None
    assert loaded.files["69"] == record
    data = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert data["license"] == "Licence Ouverte 2.0"


def test_download_merges_manifest(tmp_path: Path) -> None:
    download_departments(["69"], tmp_path, opener=FakeOpener(_valid_body()))
    manifest = download_departments(["2a"], tmp_path, opener=FakeOpener(_valid_body(1)))
    assert set(manifest.files) == {"69", "2A"}


def test_download_without_content_length(tmp_path: Path) -> None:
    manifest = download_departments(["01"], tmp_path, opener=FakeOpener(_valid_body(), {}))
    assert manifest.files["01"].etag is None


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (b"not a gzip file at all", None),
        (_valid_body()[:-10], None),  # truncated gzip
        (_gz("a;b;c\n1;2;3\n"), None),  # wrong header
        (_gz(""), None),  # empty
        (_valid_body(), {"Content-Length": "999999"}),  # size mismatch
        (_valid_body(), {"Content-Length": "abc"}),
    ],
)
def test_download_failures_leave_nothing(
    tmp_path: Path, body: bytes, headers: dict[str, str] | None
) -> None:
    with pytest.raises(BanDownloadError):
        download_departments(["69"], tmp_path, opener=FakeOpener(body, headers))
    assert not (tmp_path / "adresses-69.csv.gz").exists()
    assert not list(tmp_path.glob(".*part"))
    assert load_manifest(tmp_path) is None


def test_download_http_status_and_oserror(tmp_path: Path) -> None:
    with pytest.raises(BanDownloadError):
        download_departments(["69"], tmp_path, opener=FakeOpener(_valid_body(), status=500))

    def failing(request: urllib.request.Request, timeout: float) -> Any:
        raise OSError("network down")

    with pytest.raises(BanDownloadError):
        download_departments(["69"], tmp_path, opener=failing)


def test_download_max_bytes(tmp_path: Path) -> None:
    with pytest.raises(BanDownloadError):
        download_departments(["69"], tmp_path, opener=FakeOpener(_valid_body()), max_bytes=10)


@pytest.mark.parametrize(
    "bad", ["../x", "20", "00", "96", "6", "690", "69/../01", "2C", "979", "69\n", " 69", ""]
)
def test_invalid_department_rejected_before_network(tmp_path: Path, bad: str) -> None:
    opener = FakeOpener(_valid_body())
    with pytest.raises(ValueError):
        download_departments([bad], tmp_path, opener=opener)
    assert opener.urls == []


def test_validate_department_ok() -> None:
    for dep in ("01", "19", "21", "2A", "2b", "69", "95", "971", "976"):
        assert validate_department(dep) == dep.upper()


def test_https_required(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        download_departments(
            ["69"], tmp_path, base_url="http://example.test", opener=FakeOpener(b"")
        )


def test_corrupted_manifest(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(BanDownloadError):
        load_manifest(tmp_path)
