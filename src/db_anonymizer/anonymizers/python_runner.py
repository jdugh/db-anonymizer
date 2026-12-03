"""Apply the Python-side strategies to the workspace database.

* deterministic groups (and Faker on UNIQUE columns, through implicit private groups);
* JSON documents;
* custom trusted transformers.

Geographic address sets are applied by ``anonymizers.geographic``.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from faker import Faker

from db_anonymizer.anonymizers.custom import get_transformer
from db_anonymizer.anonymizers.deterministic import GroupMapper, MapperRegistry
from db_anonymizer.anonymizers.json_fields import make_json_function
from db_anonymizer.coverage import NUMERIC_TYPES
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.errors import ConfigError
from db_anonymizer.schema_inspector import Schema, Table
from db_anonymizer.strategy import (
    CustomStrategy,
    DeterministicStrategy,
    FakerStrategy,
    GroupDef,
    JsonStrategy,
    StrategyFile,
)

log = logging.getLogger(__name__)

BATCH = 2000


@dataclass
class ColumnTask:
    table: str
    column: str
    mapper: GroupMapper


@dataclass
class RowTask:
    table: str
    column: str
    kind: str  # "json" | "custom"
    function: Callable[[Any], Any]


@dataclass
class PythonPlan:
    column_tasks: list[ColumnTask] = field(default_factory=list)
    row_tasks: list[RowTask] = field(default_factory=list)
    counters: Counter[str] = field(default_factory=Counter)

    @property
    def empty(self) -> bool:
        return not self.column_tasks and not self.row_tasks


@dataclass
class CustomContext:
    registry: MapperRegistry
    table: str
    column: str


def build_python_plan(strategy: StrategyFile, schema: Schema, registry: MapperRegistry,
                      faker: Faker) -> PythonPlan:
    plan = PythonPlan()
    for tname, rule in strategy.tables.items():
        table = schema.base_tables.get(tname)
        if rule.action != "anonymize" or table is None:
            continue
        for cname, col_rule in rule.columns.items():
            column = table.columns[cname]
            where = f"{tname}.{cname}"
            numeric = column.data_type in NUMERIC_TYPES
            if isinstance(col_rule, DeterministicStrategy):
                mapper = registry.get(col_rule.group)
                mapper.add_column_contract(column.max_length, numeric, where)
                if table.in_unique_key(cname):
                    mapper.require_unique()
                plan.column_tasks.append(ColumnTask(tname, cname, mapper))
            elif isinstance(col_rule, FakerStrategy) and table.is_unique(cname):
                if col_rule.where:
                    raise ConfigError(f"{where}: 'where' is not supported for Faker on a UNIQUE "
                                      "column")
                mapper = registry.implicit(
                    f"__unique__{tname}.{cname}",
                    GroupDef(kind="faker", provider=col_rule.provider, args=col_rule.args,
                             normalize=[]),
                )
                mapper.add_column_contract(column.max_length, False, where)
                mapper.require_unique()
                plan.column_tasks.append(ColumnTask(tname, cname, mapper))
            elif isinstance(col_rule, JsonStrategy):
                func, _ = make_json_function(col_rule, registry, faker)
                plan.row_tasks.append(RowTask(tname, cname, "json", func))
            elif isinstance(col_rule, CustomStrategy):
                transformer = get_transformer(col_rule.function)
                ctx = CustomContext(registry, tname, cname)
                args = dict(col_rule.args)

                def func(value: Any, _t: Callable[..., Any] = transformer,
                         _c: CustomContext = ctx, _a: dict[str, Any] = args) -> Any:
                    return _t(value, _c, **_a)

                plan.row_tasks.append(RowTask(tname, cname, "custom", func))
    return plan


def _distinct_values(db: Database, table: str, column: str) -> Iterator[str]:
    sql = (f"SELECT DISTINCT CONVERT({quote_ident(column)} USING utf8mb4) COLLATE utf8mb4_bin "
           f"FROM {quote_ident(table)} WHERE {quote_ident(column)} IS NOT NULL")
    for batch in db.iterate(sql):
        for (value,) in batch:
            yield str(value)


def _sha(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _apply_mapping(db: Database, task: ColumnTask) -> int:
    t, c = quote_ident(task.table), quote_ident(task.column)
    db.execute("DROP TEMPORARY TABLE IF EXISTS _dba_map")
    db.execute("CREATE TEMPORARY TABLE _dba_map (h BINARY(32) PRIMARY KEY, v LONGTEXT) "
               "ENGINE=InnoDB")
    rows: list[tuple[bytes, str]] = []
    total = 0
    for raw in list(_distinct_values(db, task.table, task.column)):
        rows.append((_sha(raw), task.mapper.map(raw)))
        if len(rows) >= BATCH:
            total += db.executemany("INSERT INTO _dba_map (h, v) VALUES (%s, %s)", rows)
            rows = []
    total += db.executemany("INSERT INTO _dba_map (h, v) VALUES (%s, %s)", rows)
    updated = db.execute(
        f"UPDATE {t} JOIN _dba_map m ON m.h = UNHEX(SHA2(CONVERT({c} USING utf8mb4), 256)) "
        f"SET {t}.{c} = m.v"
    )
    db.execute("DROP TEMPORARY TABLE IF EXISTS _dba_map")
    return updated


def _pk_batches(db: Database, table: Table, column: str) -> Iterator[list[tuple[Any, ...]]]:
    """Keyset pagination over (pk..., column) - safe while updating the same table."""
    pk = table.primary_key
    cols = ", ".join(quote_ident(c) for c in [*pk, column])
    order = ", ".join(quote_ident(c) for c in pk)
    last: tuple[Any, ...] | None = None
    while True:
        if last is None:
            rows = db.fetchall(f"SELECT {cols} FROM {quote_ident(table.name)} ORDER BY {order} "
                               f"LIMIT {BATCH}")
        else:
            cond = f"({order}) > ({', '.join(['%s'] * len(pk))})"
            rows = db.fetchall(f"SELECT {cols} FROM {quote_ident(table.name)} WHERE {cond} "
                               f"ORDER BY {order} LIMIT {BATCH}", last)
        if not rows:
            return
        yield rows
        last = tuple(rows[-1][: len(pk)])


def _apply_rows(db: Database, table: Table, task: RowTask) -> int:
    if not table.primary_key:
        raise ConfigError(f"{task.table}.{task.column}: {task.kind} strategy requires a primary "
                          "key")
    pk = table.primary_key
    cond = " AND ".join(f"{quote_ident(c)} = %s" for c in pk)
    sql = (f"UPDATE {quote_ident(task.table)} SET {quote_ident(task.column)} = %s "
           f"WHERE {cond}")
    changed = 0
    for rows in _pk_batches(db, table, task.column):
        updates = []
        for row in rows:
            value = row[-1]
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            new = task.function(value)
            if new != value:
                updates.append((new, *row[: len(pk)]))
        changed += db.executemany(sql, updates)
    return changed


def run_python_plan(db: Database, schema: Schema, plan: PythonPlan) -> dict[str, int]:
    """Execute the plan. Foreign-key checks are disabled for the session (re-validated later)."""
    db.execute("SET SESSION foreign_key_checks = 0")
    # Phase 1: collect all distinct inputs of every group (order independence).
    for task in plan.column_tasks:
        for raw in _distinct_values(db, task.table, task.column):
            task.mapper.collect(raw)
    for mapper in {id(t.mapper): t.mapper for t in plan.column_tasks}.values():
        mapper.assign_pending()
    # Phase 2: apply.
    stats: Counter[str] = Counter()
    for task in plan.column_tasks:
        updated = _apply_mapping(db, task)
        stats[f"deterministic:{task.mapper.name}"] += updated
        log.info("deterministic %s.%s: %d rows", task.table, task.column, updated)
    for row_task in plan.row_tasks:
        changed = _apply_rows(db, schema.base_tables[row_task.table], row_task)
        stats[row_task.kind] += changed
        log.info("%s %s.%s: %d rows", row_task.kind, row_task.table, row_task.column, changed)
    db.execute("SET SESSION foreign_key_checks = 1")
    return dict(stats)
