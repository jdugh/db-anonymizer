from __future__ import annotations

import random
import re
from typing import Any

import pytest

from db_anonymizer.anonymizers.deterministic import (
    GroupMapper,
    MapperRegistry,
    collision_key,
    normalize,
)
from db_anonymizer.errors import ConfigError, ValidationFailed
from db_anonymizer.strategy import GroupDef

KEY = b"unit-test-key-0123456789abcdef!!"
OTHER_KEY = b"another-unit-test-key-abcdef0123"

EMAILS = [f"user{i}@exemple-fictif.fr" for i in range(60)] + [
    "Jane.Doe@Exemple-Fictif.FR", "  jane.doe@exemple-fictif.fr ", "élodie@exemple-fictif.fr"]
PHONES = [f"06{i:08d}" for i in range(0, 4000, 37)]


def mapper(kind: str = "email", key: bytes = KEY, name: str = "g", **kwargs: Any) -> GroupMapper:
    return GroupMapper(name, GroupDef(kind=kind, **kwargs), key, "fr_FR")


def run(m: GroupMapper, values: list[str]) -> dict[str, str]:
    for v in values:
        m.collect(v)
    m.assign_pending()
    return {v: m.map(v) for v in values}


# --------------------------------------------------------------------------------------
# normalization
# --------------------------------------------------------------------------------------
def test_normalize_steps() -> None:
    assert normalize("  Élodie  DUPONT ", ["trim", "lower", "strip_accents"]) == "elodie  dupont"
    assert normalize("+33 (0)6.12-34", ["digits"]) == "33061234"
    assert normalize("A b\t\nc", ["collapse_spaces"]) == "A b c"
    assert normalize("a-b_c!1", ["alnum", "upper"]) == "ABC1"


def test_collision_key_is_case_and_accent_insensitive() -> None:
    assert collision_key(" Éric@X.fr ") == collision_key("eric@x.FR")


def test_normalized_inputs_share_output() -> None:
    m = mapper("email", normalize=["trim", "lower"])
    out = run(m, ["Jane.Doe@Exemple-Fictif.FR", "  jane.doe@exemple-fictif.fr "])
    assert len(set(out.values())) == 1
    assert m.size == 1


def test_accent_normalization_shares_output() -> None:
    m = mapper("faker", provider="last_name", normalize=["trim", "lower", "strip_accents"])
    out = run(m, ["Lefèvre", "LEFEVRE", " lefevre"])
    assert len(set(out.values())) == 1


# --------------------------------------------------------------------------------------
# determinism & order independence
# --------------------------------------------------------------------------------------
def test_same_value_same_output_across_calls_and_instances() -> None:
    a = run(mapper(), EMAILS)
    b = run(mapper(), EMAILS)
    assert a == b
    m = mapper()
    run(m, EMAILS)
    assert m.map(EMAILS[0]) == m.map(EMAILS[0]) == a[EMAILS[0]]


def test_different_keys_give_different_outputs() -> None:
    a = run(mapper(key=KEY), EMAILS)
    b = run(mapper(key=OTHER_KEY), EMAILS)
    assert all(a[v] != b[v] for v in EMAILS)


def test_group_name_is_part_of_the_hmac() -> None:
    a = run(mapper(name="email_a"), EMAILS[:5])
    b = run(mapper(name="email_b"), EMAILS[:5])
    assert a != b


@pytest.mark.parametrize("kind,values,extra", [
    ("email", EMAILS, {}),
    ("digits", PHONES, {"normalize": ["digits"], "keep_prefix": 2}),
    ("hex", [f"ref-{i}" for i in range(200)], {"length": 2}),  # many collisions
    ("faker", [f"nom{i}" for i in range(80)], {"provider": "last_name"}),
])
def test_order_independence(kind: str, values: list[str], extra: dict[str, Any]) -> None:
    reference: dict[str, str] | None = None
    rng = random.Random(1234)
    for _ in range(5):
        shuffled = list(values)
        rng.shuffle(shuffled)
        m = mapper(kind, **extra)
        if kind == "faker":
            m.require_unique()
        result = run(m, shuffled)
        if reference is None:
            reference = result
        assert result == reference


def test_hex_collisions_are_resolved_deterministically() -> None:
    m = mapper("hex", length=2)
    out = run(m, [f"ref-{i}" for i in range(200)])
    assert len(set(out.values())) == 200
    assert m.collisions > 0


# --------------------------------------------------------------------------------------
# uniqueness / originals
# --------------------------------------------------------------------------------------
def test_email_outputs_unique_and_never_an_original() -> None:
    m = mapper("email", normalize=["trim", "lower"])
    out = run(m, EMAILS)
    outputs = list(dict.fromkeys(out.values()))
    assert len({collision_key(o) for o in outputs}) == len(outputs)
    originals = {collision_key(v) for v in EMAILS}
    assert not originals & {collision_key(o) for o in outputs}
    assert all(o.endswith("@example.invalid") for o in outputs)


def test_digits_output_never_equal_to_original_even_with_tiny_space() -> None:
    # 2 kept digits + 1 random digit: 10 possible outputs ("060".."069") for 9 inputs.
    # The 9 originals are forbidden outputs, so only "069" is left: the group must fail
    # rather than reuse an original value.
    values = [f"06{i}" for i in range(9)]
    m = mapper("digits", normalize=["digits"], keep_prefix=2)
    with pytest.raises(ValidationFailed):
        run(m, values)


def test_digits_output_avoids_originals() -> None:
    values = [f"06{i}" for i in range(5)]
    m = mapper("digits", normalize=["digits"], keep_prefix=2)
    out = run(m, values)
    assert set(out.values()).isdisjoint(values)
    assert len(set(out.values())) == 5


