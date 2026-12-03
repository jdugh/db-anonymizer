from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from dba_factories import DEMO_STRATEGY, strategy
from pydantic import ValidationError

from db_anonymizer.errors import ConfigError
from db_anonymizer.strategy import (
    DeterministicStrategy,
    EmptyStrategy,
    FakerStrategy,
    FixedStrategy,
    GroupDef,
    JsonStrategy,
    KeepStrategy,
    NullStrategy,
    StrategyFile,
    TodoStrategy,
    load_strategy,
)

ADDRESS_FIELDS = {"street": "street", "postcode": "zip", "city": "city",
                  "lat": "latitude", "lon": "longitude"}


def _users(columns: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"tables": {"users": {"columns": columns}}, **extra}


# --------------------------------------------------------------------------------------
# demo strategy
# --------------------------------------------------------------------------------------
def test_demo_strategy_loads() -> None:
    s = load_strategy(DEMO_STRATEGY)
    assert s.tables["sessions"].action == "truncate"
    assert s.tables["audit_log"].action == "exclude"
    assert s.tables["countries"].action == "keep"
    users = s.tables["users"].columns
    assert isinstance(users["id"], KeepStrategy)
    assert isinstance(users["api_token"], NullStrategy)
    assert isinstance(users["email"], DeterministicStrategy)
    assert users["email"].group == "email"
    metadata = s.tables["cases"].columns["metadata"]
    assert isinstance(metadata, JsonStrategy)
    assert isinstance(metadata.fields["source"], KeepStrategy)
    assert s.address_columns()["properties"]["latitude"] == "property_address"


# --------------------------------------------------------------------------------------
# shorthands
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("shorthand,cls", [
    ("keep", KeepStrategy), ("null", NullStrategy), ("empty", EmptyStrategy),
    ("todo", TodoStrategy),
])
def test_column_shorthands(shorthand: str, cls: type) -> None:
    s = strategy(_users({"c": shorthand}))
    assert isinstance(s.tables["users"].columns["c"], cls)


@pytest.mark.parametrize("action", ["keep", "truncate", "delete", "exclude"])
def test_table_shorthands(action: str) -> None:
    s = strategy({"tables": {"t": action}})
    assert s.tables["t"].action == action
    assert s.tables["t"].columns == {}


def test_table_default_action_is_anonymize() -> None:
    assert strategy(_users({"id": "keep"})).tables["users"].action == "anonymize"


def test_unknown_table_shorthand_rejected() -> None:
    with pytest.raises(ValidationError):
        strategy({"tables": {"t": "drop"}})


def test_columns_only_with_anonymize() -> None:
    with pytest.raises(ValidationError, match="only allowed with action=anonymize"):
        strategy({"tables": {"t": {"action": "truncate", "columns": {"id": "keep"}}}})


def test_unknown_column_shorthand_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown column shorthand"):
        strategy(_users({"c": "fake"}))


