from __future__ import annotations

from typing import Any

import pytest
from dba_factories import col, fk, schema, strategy, table

from db_anonymizer.coverage import CoverageReport, check_coverage
from db_anonymizer.errors import CoverageError, SafetyError


def _users_schema(**extra_cols: Any) -> Any:
    return schema(table("users", col("id", "int", nullable=False, max_length=None),
                        col("email", nullable=False),
                        col("nickname", "varchar", max_length=8),
                        *extra_cols.values(),
                        unique={"uq_email": ["email"]}))


def _users_rule(**columns: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"id": "keep", "email": "keep", "nickname": "keep"}
    base.update(columns)
    return {"tables": {"users": {"columns": base}}}


def test_full_coverage_ok() -> None:
    report = check_coverage(_users_schema(), strategy(_users_rule()))
    assert report.ok
    report.raise_if_blocking(strict=True)


def test_new_table_is_todo() -> None:
    s = _users_schema()
    s.tables["payments"] = table("payments", col("id", "int"))
    report = check_coverage(s, strategy(_users_rule()))
    assert report.todo == ["table payments (new or uncategorized)"]
    assert not report.ok


def test_uncovered_column_is_todo() -> None:
    s = _users_schema(phone=col("phone"))
    report = check_coverage(s, strategy(_users_rule()))
    assert report.todo == ["column users.phone (no strategy)"]


def test_explicit_todo_is_todo() -> None:
    report = check_coverage(_users_schema(), strategy(_users_rule(nickname="todo")))
    assert report.todo == ["column users.nickname"]


def test_strict_mode_raises_on_todo_non_strict_does_not() -> None:
    report = check_coverage(_users_schema(phone=col("phone")), strategy(_users_rule()))
    with pytest.raises(CoverageError, match=r"users.phone"):
        report.raise_if_blocking(strict=True)
    report.raise_if_blocking(strict=False)  # todo only: tolerated in non-strict mode


def test_coverage_error_is_a_safety_error() -> None:
    assert issubclass(CoverageError, SafetyError)


def test_errors_block_even_in_non_strict_mode() -> None:
    report = CoverageReport(errors=["x"])
    with pytest.raises(CoverageError):
        report.raise_if_blocking(strict=False)


def test_null_on_not_null_column() -> None:
    report = check_coverage(_users_schema(), strategy(_users_rule(email="null")))
    assert any("'null' strategy on a NOT NULL column" in e for e in report.errors)


@pytest.mark.parametrize("rule", ["empty", {"strategy": "fixed", "value": "x@example.invalid"}])
def test_constant_on_unique_column(rule: Any) -> None:
    report = check_coverage(_users_schema(), strategy(_users_rule(email=rule)))
    assert any("constant strategy on a UNIQUE column" in e for e in report.errors)


def test_constant_on_unique_with_where_is_allowed() -> None:
    rule = {"strategy": "fixed", "value": "x", "where": "id = 1"}
    report = check_coverage(_users_schema(), strategy(_users_rule(email=rule)))
    assert not any("UNIQUE" in e for e in report.errors)


def test_null_on_nullable_unique_is_allowed() -> None:
    s = schema(table("users", col("id", "int", nullable=False), col("token"),
                     unique={"uq_token": ["token"]}))
    report = check_coverage(s, strategy({"tables": {"users": {"columns": {
        "id": "keep", "token": "null"}}}}))
    assert report.errors == []
    assert report.ok


def test_constant_on_primary_key_rejected() -> None:
    s = schema(table("codes", col("code", "varchar", nullable=False), pk=["code"]))
    report = check_coverage(s, strategy({"tables": {"codes": {"columns": {
        "code": {"strategy": "fixed", "value": "A"}}}}}))
    assert any("UNIQUE" in e for e in report.errors)


def test_fixed_value_too_long() -> None:
    rule = {"strategy": "fixed", "value": "123456789"}  # 9 > varchar(8)
    report = check_coverage(_users_schema(), strategy(_users_rule(nickname=rule)))
    assert any("fixed value longer than 8" in e for e in report.errors)
    ok = check_coverage(_users_schema(), strategy(_users_rule(
        nickname={"strategy": "fixed", "value": "12345678"})))
    assert ok.errors == []


def test_text_fixed_on_numeric_and_empty_on_numeric() -> None:
    s = schema(table("t", col("id", "int", nullable=False), col("amount", "int")))
    r1 = check_coverage(s, strategy({"tables": {"t": {"columns": {
        "id": "keep", "amount": {"strategy": "fixed", "value": "zero"}}}}}))
    assert any("text value on numeric column" in e for e in r1.errors)
    r2 = check_coverage(s, strategy({"tables": {"t": {"columns": {
        "id": "keep", "amount": "empty"}}}}))
    assert any("'empty' strategy needs a text column" in e for e in r2.errors)


def test_generated_column_must_be_keep() -> None:
    s = schema(table("t", col("id", "int"), col("full", generated=True)))
    bad = check_coverage(s, strategy({"tables": {"t": {"columns": {
        "id": "keep", "full": {"strategy": "faker", "provider": "name"}}}}}))
    assert any("generated column" in e for e in bad.errors)
    good = check_coverage(s, strategy({"tables": {"t": {"columns": {
        "id": "keep", "full": "keep"}}}}))
    assert good.ok
    # an uncovered generated column is not a todo (recomputed from the others)
    implicit = check_coverage(s, strategy({"tables": {"t": {"columns": {"id": "keep"}}}}))
    assert implicit.ok


def test_binary_column_rejects_faker_and_deterministic() -> None:
    s = schema(table("t", col("id", "int"), col("photo", "blob", max_length=None)))
    report = check_coverage(s, strategy({"tables": {"t": {"columns": {
        "id": "keep", "photo": {"strategy": "faker", "provider": "name"}}}}}))
    assert any("binary column" in e for e in report.errors)


