"""Publication of an anonymized dump into the destination (sync only).

A ``Publisher`` can only be built from a ``PublishPermit``, which only the ``sync`` code path
creates after every safety check passed. ``dry-run`` and ``export`` never read the destination
secret and never construct this class.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from db_anonymizer.backup import (
    BackupRecord,
    create_backup,
    destination_objects,
    drop_all_objects,
    estimate_size,
    import_dump_file,
    restore_backup,
)
from db_anonymizer.config import AppConfig
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.errors import (
    AnonymizerError,
    PublishRestoreFailed,
    PublishRolledBack,
    SafetyError,
    ValidationFailed,
)
from db_anonymizer.locking import PublicationJournal
from db_anonymizer.mysql_tools import make_client
from db_anonymizer.security import (
    SENTINEL_TABLE,
    check_destination_allowed,
    check_publish_privileges,
    check_sentinel,
)
from db_anonymizer.sql_filter import sanitize_tool_error
from db_anonymizer.validation import count_rows, foreign_key_orphans

log = logging.getLogger(__name__)

_LOCK_TIMEOUT_S = 5


@dataclass(frozen=True)
class PublishPermit:
    """Proof that the sync safety gate was passed (constructed by the orchestrator only)."""

    run_id: str
    destination_label: str
    server_uuid: str
    _token: object = field(repr=False, default=None)


_PERMIT_TOKEN = object()


def issue_permit(run_id: str, label: str, server_uuid: str) -> PublishPermit:
    return PublishPermit(run_id, label, server_uuid, _PERMIT_TOKEN)


@dataclass
class PublishResult:
    backup: BackupRecord | None = None
    dropped_objects: int = 0
    row_counts: dict[str, int] = field(default_factory=dict)
    state: str = "not_started"
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"backup_id": self.backup.backup_id if self.backup else None,
                "dropped_objects": self.dropped_objects, "state": self.state,
                "steps": self.steps, "rows": sum(self.row_counts.values())}


class Publisher:
    def __init__(self, cfg: AppConfig, permit: PublishPermit, private_dir: Path,
                 journal: PublicationJournal) -> None:
        if permit._token is not _PERMIT_TOKEN:
            raise SafetyError("invalid publish permit")
        if cfg.destination is None:
            raise SafetyError("no destination configured")
        self.cfg = cfg
        self.dest = cfg.destination
        self.permit = permit
        self.private_dir = private_dir
        self.journal = journal
        self.result = PublishResult()
        self.rollback_path: Path | None = None

    # -- checks ------------------------------------------------------------------------
    def _verify_identity(self, db: Database) -> None:
        identity = db.identity()
        if identity.server_uuid.lower() != self.permit.server_uuid.lower():
            raise SafetyError("destination identity changed since the safety checks")
        check_destination_allowed(self.cfg, identity, require_uuid=True)
        check_sentinel(self.cfg, db)

    def _check_grants(self, db: Database, objects: dict[str, int], dump_has_views: bool
                      ) -> None:
        """Every privilege needed to back up, drop AND recreate what exists (rollback) and what
        the anonymized dump contains, checked before any destructive step."""
        views = int(db.scalar("SELECT COUNT(*) FROM information_schema.VIEWS "
                              "WHERE TABLE_SCHEMA=%s", (self.dest.database,)))
        needed = {"views": views > 0 or dump_has_views, **{k: v > 0 for k, v in objects.items()}}
        missing = check_publish_privileges(db.grants(), self.dest.database, needed)
        if missing:
            raise SafetyError(f"destination account lacks privileges: {', '.join(missing)}")

    def _check_definers(self, db: Database) -> None:
        """Restoring an object owned by another account would change its security context
        (SET_ANY_DEFINER is not available on managed MySQL): refuse unless explicitly allowed."""
        if self.cfg.sync.allow_definer_remap:
            return
        user = str(db.scalar("SELECT CURRENT_USER()"))
        name, _, host = user.partition("@")
        current = f"{name}@{host}"
        foreign: set[str] = set()
        for sql in ("SELECT DEFINER FROM information_schema.VIEWS WHERE TABLE_SCHEMA=%s",
                    "SELECT DEFINER FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s",
                    "SELECT DEFINER FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=%s",
                    "SELECT DEFINER FROM information_schema.EVENTS WHERE EVENT_SCHEMA=%s"):
            foreign |= {str(r[0]) for r in db.fetchall(sql, (self.dest.database,))
                        if str(r[0]) != current}
        if foreign:
            raise SafetyError(
                f"{len(foreign)} destination object owner(s) differ from the publishing account: "
                "a rollback could not restore them identically. Recreate them with this account "
                "or set sync.allow_definer_remap: true (documented risk).")

    def _probe(self, db: Database) -> None:
        """Create/drop a uniquely named table. Runs AFTER the backup, under the lock."""
        name = f"_dba_probe_{secrets.token_hex(6)}"
        exists = db.scalar("SELECT COUNT(*) FROM information_schema.TABLES WHERE "
                           "TABLE_SCHEMA=%s AND TABLE_NAME=%s", (self.dest.database, name))
        if exists:
            raise SafetyError("probe table name collision - aborting")
        probe = f"{quote_ident(self.dest.database)}.{quote_ident(name)}"
        db.execute(f"CREATE TABLE {probe} (id INT PRIMARY KEY)")
        db.execute(f"DROP TABLE {probe}")
        self.result.steps.append("capability_probe")

    # -- main ----------------------------------------------------------------------------
    def publish(self, dump_path: Path, expected_counts: dict[str, int], timeout_s: int,
                *, dump_has_views: bool = True) -> None:
        dest_db = Database(self.dest, "destination").connect()
        client = make_client(self.dest, "destination", self.private_dir)
        lock_name = f"db_anonymizer:{self.dest.database}"
        locked = False
        keep = {SENTINEL_TABLE, *self.cfg.sync.preserve_destination_tables}
        try:
            self._verify_identity(dest_db)
            # The destination lock is held from BEFORE the snapshot until the end, so that two
            # installations can never restore a stale backup over each other's publication.
            locked = dest_db.scalar("SELECT GET_LOCK(%s, %s)", (lock_name, _LOCK_TIMEOUT_S)) == 1
            if not locked:
                raise SafetyError("destination is locked by another anonymizer run")
            objects = destination_objects(dest_db, self.dest.database)
            self._check_grants(dest_db, objects, dump_has_views)
            self._check_definers(dest_db)
            if self.cfg.backup.enabled:
                self.result.backup, self.rollback_path = create_backup(
                    self.cfg, client, self.permit.run_id, timeout_s,
                    estimate_size(dest_db, self.dest.database), objects, self.private_dir)
                self.result.steps.append("backup")
            self.journal.write(run_id=self.permit.run_id, state="backup_done",
                               destination=self.dest.label,
                               backup_id=self.result.backup.backup_id if self.result.backup
                               else None)
            self._verify_identity(dest_db)  # re-check right before destruction
            self._probe(dest_db)
            self.journal.write(state="destination_modified")
            try:
                self.result.dropped_objects = drop_all_objects(dest_db, self.dest.database, keep)
                import_dump_file(client, self.dest.database, dump_path, timeout_s)
                self.result.steps.append("import")
                self._post_checks(dest_db, expected_counts)
            except BaseException as exc:
                self._rollback(dest_db, client, timeout_s, keep, exc)
                raise AssertionError("unreachable") from exc  # _rollback always raises
            self.journal.write(state="published")
            self.result.state = "published"
        finally:
            if self.rollback_path is not None and self.result.backup is not None \
                    and self.result.backup.encrypted:
                self.rollback_path.unlink(missing_ok=True)
            if locked:
                dest_db.scalar("SELECT RELEASE_LOCK(%s)", (lock_name,))
            dest_db.close()

    def _post_checks(self, db: Database, expected_counts: dict[str, int]) -> None:
        preserved = set(self.cfg.sync.preserve_destination_tables)
        expected = {t: c for t, c in expected_counts.items() if t not in preserved}
        actual = count_rows(db, list(expected))
        diff = [t for t in expected if actual.get(t) != expected[t]]
        if diff:
            raise ValidationFailed(f"post-import row counts differ for tables: {diff}")
        from db_anonymizer.schema_inspector import inspect_schema

        orphans = foreign_key_orphans(db, inspect_schema(db, self.dest.database))
        if orphans:
            raise ValidationFailed(f"post-import foreign key violations: {sorted(orphans)}")
        self.result.row_counts = actual
        self.result.steps.append("post_import_checks")

    def _rollback(self, db: Database, client: Any, timeout_s: int, keep: set[str],
                  cause: BaseException) -> None:
        log.error("publication failed (%s): restoring the destination", type(cause).__name__)
        if self.result.backup is None or not self.cfg.sync.auto_restore_on_failure:
            self.journal.write(state="restore_failed", reason="no backup or auto-restore off")
            self.result.state = "restore_failed"
            raise PublishRestoreFailed(
                "publication failed and no automatic restore is possible: destination state is "
                "uncertain") from cause
        try:
            restore_backup(self.cfg, db, client, self.result.backup, timeout_s,
                           plaintext=self.rollback_path)
        except AnonymizerError as exc:
            self.journal.write(state="restore_failed", reason=type(exc).__name__)
            self.result.state = "restore_failed"
            raise PublishRestoreFailed(
                f"publication failed AND restore failed ({exc}); backup "
                f"{self.result.backup.backup_id} must be restored manually") from cause
        except Exception as exc:
            diagnostic = f"{type(exc).__name__}: {sanitize_tool_error(str(exc))}"
            self.journal.write(state="restore_failed", reason=diagnostic,
                               publication_error=type(cause).__name__)
            self.result.state = "restore_failed"
            raise PublishRestoreFailed(
                f"publication failed ({type(cause).__name__}) AND restore failed ({diagnostic}); "
                f"backup {self.result.backup.backup_id} must be restored manually") from exc
        self.journal.write(state="restored")
        self.result.state = "restored"
        raise PublishRolledBack(f"publication failed ({type(cause).__name__}: {cause}); "
                                "destination restored from its backup") from cause
