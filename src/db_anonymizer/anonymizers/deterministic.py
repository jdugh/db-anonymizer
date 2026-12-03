"""Deterministic, collision-free value mappings shared across tables (consistency groups).

    output = generator(HMAC-SHA256(key, group || 0x00 || normalize(value)))

* The key is random per run by default: no mapping table is ever persisted.
* All distinct inputs of a group are collected first and assigned in the order of their
  digest, so the result does not depend on table/row processing order.
* Collisions are detected on the final stored value, compared case- and accent-insensitively;
  outputs equal to any original value of the group are also rejected.
* The output length is the smallest maximum length of the group's columns (one contract).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from faker import Faker

from db_anonymizer.errors import ConfigError, ValidationFailed
from db_anonymizer.strategy import GroupDef

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 50


def strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def normalize(value: str, steps: Iterable[str]) -> str:
    for step in steps:
        if step == "trim":
            value = value.strip()
        elif step == "lower":
            value = value.lower()
        elif step == "upper":
            value = value.upper()
        elif step == "digits":
            value = re.sub(r"\D", "", value)
        elif step == "alnum":
            value = re.sub(r"[^0-9A-Za-z]", "", value)
        elif step == "collapse_spaces":
            value = re.sub(r"\s+", " ", value)
        elif step == "strip_accents":
            value = strip_accents(value)
    return value


def collision_key(value: str) -> str:
    """Form under which two stored values could be considered equal by MySQL collations."""
    return strip_accents(value).casefold().strip()


@dataclass
class OutputContract:
    max_length: int | None = None
    numeric: bool = False

    def merge(self, max_length: int | None, numeric: bool, where: str) -> None:
        if self.max_length is None or (max_length is not None and max_length < self.max_length):
            self.max_length = max_length if max_length is not None else self.max_length
        if numeric != self.numeric and self._seen:
            raise ConfigError(f"group mixes numeric and text columns ({where})")
        self.numeric = numeric
        self._seen = True

    _seen: bool = False


class GroupMapper:
    """Mapping for one consistency group, valid for one run only."""

    def __init__(self, name: str, definition: GroupDef, key: bytes, locale: str) -> None:
        self.name = name
        self.definition = definition
        self._key = key
        self._locale = locale
        self.contract = OutputContract()
        self._mapping: dict[str, str] = {}
        self._used: set[str] = set()
        self._originals: set[str] = set()
        self._pending: set[str] = set()
        self.collisions = 0
        # Injective mapping by default, except Faker groups (names, cities...): their output
        # space is small and overlaps real values. Forced when a column is UNIQUE.
        self.unique = definition.kind != "faker"
        self.faker = Faker(locale)

    # -- configuration --------------------------------------------------------------------
    def require_unique(self) -> None:
        self.unique = True

    def add_column_contract(self, max_length: int | None, numeric: bool, where: str) -> None:
        if numeric and self.definition.kind not in {"digits"}:
            raise ConfigError(f"{where}: numeric column requires a group of kind 'digits'")
        self.contract.merge(max_length, numeric, where)
        if self.definition.kind == "email" and self.contract.max_length is not None \
                and self.contract.max_length < len(self.definition.domain) + 9:
            raise ConfigError(f"group {self.name}: column too short for anonymized emails "
                              f"({where})")
        if self.definition.kind == "uuid" and self.contract.max_length is not None \
                and self.contract.max_length < 36:
            raise ConfigError(f"group {self.name}: uuid needs 36 characters ({where})")

    # -- phase 1: collect ------------------------------------------------------------------
    def normalized(self, raw: str) -> str:
        return normalize(raw, self.definition.normalize)

    def collect(self, raw: str) -> None:
        norm = self.normalized(raw)
        if norm == "" and self.definition.skip_empty:
            return
        self._originals.add(collision_key(raw))
        self._originals.add(collision_key(norm))
        if norm not in self._mapping:
            self._pending.add(norm)

    # -- phase 2: assign -------------------------------------------------------------------
    def digest(self, norm: str, attempt: int = 0) -> bytes:
        msg = self.name.encode() + b"\x00" + norm.encode("utf-8") + b"\x00" + bytes([attempt])
        return hmac.new(self._key, msg, hashlib.sha256).digest()

    def assign_pending(self) -> None:
        for norm in sorted(self._pending, key=self.digest):
            self._assign(norm)
        self._pending.clear()

    def _assign(self, norm: str) -> str:
        if not self.unique:
            value = self._fit(self._generate(norm, self.digest(norm, 0)))
            self._mapping[norm] = value
            return value
        for attempt in range(MAX_ATTEMPTS):
            candidate = self._fit(self._generate(norm, self.digest(norm, attempt)))
            key = collision_key(candidate)
            if key and key not in self._used and key not in self._originals:
                self._used.add(key)
                self._mapping[norm] = candidate
                return candidate
            self.collisions += 1
        raise ValidationFailed(f"group {self.name}: unable to generate a unique value after "
                               f"{MAX_ATTEMPTS} attempts (output space too small?)")

    def map(self, raw: str) -> str:
        """Mapped value for a raw input (assigns on demand, e.g. for JSON leaves)."""
        norm = self.normalized(raw)
        if norm == "" and self.definition.skip_empty:
            return raw
        if norm not in self._mapping:
            self._originals.add(collision_key(raw))
            self._assign(norm)
        mapped = self._mapping[norm]
        if self.definition.kind == "digits":
            # Same digits everywhere; the raw formatting keeps the raw length, which already
            # fits the column the raw value comes from (no group-wide truncation).
            return _reformat_digits(raw, mapped)
        return mapped

    # -- generators ------------------------------------------------------------------------
    def _seeded_faker(self, digest: bytes) -> Faker:
        self.faker.seed_instance(int.from_bytes(digest[:8], "big"))
        return self.faker

    def _generate(self, norm: str, digest: bytes) -> str:
        kind = self.definition.kind
        if kind == "email":
            fake = self._seeded_faker(digest)
            local = strip_accents(fake.user_name()).lower()
            local = re.sub(r"[^a-z0-9._-]", "", local) or "user"
            suffix = digest[8:12].hex()
            domain = self.definition.domain
            room = (self.contract.max_length or 254) - len(domain) - len(suffix) - 2
            return f"{local[:max(room, 1)]}.{suffix}@{domain}"
        if kind == "faker":
            fake = self._seeded_faker(digest)
            provider = getattr(fake, self.definition.provider or "", None)
            if provider is None:
                raise ConfigError(f"group {self.name}: unknown Faker provider "
                                  f"{self.definition.provider!r}")
            return str(provider(**self.definition.args))
        if kind == "digits":
            digits = re.sub(r"\D", "", norm)
            keep = digits[: self.definition.keep_prefix]
            stream = int.from_bytes(digest, "big")
            body = []
            for _ in range(len(digits) - len(keep)):
                stream, digit = divmod(stream, 10)
                body.append(str(digit))
            out = keep + "".join(body)
            if self.contract.numeric and out[:1] == "0" and len(out) > 1:
                out = str(1 + int(out[0])) + out[1:]  # avoid losing a leading zero in numbers
            return out
        if kind == "hex":
            length = self.definition.length or 32
            material = b"".join(hmac.new(self._key, digest + bytes([i]), hashlib.sha256).digest()
                                for i in range(length // 64 + 1))
            return material.hex()[:length]
        if kind == "uuid":
            return str(uuid.UUID(bytes=digest[:16], version=4))
        raise ConfigError(f"unsupported group kind {kind}")

    def _fit(self, value: str) -> str:
        limit = self.contract.max_length
        if limit is not None and len(value) > limit:
            if self.definition.kind == "email":
                local, _, domain = value.partition("@")
                return local[: max(limit - len(domain) - 1, 1)] + "@" + domain
            return value[:limit]
        return value

    @property
    def size(self) -> int:
        return len(self._mapping)


def _reformat_digits(raw: str, mapped_digits: str) -> str:
    """Re-apply the formatting of ``raw`` (spaces, dots, +33...) to the mapped digits."""
    if not re.search(r"\D", raw):
        return mapped_digits
    digits = iter(mapped_digits)
    out = []
    for char in raw:
        if char.isdigit():
            out.append(next(digits, "0"))
        else:
            out.append(char)
    return "".join(out)


@dataclass
class MapperRegistry:
    key: bytes
    locale: str
    groups: dict[str, GroupDef]
    mappers: dict[str, GroupMapper] = field(default_factory=dict)

    def get(self, name: str) -> GroupMapper:
        if name not in self.mappers:
            if name not in self.groups:
                raise ConfigError(f"unknown group {name!r}")
            self.mappers[name] = GroupMapper(name, self.groups[name], self.key, self.locale)
        return self.mappers[name]

    def implicit(self, name: str, definition: GroupDef) -> GroupMapper:
        """Private group (e.g. Faker on a UNIQUE column) not declared in the strategy file."""
        if name not in self.mappers:
            self.mappers[name] = GroupMapper(name, definition, self.key, self.locale)
        return self.mappers[name]

    def stats(self) -> dict[str, Any]:
        return {name: {"values": m.size, "collisions_resolved": m.collisions}
                for name, m in self.mappers.items()}
