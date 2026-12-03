"""Workspace database lifecycle and data loading (source -> workspace -> anonymized dump)."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from db_anonymizer.config import AppConfig, DumpFileSource, MySQLConnection
from db_anonymizer.database import Database, ServerIdentity, quote_ident
from db_anonymizer.errors import ConfigError, SafetyError
from db_anonymizer.mysql_tools import (
    ClientContext,
    FileSinkResult,
    discard_partial,
    dump_args,
    file_lines,
    gzip_file_sink,
    make_client,
    mysql_import_sink,
    stream_dump,
)
from db_anonymizer.schema_inspector import Schema
from db_anonymizer.sql_filter import SqlStreamFilter
from db_anonymizer.strategy import StrategyFile

log = logging.getLogger(__name__)

# Workspace session settings applied before replaying a dump.
REGISTRY_NAME = "workspace-databases.json"
_IMPORT_INIT = "SET SESSION foreign_key_checks=0; SET SESSION unique_checks=0;"


@dataclass
class LoadResult:
    bytes_streamed: int
    definers_removed: int
    data_tables: list[str]
    structure_only_tables: list[str]
    excluded_tables: list[str]


def plan_tables(schema: Schema, strategy: StrategyFile) -> tuple[list[str], list[str], list[str]]:
    """Return (data tables, structure-only tables, excluded tables)."""
    data, structure, excluded = [], [], []
    for name in schema.base_tables:
        rule = strategy.tables.get(name)
        action = rule.action if rule else "anonymize"
        if action == "exclude":
            excluded.append(name)
        elif action in {"truncate", "delete"}:
            structure.append(name)  # data minimization: rows never leave the source
        else:
            data.append(name)
    return data, structure, excluded


class Workspace:
    def __init__(self, cfg: AppConfig, run_id: str, private_dir: Path) -> None:
        self.cfg = cfg
        self.run_id = run_id
        self.private_dir = private_dir
        self.database = f"{cfg.workspace.database_prefix}{re.sub(r'[^a-z0-9]', '', run_id)[:24]}"
        self.conn_cfg: MySQLConnection = cfg.workspace.as_connection(self.database)
        self._admin: Database | None = None
        self.client: ClientContext | None = None

    # -- lifecycle -------------------------------------------------------------------------
    def admin(self) -> Database:
        if self._admin is None:
            self._admin = Database(self.conn_cfg, "workspace", select_db=False).connect()
        return self._admin

    def db(self) -> Database:
        return Database(self.conn_cfg, "workspace").connect()

    # -- registry of databases created by this tool ------------------------------------
    @property
    def _registry_path(self) -> Path:
        return self.cfg.paths.workspace_dir / REGISTRY_NAME

    def _registry(self) -> set[str]:
        try:
            data = json.loads(self._registry_path.read_text(encoding="utf-8"))
            return {str(x) for x in data} if isinstance(data, list) else set()
        except (OSError, json.JSONDecodeError):
            return set()

    def _save_registry(self, names: set[str]) -> None:
        self._registry_path.parent.mkdir(parents=True, exist_ok=True)
        self._registry_path.write_text(json.dumps(sorted(names)), encoding="utf-8")

    def check_isolation(self, *others: ServerIdentity | None) -> None:
        """The workspace server must be dedicated: never the source or destination server."""
        own = self.admin().identity()
        for other in others:
            if other is not None and own.same_server(other):
                raise SafetyError("the workspace server is the source or destination server "
                                  f"(server_uuid {own.server_uuid}): refusing")

    def purge_leftovers(self) -> list[str]:
        """Drop databases left by interrupted runs: ONLY those this tool recorded creating."""
        prefix = self.cfg.workspace.database_prefix
        registry = self._registry()
        existing = {str(r[0]) for r in self.admin().fetchall("SHOW DATABASES")}
        dropped = []
        for name in sorted(registry):
            if name == self.database or not name.startswith(prefix):
                continue
            if name in existing:
                self.admin().execute(f"DROP DATABASE {quote_ident(name)}")
                dropped.append(name)
            registry.discard(name)
        self._save_registry(registry)
        if dropped:
            log.warning("workspace: dropped %d leftover databases", len(dropped))
        return dropped

    def create(self) -> None:
        if not self.database.startswith(self.cfg.workspace.database_prefix):
            raise SafetyError("workspace database name does not carry the configured prefix")
        if self.admin().database_exists(self.database):
            raise SafetyError(f"workspace database {self.database} already exists")
        self._save_registry(self._registry() | {self.database})  # recorded BEFORE creation
        self.admin().execute(f"CREATE DATABASE {quote_ident(self.database)} "
                             "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        self.client = make_client(self.conn_cfg, "workspace", self.private_dir)

    def drop(self) -> None:
        with contextlib.suppress(Exception):
            self.admin().execute(f"DROP DATABASE IF EXISTS {quote_ident(self.database)}")
            self._save_registry(self._registry() - {self.database})
            log.info("workspace database dropped")

    def close(self) -> None:
        if self._admin is not None:
            self._admin.close()
            self._admin = None

    # -- loading ---------------------------------------------------------------------------
    def load_from_mysql(self, source: MySQLConnection, schema: Schema, strategy: StrategyFile,
                        timeout_s: int) -> LoadResult:
        assert self.client is not None
        src_client = make_client(source, "source", self.private_dir)
        data, structure, excluded = plan_tables(schema, strategy)
        views = list(schema.views) if self.cfg.objects.views == "import" else []
        filt = SqlStreamFilter(allow_views=self.cfg.objects.views == "import")
        sink = mysql_import_sink(self.client, self.database, timeout_s, _IMPORT_INIT)
        total = 0
        # Pass 1: structure of every copied table and view (no rows).
        structure_targets = data + structure + views
        if structure_targets:
            res = stream_dump(dump_args(src_client, source.database, tables=structure_targets,
                                        no_data=True), sink=sink, sql_filter=filt,
                              timeout_s=timeout_s)
            total += res.bytes_written
        # Pass 2: rows of anonymized / kept tables only.
        if data:
            args = dump_args(src_client, source.database, tables=data)
            args.insert(-len(data) - 1, "--no-create-info")
            res = stream_dump(args, sink=sink, sql_filter=filt, timeout_s=timeout_s)
            total += res.bytes_written
        log.info("workspace loaded: %d data tables, %d structure-only, %d excluded, %d views",
                 len(data), len(structure), len(excluded), len(views))
        return LoadResult(total, filt.stats.definers_removed, data, structure, excluded)

    def load_from_file(self, source: DumpFileSource, timeout_s: int) -> LoadResult:
        assert self.client is not None
        path = self.cfg.resolve(source.path)
        datasets = self.cfg.paths.datasets_dir.resolve()
        if not path.resolve().is_relative_to(datasets):
            raise ConfigError(f"source dump must be located under {datasets}")
        if not path.is_file():
            raise ConfigError(f"source dump not found: {path}")
        filt = SqlStreamFilter(allow_views=self.cfg.objects.views == "import")
        sink = mysql_import_sink(self.client, self.database, timeout_s, _IMPORT_INIT)
        written = 0

        def lines() -> Iterator[bytes]:
            nonlocal written
            for line in filt.filter(file_lines(path)):
                written += len(line)
                yield line

        sink(lines())
        return LoadResult(written, filt.stats.definers_removed, [], [], [])

    def apply_table_minimization(self, db: Database, schema: Schema, strategy: StrategyFile
                                 ) -> None:
        """For dump-file sources: drop excluded tables right after the restore."""
        _, _, excluded = plan_tables(schema, strategy)
        db.execute("SET SESSION foreign_key_checks=0")
        for table in excluded:
            db.execute(f"DROP TABLE IF EXISTS {quote_ident(table)}")
        db.execute("SET SESSION foreign_key_checks=1")

    # -- export ----------------------------------------------------------------------------
    def export_dump(self, path: Path, timeout_s: int, ignore_tables: list[str] | None = None
                    ) -> FileSinkResult:
        """mysqldump of the anonymized workspace into a gzip file (0600)."""
        assert self.client is not None
        sink, commit = gzip_file_sink(path)
        try:
            stream_dump(dump_args(self.client, self.database, ignore_tables=ignore_tables),
                        sink=sink, sql_filter=SqlStreamFilter(), timeout_s=timeout_s)
        except BaseException:
            discard_partial(path)
            raise
        return commit()
