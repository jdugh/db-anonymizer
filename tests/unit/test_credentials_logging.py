from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from db_anonymizer import credentials
from db_anonymizer.config import MySQLConnection, TLSConfig
from db_anonymizer.credentials import (
    RedactingFilter,
    Redactor,
    private_dir,
    read_secret,
    render_option_file,
    write_private_file,
)
from db_anonymizer.errors import ConfigError
from db_anonymizer.logging_setup import JsonFormatter, TextFormatter, setup_logging


@pytest.fixture
def fresh_redactor(monkeypatch: pytest.MonkeyPatch) -> Iterator[Redactor]:
    redactor = Redactor()
    monkeypatch.setattr(credentials, "REDACTOR", redactor)
    yield redactor


def _conn(host: str = "db.example.invalid", **tls: object) -> MySQLConnection:
    return MySQLConnection(host=host, port=3307, database="crm", username="anon_reader",
                           tls=TLSConfig(**tls))  # type: ignore[arg-type]


def _option_values(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines()[1:])


# --------------------------------------------------------------------------------------
# option files
# --------------------------------------------------------------------------------------
def test_option_file_escapes_password() -> None:
    text = render_option_file(_conn(enabled=True), 'p"a\\ss#;w0rd')
    values = _option_values(text)
    assert text.startswith("[client]\n")
    assert values["password"] == '"p\\"a\\\\ss#;w0rd"'
    assert values["host"] == "db.example.invalid"
    assert values["port"] == "3307"
    assert values["user"] == "anon_reader"


def test_option_file_password_cannot_inject_lines() -> None:
    # A secret with a line break could add options to the private .my.cnf: it is rejected.
    with pytest.raises(ConfigError):
        render_option_file(_conn(enabled=True), "pw\nssl-mode=DISABLED\n#")


@pytest.mark.parametrize("tls,host,expected", [
    ({"enabled": True}, "db.example.invalid", "VERIFY_IDENTITY"),
    ({"enabled": True, "verify": False}, "db.example.invalid", "REQUIRED"),
    ({}, "db.example.invalid", "PREFERRED"),
    ({}, "workspace-db", "DISABLED"),
    ({}, "127.0.0.1", "DISABLED"),
])
def test_option_file_ssl_mode(tls: dict[str, bool], host: str, expected: str) -> None:
    assert _option_values(render_option_file(_conn(host, **tls), None))["ssl-mode"] == expected


def test_option_file_without_password_and_with_certs() -> None:
    text = render_option_file(_conn(enabled=True, ca_file=Path("/ca.pem"),
                                    cert_file=Path("/c.pem"), key_file=Path("/k.pem")),
                              None, group="mysqldump")
    assert text.startswith("[mysqldump]\n")
    assert "password" not in text
    values = _option_values(text)
    assert values["ssl-ca"] == str(Path("/ca.pem"))
    assert values["ssl-cert"] == str(Path("/c.pem"))
    assert values["ssl-key"] == str(Path("/k.pem"))


def test_write_private_file(tmp_path: Path) -> None:
    path = write_private_file(tmp_path / "priv" / "sub", "my.cnf", "[client]\npassword=x\n")
    assert path.read_bytes() == b"[client]\npassword=x\n"  # LF even on Windows
    path2 = write_private_file(tmp_path / "priv" / "sub", "my.cnf", "short\n")
    assert path2.read_text(encoding="utf-8") == "short\n"  # truncated, not appended


def test_private_dir_removed(tmp_path: Path) -> None:
    with private_dir(tmp_path / "runs") as d:
        (d / "x").write_text("secret", encoding="utf-8")
        assert d.is_dir()
    assert not d.exists()


# --------------------------------------------------------------------------------------
# secrets
# --------------------------------------------------------------------------------------
def test_read_secret_from_file_strips_newline_and_registers(
        tmp_path: Path, fresh_redactor: Redactor) -> None:
    secret = tmp_path / "pwd"
    secret.write_bytes(b"S3cret-fictif\r\n")
    assert read_secret(None, secret, "x") == "S3cret-fictif"
    assert fresh_redactor.redact("pw=S3cret-fictif!") == "pw=***!"


