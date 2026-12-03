"""Logging configuration: text or JSON, always passed through the secret redactor.

Application code logs identifiers (table / column names, counts, durations) only — never
row values. The redactor is a second line of defence for credentials.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime

from db_anonymizer.credentials import REDACTOR, RedactingFilter

_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_RESERVED = set(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = REDACTOR.redact(value) if isinstance(value, str) else value
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")

    def formatException(self, ei: object) -> str:
        # Tracebacks may embed SQL fragments or values: only show the exception type in text
        # mode unless DEBUG is enabled.
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            # Quoted literals (possible row values in DB error messages) are masked.
            return _QUOTED.sub("'***'", super().formatException(ei))  # type: ignore[arg-type]
        exc_type = ei[0] if isinstance(ei, tuple) else None
        return f"  ({getattr(exc_type, '__name__', 'error')} - use --log-level DEBUG for details)"


def setup_logging(level: str = "INFO", fmt: str = "text") -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    handler.addFilter(RedactingFilter())
    root.addHandler(handler)
    root.setLevel(level)
    # Third-party libraries are noisy and pynonymizer logs SQL at DEBUG.
    for noisy in ("faker", "pynonymizer", "urllib3", "pyproj"):
        logging.getLogger(noisy).setLevel(max(logging.getLevelName(level), logging.INFO))
