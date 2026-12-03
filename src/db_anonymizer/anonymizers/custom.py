"""Registry of trusted Python transformers and hooks.

Only code shipped in the image is executed: built-in functions of this package and modules of
the ``db_anonymizer_plugins`` package explicitly listed in ``anonymization.plugins``. Nothing
is ever loaded from the configuration content, a URL or a path.

Plugin example (``plugins/db_anonymizer_plugins/my_app.py``)::

    from db_anonymizer.anonymizers.custom import register_transformer, register_hook

    @register_transformer("my_app.mask_reference")
    def mask_reference(value, ctx, **args):
        return None if value is None else "REF-" + ctx.registry.get("ref").map(str(value))[:8]

    @register_hook("my_app.disable_webhooks")
    def disable_webhooks(ctx):
        ctx.db.execute("UPDATE webhooks SET enabled = 0, url = NULL")
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from db_anonymizer.errors import ConfigError

log = logging.getLogger(__name__)

Transformer = Callable[..., Any]
Hook = Callable[["HookContext"], None]

_TRANSFORMERS: dict[str, Transformer] = {}
_HOOKS: dict[str, Hook] = {}

HOOK_PHASES = ("pre_anonymize", "post_anonymize", "pre_export", "post_publish")


@dataclass
class HookContext:
    """What a hook may use. ``db`` is the workspace database, except for ``post_publish``."""

    phase: str
    db: Any
    database: str
    run_id: str
    registry: Any = None
    notes: list[str] = field(default_factory=list)

    def note(self, message: str) -> None:
        """Value-free message added to the execution report."""
        self.notes.append(message)


def register_transformer(name: str) -> Callable[[Transformer], Transformer]:
    def decorator(func: Transformer) -> Transformer:
        if name in _TRANSFORMERS and _TRANSFORMERS[name] is not func:
            raise ConfigError(f"transformer {name!r} registered twice")
        _TRANSFORMERS[name] = func
        return func

    return decorator


def register_hook(name: str) -> Callable[[Hook], Hook]:
    def decorator(func: Hook) -> Hook:
        if name in _HOOKS and _HOOKS[name] is not func:
            raise ConfigError(f"hook {name!r} registered twice")
        _HOOKS[name] = func
        return func

    return decorator


def load_plugins(modules: list[str]) -> None:
    from db_anonymizer import hooks  # noqa: F401 - registers built-in hooks

    for module in modules:
        if not module.startswith("db_anonymizer_plugins."):
            raise ConfigError(f"untrusted plugin module {module!r}")
        try:
            importlib.import_module(module)
        except ImportError as exc:
            raise ConfigError(f"cannot import plugin {module!r}: {exc}") from exc
        log.info("plugin loaded: %s", module)


def get_transformer(name: str) -> Transformer:
    try:
        return _TRANSFORMERS[name]
    except KeyError:
        raise ConfigError(f"unknown custom transformer {name!r} (is its plugin listed in "
                          "anonymization.plugins?)") from None


def get_hook(name: str) -> Hook:
    try:
        return _HOOKS[name]
    except KeyError:
        raise ConfigError(f"unknown hook {name!r}") from None


def known_hooks() -> list[str]:
    return sorted(_HOOKS)
