"""Destination backups (before publication) and protected restore.

Backups are gzip-compressed mysqldump files with a SHA-256 manifest, fully re-read after
writing, optionally encrypted with ``age`` to public recipients (the private identity needed
to decrypt is kept off the server), and rotated according to ``backup.retention_count``.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from db_anonymizer.config import AppConfig, MySQLConnection
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.errors import ExternalToolError, SafetyError
from db_anonymizer.mysql_tools import (
    ClientContext,
    discard_partial,
    dump_args,
    file_lines,
    gzip_file_sink,
    mysql_import_sink,
    sha256_file,
    stream_dump,
    verify_dump_file,
)
from db_anonymizer.sql_filter import SqlStreamFilter

log = logging.getLogger(__name__)


@dataclass
class BackupRecord:
    backup_id: str
    project: str
    destination: str
    file: str
    sha256: str
    size: int
    created: str
    encrypted: bool
    kind: str = "destination-backup"


def _safe_child(base: Path, name: str) -> Path:
    path = (base / name).resolve()
    if not path.is_relative_to(base.resolve()):
        raise SafetyError(f"path escapes {base}: {name}")
    return path


def check_free_space(directory: Path, needed_bytes: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(directory).free
    if free < needed_bytes:
        raise SafetyError(f"not enough free space in {directory}: {free // 2**20} MiB available, "
                          f"{needed_bytes // 2**20} MiB required")


def estimate_size(db: Database, database: str) -> int:
    value = db.scalar("SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) FROM "
                      "information_schema.TABLES WHERE TABLE_SCHEMA=%s", (database,))
    return int(value or 0)


def _age_encrypt(path: Path, recipients_file: Path) -> Path:
    if shutil.which("age") is None:
        raise ExternalToolError("backup encryption requested but the 'age' binary is missing")
    out = path.with_suffix(path.suffix + ".age")
    proc = subprocess.run(["age", "-R", str(recipients_file), "-o", str(out), str(path)],  # noqa: S603,S607
                          capture_output=True, check=False)
    if proc.returncode != 0:
        raise ExternalToolError("age encryption failed")
    path.unlink()
    out.chmod(0o600)
    return out


def create_backup(cfg: AppConfig, client: ClientContext, run_id: str, timeout_s: int,
                  estimated_bytes: int) -> BackupRecord:
    dest = cfg.destination
    assert dest is not None
    base = cfg.paths.backups_dir / cfg.project
    check_free_space(base, int(estimated_bytes * cfg.backup.min_free_space_factor) + 2**20)
    backup_id = f"{run_id}-{dest.database}"
    path = _safe_child(base, f"{backup_id}.sql.gz")
    sink, commit = gzip_file_sink(path)
    try:
        stream_dump(dump_args(client, dest.database), sink=sink,
                    sql_filter=SqlStreamFilter(), timeout_s=timeout_s)
    except BaseException:
        discard_partial(path)
        raise
    result = commit()
    verify_dump_file(path)  # full read-back: the backup must be usable before we go on
    final_path, encrypted = path, False
    if cfg.backup.encryption == "age":
        assert cfg.backup.age_recipients_file is not None
        final_path = _age_encrypt(path, cfg.resolve(cfg.backup.age_recipients_file))
        encrypted = True
    record = BackupRecord(
        backup_id=backup_id, project=cfg.project, destination=dest.label,
        file=final_path.name, sha256=sha256_file(final_path) if encrypted else result.sha256,
        size=final_path.stat().st_size, created=datetime.now(UTC).isoformat(),
        encrypted=encrypted,
    )
    manifest = _safe_child(base, f"{backup_id}.json")
    manifest.write_text(json.dumps(asdict(record), indent=2), encoding="utf-8")
    log.info("destination backup created: %s (%d bytes)", record.file, record.size)
    apply_retention(base, cfg.backup.retention_count)
    return record


def list_backups(cfg: AppConfig) -> list[BackupRecord]:
    base = cfg.paths.backups_dir / cfg.project
    records = []
    for manifest in sorted(base.glob("*.json")):
        try:
            records.append(BackupRecord(**json.loads(manifest.read_text(encoding="utf-8"))))
        except (OSError, TypeError, json.JSONDecodeError):
            log.warning("ignoring unreadable backup manifest %s", manifest.name)
    return sorted(records, key=lambda r: r.created)


def apply_retention(base: Path, keep: int) -> None:
    manifests = sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for manifest in manifests[:-keep] if len(manifests) > keep else []:
        data: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
        _safe_child(base, str(data.get("file", ""))).unlink(missing_ok=True)
        manifest.unlink()
        log.info("backup rotated out: %s", data.get("backup_id"))


def verify_backup(cfg: AppConfig, record: BackupRecord) -> Path:
    path = _safe_child(cfg.paths.backups_dir / cfg.project, record.file)
    if not path.is_file():
        raise SafetyError(f"backup file missing: {record.file}")
    if sha256_file(path) != record.sha256:
        raise SafetyError(f"backup checksum mismatch: {record.file}")
    if record.encrypted:
        raise SafetyError("encrypted backup: decrypt it with your age identity first "
                          "(see docs/installation.md#restauration)")
    verify_dump_file(path)
    return path


def drop_all_objects(db: Database, database: str, keep: set[str]) -> int:
    """Drop every view and table of ``database`` except ``keep``. Returns the count."""
    db.execute("SET SESSION foreign_key_checks=0")
    rows = db.fetchall("SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
                       "WHERE TABLE_SCHEMA=%s", (database,))
    dropped = 0
    for name, ttype in sorted(rows, key=lambda r: r[1] != "VIEW"):  # views first
        if name in keep:
            continue
        kind = "VIEW" if ttype == "VIEW" else "TABLE"
        db.execute(f"DROP {kind} IF EXISTS {quote_ident(database)}.{quote_ident(name)}")
        dropped += 1
    db.execute("SET SESSION foreign_key_checks=1")
    return dropped


def import_dump_file(client: ClientContext, database: str, path: Path, timeout_s: int) -> None:
    sink = mysql_import_sink(client, database, timeout_s,
                             "SET SESSION foreign_key_checks=0; SET SESSION unique_checks=0;")
    sink(SqlStreamFilter().filter(file_lines(path)))


def restore_backup(cfg: AppConfig, dest_db: Database, client: ClientContext, record: BackupRecord,
                   timeout_s: int, keep: set[str] | None = None) -> None:
    dest: MySQLConnection | None = cfg.destination
    assert dest is not None
    path = verify_backup(cfg, record)
    log.warning("restoring destination %s from backup %s", dest.label, record.backup_id)
    drop_all_objects(dest_db, dest.database, keep or set())
    import_dump_file(client, dest.database, path, timeout_s)
    log.warning("destination restored from %s", record.backup_id)
