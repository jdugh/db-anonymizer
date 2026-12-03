"""Errors, validation results and reports must never carry raw data values."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from dba_factories import col, schema, strategy, table
from faker import Faker

from db_anonymizer.anonymizers.deterministic import GroupMapper, MapperRegistry
from db_anonymizer.anonymizers.json_fields import JsonTransformer
from db_anonymizer.config import ValidationConfig
from db_anonymizer.errors import ValidationFailed
from db_anonymizer.strategy import GroupDef, JsonStrategy
from db_anonymizer.validation import (
    CheckResult,
    OriginalSnapshot,
    ValidationReport,
    check_policies,
    sensitive_scan,
)

PII = ["jane.doe@gmail-fictif.com", "06 12 34 56 78", "FR76 3000 6000 0112 3456 7890 189",
       "Jeanne Fictive"]
KEY = b"no-pii-unit-test-key-0123456789a"


class FakeDb:
    """Minimal stand-in for ``Database`` returning fictitious rows."""

    def __init__(self, rows: list[tuple[Any, ...]], scalar_value: int = 0) -> None:
        self.rows = rows
        self.scalar_value = scalar_value
        self.queries: list[str] = []

    def iterate(self, sql: str, params: Any = None) -> Iterator[list[tuple[Any, ...]]]:
        self.queries.append(sql)
        yield list(self.rows)

    def fetchall(self, sql: str, params: Any = None) -> list[tuple[Any, ...]]:
        self.queries.append(sql)
        return list(self.rows)

    def scalar(self, sql: str, params: Any = None) -> int:
        self.queries.append(sql)
        return self.scalar_value


def _assert_clean(text: str) -> None:
    for value in PII:
        assert value not in text
    assert "jane" not in text.lower()
    assert "@gmail" not in text


def _report_text(report: ValidationReport) -> str:
    return json.dumps(report.as_dict(), default=str) + repr(report.checks)


# --------------------------------------------------------------------------------------
# mapper errors
# --------------------------------------------------------------------------------------
def test_exhausted_group_error_has_no_inputs() -> None:
    m = GroupMapper("ref", GroupDef(kind="hex", length=1), KEY, "fr_FR")
    inputs = [f"jane.doe+{i}@gmail-fictif.com" for i in range(40)]
    with pytest.raises(ValidationFailed) as exc_info:
        for value in inputs:
            m.collect(value)
        m.assign_pending()
    message = str(exc_info.value) + repr(exc_info.value.args)
    assert "group ref" in message
    for value in inputs:
        assert value not in message
    assert "jane" not in message


def test_exhausted_group_error_on_demand_map_has_no_input() -> None:
    m = GroupMapper("ref", GroupDef(kind="hex", length=1), KEY, "fr_FR")
    with pytest.raises(ValidationFailed) as exc_info:
        for i in range(40):
            m.map(f"Jeanne Fictive {i}")
    _assert_clean(str(exc_info.value))


def test_invalid_json_error_has_no_document() -> None:
    rule = JsonStrategy.model_validate({"strategy": "json"})
    t = JsonTransformer(rule, MapperRegistry(KEY, "fr_FR", {}), Faker("fr_FR"))
    with pytest.raises(ValidationFailed) as exc_info:
        t.transform('{"email": "jane.doe@gmail-fictif.com", broken')
    _assert_clean(str(exc_info.value))
    assert exc_info.value.__cause__ is None  # the JSONDecodeError (with the doc) is dropped
    assert exc_info.value.__suppress_context__


# --------------------------------------------------------------------------------------
# validation reports
# --------------------------------------------------------------------------------------
def test_check_result_and_report_structure() -> None:
    report = ValidationReport()
    report.add("schema", "pass")
    report.add("row_counts", "fail", "users: 1 != 2", rows=3)
    assert [c.name for c in report.failed] == ["row_counts"]
    assert report.as_dict()[1] == {"name": "row_counts", "status": "fail",
                                   "detail": "users: 1 != 2", "rows": 3}
    assert isinstance(report.checks[0], CheckResult)


def test_sensitive_scan_reports_counts_only() -> None:
    s = schema(table("contacts", col("id", "int"), col("notes", "text")))
    st = strategy({"tables": {"contacts": {"columns": {"id": "keep", "notes": "keep"}}}})
    db = FakeDb([(f"Appeler {PII[3]} au {PII[1]} ou {PII[0]}, IBAN {PII[2]}",),
                 (b"bytes: jane.doe@gmail-fictif.com",),
                 ("ok: contact@example.invalid",)])
    report = ValidationReport()
    sensitive_scan(db, s, st, ValidationConfig(), report)  # type: ignore[arg-type]
    check = report.checks[0]
    assert check.status == "fail"
    assert check.detail == "contacts.notes: emails=2 phones=1 ibans=1"
    _assert_clean(_report_text(report))


def test_sensitive_scan_non_blocking_is_warn() -> None:
    s = schema(table("contacts", col("id", "int"), col("notes", "text")))
    st = strategy({"tables": {"contacts": {"columns": {"id": "keep", "notes": "keep"}}}})
    cfg = ValidationConfig.model_validate({"sensitive_scan": {"blocking": False}})
    report = ValidationReport()
    sensitive_scan(FakeDb([(PII[0],)]), s, st, cfg, report)  # type: ignore[arg-type]
    assert report.checks[0].status == "warn"
    _assert_clean(_report_text(report))


def test_original_snapshot_holds_digests_and_reports_counts() -> None:
    s = schema(table("users", col("id", "int"), col("email")))
    rows = [(1, PII[0]), (2, "bob@gmail-fictif.com"), (3, "  ")]
    snapshot = OriginalSnapshot(KEY)
    snapshot.capture(FakeDb(rows), s, "users", "email", "deterministic")  # type: ignore[arg-type]
    family, digests = snapshot.digests[("users", "email")]
    assert family == "deterministic"
    assert len(digests) == 2  # blank values are ignored
    assert all(isinstance(d, bytes) and len(d) == 16 for d in digests)
    assert PII[0].encode() not in b"".join(digests)

    report = ValidationReport()
    # one row unchanged, one anonymized
    after = FakeDb([(1, PII[0]), (2, "x.1a2b3c4d@example.invalid")])
    snapshot.compare(after, s, report)  # type: ignore[arg-type]
    check = report.checks[0]
    assert check.name == "original_values:users.email"
    assert check.status == "fail"
    assert check.data == {"unchanged": 1, "total": 2}
    _assert_clean(_report_text(report))


def test_original_snapshot_categorical_faker_is_warn() -> None:
    s = schema(table("users", col("id", "int"), col("civility")))
    rows = [(i, "Mme" if i % 2 else "M.") for i in range(1, 30)]
    snapshot = OriginalSnapshot(KEY)
    snapshot.capture(FakeDb(rows), s, "users", "civility", "faker")  # type: ignore[arg-type]
    assert snapshot.digests[("users", "civility")][0] == "categorical"
    report = ValidationReport()
    snapshot.compare(FakeDb(rows), s, report)  # type: ignore[arg-type]
    assert report.checks[0].status == "warn"


def test_check_policies_reports_counts_only() -> None:
    s = schema(table("users", col("id", "int"), col("api_token"), col("pwd")),
               table("sessions", col("id", "int")))
    st = strategy({"tables": {
        "users": {"columns": {"id": "keep", "api_token": "null",
                              "pwd": {"strategy": "fixed", "value": "Jeanne Fictive"}}},
        "sessions": "truncate"}})
    report = ValidationReport()
    check_policies(FakeDb([], scalar_value=2), st, s, report)  # type: ignore[arg-type]
    check = report.checks[0]
    assert check.status == "fail"
    assert sorted(check.detail.split("; ")) == ["sessions: 2 rows remain after truncate",
                                                "users.api_token: 2 rows not neutralized",
                                                "users.pwd: 2 rows not neutralized"]
    _assert_clean(_report_text(report))