def test_yaml_null_rule_rejected_with_clear_message(tmp_path: Path) -> None:
    path = tmp_path / "s.yml"
    # `api_token: null` (unquoted) is YAML null, a classic mistake.
    path.write_text("version: 1\ntables:\n  users:\n    columns:\n      api_token: null\n",
                    encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_strategy(path)
    message = str(exc_info.value)
    assert "YAML-null" in message
    assert "'null' (quoted)" in message


def test_quoted_null_accepted(tmp_path: Path) -> None:
    path = tmp_path / "s.yml"
    path.write_text("version: 1\ntables:\n  users:\n    columns:\n      api_token: \"null\"\n",
                    encoding="utf-8")
    assert isinstance(load_strategy(path).tables["users"].columns["api_token"], NullStrategy)


def test_unknown_keys_rejected() -> None:
    with pytest.raises(ValidationError):
        strategy(_users({"c": {"strategy": "keep", "extra": 1}}))
    with pytest.raises(ValidationError):
        strategy({"tables": {}, "unknown": 1})
    with pytest.raises(ValidationError):
        strategy({"groups": {"g": {"kind": "email", "domian": "x.invalid"}}})


# --------------------------------------------------------------------------------------
# groups
# --------------------------------------------------------------------------------------
def test_unknown_group_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown group 'nope'"):
        strategy(_users({"email": {"strategy": "deterministic", "group": "nope"}}))


def test_unknown_group_inside_json_rejected() -> None:
    rule = {"strategy": "json", "fields": {"a.email": {"strategy": "deterministic",
                                                       "group": "ghost"}}}
    with pytest.raises(ValidationError, match="unknown group 'ghost'"):
        strategy(_users({"doc": rule}))


def test_faker_group_requires_provider() -> None:
    with pytest.raises(ValidationError, match="requires 'provider'"):
        GroupDef(kind="faker")


def test_provider_only_for_faker_groups() -> None:
    with pytest.raises(ValidationError, match="only valid for kind=faker"):
        GroupDef(kind="email", provider="email")


@pytest.mark.parametrize("domain", ["example", "exa mple.invalid", "EXAMPLE.INVALID",
                                    "example.invalid;", "@example.invalid"])
def test_invalid_email_domain(domain: str) -> None:
    with pytest.raises(ValidationError, match="invalid email domain"):
        GroupDef(kind="email", domain=domain)


@pytest.mark.parametrize("bad", ["Last_Name", "last-name", "_private", "1name", "a.b", ""])
def test_faker_strategy_provider_name_validated(bad: str) -> None:
    with pytest.raises(ValidationError):
        FakerStrategy(strategy="faker", provider=bad)


def test_faker_strategy_provider_valid() -> None:
    rule = FakerStrategy(strategy="faker", provider="date_of_birth",
                         args={"minimum_age": 18})
    assert rule.args == {"minimum_age": 18}


def test_group_faker_provider_name_validated() -> None:
    with pytest.raises(ValidationError):
        GroupDef(kind="faker", provider="__class__")


@pytest.mark.parametrize("length", [0, 513])
def test_hex_length_bounds(length: int) -> None:
    with pytest.raises(ValidationError):
        GroupDef(kind="hex", length=length)


# --------------------------------------------------------------------------------------
# JSON fields
# --------------------------------------------------------------------------------------
def test_json_field_shorthands_expand() -> None:
    rule = {"strategy": "json", "fields": {"a": "keep", "b": "null", "c": "empty",
                                           "d": {"strategy": "fixed", "value": 3}},
            "others": "keep"}
    s = strategy(_users({"doc": rule}))
    doc = s.tables["users"].columns["doc"]
    assert isinstance(doc, JsonStrategy)
    assert isinstance(doc.fields["a"], KeepStrategy)
    assert isinstance(doc.fields["b"], NullStrategy)
    assert isinstance(doc.fields["c"], EmptyStrategy)
    assert isinstance(doc.fields["d"], FixedStrategy)
    assert doc.invalid_json == "abort"


def test_json_field_todo_not_allowed() -> None:
    with pytest.raises(ValidationError):
        strategy(_users({"doc": {"strategy": "json", "fields": {"a": "todo"}}}))


def test_json_field_yaml_null_rejected() -> None:
    with pytest.raises(ValidationError, match="YAML-null"):
        strategy(_users({"doc": {"strategy": "json", "fields": {"a": None}}}))


def test_json_defaults() -> None:
    doc = strategy(_users({"doc": {"strategy": "json"}})).tables["users"].columns["doc"]
    assert isinstance(doc, JsonStrategy)
    assert doc.others == "redact"


# --------------------------------------------------------------------------------------
# address sets
# --------------------------------------------------------------------------------------
def test_address_set_valid() -> None:
    s = strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                  "address_sets": {"a": {"table": "props", "fields": ADDRESS_FIELDS}}})
    assert s.address_columns() == {"props": {v: "a" for v in ADDRESS_FIELDS.values()}}


@pytest.mark.parametrize("action", ["keep", "truncate", None])
def test_address_set_table_must_be_anonymize(action: str | None) -> None:
    tables = {} if action is None else {"props": action}
    with pytest.raises(ValidationError, match="must have action=anonymize"):
        strategy({"tables": tables,
                  "address_sets": {"a": {"table": "props", "fields": ADDRESS_FIELDS}}})


def test_column_in_address_set_and_columns_rejected() -> None:
    with pytest.raises(ValidationError, match="managed by address set"):
        strategy({"tables": {"props": {"columns": {"id": "keep", "city": "keep"}}},
                  "address_sets": {"a": {"table": "props", "fields": ADDRESS_FIELDS}}})


def test_lat_without_lon_rejected() -> None:
    fields = {"street": "street", "lat": "latitude"}
    with pytest.raises(ValidationError, match="mapped together"):
        strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                  "address_sets": {"a": {"table": "props", "fields": fields}}})


def test_address_set_needs_coords_or_text() -> None:
    with pytest.raises(ValidationError, match="lat\\+lon or street"):
        strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                  "address_sets": {"a": {"table": "props", "fields": {"city": "city"}}}})


def test_column_mapped_to_two_roles_rejected() -> None:
    with pytest.raises(ValidationError, match="several address roles"):
        strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                  "address_sets": {"a": {"table": "props",
                                         "fields": {"street": "addr", "full_address": "addr"}}}})


def test_unknown_address_role_rejected() -> None:
    with pytest.raises(ValidationError):
        strategy({"tables": {"props": {"columns": {"id": "keep"}}},
                  "address_sets": {"a": {"table": "props",
                                         "fields": {"street": "s", "country": "c"}}}})


def test_strategy_file_is_frozen() -> None:
    s: StrategyFile = strategy({"tables": {"t": "keep"}})
    with pytest.raises(ValidationError):
        s.locale = "en_US"  # type: ignore[misc]
