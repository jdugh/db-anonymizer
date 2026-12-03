"""Hooks and transformers used by the demo configuration (fictitious CRM)."""

from __future__ import annotations

from typing import Any

from db_anonymizer.anonymizers.custom import HookContext, register_hook, register_transformer


@register_hook("demo.reset_test_accounts")
def reset_test_accounts(ctx: HookContext) -> None:
    """Keep one explicitly allowed test account usable in the destination environment."""
    ctx.db.execute(
        "UPDATE users SET email = 'admin@example.invalid', role = 'admin' WHERE id = 1"
    )
    ctx.note("test account #1 reset to admin@example.invalid")


@register_transformer("demo.case_reference")
def case_reference(value: Any, ctx: Any, *, prefix: str = "ANO") -> Any:
    """Replace a business reference by a deterministic, non-identifying one."""
    if value is None:
        return None
    return f"{prefix}-{ctx.registry.get('case_ref').map(str(value))[:12]}"
