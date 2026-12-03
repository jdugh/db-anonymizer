"""Safety checks performed before any read of the source or write to the destination."""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field

from db_anonymizer.config import AppConfig, MySQLConnection
from db_anonymizer.database import Database, ServerIdentity, quote_ident
from db_anonymizer.errors import SafetyError

log = logging.getLogger(__name__)

SENTINEL_TABLE = "_dba_target"

_WRITE_PRIVILEGES = {"INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "INDEX",
                     "REFERENCES", "TRIGGER", "CREATE VIEW", "CREATE ROUTINE", "ALTER ROUTINE",
                     "EVENT", "ALL", "ALL PRIVILEGES", "SUPER", "FILE", "CREATE TEMPORARY TABLES"}
_PUBLISH_PRIVILEGES = {"SELECT", "INSERT", "DELETE", "DROP", "CREATE", "ALTER", "INDEX",
                       "REFERENCES"}
_GRANT_RE = re.compile(r"^GRANT\s+(.+?)\s+ON\s+(\S+)\s+TO\s", re.IGNORECASE)


def is_local_host(host: str) -> bool:
    """Hosts for which TLS is not required (loopback, Docker service names, host gateway)."""
    if host in {"localhost", "host.docker.internal"}:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        # Not an IP literal: a bare name without dots is a Docker service / container name.
        return "." not in host and ":" not in host


@dataclass
class GrantSummary:
    privileges_by_scope: dict[str, set[str]] = field(default_factory=dict)

    def privileges_on(self, database: str) -> set[str]:
        result: set[str] = set()
        for scope, privs in self.privileges_by_scope.items():
            db_part = scope.split(".", 1)[0].strip("`'\"")
            if db_part == "*" or _db_pattern_matches(db_part, database):
                result |= privs
        if "ALL PRIVILEGES" in result or "ALL" in result:
            result |= _WRITE_PRIVILEGES | _PUBLISH_PRIVILEGES | {
                p for ps in _OBJECT_PRIVILEGES.values() for p in ps}
        return result


def _db_pattern_matches(pattern: str, database: str) -> bool:
    regex = "^" + re.escape(pattern.replace("\\_", "\x00")).replace("%", ".*").replace(
        "_", ".").replace("\x00", "_") + "$"
    return re.match(regex, database, re.IGNORECASE) is not None


def parse_grants(grants: list[str]) -> GrantSummary:
    summary = GrantSummary()
    for grant in grants:
        match = _GRANT_RE.match(grant)
        if not match:
            continue
        privs = {p.strip().upper().split("(")[0].strip() for p in match.group(1).split(",")}
        summary.privileges_by_scope.setdefault(match.group(2), set()).update(privs)
    return summary


def enforce_tls_policy(cfg: AppConfig, conn: MySQLConnection, role: str) -> list[str]:
    """Raise on a remote connection without verified TLS, unless explicitly allowed
    (``safety.allow_insecure_remote``), in which case the problems are returned as warnings."""
    problems = check_tls_policy(conn, role)
    if problems and not cfg.safety.allow_insecure_remote:
        raise SafetyError("; ".join(problems) + " (or set safety.allow_insecure_remote: true)")
    return problems


def check_tls_policy(conn: MySQLConnection, role: str) -> list[str]:
    problems = []
    if not is_local_host(conn.host):
        if not conn.tls.enabled:
            problems.append(f"{role}: remote host {conn.host} without TLS (set tls.enabled=true)")
        elif not conn.tls.verify:
            problems.append(f"{role}: TLS certificate verification disabled for {conn.host}")
    return problems


def check_destination_name(cfg: AppConfig) -> None:
    dest = cfg.destination
    if dest is None:
        raise SafetyError("no destination configured")
    for pattern in cfg.safety.deny_destination_patterns:
        if re.search(pattern, dest.database, re.IGNORECASE):
            raise SafetyError(f"destination database name {dest.database!r} matches the forbidden "
                              f"pattern {pattern!r}")


