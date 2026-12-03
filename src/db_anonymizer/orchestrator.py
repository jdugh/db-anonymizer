"""Workflow orchestration for dry-run / export / sync.

Modes:
* ``dry-run``: full pipeline, the anonymized dump is produced then deleted. The destination is
  never contacted and its secret never read.
* ``export``: same, the anonymized dump is kept in ``exports/``.
* ``sync``: export + publication (backup, import, post-checks, automatic restore on failure).
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import signal
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Literal

from faker import Faker

from db_anonymizer.anonymizers.custom import HookContext, get_hook, load_plugins
from db_anonymizer.anonymizers.deterministic import MapperRegistry
from db_anonymizer.anonymizers.pynonymizer import PynonymizerPlan, run_pynonymizer
from db_anonymizer.anonymizers.python_runner import build_python_plan, run_python_plan
from db_anonymizer.config import AppConfig, DumpFileSource, MySQLConnection
from db_anonymizer.coverage import check_coverage
from db_anonymizer.credentials import private_dir, read_secret
from db_anonymizer.database import Database, ServerIdentity, quote_ident
from db_anonymizer.errors import (
    AnonymizerError,
    ConfigError,
    ExitCode,
    Interrupted,
    SafetyError,
    ValidationFailed,
)
from db_anonymizer.locking import PublicationJournal, run_lock
from db_anonymizer.publisher import Publisher, issue_permit
from db_anonymizer.reporting import RunReport, component_versions
from db_anonymizer.schema_inspector import Schema, external_schema_references, inspect_schema
from db_anonymizer.security import (
    check_destination_allowed,
    check_not_same_database,
    check_sentinel,
    check_source_readonly,
    confirmation_token,
    enforce_tls_policy,
)
from db_anonymizer.strategy import (
    EmptyStrategy,
    FakerStrategy,
    FixedStrategy,
    NullStrategy,
    StrategyFile,
)
from db_anonymizer.validation import (
    OriginalSnapshot,
    ValidationReport,
    capture_originals,
    check_policies,
    check_structure,
    count_rows,
    sensitive_scan,
)
from db_anonymizer.workspace import Workspace

log = logging.getLogger(__name__)

Mode = Literal["dry-run", "export", "sync"]


def new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


@contextlib.contextmanager
def interrupt_guard() -> Iterator[None]:
    """Turn SIGTERM into a clean exception so that cleanup and rollback run."""

    def handler(signum: int, frame: FrameType | None) -> None:
        raise Interrupted(f"received signal {signum}")

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@dataclass
class RunOptions:
    mode: Mode
    confirm: str | None = None
    scheduled: bool = False
    keep_workspace: bool = False


def build_pynonymizer_plan(strategy: StrategyFile, schema: Schema) -> PynonymizerPlan:
    plan = PynonymizerPlan()
    for tname, rule in strategy.tables.items():
        table = schema.base_tables.get(tname)
        if table is None:
            continue
        if rule.action in {"truncate", "delete"}:
            plan.add_table_action(tname, rule.action)
            continue
        if rule.action != "anonymize":
            continue
        for cname, col_rule in rule.columns.items():
            if isinstance(col_rule, (NullStrategy, EmptyStrategy, FixedStrategy)):
                plan.add_column(tname, cname, col_rule)
            elif isinstance(col_rule, FakerStrategy) and not table.is_unique(cname):
                plan.add_column(tname, cname, col_rule)
    return plan


class Pipeline:
    def __init__(self, cfg: AppConfig, strategy: StrategyFile, options: RunOptions) -> None:
        self.cfg = cfg
        self.strategy = strategy
        self.opt = options
        self.run_id = new_run_id()
        self.report = RunReport(run_id=self.run_id, command=options.mode, project=cfg.project)
        self.report.versions = component_versions()
        self.report.config = {"strategy_file": str(cfg.anonymization.strategy_file),
                              "strict_mode": cfg.anonymization.strict_mode,
                              "mapping_scope": cfg.anonymization.mapping.scope,
                              "schema_fingerprint": strategy.schema_fingerprint}
        self.journal = PublicationJournal(cfg.paths.workspace_dir)

    # -- helpers ---------------------------------------------------------------------------
    def _mapping_key(self) -> bytes:
        mapping = self.cfg.anonymization.mapping
        if mapping.scope == "persistent":
            value = read_secret(mapping.key_env, self.cfg.resolve(mapping.key_file)
                                if mapping.key_file else None, "mapping key")
            if not value or len(value) < 32:
                raise SafetyError("persistent mapping key must be at least 32 characters")
            return value.encode()
        return secrets.token_bytes(32)

    def _run_hooks(self, phase: str, db: Database, database: str,
                   registry: MapperRegistry | None = None) -> None:
        for name in getattr(self.cfg.hooks, phase):
            ctx = HookContext(phase=phase, db=db, database=database, run_id=self.run_id,
                              registry=registry)
            get_hook(name)(ctx)
            self.report.warnings.extend(f"hook {name}: {n}" for n in ctx.notes)

    def _source_checksum(self, src: Database, schema: Schema) -> dict[str, int]:
        result: dict[str, int] = {}
        for table in schema.base_tables:
            row = src.fetchone(f"CHECKSUM TABLE {quote_ident(table)} EXTENDED")
            result[table] = int(row[1]) if row and row[1] is not None else -1
        return result

    # -- destination gate (sync only) ------------------------------------------------------
    def _destination_gate(self, src_identity: ServerIdentity | None) -> ServerIdentity:
        dest = self.cfg.destination
        if dest is None:
            raise SafetyError("sync requires a destination")
        self.report.warnings += enforce_tls_policy(self.cfg, dest, "destination")
        self.journal.ensure_clear()
        if self.opt.scheduled and not self.cfg.sync.schedule_enabled:
            raise SafetyError("scheduled sync requested but sync.schedule_enabled is false")
        with Database(dest, "destination", read_only=True) as db:
            identity = db.identity()
            check_destination_allowed(self.cfg, identity, require_uuid=True)
            check_sentinel(self.cfg, db)
        if src_identity is not None:
            assert isinstance(self.cfg.source, MySQLConnection)
            check_not_same_database(src_identity, self.cfg.source.database, identity,
                                    dest.database)
        expected = confirmation_token(dest.database, identity)
        if not self.opt.scheduled and self.opt.confirm != expected:
            raise SafetyError(f"sync requires --confirm {expected} (destination database and "
                              "server_uuid prefix)")
        return identity

    # -- main ------------------------------------------------------------------------------
    def run(self) -> RunReport:
        cfg = self.cfg
        os.umask(0o077)
        with interrupt_guard(), run_lock(cfg.paths.workspace_dir, self.run_id), \
                private_dir(cfg.paths.workspace_dir / "tmp", prefix=f"run-{self.run_id}-") as pdir:
            load_plugins(cfg.anonymization.plugins)
            workspace = Workspace(cfg, self.run_id, pdir)
            try:
                self._run(workspace, pdir)
            finally:
                if cfg.workspace.cleanup and not self.opt.keep_workspace:
                    with self.report.step("cleanup"):
                        workspace.drop()
                workspace.close()
        return self.report

    def _run(self, workspace: Workspace, pdir: Path) -> None:
        cfg, strategy, report = self.cfg, self.strategy, self.report
        src_db: Database | None = None
        src_identity: ServerIdentity | None = None
        dest_identity: ServerIdentity | None = None
        try:
            with report.step("connections"):
                if isinstance(cfg.source, MySQLConnection):
                    report.warnings += enforce_tls_policy(cfg, cfg.source, "source")
                    src_db = Database(cfg.source, "source", read_only=True).connect()
                    src_identity = src_db.identity()
                    report.warnings += check_source_readonly(cfg, src_db.grants(),
                                                             cfg.source.database)
                if self.opt.mode == "sync":
                    dest_identity = self._destination_gate(src_identity)
                workspace.check_isolation(src_identity, dest_identity)
                workspace.purge_leftovers()
                workspace.create()

            source_schema: Schema | None = None
            before_checksum: dict[str, int] = {}
            if src_db is not None:
                assert isinstance(cfg.source, MySQLConnection)
                with report.step("inspect_source"):
                    source_schema = inspect_schema(src_db, cfg.source.database)
                    self._check_schema_objects(src_db, source_schema, cfg.source.database)
                with report.step("coverage"):
                    self._coverage(source_schema)
                if cfg.validation.verify_source_unchanged:
                    before_checksum = self._source_checksum(src_db, source_schema)
                with report.step("export_source"):
                    res = workspace.load_from_mysql(cfg.source, source_schema, strategy,
                                                    cfg.sync.step_timeout_s)
                    report.artifacts["source_stream_bytes"] = res.bytes_streamed
            else:
                assert isinstance(cfg.source, DumpFileSource)
                with report.step("restore_dump"):
                    workspace.load_from_file(cfg.source, cfg.sync.step_timeout_s)

            with workspace.db() as wdb:
                schema = inspect_schema(wdb, workspace.database)
                if source_schema is None:
                    with report.step("coverage"):
                        self._coverage(schema)
                    workspace.apply_table_minimization(wdb, schema, strategy)
                    schema = inspect_schema(wdb, workspace.database)
                expected_schema = source_schema or schema
                before_counts = count_rows(wdb, list(schema.base_tables))
                report.tables_processed = len(schema.base_tables)
                report.rows_processed = sum(before_counts.values())

                registry = MapperRegistry(self._mapping_key(), cfg.anonymization.locale,
                                          dict(strategy.groups))
                snapshot = OriginalSnapshot(secrets.token_bytes(32))
                with report.step("pre_anonymize_hooks"):
                    self._run_hooks("pre_anonymize", wdb, workspace.database, registry)
                if cfg.validation.check_original_values:
                    with report.step("snapshot_originals"):
                        capture_originals(wdb, schema, strategy, snapshot)

                with report.step("pynonymizer"):
                    plan = build_pynonymizer_plan(strategy, schema)
                    run_pynonymizer(plan, workspace.conn_cfg, workspace.database,
                                    strategy.locale or cfg.anonymization.locale, pdir,
                                    seed_rows=cfg.anonymization.pynonymizer.seed_rows,
                                    timeout_s=cfg.anonymization.pynonymizer.timeout_s)
                    report.transformations["pynonymizer_columns"] = plan.column_count
                    report.transformations["tables_truncated_or_deleted"] = sum(
                        1 for v in plan.tables.values() if isinstance(v, str))

                with report.step("python_strategies"):
                    faker = Faker(strategy.locale or cfg.anonymization.locale)
                    py_plan = build_python_plan(strategy, schema, registry, faker)
                    report.transformations.update(run_python_plan(wdb, schema, py_plan))

                if strategy.address_sets:
                    with report.step("geographic"):
                        from db_anonymizer.anonymizers.geographic import apply_address_sets

                        report.geographic, report.ban = apply_address_sets(
                            cfg, strategy, schema, wdb, registry.key)
                else:
                    report.skip("geographic", "no address set")

                with report.step("post_anonymize_hooks"):
                    self._run_hooks("post_anonymize", wdb, workspace.database, registry)
                # Every mutating hook runs BEFORE validation, so that what is validated is
                # exactly what is exported.
                with report.step("pre_export_hooks"):
                    self._run_hooks("pre_export", wdb, workspace.database, registry)
                report.transformations["mapping_groups"] = len(registry.mappers)
                report.artifacts["groups"] = registry.stats()

                with report.step("validation"):
                    vreport = ValidationReport()
                    check_structure(wdb, workspace.database, expected_schema, strategy,
                                    before_counts, cfg.validation, vreport)
                    check_policies(wdb, strategy, schema, vreport)
                    if cfg.validation.check_original_values:
                        snapshot.compare(wdb, schema, vreport)
                    sensitive_scan(wdb, schema, strategy, cfg.validation, vreport)
                    if report.geographic.get("checks_failed"):
                        vreport.add("geographic", "fail", report.geographic["checks_failed"])
                    report.validation = vreport.as_dict()
                    if vreport.failed:
                        raise ValidationFailed(
                            "blocking validation failed: "
                            + ", ".join(c.name for c in vreport.failed))
                expected_counts = count_rows(wdb, list(schema.base_tables))

            with report.step("export_anonymized"):
                dump_path = self._export(workspace)

            # Checked BEFORE any publication: a changing source aborts without touching the
            # destination (the source is not read anymore after the export).
            if before_checksum and src_db is not None and source_schema is not None:
                with report.step("verify_source_unchanged"):
                    after = self._source_checksum(src_db, source_schema)
                    changed = sorted(t for t in before_checksum if before_checksum[t] != after[t])
                    if changed:
                        raise SafetyError(f"source tables changed during the run: {changed}")

            if self.opt.mode == "sync":
                assert dest_identity is not None and cfg.destination is not None
                permit = issue_permit(self.run_id, cfg.destination.label,
                                      dest_identity.server_uuid)
                publisher = Publisher(cfg, permit, pdir, self.journal)
                with report.step("publish"):
                    try:
                        publisher.publish(dump_path, expected_counts, cfg.sync.step_timeout_s,
                                          dump_has_views=bool(schema.views))
                    finally:
                        report.artifacts["publication"] = publisher.result.as_dict()
                with report.step("post_publish_hooks"), \
                        Database(cfg.destination, "destination") as ddb:
                    self._run_hooks("post_publish", ddb, cfg.destination.database)

            report.finish("success", ExitCode.OK)
        except AnonymizerError as exc:
            report.errors.append(str(exc))
            status = "blocked" if exc.exit_code in {ExitCode.SAFETY, ExitCode.CONFIG,
                                                    ExitCode.VALIDATION} else "failed"
            report.finish(status, exc.exit_code)
            raise
        except BaseException as exc:
            report.errors.append(f"unexpected error: {type(exc).__name__}")
            report.finish("failed", ExitCode.UNEXPECTED)
            raise
        finally:
            if src_db is not None:
                src_db.close()

    def _check_schema_objects(self, db: Database, schema: Schema, database: str) -> None:
        external = external_schema_references(db, database)
        if external:
            raise SafetyError(f"views referencing other databases are not allowed: "
                              f"{sorted(external)}")
        objects = schema.objects
        if objects.triggers:
            self.report.warnings.append(
                f"{len(objects.triggers)} triggers are not copied (objects.triggers=skip)")
        if objects.routines:
            self.report.warnings.append(f"{len(objects.routines)} routines are not copied")
        if objects.events:
            self.report.warnings.append(f"{len(objects.events)} events are not copied")

    def _coverage(self, schema: Schema) -> None:
        if self.strategy.address_sets and not self.cfg.anonymization.geographic.enabled:
            raise ConfigError("the strategy declares address_sets but "
                              "anonymization.geographic.enabled is false")
        coverage = check_coverage(schema, self.strategy)
        self.report.warnings.extend(coverage.warnings)
        coverage.raise_if_blocking(self.cfg.anonymization.strict_mode)
        if coverage.todo:
            self.report.warnings.append(f"{len(coverage.todo)} items without decision "
                                        "(strict mode disabled)")

    def _export(self, workspace: Workspace) -> Path:
        cfg = self.cfg
        if self.opt.mode == "dry-run":
            target = cfg.paths.workspace_dir / "tmp" / f"dryrun-{self.run_id}.sql.gz"
        else:
            target = cfg.paths.exports_dir / cfg.project / f"{self.run_id}-anonymized.sql.gz"
        ignore = cfg.sync.preserve_destination_tables if self.opt.mode == "sync" else []
        result = workspace.export_dump(target, cfg.sync.step_timeout_s, ignore_tables=ignore)
        self.report.artifacts["anonymized_dump"] = {"file": target.name, "sha256": result.sha256,
                                                    "size": result.size}
        if self.opt.mode == "dry-run":
            target.unlink(missing_ok=True)
            self.report.artifacts["anonymized_dump"]["deleted"] = True
        else:
            _rotate(target.parent, cfg.export.keep_count)
        return target


def _rotate(directory: Path, keep: int) -> None:
    files = sorted(directory.glob("*-anonymized.sql.gz"), key=lambda p: p.stat().st_mtime)
    for old in files[:-keep] if len(files) > keep else []:
        old.unlink(missing_ok=True)
