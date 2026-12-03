"""Secret resolution, private MySQL option files and log redaction.

Passwords are read from environment variables or Docker secret files, registered in a
process-wide redactor (so they can never be printed by the logging system), and handed to
MySQL command-line clients exclusively through ``--defaults-extra-file`` option files
created with mode 0600 in a private run directory. They never appear in process arguments.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

from db_anonymizer.config import MySQLConnection
from db_anonymizer.errors import ConfigError

_MIN_REDACT_LEN = 4


class Redactor:
    """Holds secret values that must never be emitted in logs or reports."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def register(self, value: str | None) -> None:
        if value and len(value) >= _MIN_REDACT_LEN:
            with self._lock:
                self._secrets.add(value)

    def redact(self, text: str) -> str:
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            if secret in text:
                text = text.replace(secret, "***")
        return text


REDACTOR = Redactor()


class RedactingFilter(logging.Filter):
    """Logging filter that removes registered secrets from rendered messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = REDACTOR.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def read_secret(env_name: str | None, file_path: Path | None, what: str) -> str | None:
    """Return a secret from an env var or a (Docker secret) file, registering it for redaction."""
    value: str | None = None
    if file_path is not None:
        try:
            value = file_path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise ConfigError(f"cannot read secret file for {what}: {file_path}") from exc
    elif env_name is not None:
        value = os.environ.get(env_name)
        if value is None:
            raise ConfigError(f"environment variable {env_name} ({what}) is not set")
    REDACTOR.register(value)
    return value


def connection_password(conn: MySQLConnection, what: str) -> str | None:
    return read_secret(conn.password_env, conn.password_file, what)


def _escape_option_value(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise ConfigError("secrets must not contain line breaks or NUL characters")
    # MySQL option files: values may be quoted; backslash and quote must be escaped.
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_option_file(conn: MySQLConnection, password: str | None, group: str = "client") -> str:
    lines = [f"[{group}]", f"host={conn.host}", f"port={conn.port}", f"user={conn.username}"]
    if password is not None:
        lines.append(f"password={_escape_option_value(password)}")
    lines.append("default-character-set=utf8mb4")
    if conn.tls.enabled:
        lines.append("ssl-mode=VERIFY_IDENTITY" if conn.tls.verify else "ssl-mode=REQUIRED")
        if conn.tls.ca_file:
            lines.append(f"ssl-ca={conn.tls.ca_file}")
        if conn.tls.cert_file and conn.tls.key_file:
            lines.append(f"ssl-cert={conn.tls.cert_file}")
            lines.append(f"ssl-key={conn.tls.key_file}")
    else:
        lines.append("ssl-mode=DISABLED" if _is_local_host(conn.host) else "ssl-mode=PREFERRED")
    return "\n".join(lines) + "\n"


def _is_local_host(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1", "workspace-db"}


def write_private_file(directory: Path, name: str, content: str) -> Path:
    """Create a file readable only by the current user (0600) inside a private directory."""
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # best effort on Windows hosts (tests)
        directory.chmod(stat.S_IRWXU)
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    return path


@contextlib.contextmanager
def private_dir(parent: Path | None = None, prefix: str = "dba-") -> Iterator[Path]:
    """A 0700 temporary directory that is always removed afterwards."""
    if parent is not None:
        parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as tmp:
        path = Path(tmp)
        with contextlib.suppress(OSError):
            path.chmod(stat.S_IRWXU)
        yield path
