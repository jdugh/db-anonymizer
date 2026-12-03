"""Safe execution of the ``mysql`` / ``mysqldump`` command-line clients.

* Credentials are passed only through ``--defaults-extra-file`` (first argument, mode 0600).
* stderr is captured in memory and reduced to a value-free diagnostic (never logged raw).
* Dumps are streamed: source -> filter -> target, without writing raw data to disk.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import logging
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from db_anonymizer.config import MySQLConnection
from db_anonymizer.credentials import connection_password, render_option_file, write_private_file
from db_anonymizer.errors import ExternalToolError
from db_anonymizer.sql_filter import SqlStreamFilter, sanitize_tool_error

log = logging.getLogger(__name__)

MYSQL = "mysql"
MYSQLDUMP = "mysqldump"

DUMP_BASE_OPTS = [
    "--single-transaction",
    "--quick",
    "--no-tablespaces",
    "--skip-triggers",
    "--skip-routines",
    "--skip-events",
    "--set-gtid-purged=OFF",
    "--hex-blob",
    "--default-character-set=utf8mb4",
    "--skip-lock-tables",
]


def require_binaries() -> None:
    missing = [b for b in (MYSQL, MYSQLDUMP) if shutil.which(b) is None]
    if missing:
        raise ExternalToolError(f"missing MySQL client binaries: {', '.join(missing)}")


@dataclass
class ClientContext:
    """An option file bound to one endpoint, created inside a private run directory."""

    conn: MySQLConnection
    option_file: Path

    def base_args(self, binary: str) -> list[str]:
        # --defaults-extra-file MUST be the first option.
        return [binary, f"--defaults-extra-file={self.option_file}"]


def make_client(conn: MySQLConnection, role: str, private_dir: Path) -> ClientContext:
    password = connection_password(conn, f"{role} password")
    path = write_private_file(private_dir, f"{role}.cnf", render_option_file(conn, password))
    return ClientContext(conn=conn, option_file=path)


class _StderrCollector(threading.Thread):
    def __init__(self, stream: IO[bytes]) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.data = bytearray()

    def run(self) -> None:
        for chunk in iter(lambda: self.stream.read(8192), b""):
            if len(self.data) < 64_000:
                self.data.extend(chunk)


def _popen(args: list[str], *, stdin: int | IO[bytes] | None = None,
           stdout: int | IO[bytes] | None = None) -> subprocess.Popen[bytes]:
    log.debug("running %s", " ".join(a if not a.startswith("--defaults") else "--defaults-..."
                                     for a in args[:2]))
    return subprocess.Popen(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE)  # noqa: S603


def _wait(proc: subprocess.Popen[bytes], collector: _StderrCollector, what: str,
          timeout_s: float | None) -> None:
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise ExternalToolError(f"{what}: timeout after {timeout_s}s") from None
    collector.join(timeout=5)
    if code != 0:
        raise ExternalToolError(f"{what} failed (exit {code}): "
                                f"{sanitize_tool_error(bytes(collector.data))}")


def run_sql(client: ClientContext, sql: str, *, database: str | None = None,
            timeout_s: float = 600) -> None:
    """Execute SQL text through the mysql client (used for imports of small scripts)."""
    args = [*client.base_args(MYSQL), "--batch", "--silent"]
    if database:
        args.append(database)
    proc = _popen(args, stdin=subprocess.PIPE)
    assert proc.stdin is not None and proc.stderr is not None
    collector = _StderrCollector(proc.stderr)
    collector.start()
    try:
        proc.stdin.write(sql.encode("utf-8"))
    finally:
        proc.stdin.close()
    _wait(proc, collector, "mysql", timeout_s)


_OBJECT_FLAGS = {"triggers": "--skip-triggers", "routines": "--skip-routines",
                 "events": "--skip-events"}


def dump_args(client: ClientContext, database: str, *, tables: list[str] | None = None,
              ignore_tables: list[str] | None = None, no_data: bool = False,
              include_objects: set[str] | None = None) -> list[str]:
    """mysqldump arguments. Source copies never include triggers/routines/events;
    destination backups include those that exist (``include_objects``) for exact rollback."""
    opts = list(DUMP_BASE_OPTS)
    for kind in include_objects or set():
        opts.remove(_OBJECT_FLAGS[kind])
        opts.append(f"--{kind}")
    args = [*client.base_args(MYSQLDUMP), *opts]
    if no_data:
        args.append("--no-data")
    for table in ignore_tables or []:
        args.append(f"--ignore-table={database}.{table}")
    args.append(database)
    args.extend(tables or [])
    return args


@dataclass
class StreamResult:
    bytes_written: int
    lines: int
    definers_removed: int


def stream_dump(dump_cmd: list[str], *, sink: Callable[[Iterator[bytes]], None],
                sql_filter: SqlStreamFilter | None, timeout_s: float) -> StreamResult:
    """Run mysqldump and pass its (filtered) output lines to ``sink``."""
    proc = _popen(dump_cmd, stdout=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    collector = _StderrCollector(proc.stderr)
    collector.start()
    written = 0

    def lines() -> Iterator[bytes]:
        nonlocal written
        assert proc.stdout is not None
        source: Iterator[bytes] = iter(proc.stdout.readline, b"")
        stream = sql_filter.filter(source) if sql_filter else source
        for line in stream:
            written += len(line)
            yield line

    try:
        sink(lines())
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
    _wait(proc, collector, "mysqldump", timeout_s)
    stats = sql_filter.stats if sql_filter else None
    return StreamResult(written, stats.lines if stats else 0,
                        stats.definers_removed if stats else 0)


def mysql_import_sink(client: ClientContext, database: str, timeout_s: float,
                      init_sql: str | None = None) -> Callable[[Iterator[bytes]], None]:
    """A sink that pipes lines into ``mysql <database>``."""

    def sink(lines: Iterator[bytes]) -> None:
        args = [*client.base_args(MYSQL), "--batch", "--silent", "--max-allowed-packet=1G",
                database]
        proc = _popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        assert proc.stdin is not None and proc.stderr is not None
        collector = _StderrCollector(proc.stderr)
        collector.start()
        try:
            if init_sql:
                proc.stdin.write(init_sql.encode() + b"\n")
            for line in lines:
                proc.stdin.write(line)
        except BrokenPipeError:
            pass  # the client exited early: its exit status / stderr explains why
        except BaseException:
            proc.kill()
            raise
        finally:
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.close()
        _wait(proc, collector, "mysql import", timeout_s)

    return sink


def file_lines(path: Path) -> Iterator[bytes]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as handle:
        yield from iter(handle.readline, b"")


@dataclass
class FileSinkResult:
    path: Path
    sha256: str
    size: int


def gzip_file_sink(path: Path) -> tuple[Callable[[Iterator[bytes]], None],
                                         Callable[[], FileSinkResult]]:
    """A sink writing gzip-compressed lines to ``path`` (0600) and computing its SHA-256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")

    def sink(lines: Iterator[bytes]) -> None:
        tmp.touch(mode=0o600)
        with gzip.open(tmp, "wb", compresslevel=6) as handle:
            for line in lines:
                handle.write(line)

    def commit() -> FileSinkResult:
        """Call only after the producer succeeded: publishes the file atomically."""
        tmp.replace(path)
        return FileSinkResult(path, sha256_file(path), path.stat().st_size)

    return sink, commit


def discard_partial(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.with_suffix(path.suffix + ".part").unlink()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_dump_file(path: Path) -> None:
    """Read the whole gzip file back and check mysqldump's completion marker."""
    tail = b""
    try:
        with gzip.open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                tail = (tail + chunk)[-4096:]
    except (OSError, EOFError) as exc:
        raise ExternalToolError(f"dump file is corrupted: {path.name}") from exc
    if b"-- Dump completed" not in tail:
        raise ExternalToolError(f"dump file is incomplete (no completion marker): {path.name}")
