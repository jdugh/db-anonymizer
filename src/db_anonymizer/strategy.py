"""Anonymization strategy file (rules), independent from connection settings.

Example::

    version: 1
    groups:
      email: {kind: email, normalize: [trim, lower]}
    tables:
      users:
        action: anonymize
        columns:
          id: keep
          email: {strategy: deterministic, group: email}
          first_name: {strategy: faker, provider: first_name}
          password_hash: {strategy: fixed, value: "!disabled"}
      sessions: truncate
    address_sets:
      property:
        table: properties
        fields: {housenumber: number, street: street, postcode: zip, city: city,
                 lat: latitude, lon: longitude}
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from db_anonymizer.config import format_validation_error, load_yaml_file
from db_anonymizer.errors import ConfigError

Scalar = str | int | float | bool


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Normalizer = Literal["trim", "lower", "upper", "digits", "alnum", "collapse_spaces",
                     "strip_accents"]


# --------------------------------------------------------------------------------------
# Consistency groups (shared mappings across columns / tables)
# --------------------------------------------------------------------------------------
class GroupDef(_Strict):
    kind: Literal["email", "faker", "digits", "hex", "uuid"]
    normalize: list[Normalizer] = Field(default_factory=lambda: ["trim"])  # type: ignore[arg-type]
    # kind=email
    domain: str = "example.invalid"
    # kind=faker
    provider: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    # kind=hex
    length: int | None = Field(default=None, ge=1, le=512)
    # kind=digits: number of leading digits kept (e.g. 2 keeps "06" of a mobile number)
    keep_prefix: int = Field(default=0, ge=0, le=6)
    skip_empty: bool = True

    @model_validator(mode="after")
    def _check(self) -> GroupDef:
        if self.kind == "faker" and not self.provider:
            raise ValueError("group kind=faker requires 'provider'")
        if self.provider is not None and not re.fullmatch(r"[a-z][a-z0-9_]*", self.provider):
            raise ValueError(f"invalid Faker provider name {self.provider!r}")
        if self.kind != "faker" and (self.provider or self.args):
            raise ValueError("'provider'/'args' are only valid for kind=faker")
        if not re.fullmatch(r"[a-z0-9.\-]+\.[a-z]+", self.domain):
            raise ValueError(f"invalid email domain {self.domain!r}")
        return self


# --------------------------------------------------------------------------------------
# Column strategies
# --------------------------------------------------------------------------------------
class _WhereMixin(_Strict):
    # Raw SQL condition (trusted configuration, like code). Only for SQL-applied strategies.
    where: str | None = None


class KeepStrategy(_Strict):
    strategy: Literal["keep"]


class TodoStrategy(_Strict):
    """Placeholder produced by generate-strategy: a human decision is required."""

    strategy: Literal["todo"]
    suggestion: str | None = None
    reason: str | None = None


class NullStrategy(_WhereMixin):
    strategy: Literal["null"]


class EmptyStrategy(_WhereMixin):
    strategy: Literal["empty"]


class FixedStrategy(_WhereMixin):
    strategy: Literal["fixed"]
    value: Scalar

    @field_validator("value")
    @classmethod
    def _finite(cls, value: Scalar) -> Scalar:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("fixed value must be a finite number")
        return value


class FakerStrategy(_WhereMixin):
    strategy: Literal["faker"]
    provider: str
    args: dict[str, Any] = Field(default_factory=dict)

    @field_validator("provider")
    @classmethod
    def _provider_name(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", value):
            raise ValueError(f"invalid Faker provider name {value!r}")
        return value


class DeterministicStrategy(_Strict):
    strategy: Literal["deterministic"]
    group: str


class CustomStrategy(_Strict):
    strategy: Literal["custom"]
    function: str
    args: dict[str, Any] = Field(default_factory=dict)


_SHORTHANDS = {"keep", "null", "empty", "todo"}


def _expand_column(value: Any) -> Any:
    if value is None:
        raise ValueError("empty/YAML-null column rule: write the strategy explicitly, e.g. "
                         "'null' (quoted), keep, empty or todo")
    if isinstance(value, str):
        if value in _SHORTHANDS:
            return {"strategy": value}
        raise ValueError(f"unknown column shorthand {value!r} (use keep/null/empty/todo or a "
                         "mapping with 'strategy')")
    return value


JsonLeafStrategy = Annotated[
    NullStrategy | EmptyStrategy | FixedStrategy | FakerStrategy | DeterministicStrategy
    | KeepStrategy,
    Field(discriminator="strategy"),
]


class JsonStrategy(_Strict):
    strategy: Literal["json"]

    @model_validator(mode="before")
    @classmethod
    def _expand_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("fields"), dict):
            data = dict(data)
            data["fields"] = {k: _expand_column(v) for k, v in data["fields"].items()}
        return data

    # dotted paths ("contact.email", "phones.*") -> leaf strategy
    fields: dict[str, JsonLeafStrategy] = Field(default_factory=dict)
    # what happens to string leaves that are not listed in `fields`
    others: Literal["keep", "redact", "null"] = "redact"
    invalid_json: Literal["abort", "null", "empty_object"] = "abort"


ColumnStrategy = Annotated[
    KeepStrategy | TodoStrategy | NullStrategy | EmptyStrategy | FixedStrategy | FakerStrategy
    | DeterministicStrategy | CustomStrategy | JsonStrategy,
    Field(discriminator="strategy"),
]

# --------------------------------------------------------------------------------------
# Tables
# --------------------------------------------------------------------------------------
class TableRule(_Strict):
    # anonymize: column rules apply; keep: copied as-is (explicit decision);
    # truncate: structure only; delete: rows deleted after restore; exclude: not copied at all.
    action: Literal["anonymize", "keep", "truncate", "delete", "exclude"] = "anonymize"
    columns: dict[str, ColumnStrategy] = Field(default_factory=dict)
    reason: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _expand(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"action": data}
        if isinstance(data, dict) and isinstance(data.get("columns"), dict):
            data = dict(data)
            data["columns"] = {k: _expand_column(v) for k, v in data["columns"].items()}
        return data

    @model_validator(mode="after")
    def _columns_only_for_anonymize(self) -> TableRule:
        if self.action != "anonymize" and self.columns:
            raise ValueError(f"'columns' is only allowed with action=anonymize (got {self.action})")
        return self


# --------------------------------------------------------------------------------------
# Geographic address sets
# --------------------------------------------------------------------------------------
AddressRole = Literal["housenumber", "rep", "street", "complement", "full_address", "postcode",
                      "city", "insee", "department", "region", "lat", "lon", "ban_id",
                      "geometry"]


class GeoParams(_Strict):
    min_distance_m: float | None = None
    max_distance_m: float | None = None
    same_department: bool | None = None
    same_city: bool | None = None
    same_postcode: bool | None = None
    min_candidates: int | None = None
    exclude_same_street: bool | None = None
    on_failure: Literal["abort", "expand_radius", "city_centroid", "nullify"] | None = None
    on_missing_coordinates: Literal["geocode", "abort", "nullify"] | None = None


class AddressSet(_Strict):
    table: str
    fields: dict[AddressRole, str]
    full_address_template: str = "{housenumber}{rep} {street}, {postcode} {city}"
    complement: Literal["null", "empty", "keep"] = "null"
    # Only WGS84 (SRID 4326) geometries are supported in V1 (no reprojection).
    geometry_srid: Literal[4326] = 4326
    params: GeoParams = GeoParams()

    @model_validator(mode="after")
    def _check(self) -> AddressSet:
        has_coords = "lat" in self.fields and "lon" in self.fields
        has_text = "street" in self.fields or "full_address" in self.fields
        if not (has_coords or has_text):
            raise ValueError("an address set needs lat+lon or street/full_address columns")
        if ("lat" in self.fields) != ("lon" in self.fields):
            raise ValueError("'lat' and 'lon' must be mapped together")
        columns = list(self.fields.values())
        if len(columns) != len(set(columns)):
            raise ValueError("a column cannot be mapped to several address roles")
        return self


class StrategyFile(_Strict):
    version: Literal[1]
    schema_fingerprint: str | None = None
    locale: str | None = None
    groups: dict[str, GroupDef] = Field(default_factory=dict)
    tables: dict[str, TableRule] = Field(default_factory=dict)
    address_sets: dict[str, AddressSet] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _references(self) -> StrategyFile:
        errors: list[str] = []
        for tname, rule in self.tables.items():
            for cname, col in rule.columns.items():
                groups = [col.group] if isinstance(col, DeterministicStrategy) else []
                if isinstance(col, JsonStrategy):
                    groups += [f.group for f in col.fields.values()
                               if isinstance(f, DeterministicStrategy)]
                errors += [f"{tname}.{cname}: unknown group {g!r}"
                           for g in groups if g not in self.groups]
        for sname, aset in self.address_sets.items():
            set_rule = self.tables.get(aset.table)
            if set_rule is None or set_rule.action != "anonymize":
                errors.append(f"address set {sname!r}: table {aset.table!r} must have "
                              "action=anonymize")
                continue
            for column in aset.fields.values():
                if column in set_rule.columns:
                    errors.append(f"{aset.table}.{column}: column is managed by address set "
                                  f"{sname!r} and must not also have a column strategy")
        if errors:
            raise ValueError("; ".join(errors))
        return self

    def address_columns(self) -> dict[str, dict[str, str]]:
        """{table: {column: address_set_name}}"""
        result: dict[str, dict[str, str]] = {}
        for sname, aset in self.address_sets.items():
            for column in aset.fields.values():
                result.setdefault(aset.table, {})[column] = sname
        return result


def load_strategy(path: Path) -> StrategyFile:
    raw = load_yaml_file(path)
    try:
        return StrategyFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid strategy file {path}:\n{format_validation_error(exc)}") from exc