def test_faker_group_not_unique_by_default() -> None:
    m = mapper("faker", provider="random_element", args={"elements": ["A", "B"]})
    assert m.unique is False
    out = run(m, [f"x{i}" for i in range(20)])
    assert set(out.values()) <= {"A", "B"}  # duplicates allowed, no exhaustion error


def test_faker_require_unique_forces_injectivity() -> None:
    m = mapper("faker", provider="last_name")
    m.require_unique()
    out = run(m, [f"nom{i}" for i in range(150)])
    assert len({collision_key(v) for v in out.values()}) == 150


def test_exhaustion_raises_validation_failed() -> None:
    m = mapper("hex", length=1)  # 16 possible outputs
    with pytest.raises(ValidationFailed, match="unable to generate a unique value"):
        run(m, [f"v{i}" for i in range(40)])


# --------------------------------------------------------------------------------------
# output contracts
# --------------------------------------------------------------------------------------
def test_email_respects_smallest_length_and_same_value_for_both_columns() -> None:
    m = mapper("email", normalize=["trim", "lower"])
    m.add_column_contract(255, False, "users.email")
    m.add_column_contract(30, False, "contacts.email")
    out = run(m, EMAILS)
    assert m.contract.max_length == 30
    assert all(len(v) <= 30 for v in out.values())
    # what users.email and contacts.email receive for the same address is identical
    assert m.map("jane.doe@exemple-fictif.fr") == m.map("JANE.DOE@exemple-fictif.fr")


@pytest.mark.parametrize("limit", [24, 25, 26, 40])
def test_email_length_boundaries(limit: int) -> None:
    m = mapper("email")
    m.add_column_contract(limit, False, "t.c")
    out = run(m, EMAILS[:30])
    for value in out.values():
        assert len(value) <= limit
        assert re.fullmatch(r"[a-z0-9._-]+@example\.invalid", value)


def test_email_column_too_short_rejected() -> None:
    m = mapper("email")
    with pytest.raises(ConfigError, match="too short"):
        m.add_column_contract(23, False, "t.c")


def test_custom_email_domain() -> None:
    m = mapper("email", domain="anon.test")
    assert all(v.endswith("@anon.test") for v in run(m, EMAILS[:10]).values())


def test_uuid_contract() -> None:
    m = mapper("uuid")
    with pytest.raises(ConfigError, match="36"):
        m.add_column_contract(32, False, "t.c")
    out = run(mapper("uuid"), ["a", "b"])
    assert all(re.fullmatch(r"[0-9a-f-]{36}", v) for v in out.values())


def test_numeric_contract_requires_digits_kind() -> None:
    with pytest.raises(ConfigError, match="numeric column requires a group of kind 'digits'"):
        mapper("hex").add_column_contract(None, True, "t.n")


def test_group_mixing_numeric_and_text_rejected() -> None:
    m = mapper("digits", normalize=["digits"])
    m.add_column_contract(None, True, "a.siret")
    with pytest.raises(ConfigError, match="mixes numeric and text"):
        m.add_column_contract(14, False, "b.siret")


def test_numeric_digits_never_start_with_zero() -> None:
    m = mapper("digits", normalize=["digits"])
    m.add_column_contract(None, True, "t.n")
    out = run(m, [str(10_000 + i) for i in range(300)])
    assert all(not v.startswith("0") for v in out.values())


def test_digits_keep_prefix_and_formatting() -> None:
    m = mapper("digits", normalize=["digits"], keep_prefix=2)
    out = run(m, ["06 12 34 56 78", "0612345678", "07.98.76.54.32"])
    spaced, plain, dotted = out["06 12 34 56 78"], out["0612345678"], out["07.98.76.54.32"]
    assert re.fullmatch(r"06 \d\d \d\d \d\d \d\d", spaced)
    assert re.fullmatch(r"07\.\d\d\.\d\d\.\d\d\.\d\d", dotted)
    assert spaced.replace(" ", "") == plain  # same normalized input, same digits
    assert plain != "0612345678"


def test_digits_formatting_not_truncated_by_narrower_sibling_column() -> None:
    m = mapper("digits", normalize=["digits"], keep_prefix=2)
    m.add_column_contract(20, False, "contacts.phone")  # stores "06 12 34 56 78"
    m.add_column_contract(10, False, "users.phone")  # stores "0612345678"
    out = run(m, ["06 12 34 56 78", "0612345678"])
    assert out["06 12 34 56 78"].replace(" ", "") == out["0612345678"]


def test_skip_empty_values() -> None:
    m = mapper("email", normalize=["trim"])
    m.collect("   ")
    m.assign_pending()
    assert m.size == 0
    assert m.map("   ") == "   "


def test_map_on_demand_without_collect() -> None:
    m = mapper("hex", length=16)
    assert re.fullmatch(r"[0-9a-f]{16}", m.map("never-collected"))
    assert m.size == 1


def test_hex_long_lengths() -> None:
    out = run(mapper("hex", length=200), ["a", "b"])
    assert all(len(v) == 200 for v in out.values())


# --------------------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------------------
def test_registry_get_and_unknown() -> None:
    reg = MapperRegistry(KEY, "fr_FR", {"email": GroupDef(kind="email")})
    assert reg.get("email") is reg.get("email")
    with pytest.raises(ConfigError, match="unknown group"):
        reg.get("phone")


def test_registry_implicit_group() -> None:
    reg = MapperRegistry(KEY, "fr_FR", {})
    definition = GroupDef(kind="faker", provider="first_name", normalize=[])
    m = reg.implicit("__unique__users.login", definition)
    assert reg.implicit("__unique__users.login", definition) is m
    assert reg.get("__unique__users.login") is m  # now registered
    m.require_unique()
    run(m, ["a", "b", "c"])
    assert reg.stats()["__unique__users.login"]["values"] == 3