def check_destination_allowed(cfg: AppConfig, identity: ServerIdentity | None,
                              *, require_uuid: bool) -> None:
    dest = cfg.destination
    if dest is None:
        raise SafetyError("no destination configured")
    check_destination_name(cfg)
    matches = [a for a in cfg.safety.allowed_destinations
               if a.host.lower() == dest.host.lower() and a.port == dest.port
               and a.database == dest.database]
    if not matches:
        raise SafetyError(f"destination {dest.label} is not listed in "
                          "safety.allowed_destinations")
    entry = matches[0]
    if require_uuid and not entry.server_uuid:
        raise SafetyError("sync requires safety.allowed_destinations[].server_uuid "
                          "(run 'check' to read it)")
    if identity is not None:
        if entry.server_uuid and entry.server_uuid.lower() != identity.server_uuid.lower():
            raise SafetyError(f"destination server_uuid mismatch: expected {entry.server_uuid}, "
                              f"connected to {identity.server_uuid} (DNS alias or wrong server?)")
        forbidden = {u.lower() for u in cfg.safety.forbidden_server_uuids}
        if identity.server_uuid.lower() in forbidden:
            raise SafetyError("destination server is listed in safety.forbidden_server_uuids")


def same_database(a: ServerIdentity, a_db: str, b: ServerIdentity, b_db: str) -> bool:
    if not a.same_server(b):
        return False
    if a.lower_case_table_names or b.lower_case_table_names:
        return a_db.lower() == b_db.lower()
    return a_db == b_db


def check_not_same_database(src: ServerIdentity, src_db: str, dst: ServerIdentity, dst_db: str
                            ) -> None:
    if same_database(src, src_db, dst, dst_db):
        raise SafetyError("source and destination designate the SAME database "
                          f"(server_uuid {src.server_uuid}, database {src_db}) - refusing")
    if src.same_server(dst):
        log.warning("source and destination are different databases on the same MySQL server")


def check_source_readonly(cfg: AppConfig, grants: list[str], database: str) -> list[str]:
    privs = parse_grants(grants).privileges_on(database)
    writes = sorted(privs & _WRITE_PRIVILEGES)
    if writes:
        msg = (f"source account has write privileges on {database}: {', '.join(writes)} "
               "(use a dedicated read-only account)")
        if cfg.safety.require_readonly_source:
            raise SafetyError(msg)
        return [msg]
    return []


_OBJECT_PRIVILEGES = {
    "views": {"CREATE VIEW", "SHOW VIEW"},
    "triggers": {"TRIGGER"},
    "routines": {"CREATE ROUTINE", "ALTER ROUTINE"},
    "events": {"EVENT"},
}


def check_publish_privileges(grants: list[str], database: str,
                             objects: dict[str, bool] | None = None) -> list[str]:
    """Missing privileges to publish (and roll back) the given object kinds."""
    privs = parse_grants(grants).privileges_on(database)
    needed = set(_PUBLISH_PRIVILEGES)
    for kind, present in (objects or {}).items():
        if present:
            needed |= _OBJECT_PRIVILEGES.get(kind, set())
    return sorted(needed - privs)


def read_sentinel(db: Database, database: str) -> str | None:
    exists = db.scalar(
        "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
        (database, SENTINEL_TABLE),
    )
    if not exists:
        return None
    value = db.scalar(f"SELECT target_id FROM {quote_ident(database)}.{quote_ident(SENTINEL_TABLE)}"
                      " LIMIT 1")
    return str(value) if value is not None else None


def expected_target_id(cfg: AppConfig) -> str:
    assert cfg.destination is not None
    return f"{cfg.project}:{cfg.destination.database}"


def check_sentinel(cfg: AppConfig, db: Database) -> None:
    assert cfg.destination is not None
    found = read_sentinel(db, cfg.destination.database)
    expected = expected_target_id(cfg)
    if found is None:
        raise SafetyError(
            f"destination {cfg.destination.label} is not marked as an anonymizer target "
            f"(table {SENTINEL_TABLE} missing). Run 'mark-destination' once, deliberately.")
    if found != expected:
        raise SafetyError(f"destination sentinel mismatch: expected {expected!r}, found {found!r}")


def confirmation_token(database: str, identity: ServerIdentity) -> str:
    return f"{database}@{identity.server_uuid[:8]}"