def test_read_secret_from_env(monkeypatch: pytest.MonkeyPatch, fresh_redactor: Redactor) -> None:
    monkeypatch.setenv("DBA_TEST_PWD", "env-secret-value")
    assert read_secret("DBA_TEST_PWD", None, "x") == "env-secret-value"
    assert "env-secret-value" not in fresh_redactor.redact("value env-secret-value")


def test_read_secret_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DBA_TEST_MISSING", raising=False)
    with pytest.raises(ConfigError, match="DBA_TEST_MISSING"):
        read_secret("DBA_TEST_MISSING", None, "x")
    with pytest.raises(ConfigError, match="cannot read secret file"):
        read_secret(None, tmp_path / "nope", "x")
    assert read_secret(None, None, "x") is None


def test_redactor_ignores_short_secrets_and_prefers_longest() -> None:
    r = Redactor()
    r.register("abc")
    r.register(None)
    r.register("")
    assert r.redact("abc") == "abc"
    r.register("pass")
    r.register("password123")
    assert r.redact("password123 pass") == "*** ***"


def test_redacting_filter_on_log_record(fresh_redactor: Redactor) -> None:
    fresh_redactor.register("Tr0ub4dor&3")
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "connect with %s to %s",
                               ("Tr0ub4dor&3", "db"), None)
    assert RedactingFilter().filter(record) is True
    assert record.getMessage() == "connect with *** to db"
    assert record.args is None


def test_redacting_filter_with_caplog(fresh_redactor: Redactor,
                                      caplog: pytest.LogCaptureFixture) -> None:
    fresh_redactor.register("hunter2-fictif")
    logger = logging.getLogger("dba.test.redact")
    redacting = RedactingFilter()
    caplog.handler.addFilter(redacting)
    try:
        with caplog.at_level(logging.INFO, logger="dba.test.redact"):
            logger.info("password is %s", "hunter2-fictif")
    finally:
        caplog.handler.removeFilter(redacting)
    assert "hunter2-fictif" not in caplog.text
    assert "password is ***" in caplog.text


# --------------------------------------------------------------------------------------
# logging formatters
# --------------------------------------------------------------------------------------
def test_json_formatter_is_valid_json_and_redacted(fresh_redactor: Redactor) -> None:
    fresh_redactor.register("json-secret-xyz")
    record = logging.LogRecord("dba.x", logging.WARNING, __file__, 1, 'quote " and %s',
                               ("json-secret-xyz",), None)
    record.table = "users"
    RedactingFilter().filter(record)
    payload = json.loads(JsonFormatter().format(record))
    assert payload["msg"] == 'quote " and ***'
    assert payload["level"] == "WARNING"
    assert payload["logger"] == "dba.x"
    assert payload["table"] == "users"
    assert "json-secret-xyz" not in json.dumps(payload)


def test_json_formatter_exception_type_only() -> None:
    try:
        raise ValueError("value jane@exemple-fictif.fr")
    except ValueError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None,
                                   sys.exc_info())
    payload = json.loads(JsonFormatter().format(record))
    assert payload["exc_type"] == "ValueError"
    assert "jane@" not in json.dumps(payload)


def test_text_formatter_hides_traceback_unless_debug() -> None:
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.INFO)
    try:
        try:
            raise RuntimeError("secret detail")
        except RuntimeError:
            import sys

            text = TextFormatter().formatException(sys.exc_info())
    finally:
        root.setLevel(previous)
    assert "secret detail" not in text
    assert "RuntimeError" in text


def test_setup_logging_end_to_end(fresh_redactor: Redactor,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    fresh_redactor.register("end2end-secret")
    try:
        setup_logging("INFO", "json")
        logging.getLogger("dba.e2e").info("token=%s", "end2end-secret")
        err = capsys.readouterr().err.strip().splitlines()[-1]
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved_handlers:
            root.addHandler(h)
        root.setLevel(saved_level)
    payload = json.loads(err)
    assert payload["msg"] == "token=***"
