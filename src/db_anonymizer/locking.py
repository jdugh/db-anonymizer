"""Run lock (no concurrent executions) and persistent publication journal."""

from __future__ import annotations

import contextlib
import json
import os
import socket
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from db_anonymizer.errors import LockBusyError, SafetyError

LOCK_NAME = "db-anonymizer.lock"
JOURNAL_NAME = "publication.journal.json"


def _try_lock(handle: IO[str]) -> bool:
    if os.name == "nt":  # pragma: no cover - developer workstation only
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined,unused-ignore]
        return True
    except OSError:
        return False


@contextlib.contextmanager
def run_lock(workspace_dir: Path, run_id: str) -> Iterator[None]:
    """Exclusive, non-blocking lock held for the whole execution.

    The kernel releases a ``flock`` automatically if the process dies, so a crash never leaves
    a stale lock behind (the lock file content is informative only).
    """
    workspace_dir.mkdir(parents=True, exist_ok=True)
    path = workspace_dir / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    handle = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        handle.seek(0)  # the lock always covers byte 0 (msvcrt locks a byte range)
        if not _try_lock(handle):
            holder = "unknown"
            with contextlib.suppress(OSError):
                handle.seek(1)  # holder info is written after the locked byte
                holder = handle.read().strip() or "unknown"
            raise LockBusyError(f"another execution is running (lock held by: {holder[:200]})")
        handle.seek(0)
        handle.write(" " + json.dumps({"run_id": run_id, "pid": os.getpid(),
                                       "host": socket.gethostname(),
                                       "started": datetime.now(UTC).isoformat()}))
        handle.truncate()
        handle.flush()
        yield
    finally:
        handle.close()


class PublicationJournal:
    """Durable record of a destructive publication; blocks new syncs while state is uncertain.

    States: started -> backup_done -> destination_modified -> (published | restored |
    restore_failed). Anything else than ``published``/``restored`` left on disk means the
    destination state is uncertain.
    """

    SAFE_FINAL = frozenset({"published", "restored", "acknowledged"})

    def __init__(self, workspace_dir: Path) -> None:
        self.path = workspace_dir / JOURNAL_NAME

    def read(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"state": "corrupted"}
        return data if isinstance(data, dict) else {"state": "corrupted"}

    def ensure_clear(self) -> None:
        data = self.read()
        if data is not None and data.get("state") not in self.SAFE_FINAL:
            raise SafetyError(
                f"previous publication (run {data.get('run_id')}) ended in state "
                f"{data.get('state')!r}: the destination state is uncertain. Restore it "
                "('restore') or acknowledge ('cleanup --acknowledge-publication') first.")

    def write(self, **fields: Any) -> None:
        data = self.read() or {}
        if data.get("state") == "corrupted":
            data = {}
        data.update(fields)
        data["updated"] = datetime.now(UTC).isoformat()
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.path)

    def acknowledge(self) -> None:
        self.write(state="acknowledged")
