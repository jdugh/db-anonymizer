"""Built-in, generic hooks and transformers (trusted code shipped with the tool)."""

from __future__ import annotations

from db_anonymizer.anonymizers.custom import HookContext, register_hook
from db_anonymizer.database import quote_ident


@register_hook("builtin.drop_temporary_artifacts")
def drop_temporary_artifacts(ctx: HookContext) -> None:
    """Drop leftover helper tables created by the tool (``_dba_*`` except the sentinel)."""
    rows = ctx.db.fetchall(
        "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s "
        "AND TABLE_NAME LIKE '\\_dba\\_%%' AND TABLE_NAME <> '_dba_target'",
        (ctx.database,),
    )
    for (name,) in rows:
        ctx.db.execute(f"DROP TABLE IF EXISTS {quote_ident(name)}")
    ctx.note(f"dropped {len(rows)} helper tables")
