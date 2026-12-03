from __future__ import annotations

import shlex
from typing import Any

import pytest
import yaml
from pynonymizer.strategy.parser import StrategyParser
from pynonymizer.strategy.table import TableStrategyTypes

from db_anonymizer.anonymizers.pynonymizer import NON_STRICT_INIT, PynonymizerPlan, sql_literal
from db_anonymizer.strategy import EmptyStrategy, FakerStrategy, FixedStrategy, NullStrategy


@pytest.mark.parametrize("value,expected", [
    (None, "(NULL)"),
    (True, "(1)"),
    (False, "(0)"),
    (0, "(0)"),
    (-42, "(-42)"),
    (3.5, "(3.5)"),
    ("abc", "('abc')"),
    ("", "('')"),
    ("O'Brien", "('O''Brien')"),
    ("a\\b", "('a\\\\b')"),
    ("\\'; DROP TABLE users; --", "('\\\\''; DROP TABLE users; --')"),
    ("nul\x00byte", "('nulbyte')"),
    ("Élodie", "('Élodie')"),
])
def test_sql_literal(value: Any, expected: str) -> None:
    assert sql_literal(value) == expected


def test_sql_literal_quotes_are_balanced() -> None:
    for text in ["'", "''", "\\", "\\'", "a'b\\'c", "'\\"]:
        rendered = sql_literal(text)[1:-1]  # strip parentheses
        inner = rendered[1:-1]
        # after removing escaped pairs, no lone quote nor backslash may remain
        assert "'" not in inner.replace("''", "").replace("\\\\", "")
        assert "\\" not in inner.replace("\\\\", "")


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_sql_literal_rejects_non_finite_floats(value: float) -> None:
    with pytest.raises(ValueError, match="non-finite"):
        sql_literal(value)


def _parse(plan: PynonymizerPlan) -> Any:
    raw = yaml.safe_load(plan.to_yaml("fr_FR"))
    assert raw["locale"] == "fr_FR"
    return StrategyParser().parse_config(raw)


def test_plan_accepted_by_pynonymizer_parser() -> None:
    plan = PynonymizerPlan()
    plan.add_table_action("sessions", "truncate")
    plan.add_table_action("audit_log", "delete")
    plan.add_column("users", "api_token", NullStrategy(strategy="null"))
    plan.add_column("users", "notes", EmptyStrategy(strategy="empty"))
    plan.add_column("users", "password_hash",
                    FixedStrategy(strategy="fixed", value="!anonymized-'disabled'\\"))
    plan.add_column("users", "flag", FixedStrategy(strategy="fixed", value=True))
    plan.add_column("users", "first_name", FakerStrategy(strategy="faker", provider="first_name"))
    plan.add_column("contacts", "birth_date", FakerStrategy(
        strategy="faker", provider="date_of_birth", args={"minimum_age": 20, "maximum_age": 90}))
    plan.add_column("contacts", "civility", FakerStrategy(
        strategy="faker", provider="random_element", args={"elements": ["M.", "Mme"]}))
    plan.add_column("app_settings", "value", FixedStrategy(
        strategy="fixed", value="neutralized", where="name IN ('smtp_host','smtp_user')"))
    assert plan.column_count == 8
    assert not plan.empty

    parsed = _parse(plan)
    by_name = {t.table_name: t for t in parsed.table_strategies}
    assert by_name["sessions"].strategy_type == TableStrategyTypes.TRUNCATE
    assert by_name["audit_log"].strategy_type == TableStrategyTypes.DELETE
    assert by_name["users"].strategy_type == TableStrategyTypes.UPDATE_COLUMNS
    users = {c.column_name: c for c in by_name["users"].column_strategies}
    assert users["api_token"].value == "(NULL)"
    assert users["notes"].value == "('')"
    assert users["password_hash"].value == "('!anonymized-''disabled''\\\\')"
    assert users["flag"].value == "(1)"
    assert users["first_name"].fake_type == "first_name"
    contacts = {c.column_name: c for c in by_name["contacts"].column_strategies}
    assert contacts["birth_date"].fake_args == {"minimum_age": 20, "maximum_age": 90}
    settings = by_name["app_settings"].column_strategies[0]
    assert settings.where_condition == "name IN ('smtp_host','smtp_user')"


def test_null_and_empty_use_literals_not_deprecated_empty_type() -> None:
    plan = PynonymizerPlan()
    plan.add_column("t", "a", EmptyStrategy(strategy="empty"))
    raw = yaml.safe_load(plan.to_yaml("fr_FR"))
    assert raw["tables"]["t"]["columns"]["a"] == {"type": "literal", "value": "('')"}


def test_where_on_every_rule_kind_is_accepted() -> None:
    plan = PynonymizerPlan()
    plan.add_column("t", "a", NullStrategy(strategy="null", where="id > 1"))
    plan.add_column("t", "b", EmptyStrategy(strategy="empty", where="id > 2"))
    plan.add_column("t", "c", FakerStrategy(strategy="faker", provider="name", where="id > 3"))
    parsed = _parse(plan)
    columns = parsed.table_strategies[0].column_strategies
    wheres = {c.column_name: c.where_condition for c in columns}
    assert wheres == {"a": "id > 1", "b": "id > 2", "c": "id > 3"}


def test_unknown_faker_provider_is_refused_by_pynonymizer() -> None:
    plan = PynonymizerPlan()
    plan.add_column("t", "a", FakerStrategy(strategy="faker", provider="not_a_real_provider"))
    with pytest.raises(Exception):  # noqa: B017 - pynonymizer raises its own error type
        _parse(plan)


def test_empty_plan() -> None:
    assert PynonymizerPlan().empty


def test_non_strict_init_is_one_shell_token() -> None:
    tokens = shlex.split(NON_STRICT_INIT)
    assert len(tokens) == 1
    assert tokens[0].startswith("--init-command=SET SESSION sql_mode=")
    assert "'STRICT_TRANS_TABLES'" in tokens[0]
    assert "'STRICT_ALL_TABLES'" in tokens[0]
