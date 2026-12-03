"""Check a strategy file against an inspected schema (strict coverage + type constraints).

In strict mode, any table or column without an explicit decision blocks the run, as does
any rule incompatible with SQL constraints (NOT NULL, length, uniqueness, foreign keys).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from db_anonymizer.errors import CoverageError
from db_anonymizer.schema_inspector import Column, Schema, Table
from db_anonymizer.strategy import (
    ColumnStrategy,
    DeterministicStrategy,
    EmptyStrategy,
    FakerStrategy,
    FixedStrategy,
    JsonStrategy,
    KeepStrategy,
    NullStrategy,
    StrategyFile,
    TodoStrategy,
)

TEXT_TYPES = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext", "json", "enum",
              "set"}
NUMERIC_TYPES = {"tinyint", "smallint", "mediumint", "int", "bigint", "decimal", "float",
                 "double", "bit"}


# Tables created by the tool itself: never part of the application schema.
TOOL_TABLES = {"_dba_target", "_dba_probe", "_pynonymizer_seed_fake_data"}


@dataclass
class CoverageReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    todo: list[str] = field(default_factory=list)
    fingerprint_changed: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and not self.todo

    def raise_if_blocking(self, strict: bool) -> None:
        problems = list(self.errors)
        if strict:
            problems += [f"{item}: decision required (strategy 'todo')" for item in self.todo]
            if self.fingerprint_changed:
                problems.append("schema fingerprint differs from the strategy file "
                                "(schema changed: review the strategy and update the fingerprint)")
        if problems:
            raise CoverageError("strategy does not safely cover the schema:\n  - "
                                + "\n  - ".join(problems))


def _fk_columns(schema: Schema) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """(table, column) -> list of linked (table, column) through foreign keys (both sides)."""
    links: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for table in schema.base_tables.values():
        for fk in table.foreign_keys:
            if fk.ref_schema and fk.ref_schema != schema.database:
                continue
            for col, ref_col in zip(fk.columns, fk.ref_columns, strict=True):
                a, b = (table.name, col), (fk.ref_table, ref_col)
                links.setdefault(a, []).append(b)
                links.setdefault(b, []).append(a)
    return links


def _check_column(table: Table, column: Column, rule: ColumnStrategy, report: CoverageReport
                  ) -> None:
    where = f"{table.name}.{column.name}"
    if column.generated and not isinstance(rule, KeepStrategy):
        report.errors.append(f"{where}: generated column, only 'keep' is allowed (its value is "
                             "recomputed from the anonymized columns)")
        return
    if isinstance(rule, NullStrategy) and not column.nullable:
        report.errors.append(f"{where}: 'null' strategy on a NOT NULL column")
    unconditional = getattr(rule, "where", None) is None
    # NULLs never collide in a MySQL UNIQUE index; any other constant does.
    if isinstance(rule, (EmptyStrategy, FixedStrategy)) and unconditional \
            and table.is_unique(column.name):
        report.errors.append(f"{where}: constant strategy on a UNIQUE column")
    if isinstance(rule, FixedStrategy):
        if isinstance(rule.value, str) and column.max_length is not None \
                and len(rule.value) > column.max_length:
            report.errors.append(f"{where}: fixed value longer than {column.max_length}")
        if isinstance(rule.value, str) and column.data_type in NUMERIC_TYPES:
            report.errors.append(f"{where}: text value on numeric column")
    if isinstance(rule, EmptyStrategy) and column.data_type not in TEXT_TYPES:
        report.errors.append(f"{where}: 'empty' strategy needs a text column "
                             f"(type {column.data_type})")
    if isinstance(rule, JsonStrategy) and column.data_type not in TEXT_TYPES:
        report.errors.append(f"{where}: 'json' strategy needs a JSON/text column")
    if isinstance(rule, (FakerStrategy, DeterministicStrategy)) and column.data_type in {
            "blob", "tinyblob", "mediumblob", "longblob", "binary", "varbinary"}:
        report.errors.append(f"{where}: binary column, use null/fixed/keep or a custom strategy")


def check_coverage(schema: Schema, strategy: StrategyFile) -> CoverageReport:
    report = CoverageReport()
    if strategy.schema_fingerprint and strategy.schema_fingerprint != schema.fingerprint():
        report.fingerprint_changed = True

    base = {n: t for n, t in schema.base_tables.items() if n not in TOOL_TABLES}
    for name in sorted(set(base) - set(strategy.tables)):
        report.todo.append(f"table {name} (new or uncategorized)")
    for name in sorted(set(strategy.tables) - set(base)):
        report.errors.append(f"table {name}: present in the strategy but not in the schema")

    address_cols = strategy.address_columns()
    fk_links = _fk_columns(schema)
    for tname, rule in strategy.tables.items():
        table = base.get(tname)
        if table is None:
            continue
        if rule.action in {"truncate", "delete", "exclude"}:
            for (t, c), linked in fk_links.items():
                if t != tname:
                    continue
                for other_t, _ in linked:
                    other = strategy.tables.get(other_t)
                    if other is not None and other.action in {"anonymize", "keep"} \
                            and any(fk.ref_table == tname for fk in base[other_t].foreign_keys
                                    if other_t in base):
                        report.warnings.append(
                            f"{other_t} references {tname} ({rule.action}): rows of {other_t} "
                            f"may violate the foreign key on {tname}.{c}")
            continue
        if rule.action == "keep":
            continue
        managed = address_cols.get(tname, {})
        for cname, column in table.columns.items():
            if cname in managed:
                continue
            col_rule = rule.columns.get(cname)
            if col_rule is None:
                if column.generated:
                    continue
                report.todo.append(f"column {tname}.{cname} (no strategy)")
                continue
            if isinstance(col_rule, TodoStrategy):
                report.todo.append(f"column {tname}.{cname}")
                continue
            _check_column(table, column, col_rule, report)
            linked = fk_links.get((tname, cname), [])
            if linked and not isinstance(col_rule, KeepStrategy):
                ok = isinstance(col_rule, DeterministicStrategy) and all(
                    isinstance(_rule_for(strategy, lt, lc), DeterministicStrategy)
                    and _rule_for(strategy, lt, lc).group == col_rule.group  # type: ignore[union-attr]
                    for lt, lc in linked)
                if not ok:
                    report.errors.append(
                        f"{tname}.{cname}: foreign-key column must be 'keep' or use the same "
                        "deterministic group on both sides")
        for cname in sorted(set(rule.columns) - set(table.columns)):
            report.errors.append(f"column {tname}.{cname}: in the strategy but not in the schema")
        for cname in managed:
            if cname not in table.columns:
                report.errors.append(f"address set column {tname}.{cname} not in the schema")
        if managed and not table.primary_key:
            report.errors.append(f"table {tname}: address sets require a primary key")
        if any(not isinstance(r, (KeepStrategy, TodoStrategy)) for r in rule.columns.values()) \
                and not table.primary_key:
            report.warnings.append(f"table {tname}: no primary key (Python strategies need one)")
    return report


def _rule_for(strategy: StrategyFile, table: str, column: str) -> ColumnStrategy | None:
    rule = strategy.tables.get(table)
    if rule is None:
        return None
    if rule.action == "keep":
        return KeepStrategy(strategy="keep")
    return rule.columns.get(column)