# --------------------------------------------------------------------------------------
# foreign keys
# --------------------------------------------------------------------------------------
def _fk_schema() -> Any:
    users = table("users", col("id", "int"), col("email", nullable=False),
                  unique={"uq": ["email"]})
    orders = table("orders", col("id", "int"), col("user_email"),
                   fks=[fk("fk_orders_user", ["user_email"], "users", ["email"])])
    return schema(users, orders)


def _fk_strategy(user_email: Any, orders_email: Any) -> Any:
    return strategy({
        "groups": {"email": {"kind": "email"}, "other": {"kind": "email"}},
        "tables": {"users": {"columns": {"id": "keep", "email": user_email}},
                   "orders": {"columns": {"id": "keep", "user_email": orders_email}}},
    })


def test_fk_columns_both_keep_ok() -> None:
    assert check_coverage(_fk_schema(), _fk_strategy("keep", "keep")).ok


def test_fk_columns_same_group_ok() -> None:
    rule = {"strategy": "deterministic", "group": "email"}
    assert check_coverage(_fk_schema(), _fk_strategy(rule, rule)).ok


@pytest.mark.parametrize("user_email,orders_email", [
    ({"strategy": "deterministic", "group": "email"}, "keep"),
    ({"strategy": "deterministic", "group": "email"},
     {"strategy": "deterministic", "group": "other"}),
    ({"strategy": "faker", "provider": "email"}, {"strategy": "faker", "provider": "email"}),
    ("keep", {"strategy": "deterministic", "group": "email"}),
], ids=["det-vs-keep", "different-groups", "faker", "keep-vs-det"])
def test_fk_columns_inconsistent_rejected(user_email: Any, orders_email: Any) -> None:
    report = check_coverage(_fk_schema(), _fk_strategy(user_email, orders_email))
    assert any("foreign-key column must be 'keep'" in e for e in report.errors)


def test_fk_to_keep_table_rejected_when_deterministic() -> None:
    s = _fk_schema()
    st = strategy({"groups": {"email": {"kind": "email"}},
                   "tables": {"users": "keep",
                              "orders": {"columns": {"id": "keep", "user_email": {
                                  "strategy": "deterministic", "group": "email"}}}}})
    report = check_coverage(s, st)
    assert any("orders.user_email: foreign-key column" in e for e in report.errors)


def test_truncated_parent_referenced_by_kept_child_warns() -> None:
    s = _fk_schema()
    st = strategy({"tables": {"users": "truncate",
                              "orders": {"columns": {"id": "keep", "user_email": "keep"}}}})
    report = check_coverage(s, st)
    assert any("orders references users (truncate)" in w for w in report.warnings)


# --------------------------------------------------------------------------------------
# fingerprint / tool tables / stale entries
# --------------------------------------------------------------------------------------
def test_fingerprint_mismatch_blocks_in_strict_mode_only() -> None:
    s = _users_schema()
    data = _users_rule()
    data["schema_fingerprint"] = "sha256:" + "0" * 64
    report = check_coverage(s, strategy(data))
    assert report.fingerprint_changed
    with pytest.raises(CoverageError, match="fingerprint"):
        report.raise_if_blocking(strict=True)
    report.raise_if_blocking(strict=False)


def test_matching_fingerprint_ok() -> None:
    s = _users_schema()
    data = _users_rule()
    data["schema_fingerprint"] = s.fingerprint()
    report = check_coverage(s, strategy(data))
    assert not report.fingerprint_changed


def test_fingerprint_changes_with_schema() -> None:
    a = _users_schema()
    b = _users_schema(phone=col("phone"))
    assert a.fingerprint() != b.fingerprint()
    assert a.fingerprint() == _users_schema().fingerprint()


@pytest.mark.parametrize("tool_table", ["_dba_target", "_dba_probe",
                                        "_pynonymizer_seed_fake_data"])
def test_tool_tables_ignored(tool_table: str) -> None:
    s = _users_schema()
    s.tables[tool_table] = table(tool_table, col("target_id"))
    report = check_coverage(s, strategy(_users_rule()))
    assert report.ok


def test_views_are_not_todo() -> None:
    s = _users_schema()
    s.tables["v_users"] = table("v_users", col("email"), kind="view")
    assert check_coverage(s, strategy(_users_rule())).ok


def test_stale_table_in_strategy_is_error() -> None:
    data = _users_rule()
    data["tables"]["legacy"] = "keep"
    report = check_coverage(_users_schema(), strategy(data))
    assert "table legacy: present in the strategy but not in the schema" in report.errors


def test_stale_column_in_strategy_is_error() -> None:
    report = check_coverage(_users_schema(), strategy(_users_rule(fax="null")))
    assert "column users.fax: in the strategy but not in the schema" in report.errors


def test_address_set_columns_are_managed() -> None:
    s = schema(table("props", col("id", "int"), col("street"), col("city"),
                     col("latitude", "double", max_length=None),
                     col("longitude", "double", max_length=None)))
    st = strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                   "address_sets": {"a": {"table": "props", "fields": {
                       "street": "street", "city": "city", "lat": "latitude",
                       "lon": "longitude"}}}})
    assert check_coverage(s, st).ok


def test_address_set_requires_primary_key_and_existing_columns() -> None:
    s = schema(table("props", col("street"), col("city"), pk=[]))
    st = strategy({"tables": {"props": {"columns": {}}},
                   "address_sets": {"a": {"table": "props", "fields": {
                       "street": "street", "city": "city", "postcode": "zip"}}}})
    report = check_coverage(s, st)
    assert "table props: address sets require a primary key" in report.errors
    assert "address set column props.zip not in the schema" in report.errors
