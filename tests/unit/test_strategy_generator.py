from __future__ import annotations

import pytest
import yaml
from dba_factories import col, fk, schema, table

from db_anonymizer.coverage import check_coverage
from db_anonymizer.strategy import StrategyFile, TodoStrategy
from db_anonymizer.strategy_generator import HEADER, analyze, classify_column, render_draft


def _classify(name: str, data_type: str = "varchar") -> tuple[str, dict] | None:
    t = table("t", col("id", "int"), col(name, data_type))
    return classify_column(t, t.columns[name])


@pytest.mark.parametrize("name,category,strategy", [
    ("email", "email", "deterministic"),
    ("contact_email", "email", "deterministic"),
    ("courriel", "email", "deterministic"),
    ("prenom", "first_name", "faker"),
    ("first_name", "first_name", "faker"),
    ("nom", "last_name", "deterministic"),
    ("last_name", "last_name", "deterministic"),
    ("telephone", "phone", "deterministic"),
    ("mobile", "phone", "deterministic"),
    ("password", "password", "fixed"),
    ("mot_de_passe", "password", "fixed"),
    ("api_token", "secret", "null"),
    ("token", "secret", "null"),
    ("iban", "bank", "null"),
    ("adresse", "address", "todo"),
    ("code_postal", "address", "todo"),
    ("latitude", "geo_lat", "todo"),
    ("lng", "geo_lon", "todo"),
    ("siret", "siret", "deterministic"),
    ("notes", "free_text", "empty"),
])
def test_classify_column(name: str, category: str, strategy: str) -> None:
    hit = _classify(name)
    assert hit is not None
    assert hit[0] == category
    assert hit[1]["strategy"] == strategy


def test_classify_column_uses_comment() -> None:
    t = table("t", col("id", "int"), col("c1"))
    t.columns["c1"].comment = "Courriel du client"
    hit = classify_column(t, t.columns["c1"])
    assert hit is not None
    assert hit[0] == "email"


@pytest.mark.parametrize("name", ["quantity", "amount", "color"])
def test_unknown_columns_not_classified(name: str) -> None:
    assert _classify(name) is None


def _sample_schema() -> object:
    users = table("users", col("id", "int", nullable=False), col("email", nullable=False),
                  col("prenom"), col("nom"), col("telephone"), col("password"),
                  col("api_token", nullable=False), col("iban"), col("adresse"),
                  col("latitude", "double", max_length=None), col("mystery"),
                  col("created_at", "datetime", max_length=None),
                  col("full", generated=True), unique={"uq": ["email"]})
    orders = table("orders", col("id", "int"), col("user_id", "int"),
                   col("account_ref", "int"),
                   fks=[fk("fk_u", ["user_id"], "users", ["id"]),
                        fk("fk_a", ["account_ref"], "users", ["id"])])
    sessions = table("sessions", col("id", "int"), col("payload", "text"))
    return schema(users, orders, sessions)


def test_analyze_draft_decisions() -> None:
    draft, detections, decisions = analyze(_sample_schema())  # type: ignore[arg-type]
    users = draft["tables"]["users"]["columns"]
    assert users["id"] == "keep"
    assert users["created_at"] == "keep"
    assert users["full"] == "keep"
    assert users["mystery"] == {"strategy": "todo", "reason": "unrecognized column"}
    assert users["email"] == {"strategy": "deterministic", "group": "email"}
    assert users["telephone"] == {"strategy": "deterministic", "group": "phone"}
    assert users["iban"] == {"strategy": "null"}
    # 'null' proposal on a NOT NULL varchar becomes 'empty'
    assert users["api_token"] == {"strategy": "empty"}
    assert users["adresse"]["strategy"] == "todo"
    assert "address" in users["adresse"]["reason"]
    orders = draft["tables"]["orders"]["columns"]
    assert orders == {"id": "keep", "user_id": "keep", "account_ref": "keep"}
    assert set(draft["groups"]) == {"email", "last_name", "phone"}
    assert any("users.mystery: unrecognized" in d for d in decisions)
    assert any("table sessions" in d and "truncate" in d for d in decisions)
    assert any("address_sets" in d for d in decisions)
    assert {d.column for d in detections} >= {"email", "iban", "adresse"}


def test_null_proposal_on_not_null_non_text_becomes_todo() -> None:
    s = schema(table("t", col("id", "int"), col("secret_key", "int", nullable=False)))
    draft, _, decisions = analyze(s)
    assert draft["tables"]["t"]["columns"]["secret_key"] == {"strategy": "todo",
                                                            "reason": "NOT NULL column"}
    assert decisions == ["t.secret_key: secret -> decision required"]


def test_rendered_draft_valid_and_blocking() -> None:
    s = _sample_schema()
    draft, _, _ = analyze(s)  # type: ignore[arg-type]
    text = render_draft(draft)
    assert text.startswith(HEADER)
    assert "HUMAN REVIEW REQUIRED" in text
    data = yaml.safe_load(text)
    assert data["schema_fingerprint"] == s.fingerprint()  # type: ignore[attr-defined]
    parsed = StrategyFile.model_validate(data)
    assert isinstance(parsed.tables["users"].columns["mystery"], TodoStrategy)
    # the draft is never usable as-is in strict mode
    report = check_coverage(s, parsed)  # type: ignore[arg-type]
    assert report.todo
    assert not report.fingerprint_changed


def test_fk_column_with_pii_like_name_is_keep() -> None:
    templates = table("mail_templates", col("id", "int"))
    users = table("users", col("id", "int"), col("mail_template_id", "int"),
                  fks=[fk("fk_t", ["mail_template_id"], "mail_templates", ["id"])])
    draft, _, _ = analyze(schema(templates, users))
    assert draft["tables"]["users"]["columns"]["mail_template_id"] == "keep"
