"""Implementation of the non-pipeline commands (check, inspect, validate, restore, ...)."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

from db_anonymizer.backup import list_backups, restore_backup
from db_anonymizer.config import AppConfig, MySQLConnection
from db_anonymizer.coverage import check_coverage
from db_anonymizer.credentials import private_dir
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.errors import ConfigError, SafetyError, ValidationFailed
from db_anonymizer.locking import PublicationJournal, run_lock
from db_anonymizer.mysql_tools import make_client, require_binaries
from db_anonymizer.orchestrator import new_run_id
from db_anonymizer.schema_inspector import Schema, external_schema_references, inspect_schema
from db_anonymizer.security import (
    SENTINEL_TABLE,
    check_destination_allowed,
    check_destination_name,
    check_not_same_database,
    check_publish_privileges,
    check_source_readonly,
    check_tls_policy,
    confirmation_token,
    expected_target_id,
    read_sentinel,
)
from db_anonymizer.strategy import StrategyFile, load_strategy
from db_anonymizer.strategy_generator import analyze
from db_anonymizer.validation import (
    ValidationReport,
    check_policies,
    foreign_key_orphans,
    sensitive_scan,
    unique_duplicates,
)
from db_anonymizer.workspace import Workspace

log = logging.getLogger(__name__)


def _item(results: list[dict[str, Any]], name: str, status: str, detail: str = "") -> None:
    results.append({"check": name, "status": status, "detail": detail})


def run_check(cfg: AppConfig, *, with_destination: bool) -> list[dict[str, Any]]:
    """Non-destructive verification of configuration, connections and privileges."""
    results: list[dict[str, Any]] = []
    try:
        require_binaries()
        _item(results, "mysql_client_binaries", "ok")
    except Exception as exc:  # noqa: BLE001
        _item(results, "mysql_client_binaries", "fail", str(exc))
    src_identity = None
    if isinstance(cfg.source, MySQLConnection):
        for problem in check_tls_policy(cfg.source, "source"):
            _item(results, "source_tls", "warn" if cfg.safety.allow_insecure_remote else "fail",
                  problem)
        try:
            with Database(cfg.source, "source", read_only=True) as db:
                src_identity = db.identity()
                _item(results, "source_connection", "ok",
                      f"{src_identity.version} ({src_identity.version_comment}) "
                      f"server_uuid={src_identity.server_uuid}")
                if not src_identity.version.startswith("8.4"):
                    _item(results, "source_version", "warn",
                          "workspace image is MySQL 8.4: check compatibility")
                try:
                    warnings = check_source_readonly(cfg, db.grants(), cfg.source.database)
                    _item(results, "source_readonly_account", "warn" if warnings else "ok",
                          "; ".join(warnings))
                except SafetyError as exc:
                    _item(results, "source_readonly_account", "fail", str(exc))
                external = external_schema_references(db, cfg.source.database)
                _item(results, "source_views_external_refs", "fail" if external else "ok",
                      ", ".join(sorted(external)))
        except Exception as exc:  # noqa: BLE001
            _item(results, "source_connection", "fail", str(exc))
    else:
        path = cfg.resolve(cfg.source.path)
        _item(results, "source_dump_file", "ok" if path.is_file() else "fail", path.name)
    try:
        ws = cfg.workspace.as_connection("mysql")
        with Database(ws, "workspace", select_db=False) as db:
            ident = db.identity()
            _item(results, "workspace_connection", "ok", ident.version)
            if src_identity and ident.same_server(src_identity):
                _item(results, "workspace_isolation", "fail",
                      "workspace server is the source server")
    except Exception as exc:  # noqa: BLE001
        _item(results, "workspace_connection", "fail", str(exc))
    if with_destination and cfg.destination is not None:
        _check_destination(cfg, src_identity, results)
    elif cfg.destination is not None:
        _item(results, "destination", "skipped", "use --destination to check it (reads its secret)")
    try:
        strategy = load_strategy(cfg.strategy_path)
        _item(results, "strategy_file", "ok", str(cfg.anonymization.strategy_file))
        if strategy.address_sets and not cfg.anonymization.geographic.enabled:
            _item(results, "geographic_enabled", "fail",
                  "address_sets declared but anonymization.geographic.enabled is false")
    except ConfigError as exc:
        _item(results, "strategy_file", "fail", str(exc).splitlines()[0])
    if cfg.anonymization.geographic.enabled:
        index = cfg.ban_dir / "ban-index.sqlite"
        _item(results, "ban_index", "ok" if index.is_file() else "fail",
              "present" if index.is_file() else "run update-ban then build-ban-index")
    journal = PublicationJournal(cfg.paths.workspace_dir).read()
    if journal and journal.get("state") not in PublicationJournal.SAFE_FINAL:
        _item(results, "publication_journal", "fail",
              f"previous publication in state {journal.get('state')}")
    return results


def _check_destination(cfg: AppConfig, src_identity: Any, results: list[dict[str, Any]]) -> None:
    dest = cfg.destination
    assert dest is not None
    for problem in check_tls_policy(dest, "destination"):
        _item(results, "destination_tls", "warn" if cfg.safety.allow_insecure_remote else "fail",
              problem)
    try:
        check_destination_name(cfg)
        with Database(dest, "destination", read_only=True) as db:
            identity = db.identity()
            _item(results, "destination_connection", "ok",
                  f"{identity.version} server_uuid={identity.server_uuid}")
            try:
                check_destination_allowed(cfg, identity, require_uuid=True)
                _item(results, "destination_allowlist", "ok")
            except SafetyError as exc:
                _item(results, "destination_allowlist", "fail", str(exc))
            if src_identity is not None and isinstance(cfg.source, MySQLConnection):
                try:
                    check_not_same_database(src_identity, cfg.source.database, identity,
                                            dest.database)
                    _item(results, "source_destination_distinct", "ok")
                except SafetyError as exc:
                    _item(results, "source_destination_distinct", "fail", str(exc))
            sentinel = read_sentinel(db, dest.database)
            expected = expected_target_id(cfg)
            _item(results, "destination_sentinel",
                  "ok" if sentinel == expected else "fail",
                  "present" if sentinel == expected else
                  f"missing or different (run mark-destination; expected {expected})")
            missing = check_publish_privileges(db.grants(), dest.database)
            _item(results, "destination_privileges", "fail" if missing else "ok",
                  ", ".join(missing))
            _item(results, "sync_confirmation_token", "info",
                  confirmation_token(dest.database, identity))
    except Exception as exc:  # noqa: BLE001
        _item(results, "destination_connection", "fail", str(exc))


def load_schema(cfg: AppConfig) -> tuple[Schema, dict[str, list[str]]]:
    """Inspect the source (MySQL) or, for a dump source, a temporary workspace restore."""
    if isinstance(cfg.source, MySQLConnection):
        with Database(cfg.source, "source", read_only=True) as db:
            return (inspect_schema(db, cfg.source.database),
                    external_schema_references(db, cfg.source.database))
    run_id = new_run_id()
    with run_lock(cfg.paths.workspace_dir, run_id), \
            private_dir(cfg.paths.workspace_dir / "tmp") as pdir:
        ws = Workspace(cfg, run_id, pdir)
        try:
            ws.create()
            ws.load_from_file(cfg.source, cfg.sync.step_timeout_s)
            with ws.db() as db:
                return inspect_schema(db, ws.database), {}
        finally:
            ws.drop()
            ws.close()


def schema_summary(schema: Schema, external: dict[str, list[str]]) -> dict[str, Any]:
    _, detections, decisions = analyze(schema)
    return {
        "database": schema.database,
        "server_version": schema.server_version,
        "fingerprint": schema.fingerprint(),
        "tables": len(schema.base_tables),
        "views": len(schema.views),
        "columns": sum(len(t.columns) for t in schema.base_tables.values()),
        "approx_rows": sum(t.approx_rows for t in schema.base_tables.values()),
        "triggers": schema.objects.triggers,
        "routines": schema.objects.routines if schema.objects.routines_accessible
        else "not accessible",
        "events": schema.objects.events if schema.objects.events_accessible
        else "not accessible",
        "views_with_external_refs": external,
        "sensitive_candidates": [{"table": d.table, "column": d.column,
                                  "category": d.category} for d in detections],
        "decisions_required": decisions,
        "schema": schema.to_dict(),
    }


def run_plan(cfg: AppConfig, strategy: StrategyFile) -> dict[str, Any]:
    schema, external = load_schema(cfg)
    coverage = check_coverage(schema, strategy)
    actions: dict[str, int] = {}
    for name in schema.base_tables:
        rule = strategy.tables.get(name)
        key = rule.action if rule else "uncategorized"
        actions[key] = actions.get(key, 0) + 1
    return {
        "fingerprint": schema.fingerprint(),
        "fingerprint_matches": not coverage.fingerprint_changed,
        "coverage_errors": coverage.errors,
        "decisions_required": coverage.todo,
        "warnings": coverage.warnings,
        "views_with_external_refs": external,
        "table_actions": actions,
        "estimated_rows": sum(t.approx_rows for t in schema.base_tables.values()),
        "estimated_bytes": sum(t.data_bytes for t in schema.base_tables.values()),
        "address_sets": list(strategy.address_sets),
        "ok": coverage.ok and not external and not coverage.fingerprint_changed,
    }


def validate_database(cfg: AppConfig, strategy: StrategyFile, target: str) -> ValidationReport:
    """Read-only checks of an already anonymized database (destination by default)."""
    if target != "destination":
        raise ConfigError("only 'destination' can be validated directly")
    dest = cfg.destination
    if dest is None:
        raise ConfigError("no destination configured")
    report = ValidationReport()
    with Database(dest, "destination", read_only=True) as db:
        schema = inspect_schema(db, dest.database)
        coverage = check_coverage(schema, strategy)
        unknown = [t for t in coverage.todo if t.startswith("table")]
        report.add("schema_known", "fail" if unknown else "pass", "; ".join(unknown))
        orphans = foreign_key_orphans(db, schema)
        report.add("foreign_keys", "fail" if orphans else "pass", json.dumps(orphans))
        dupes = unique_duplicates(db, schema)
        report.add("unique_constraints", "fail" if dupes else "pass", "; ".join(dupes))
        check_policies(db, strategy, schema, report)
        sensitive_scan(db, schema, strategy, cfg.validation, report)
    return report


def mark_destination(cfg: AppConfig, confirm: str | None) -> str:
    dest = cfg.destination
    if dest is None:
        raise ConfigError("no destination configured")
    check_destination_name(cfg)
    with Database(dest, "destination") as db:
        identity = db.identity()
        check_destination_allowed(cfg, identity, require_uuid=True)
        if isinstance(cfg.source, MySQLConnection):
            with Database(cfg.source, "source", read_only=True) as src:
                check_not_same_database(src.identity(), cfg.source.database, identity,
                                        dest.database)
        expected = confirmation_token(dest.database, identity)
        if confirm != expected:
            raise SafetyError(f"mark-destination requires --confirm {expected}")
        table = f"{quote_ident(dest.database)}.{quote_ident(SENTINEL_TABLE)}"
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (target_id VARCHAR(190) NOT NULL "
                   "PRIMARY KEY, marked_at DATETIME NOT NULL) ENGINE=InnoDB")
        db.execute(f"DELETE FROM {table}")
        db.execute(f"INSERT INTO {table} (target_id, marked_at) VALUES (%s, UTC_TIMESTAMP())",
                   (expected_target_id(cfg),))
    return expected_target_id(cfg)


def run_restore(cfg: AppConfig, backup_id: str, confirm: str | None) -> None:
    dest = cfg.destination
    if dest is None:
        raise ConfigError("no destination configured")
    records = {r.backup_id: r for r in list_backups(cfg)}
    record = records.get(backup_id)
    if record is None:
        raise ConfigError(f"unknown backup {backup_id!r} (available: {sorted(records)})")
    if record.destination != dest.label:
        raise SafetyError(f"backup {backup_id} belongs to {record.destination}, not {dest.label}")
    run_id = new_run_id()
    journal = PublicationJournal(cfg.paths.workspace_dir)
    with run_lock(cfg.paths.workspace_dir, run_id), \
            private_dir(cfg.paths.workspace_dir / "tmp") as pdir, \
            Database(dest, "destination") as db:
        identity = db.identity()
        check_destination_allowed(cfg, identity, require_uuid=True)
        expected = confirmation_token(dest.database, identity)
        if confirm != expected:
            raise SafetyError(f"restore requires --confirm {expected}")
        client = make_client(dest, "destination", pdir)
        try:
            restore_backup(cfg, db, client, record, cfg.sync.step_timeout_s)
        except Exception:
            journal.write(run_id=run_id, state="restore_failed", backup_id=backup_id)
            raise
        journal.write(run_id=run_id, state="restored", backup_id=backup_id)


def run_cleanup(cfg: AppConfig, acknowledge_publication: bool) -> dict[str, Any]:
    run_id = new_run_id()
    result: dict[str, Any] = {}
    with run_lock(cfg.paths.workspace_dir, run_id):
        tmp = cfg.paths.workspace_dir / "tmp"
        base = cfg.paths.workspace_dir.resolve()
        if tmp.exists():
            if not tmp.resolve().is_relative_to(base):
                raise SafetyError("refusing to clean a directory outside the workspace")
            removed = 0
            for child in tmp.iterdir():
                if child.resolve().is_relative_to(base) and not child.is_symlink():
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                    removed += 1
            result["temporary_entries_removed"] = removed
        with private_dir(cfg.paths.workspace_dir / "tmp") as pdir:
            ws = Workspace(cfg, run_id, pdir)
            try:
                result["workspace_databases_dropped"] = ws.purge_leftovers()
            except Exception as exc:  # noqa: BLE001
                result["workspace_databases_dropped"] = f"workspace unreachable: {exc}"
            finally:
                ws.close()
        if acknowledge_publication:
            journal = PublicationJournal(cfg.paths.workspace_dir)
            if journal.read():
                journal.acknowledge()
                result["publication_journal"] = "acknowledged"
    return result


def ban_paths(cfg: AppConfig) -> tuple[Path, Path]:
    return cfg.ban_dir / "raw", cfg.ban_dir / "ban-index.sqlite"


def ensure_valid(report: ValidationReport) -> None:
    if report.failed:
        raise ValidationFailed("validation failed: " + ", ".join(c.name for c in report.failed))
