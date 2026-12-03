"""Fail-closed filter for mysqldump output streams.

Relies on the documented shape of mysqldump output:

* data statements are emitted as single physical lines starting with ``INSERT INTO`` (embedded
  newlines are escaped as ``\\n``), so they are passed through without inspecting their content;
* every other line is DDL, a comment, a ``SET`` or a versioned comment (``/*!40101 ... */``).

Any non-data line that is not recognized as safe aborts the processing. DEFINER clauses of
views are removed and ``SQL SECURITY INVOKER`` is enforced.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from db_anonymizer.errors import SafetyError

_DATA_PREFIXES = (b"INSERT INTO ",)

# Keywords that must never appear (outside literals / quoted identifiers) in a non-data line.
# mysqldump always backticks identifiers, so bare keywords only come from statements. The
# check is deliberately broad (fail-closed): versioned comment markers are removed first so
# that "/*!50003 CREATE*/ /*!50017 DEFINER=... */ /*!50003 TRIGGER ..." is caught.
_FORBIDDEN = re.compile(
    rb"\b(TRIGGER|PROCEDURE|FUNCTION|EVENT|DATABASE|SCHEMA|USER|SERVER|TABLESPACE|LOGFILE|"
    rb"GRANT|REVOKE|DELIMITER|OUTFILE|DUMPFILE|INFILE|PLUGIN|COMPONENT|PERSIST|PERSIST_ONLY|"
    rb"SHUTDOWN|MASTER|REPLICA|SLAVE|FEDERATED|CONNECTION|HANDLER|PREPARE|EXECUTE|CALL|DO)\b",
    re.IGNORECASE,
)
_SET_GLOBAL = re.compile(rb"\bSET\s+(GLOBAL\b|@@GLOBAL\.)", re.IGNORECASE)
_VERSIONED_MARKERS = re.compile(rb"/\*!\d*|\*/")
# Literals and quoted identifiers are blanked before keyword detection, so that names or
# comments such as `grant_amount` or 'use this' cannot trigger false positives.
_LITERALS = re.compile(rb"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"|`(?:[^`]|``)*`")
_USE = re.compile(rb"^\s*USE\s", re.IGNORECASE)
# mysqldump view header: /*!50013 DEFINER=`u`@`h` SQL SECURITY DEFINER */
_DEFINER_CLAUSE = re.compile(
    rb"DEFINER\s*=\s*(`(?:[^`]|``)*`|'(?:[^']|'')*'|[^\s@]+)\s*@\s*"
    rb"(`(?:[^`]|``)*`|'(?:[^']|'')*'|[^\s*]+)\s*",
    re.IGNORECASE,
)
_SQL_SECURITY = re.compile(rb"SQL\s+SECURITY\s+DEFINER", re.IGNORECASE)
_RESIDUAL_DEFINER = re.compile(rb"\bDEFINER\b", re.IGNORECASE)
_GTID = re.compile(rb"^\s*(SET\s+@@GLOBAL\.GTID_PURGED|SET\s+@@SESSION\.SQL_LOG_BIN)",
                   re.IGNORECASE)
_COMMENT_GTID = re.compile(rb"^/\*!\d+\s+SET\s+@@GLOBAL\.GTID_PURGED", re.IGNORECASE)


class FilterStats:
    def __init__(self) -> None:
        self.lines = 0
        self.data_lines = 0
        self.definers_removed = 0
        self.dropped_lines = 0


class SqlStreamFilter:
    """Line-oriented, fail-closed rewriting of a mysqldump stream."""

    def __init__(self, *, allow_views: bool = True) -> None:
        self.allow_views = allow_views
        self.stats = FilterStats()

    def filter_line(self, line: bytes) -> bytes | None:
        self.stats.lines += 1
        if line.startswith(_DATA_PREFIXES):
            self.stats.data_lines += 1
            return line
        if _GTID.match(line) or _COMMENT_GTID.match(line):
            # Replication metadata from the source server: never replay it.
            self.stats.dropped_lines += 1
            return None
        if line.startswith(b"-- ") or line.strip() in (b"--", b""):
            return line  # SQL comment / blank line: never executed
        bare = _VERSIONED_MARKERS.sub(b" ", _LITERALS.sub(b"''", line))
        if _USE.match(bare):
            raise SafetyError(f"dump line {self.stats.lines}: 'USE' statement is not allowed")
        if _FORBIDDEN.search(bare) or _SET_GLOBAL.search(bare):
            raise SafetyError(
                f"dump line {self.stats.lines}: forbidden statement (trigger, routine, event, "
                "database-level or privileged statement) - aborting"
            )
        if b"DEFINER" in bare.upper():
            if not self.allow_views and b"VIEW" in bare.upper():
                raise SafetyError(f"dump line {self.stats.lines}: views are disabled by policy")
            line, count = _DEFINER_CLAUSE.subn(b"", line)
            line = _SQL_SECURITY.sub(b"SQL SECURITY INVOKER", line)
            self.stats.definers_removed += count
            if _RESIDUAL_DEFINER.search(_LITERALS.sub(b"''", line)):
                raise SafetyError(f"dump line {self.stats.lines}: unrecognized DEFINER clause")
        return line

    def filter(self, lines: Iterable[bytes]) -> Iterator[bytes]:
        for line in lines:
            out = self.filter_line(line)
            if out is not None:
                yield out


class DefinerStripper:
    """Filter for restoring the destination's OWN backup (trusted content).

    Triggers / routines / events of the destination are kept (exact rollback), but DEFINER
    clauses are removed so that objects are owned by the restoring account, and replication
    metadata is dropped. Data lines are never inspected.
    """

    def filter(self, lines: Iterable[bytes]) -> Iterator[bytes]:
        for line in lines:
            if line.startswith(_DATA_PREFIXES):
                yield line
                continue
            if _GTID.match(line) or _COMMENT_GTID.match(line):
                continue
            if b"DEFINER" in line.upper():
                # Only the owner clause is removed (objects become owned by the restoring
                # account, checked beforehand by the publisher); SQL SECURITY is kept as dumped.
                yield _DEFINER_CLAUSE.sub(b"", line)
            else:
                yield line


# MySQL prints values unescaped (o'brien...): everything between the first and the last
# quote of a line is masked, which may also hide a key name but never leaks a value.
_QUOTED = re.compile(r"'.*'|\".*\"")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MYSQL_ERR = re.compile(r"ERROR\s+(\d{4,5})(?:\s+\((\w+)\))?")


def masked_lines(stderr: bytes | str, limit: int = 40) -> list[str]:
    """All diagnostic lines with quoted literals masked (for DEBUG logging only)."""
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    return [_QUOTED.sub("'***'", _ANSI.sub("", ln))[:300]
            for ln in text.splitlines() if ln.strip()][-limit:]


def sanitize_tool_error(stderr: bytes | str, limit: int = 300) -> str:
    """Reduce a mysql/mysqldump error output to a value-free diagnostic.

    MySQL error messages can embed data (``Duplicate entry 'jane@x' for key ...``): every quoted
    literal is masked and the text is truncated.
    """
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    text = _ANSI.sub("", text)
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and "Using a password" not in ln]
    if not lines:
        return "no diagnostic output"
    match = _MYSQL_ERR.search(text)
    # Prefer a MySQL error line, then the last exception line of a Python traceback.
    candidates = [ln for ln in lines if _MYSQL_ERR.search(ln)] or \
        [ln for ln in lines if re.match(r"^[\w.]+(Error|Exception)\b", ln)] or \
        [ln for ln in lines if "error" in ln.lower()] or lines
    first = candidates[-1] if not _MYSQL_ERR.search(candidates[0]) else candidates[0]
    masked = _QUOTED.sub("'***'", first)
    masked = re.sub(r"\b\d{6,}\b", "***", masked)  # long numbers may be identifiers
    prefix = f"MySQL error {match.group(1)}: " if match else ""
    return (prefix + masked)[:limit]
