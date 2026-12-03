"""Pynonymizer integration (standard, non-deterministic strategies).

Pynonymizer 2.5.0 is run as a subprocess with ``--only-step ANONYMIZE_DB`` against the
already restored workspace database. Its MySQL provider passes ``-p<password>`` on the command
line when a password is given, so we never give it one: the password is provided through a
``.my.cnf`` in a private ``HOME`` directory (mode 0600), read natively by the mysql client.

SQL literals are always generated here from typed values (never copied from configuration).
"""

from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from db_anonymizer.config import MySQLConnection
from db_anonymizer.credentials import connection_password, render_option_file, write_private_file
from db_anonymizer.errors import ExternalToolError
from db_anonymizer.sql_filter import masked_lines, sanitize_tool_error
from db_anonymizer.strategy import EmptyStrategy, FakerStrategy, FixedStrategy, NullStrategy

log = logging.getLogger(__name__)

PYNONYMIZER_SEED_TABLE = "_pynonymizer_seed_fake_data"
# Pynonymizer shlex-splits --mysql-cmd-opts: the value must be quoted as a single token.
# Non-strict mode lets Faker values longer than VARCHAR(n) be truncated instead of failing.
NON_STRICT_INIT = ('"--init-command=SET SESSION sql_mode=REPLACE(REPLACE(@@sql_mode,'
                   "'STRICT_TRANS_TABLES',''),'STRICT_ALL_TABLES','')\"")


def sql_literal(value: Any) -> str:
    """Render a Python scalar as a parenthesized SQL literal accepted by Pynonymizer."""
    if value is None:
        return "(NULL)"
    if isinstance(value, bool):
        return "(1)" if value else "(0)"
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite numbers cannot be used as SQL literals")
    if isinstance(value, (int, float)):
        return f"({value!r})"
    text = str(value).replace("\\", "\\\\").replace("'", "''").replace("\x00", "")
    return f"('{text}')"


@dataclass
class PynonymizerPlan:
    tables: dict[str, Any] = field(default_factory=dict)
    column_count: int = 0

    def add_table_action(self, table: str, action: str) -> None:
        self.tables[table] = action  # "truncate" | "delete"

    def add_column(self, table: str, column: str,
                   rule: NullStrategy | EmptyStrategy | FixedStrategy | FakerStrategy) -> None:
        entry: dict[str, Any]
        if isinstance(rule, NullStrategy):
            entry = {"type": "literal", "value": "(NULL)"}
        elif isinstance(rule, EmptyStrategy):
            entry = {"type": "literal", "value": "('')"}
        elif isinstance(rule, FixedStrategy):
            entry = {"type": "literal", "value": sql_literal(rule.value)}
        else:
            entry = {"type": "fake_update", "fake_type": rule.provider}
            if rule.args:
                entry["fake_args"] = dict(rule.args)
        if rule.where:
            entry["where"] = rule.where
        table_cfg = self.tables.setdefault(table, {"type": "update_columns", "columns": {}})
        table_cfg["columns"][column] = entry
        self.column_count += 1

    @property
    def empty(self) -> bool:
        return not self.tables

    def to_yaml(self, locale: str) -> str:
        return yaml.safe_dump({"locale": locale, "tables": self.tables}, sort_keys=True,
                              allow_unicode=True)


def run_pynonymizer(plan: PynonymizerPlan, workspace: MySQLConnection, database: str,
                    locale: str, private_dir: Path, *, seed_rows: int, timeout_s: int) -> None:
    if plan.empty:
        log.info("pynonymizer: nothing to do")
        return
    strategy_path = write_private_file(private_dir, "pynonymizer-strategy.yml",
                                       plan.to_yaml(locale))
    home = private_dir / "pynonymizer-home"
    password = connection_password(workspace, "workspace password")
    write_private_file(home, ".my.cnf", render_option_file(workspace, password))
    args = [
        sys.executable, "-m", "pynonymizer",
        "--only-step", "ANONYMIZE_DB",
        "--db-type", "mysql",
        "--db-host", workspace.host,
        "--db-port", str(workspace.port),
        "--db-user", workspace.username,
        "--db-name", database,
        "--strategy", str(strategy_path),
        "--seed-rows", str(seed_rows),
        "--mysql-cmd-opts", NON_STRICT_INIT,
    ]
    env = {k: v for k, v in os.environ.items()
           if not k.endswith("PASSWORD") and not k.startswith("MYSQL")}
    env["HOME"] = str(home)
    env["PYTHONUNBUFFERED"] = "1"
    log.info("pynonymizer: %d tables, %d columns", len(plan.tables), plan.column_count)
    try:
        proc = subprocess.run(args, env=env, capture_output=True, timeout=timeout_s,  # noqa: S603
                              check=False)
    except subprocess.TimeoutExpired:
        raise ExternalToolError(f"pynonymizer: timeout after {timeout_s}s") from None
    if proc.returncode != 0:
        for line in masked_lines(proc.stderr):
            log.debug("pynonymizer: %s", line)
        raise ExternalToolError("pynonymizer failed (exit "
                                f"{proc.returncode}): {sanitize_tool_error(proc.stderr)}")
