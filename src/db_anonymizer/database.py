"""MySQL connections (PyMySQL) with TLS, timeouts, bounded retries and read-only sessions.

All dynamic identifiers go through ``quote_ident``; all values go through query parameters.
"""

from __future__ import annotations

import contextlib
import logging
import ssl
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import pymysql
import pymysql.cursors
from pymysql.connections import Connection

from db_anonymizer.config import MySQLConnection
from db_anonymizer.credentials import connection_password
from db_anonymizer.errors import AnonymizerError, SafetyError

log = logging.getLogger(__name__)

# Client-side errors considered transient for connection establishment only.
_TRANSIENT_ERRNOS = {2002, 2003, 2006, 2013, 1040, 1205}


def quote_ident(name: str) -> str:
    """Quote a MySQL identifier (table, column, database)."""
    if "\x00" in name or len(name) > 64 or not name:
        raise SafetyError(f"refusing suspicious identifier (length={len(name)})")
    return "`" + name.replace("`", "``") + "`"


def qualified(database: str, table: str) -> str:
    return f"{quote_ident(database)}.{quote_ident(table)}"


def _ssl_context(conn: MySQLConnection) -> ssl.SSLContext | None:
    if not conn.tls.enabled:
        return None
    ctx = ssl.create_default_context(cafile=str(conn.tls.ca_file) if conn.tls.ca_file else None)
    if not conn.tls.verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if conn.tls.cert_file and conn.tls.key_file:
        ctx.load_cert_chain(str(conn.tls.cert_file), str(conn.tls.key_file))
    return ctx


class DatabaseError(AnonymizerError):
    pass


@dataclass(frozen=True)
class ServerIdentity:
    server_uuid: str
    hostname: str
    port: int
    version: str
    version_comment: str
    lower_case_table_names: int

    def same_server(self, other: ServerIdentity) -> bool:
        return self.server_uuid.lower() == other.server_uuid.lower()


class Database:
    """Thin wrapper around a PyMySQL connection bound to one configured endpoint."""

    def __init__(self, cfg: MySQLConnection, role: str, *, read_only: bool = False,
                 select_db: bool = True) -> None:
        self.cfg = cfg
        self.role = role
        self.read_only = read_only
        self._select_db = select_db
        self._conn: Connection[Any] | None = None

    # -- lifecycle ---------------------------------------------------------------------
    def connect(self) -> Database:
        password = connection_password(self.cfg, f"{self.role} password")
        attempts = self.cfg.connect_retries + 1
        delay = 1.0
        for attempt in range(1, attempts + 1):
            try:
                self._conn = pymysql.connect(
                    host=self.cfg.host,
                    port=self.cfg.port,
                    user=self.cfg.username,
                    password=password or "",
                    database=self.cfg.database if self._select_db else None,
                    charset="utf8mb4",
                    connect_timeout=self.cfg.connect_timeout_s,
                    read_timeout=self.cfg.read_timeout_s,
                    write_timeout=self.cfg.read_timeout_s,
                    ssl=_ssl_context(self.cfg),
                    autocommit=True,
                    cursorclass=pymysql.cursors.Cursor,
                    local_infile=False,
                )
                break
            except pymysql.err.OperationalError as exc:
                errno = exc.args[0] if exc.args else None
                if errno in _TRANSIENT_ERRNOS and attempt < attempts:
                    log.warning("%s: connection attempt %d/%d failed (errno %s), retrying",
                                self.role, attempt, attempts, errno)
                    time.sleep(delay)
                    delay = min(delay * 2, 15)
                    continue
                raise DatabaseError(
                    f"{self.role}: cannot connect to {self.cfg.label} (errno {errno})"
                ) from None
        if self.read_only:
            self.execute("SET SESSION TRANSACTION READ ONLY")
        return self

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def __enter__(self) -> Database:
        return self.connect() if self._conn is None else self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def conn(self) -> Connection[Any]:
        if self._conn is None:
            raise DatabaseError(f"{self.role}: not connected")
        return self._conn

    # -- queries -----------------------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None) -> int:
        with self.conn.cursor() as cur:
            return int(cur.execute(sql, params))

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> int:
        if not rows:
            return 0
        with self.conn.cursor() as cur:
            return int(cur.executemany(sql, rows))

    def fetchall(self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
                 ) -> list[tuple[Any, ...]]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())

    def fetchone(self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
                 ) -> tuple[Any, ...] | None:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return tuple(row) if row is not None else None

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None) -> Any:
        row = self.fetchone(sql, params)
        return row[0] if row else None

    def iterate(self, sql: str, params: Sequence[Any] | None = None,
                batch: int = 5000) -> Iterator[list[tuple[Any, ...]]]:
        """Stream a large result set (server-side cursor) in batches."""
        with self.conn.cursor(pymysql.cursors.SSCursor) as cur:
            cur.execute(sql, params)
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    break
                yield [tuple(r) for r in rows]

    # -- metadata ----------------------------------------------------------------------
    def identity(self) -> ServerIdentity:
        row = self.fetchone(
            "SELECT @@server_uuid, @@hostname, @@port, @@version, @@version_comment, "
            "@@lower_case_table_names"
        )
        if row is None:
            raise DatabaseError(f"{self.role}: cannot read server identity")
        return ServerIdentity(str(row[0]), str(row[1]), int(row[2]), str(row[3]), str(row[4]),
                              int(row[5]))

    def grants(self) -> list[str]:
        return [str(r[0]) for r in self.fetchall("SHOW GRANTS FOR CURRENT_USER()")]

    def database_exists(self, name: str) -> bool:
        return bool(self.scalar(
            "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (name,)
        ) == 1)
