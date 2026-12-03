from __future__ import annotations

import json
from typing import Any

import pytest
from faker import Faker

from db_anonymizer.anonymizers.deterministic import MapperRegistry
from db_anonymizer.anonymizers.json_fields import REDACTED, JsonTransformer, make_json_function
from db_anonymizer.errors import ValidationFailed
from db_anonymizer.strategy import GroupDef, JsonStrategy

KEY = b"json-unit-test-key-0123456789abc"
GROUPS = {"email": GroupDef(kind="email", normalize=["trim", "lower"]),
          "phone": GroupDef(kind="digits", normalize=["digits"], keep_prefix=2)}

DOC = {
    "contact": {"email": "Jane.Doe@exemple-fictif.fr", "phone": "06 11 22 33 44",
                "name": "Jane Doe"},
    "source": "web",
    "score": 12.5,
    "count": 3,
    "vip": True,
    "missing": None,
    "tags": ["prospect", "jane-doe-2024"],
    "visits": [{"slot": "matin", "who": "Jane"}, {"slot": "soir", "who": "John"}],
}


def transformer(fields: dict[str, Any], others: str = "redact", invalid: str = "abort",
                registry: MapperRegistry | None = None) -> JsonTransformer:
    rule = JsonStrategy.model_validate({"strategy": "json", "fields": fields, "others": others,
                                        "invalid_json": invalid})
    reg = registry or MapperRegistry(KEY, "fr_FR", GROUPS)
    return JsonTransformer(rule, reg, Faker("fr_FR"))


def apply(t: JsonTransformer, doc: Any = DOC) -> Any:
    out = t.transform(json.dumps(doc))
    assert out is not None
    return json.loads(out)


def test_others_redact_strings_numbers_keep_booleans_and_nulls() -> None:
    out = apply(transformer({}))
    assert out["source"] == REDACTED
    assert out["contact"]["email"] == REDACTED
    assert out["score"] == 0
    assert out["count"] == 0
    assert out["vip"] is True
    assert out["missing"] is None
    assert out["tags"] == [REDACTED, REDACTED]
    assert out["visits"][1] == {"slot": REDACTED, "who": REDACTED}


def test_others_keep() -> None:
    assert apply(transformer({}, others="keep")) == DOC


def test_others_null_keeps_booleans() -> None:
    out = apply(transformer({}, others="null"))
    assert out["source"] is None
    assert out["score"] is None
    assert out["vip"] is True
    assert out["contact"] == {"email": None, "phone": None, "name": None}


def test_explicit_paths_and_wildcards() -> None:
    t = transformer({"source": "keep", "tags.*": "keep", "visits.*.slot": "keep",
                     "contact.name": {"strategy": "fixed", "value": "Anonyme"},
                     "contact.phone": "null", "count": "empty"})
    out = apply(t)
    assert out["source"] == "web"
    assert out["tags"] == DOC["tags"]
    assert [v["slot"] for v in out["visits"]] == ["matin", "soir"]
    assert [v["who"] for v in out["visits"]] == [REDACTED, REDACTED]
    assert out["contact"]["name"] == "Anonyme"
    assert out["contact"]["phone"] is None
    assert out["count"] == ""
    assert out["contact"]["email"] == REDACTED


def test_wildcard_matches_any_key_at_one_level_only() -> None:
    t = transformer({"*.email": "keep"})
    out = apply(t, {"a": {"email": "x@exemple-fictif.fr"}, "email": "top@exemple-fictif.fr",
                    "b": {"c": {"email": "deep@exemple-fictif.fr"}}})
    assert out["a"]["email"] == "x@exemple-fictif.fr"
    assert out["email"] == REDACTED
    assert out["b"]["c"]["email"] == REDACTED


def test_path_on_subtree_replaces_whole_subtree() -> None:
    out = apply(transformer({"contact": "null"}, others="keep"))
    assert out["contact"] is None
    assert out["source"] == "web"


def test_faker_leaf() -> None:
    out = apply(transformer({"contact.name": {"strategy": "faker", "provider": "name"}},
                            others="keep"))
    assert out["contact"]["name"] != "Jane Doe"
    assert isinstance(out["contact"]["name"], str)


def test_deterministic_leaf_consistent_with_column_mapping() -> None:
    registry = MapperRegistry(KEY, "fr_FR", GROUPS)
    email_mapper = registry.get("email")
    for raw in ("jane.doe@exemple-fictif.fr", "autre@exemple-fictif.fr"):
        email_mapper.collect(raw)
    email_mapper.assign_pending()
    column_value = email_mapper.map("jane.doe@exemple-fictif.fr")
    t = transformer({"contact.email": {"strategy": "deterministic", "group": "email"},
                     "contact.phone": {"strategy": "deterministic", "group": "phone"}},
                    others="keep", registry=registry)
    out = apply(t)
    assert out["contact"]["email"] == column_value  # normalized (case-insensitive) match
    assert out["contact"]["phone"].startswith("06 ")
    assert out["contact"]["phone"] != DOC["contact"]["phone"]
    # same document again -> same values
    assert apply(t) == out


def test_deterministic_leaf_null_stays_null() -> None:
    t = transformer({"missing": {"strategy": "deterministic", "group": "email"}}, others="keep")
    assert apply(t)["missing"] is None


def test_leaves_changed_counter() -> None:
    t = transformer({"source": "keep"}, others="keep")
    apply(t)
    assert t.leaves_changed == 0
    t2 = transformer({"source": "null"}, others="keep")
    apply(t2)
    assert t2.leaves_changed == 1


@pytest.mark.parametrize("raw", ["{not json", "", "{'single': 'quotes'}"])
def test_invalid_json_policies(raw: str) -> None:
    with pytest.raises(ValidationFailed, match="invalid JSON") as exc_info:
        transformer({}, invalid="abort").transform(raw)
    assert raw not in str(exc_info.value) or raw == ""
    assert transformer({}, invalid="null").transform(raw) is None
    assert transformer({}, invalid="empty_object").transform(raw) == "{}"


def test_none_document_stays_none() -> None:
    assert transformer({}).transform(None) is None


def test_scalar_and_unicode_documents() -> None:
    t = transformer({}, others="keep")
    assert t.transform('"Élodie"') == '"Élodie"'
    assert transformer({}).transform('"Élodie"') == f'"{REDACTED}"'
    assert transformer({}).transform("[1, true, null]") == "[0,true,null]"


def test_make_json_function() -> None:
    rule = JsonStrategy.model_validate({"strategy": "json", "others": "null"})
    func, t = make_json_function(rule, MapperRegistry(KEY, "fr_FR", {}), Faker("fr_FR"))
    assert func('{"a": "x"}') == '{"a":null}'
    assert t.leaves_changed == 1
