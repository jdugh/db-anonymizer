"""Blocking data validation performed on the workspace before any export or publication.

Results contain only names and counts - never data values.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from db_anonymizer.config import ValidationConfig
from db_anonymizer.database import Database, quote_ident
from db_anonymizer.schema_inspector import Schema
from db_anonymizer.strategy import (
    CustomStrategy,
    DeterministicStrategy,
    EmptyStrategy,
    FakerStrategy,
    FixedStrategy,
    JsonStrategy,
    KeepStrategy,
    NullStrategy,
    StrategyFile,
)

log = logging.getLogger(__name__)

Status = Literal["pass", "warn", "fail"]

# Maximum share of rows allowed to keep their original value, per strategy family.
# Random Faker values can coincide with real ones (common first names...).
# "categorical": <= CATEGORICAL_MAX distinct source values (civility, gender...): random
# draws keep many values by chance, so the check is reported but never blocking.
UNCHANGED_TOLERANCE = {"deterministic": 0.0, "address": 0.0, "faker": 0.10,
                       "categorical": 1.0, "custom": 0.0}
CATEGORICAL_MAX = 10

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)")
_PHONE_FR = re.compile(r"(?<!\d)(?:\+33\s?|0033\s?|0)[1-9](?:[\s.\-]?\d{2}){4}(?!\d)")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b")


@dataclass
class CheckResult:
    name: str
    status: Status
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationReport:
    checks: list[CheckResult] = field(default_factory=list)

    def add(self, name: str, status: Status, detail: str = "", **data: Any) -> None:
        self.checks.append(CheckResult(name, status, detail, data))
        level = logging.ERROR if status == "fail" else logging.INFO
        log.log(level, "validation %s: %s %s", name, status, detail)

    @property
    def failed(self) -> list[CheckResult]:
        return [c for c in self.checks if c.status == "fail"]

    def as_dict(self) -> list[dict[str, Any]]:
        return [{"name": c.name, "status": c.status, "detail": c.detail, **c.data}
                for c in self.checks]


# --------------------------------------------------------------------------------------
# Original-value snapshot (row-level, keyed HMAC: no value is retained)
# --------------------------------------------------------------------------------------
@dataclass
class OriginalSnapshot:
    key: bytes
    # (table, column) -> (family, set of truncated HMAC(pk || value))
    digests: dict[tuple[str, str], tuple[str, set[bytes]]] = field(default_factory=dict)

    def _digest(self, pk: tuple[Any, ...], value: Any) -> bytes:
        material = repr(pk).encode() + b"\x00" + repr(value).encode()
        return hmac.new(self.key, material, hashlib.sha256).digest()[:16]

    def _rows(self, db: Database, schema: Schema, table: str, column: str,
              where: str | None = None) -> list[tuple[Any, ...]]:
        pk = schema.base_tables[table].primary_key
        cols = ", ".join(quote_ident(c) for c in [*pk, column])
        scope = f" AND ({where})" if where else ""
        rows: list[tuple[Any, ...]] = []
        for batch in db.iterate(f"SELECT {cols} FROM {quote_ident(table)} "
                                f"WHERE {quote_ident(column)} IS NOT NULL{scope}"):
            rows.extend(batch)
        return rows

    def capture(self, db: Database, schema: Schema, table: str, column: str,
                family: str, where: str | None = None) -> None:
        """Snapshot (keyed digests only) of the rows a strategy must change. For conditional
        rules, only the rows selected by the predicate BEFORE transformation are captured;
        the comparison looks them up by primary key, whatever their state afterwards."""
        if not schema.base_tables[table].primary_key:
            return
        pk_len = len(schema.base_tables[table].primary_key)
        rows = self._rows(db, schema, table, column, where)
        if family == "faker" and len({r[-1] for r in rows}) <= CATEGORICAL_MAX:
            family = "categorical"
        self.digests[(table, column)] = (family, {
            self._digest(tuple(r[:pk_len]), r[-1])
            for r in rows
            if not (isinstance(r[-1], str) and r[-1].strip() == "")
        })

    def compare(self, db: Database, schema: Schema, report: ValidationReport) -> None:
        for (table, column), (family, before) in self.digests.items():
            if not before:
                continue
            pk_len = len(schema.base_tables[table].primary_key)
            same = sum(1 for r in self._rows(db, schema, table, column)
                       if self._digest(tuple(r[:pk_len]), r[-1]) in before)
            ratio = same / len(before)
            tolerance = UNCHANGED_TOLERANCE.get(family, 0.0)
            status: Status = "fail" if ratio > tolerance else "pass"
            if family == "categorical":
                status = "warn" if ratio > UNCHANGED_TOLERANCE["faker"] else "pass"
            report.add(f"original_values:{table}.{column}", status,
                       f"{same}/{len(before)} rows kept their original value "
                       f"(tolerance {tolerance:.0%})", unchanged=same, total=len(before))


def capture_originals(db: Database, schema: Schema, strategy: StrategyFile,
                      snapshot: OriginalSnapshot) -> None:
    for tname, rule in strategy.tables.items():
        if rule.action != "anonymize" or tname not in schema.base_tables:
            continue
        for cname, col_rule in rule.columns.items():
            if isinstance(col_rule, DeterministicStrategy):
                kind = strategy.groups[col_rule.group].kind
                snapshot.capture(db, schema, tname, cname,
                                 "faker" if kind == "faker" else "deterministic")
            elif isinstance(col_rule, FakerStrategy):
                snapshot.capture(db, schema, tname, cname, "faker", col_rule.where)
            elif isinstance(col_rule, CustomStrategy):
                snapshot.capture(db, schema, tname, cname, "custom")
        for column, set_name in strategy.address_columns().get(tname, {}).items():
            role = next(r for r, c in strategy.address_sets[set_name].fields.items()
                        if c == column)
            if role in {"street", "full_address", "lat", "lon", "ban_id", "geometry"}:
                snapshot.capture(db, schema, tname, column, "address")


# --------------------------------------------------------------------------------------
# Structural checks
# --------------------------------------------------------------------------------------
def count_rows(db: Database, tables: list[str]) -> dict[str, int]:
    return {t: int(db.scalar(f"SELECT COUNT(*) FROM {quote_ident(t)}")) for t in tables}


def check_structure(db: Database, database: str, expected: Schema, strategy: StrategyFile,
                    before_counts: dict[str, int], cfg: ValidationConfig,
                    report: ValidationReport) -> None:
    from db_anonymizer.schema_inspector import inspect_schema

    actual = inspect_schema(db, database)
    kept = [t for t in expected.base_tables
            if strategy.tables.get(t) is None or strategy.tables[t].action != "exclude"]
    if cfg.check_schema:
        missing = sorted(set(kept) - set(actual.base_tables))
        extra = sorted(set(actual.base_tables) - set(kept))
        col_diff = sorted(
            t for t in kept if t in actual.base_tables
            and list(expected.base_tables[t].columns) != list(actual.base_tables[t].columns))
        ok = not (missing or extra or col_diff)
        report.add("schema", "pass" if ok else "fail",
                   "" if ok else f"missing={missing} unexpected={extra} columns_changed={col_diff}")
    if cfg.check_row_counts:
        after = count_rows(db, [t for t in kept if t in actual.base_tables])
        bad = []
        for table, count in after.items():
            action = strategy.tables[table].action if table in strategy.tables else "anonymize"
            expected_count = 0 if action in {"truncate", "delete"} else before_counts.get(table)
            if expected_count is not None and count != expected_count:
                bad.append(f"{table}: {count} != {expected_count}")
        report.add("row_counts", "fail" if bad else "pass", "; ".join(bad),
                   rows=sum(after.values()))
    if cfg.check_foreign_keys:
        orphans = foreign_key_orphans(db, actual)
        report.add("foreign_keys", "fail" if orphans else "pass",
                   "; ".join(f"{k}: {v} orphan rows" for k, v in orphans.items()))
    if cfg.check_unique_constraints:
        dupes = unique_duplicates(db, actual)
        report.add("unique_constraints", "fail" if dupes else "pass", "; ".join(dupes))
    if cfg.check_not_null:
        nulls = []
        for tbl in actual.base_tables.values():
            for column in tbl.columns.values():
                if not column.nullable and not column.generated:
                    n = int(db.scalar(f"SELECT COUNT(*) FROM {quote_ident(tbl.name)} "
                                      f"WHERE {quote_ident(column.name)} IS NULL"))
                    if n:
                        nulls.append(f"{tbl.name}.{column.name}: {n}")
        report.add("not_null", "fail" if nulls else "pass", "; ".join(nulls))


def foreign_key_orphans(db: Database, schema: Schema) -> dict[str, int]:
    result: dict[str, int] = {}
    for table in schema.base_tables.values():
        for fk in table.foreign_keys:
            if fk.ref_schema and fk.ref_schema != schema.database:
                continue
            join = " AND ".join(f"p.{quote_ident(r)} = c.{quote_ident(c)}"
                                for c, r in zip(fk.columns, fk.ref_columns, strict=True))
            not_null = " AND ".join(f"c.{quote_ident(c)} IS NOT NULL" for c in fk.columns)
            sql = (f"SELECT COUNT(*) FROM {quote_ident(table.name)} c LEFT JOIN "
                   f"{quote_ident(fk.ref_table)} p ON {join} WHERE {not_null} AND "
                   f"p.{quote_ident(fk.ref_columns[0])} IS NULL")
            count = int(db.scalar(sql))
            if count:
                result[f"{table.name}.{fk.name}"] = count
    return result


def unique_duplicates(db: Database, schema: Schema) -> list[str]:
    problems = []
    for table in schema.base_tables.values():
        keys = dict(table.unique_keys)
        for name, cols in keys.items():
            cols_sql = ", ".join(quote_ident(c) for c in cols)
            not_null = " AND ".join(f"{quote_ident(c)} IS NOT NULL" for c in cols)
            count = int(db.scalar(
                f"SELECT COUNT(*) FROM (SELECT {cols_sql} FROM {quote_ident(table.name)} "
                f"WHERE {not_null} GROUP BY {cols_sql} HAVING COUNT(*) > 1) d"))
            if count:
                problems.append(f"{table.name}.{name}: {count} duplicated keys")
    return problems


def check_policies(db: Database, strategy: StrategyFile, schema: Schema,
                   report: ValidationReport) -> None:
    """Constant strategies (secrets, tokens...) must have been applied to every row."""
    problems = []
    for tname, rule in strategy.tables.items():
        if tname not in schema.base_tables:
            continue
        t = quote_ident(tname)
        if rule.action in {"truncate", "delete"}:
            n = int(db.scalar(f"SELECT COUNT(*) FROM {t}"))
            if n:
                problems.append(f"{tname}: {n} rows remain after {rule.action}")
            continue
        if rule.action != "anonymize":
            continue
        for cname, col_rule in rule.columns.items():
            c = quote_ident(cname)
            where = getattr(col_rule, "where", None)
            # Conditional rules are checked on the rows they target (trusted predicate from
            # the strategy file); a predicate matching no row is reported.
            scope = f" AND ({where})" if where else ""
            if where and isinstance(col_rule, (NullStrategy, EmptyStrategy, FixedStrategy,
                                               FakerStrategy)):
                matched = int(db.scalar(f"SELECT COUNT(*) FROM {t} WHERE ({where})"))
                if matched == 0:
                    report.add(f"predicate:{tname}.{cname}", "warn",
                               "the 'where' condition matches no row")
            if isinstance(col_rule, NullStrategy):
                n = int(db.scalar(f"SELECT COUNT(*) FROM {t} WHERE {c} IS NOT NULL{scope}"))
            elif isinstance(col_rule, EmptyStrategy):
                n = int(db.scalar(f"SELECT COUNT(*) FROM {t} WHERE {c} <> ''{scope}"))
            elif isinstance(col_rule, FixedStrategy):
                n = int(db.scalar(f"SELECT COUNT(*) FROM {t} WHERE NOT ({c} <=> %s){scope}",
                                  (col_rule.value,)))
            else:
                continue
            if n:
                problems.append(f"{tname}.{cname}: {n} rows not neutralized")
    report.add("policies_applied", "fail" if problems else "pass", "; ".join(problems))


def sensitive_scan(db: Database, schema: Schema, strategy: StrategyFile, cfg: ValidationConfig,
                   report: ValidationReport) -> None:
    """Heuristic scan of columns kept as-is. A complement, never a guarantee."""
    scan = cfg.sensitive_scan
    if not scan.enabled:
        return
    allowed = {d.lower() for d in scan.allowed_email_domains}
    findings = []
    for tname, table in schema.base_tables.items():
        rule = strategy.tables.get(tname)
        if rule is None or rule.action in {"truncate", "delete", "exclude"}:
            continue
        managed = strategy.address_columns().get(tname, {})
        for cname, column in table.columns.items():
            if column.data_type not in {"char", "varchar", "text", "tinytext", "mediumtext",
                                        "longtext", "json"} or cname in managed:
                continue
            if rule.action == "anonymize":
                col_rule = rule.columns.get(cname)
                # scan columns kept as-is, and JSON documents whose unlisted values are kept
                # (listed JSON paths are transformed and would only yield false positives)
                scan_json = isinstance(col_rule, JsonStrategy) and col_rule.others == "keep"
                if not isinstance(col_rule, KeepStrategy) and not scan_json:
                    continue
            sql = (f"SELECT {quote_ident(cname)} FROM {quote_ident(tname)} WHERE "
                   f"{quote_ident(cname)} IS NOT NULL LIMIT {int(scan.sample_rows)}")
            emails = phones = ibans = 0
            for (value,) in db.fetchall(sql):
                text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
                emails += sum(1 for m in _EMAIL.finditer(text) if m.group(1).lower() not in allowed)
                phones += len(_PHONE_FR.findall(text))
                ibans += len(_IBAN.findall(text))
            if emails or phones or ibans:
                findings.append(f"{tname}.{cname}: emails={emails} phones={phones} "
                                f"ibans={ibans}")
    status: Status = "pass"
    if findings:
        status = "fail" if scan.blocking else "warn"
    report.add("sensitive_scan", status, "; ".join(findings))
