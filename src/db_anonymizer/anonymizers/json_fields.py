"""Anonymization of JSON documents by dotted paths.

Paths use ``.`` as separator and ``*`` as a wildcard for any object key or array index:
``contact.email``, ``phones.*``, ``*.iban``. Leaves not matched by any path follow the
``others`` policy: ``keep``, ``redact`` (strings -> "[redacted]", numbers -> 0) or ``null``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from faker import Faker

from db_anonymizer.anonymizers.deterministic import MapperRegistry
from db_anonymizer.errors import ValidationFailed
from db_anonymizer.strategy import (
    DeterministicStrategy,
    EmptyStrategy,
    FakerStrategy,
    FixedStrategy,
    JsonLeafStrategy,
    JsonStrategy,
    KeepStrategy,
    NullStrategy,
)

REDACTED = "[redacted]"


def _match(pattern: list[str], path: list[str]) -> bool:
    return len(pattern) == len(path) and all(p in ("*", s) for p, s in zip(pattern, path,
                                                                            strict=True))


class JsonTransformer:
    def __init__(self, rule: JsonStrategy, registry: MapperRegistry, faker: Faker) -> None:
        self.rule = rule
        self.registry = registry
        self.faker = faker
        self.patterns = [(path.split("."), leaf) for path, leaf in rule.fields.items()]
        self.leaves_changed = 0

    def _leaf_rule(self, path: list[str]) -> JsonLeafStrategy | None:
        for pattern, leaf in self.patterns:
            if _match(pattern, path):
                return leaf
        return None

    def _apply_leaf(self, leaf: JsonLeafStrategy, value: Any) -> Any:
        if isinstance(leaf, KeepStrategy):
            return value
        self.leaves_changed += 1
        if isinstance(leaf, NullStrategy):
            return None
        if isinstance(leaf, EmptyStrategy):
            return ""
        if isinstance(leaf, FixedStrategy):
            return leaf.value
        if isinstance(leaf, FakerStrategy):
            return getattr(self.faker, leaf.provider)(**leaf.args)
        if isinstance(leaf, DeterministicStrategy):
            if value is None:
                return None
            return self.registry.get(leaf.group).map(str(value))
        raise ValidationFailed(f"unsupported JSON leaf strategy {type(leaf).__name__}")

    def _others(self, value: Any) -> Any:
        policy = self.rule.others
        if policy == "keep" or value is None or isinstance(value, bool):
            return value
        self.leaves_changed += 1
        if policy == "null":
            return None
        if isinstance(value, str):
            return REDACTED
        if isinstance(value, (int, float)):
            return 0
        return value

    def _walk(self, node: Any, path: list[str]) -> Any:
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                sub = [*path, str(key)]
                leaf = self._leaf_rule(sub)
                out[key] = self._apply_leaf(leaf, value) if leaf is not None \
                    else self._walk(value, sub)
            return out
        if isinstance(node, list):
            result = []
            for index, value in enumerate(node):
                sub = [*path, str(index)]
                leaf = self._leaf_rule(sub)
                result.append(self._apply_leaf(leaf, value) if leaf is not None
                              else self._walk(value, sub))
            return result
        leaf = self._leaf_rule(path) if path else None
        if leaf is not None:
            return self._apply_leaf(leaf, node)
        return self._others(node)

    def transform(self, raw: str | None) -> str | None:
        if raw is None:
            return None
        try:
            document = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            policy = self.rule.invalid_json
            if policy == "null":
                return None
            if policy == "empty_object":
                return "{}"
            raise ValidationFailed("invalid JSON document found (policy invalid_json=abort)"
                                   ) from None
        return json.dumps(self._walk(document, []), ensure_ascii=False, separators=(",", ":"))


def make_json_function(rule: JsonStrategy, registry: MapperRegistry, faker: Faker
                       ) -> tuple[Callable[[Any], Any], JsonTransformer]:
    transformer = JsonTransformer(rule, registry, faker)
    return transformer.transform, transformer
