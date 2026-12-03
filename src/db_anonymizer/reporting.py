"""Execution reports (console + JSON). Reports never contain data values."""

from __future__ import annotations

import contextlib
import json
import logging
import platform
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

log = logging.getLogger(__name__)


@dataclass
class StepRecord:
    name: str
    status: str = "running"
    started: str = ""
    duration_s: float = 0.0
    detail: str = ""


@dataclass
class RunReport:
    run_id: str
    command: str
    project: str
    started: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished: str | None = None
    duration_s: float = 0.0
    status: str = "running"
    exit_code: int | None = None
    steps: list[StepRecord] = field(default_factory=list)
    tables_processed: int = 0
    rows_processed: int = 0
    transformations: dict[str, int] = field(default_factory=dict)
    geographic: dict[str, Any] = field(default_factory=dict)
    validation: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    ban: dict[str, Any] = field(default_factory=dict)
    _t0: float = field(default_factory=time.monotonic, repr=False)

    @contextlib.contextmanager
    def step(self, name: str) -> Iterator[StepRecord]:
        record = StepRecord(name=name, started=datetime.now(UTC).isoformat())
        self.steps.append(record)
        t0 = time.monotonic()
        log.info("step %s: started", name)
        try:
            yield record
            record.status = "ok"
        except BaseException as exc:
            record.status = "failed"
            record.detail = type(exc).__name__
            raise
        finally:
            record.duration_s = round(time.monotonic() - t0, 3)
            log.info("step %s: %s (%.1fs)", name, record.status, record.duration_s)

    def skip(self, name: str, reason: str) -> None:
        self.steps.append(StepRecord(name, "skipped", datetime.now(UTC).isoformat(), 0.0, reason))

    def finish(self, status: str, exit_code: int) -> None:
        self.status = status
        self.exit_code = exit_code
        self.finished = datetime.now(UTC).isoformat()
        self.duration_s = round(time.monotonic() - self._t0, 3)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_t0", None)
        return data

    def save(self, reports_dir: Path) -> Path:
        reports_dir.mkdir(parents=True, exist_ok=True)
        path = reports_dir / f"{self.run_id}.json"
        path.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False, default=str),
                        encoding="utf-8")
        return path


def component_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for dist in ("db-anonymizer", "pynonymizer", "faker", "pyproj", "pymysql", "pydantic"):
        try:
            versions[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            versions[dist] = "unknown"
    return versions


def print_report(report: dict[str, Any], console: Console | None = None) -> None:
    console = console or Console(stderr=False)
    status = report.get("status", "?")
    color = {"success": "green", "failed": "red", "blocked": "yellow"}.get(status, "white")
    console.print(f"[bold]Run[/bold] {report['run_id']}  [bold]{report['command']}[/bold]  "
                  f"project={report['project']}  status=[{color}]{status}[/{color}]  "
                  f"exit={report.get('exit_code')}  duration={report.get('duration_s')}s")
    table = Table(title="Steps", show_lines=False)
    for col in ("step", "status", "duration (s)", "detail"):
        table.add_column(col)
    for step in report.get("steps", []):
        table.add_row(step["name"], step["status"], str(step["duration_s"]), step["detail"])
    console.print(table)
    if report.get("transformations"):
        console.print("[bold]Transformations[/bold]: " + ", ".join(
            f"{k}={v}" for k, v in sorted(report["transformations"].items())))
    if report.get("geographic"):
        geo = report["geographic"]
        console.print("[bold]Geographic[/bold]: " + ", ".join(
            f"{k}={v}" for k, v in geo.items() if not isinstance(v, dict)))
    checks = report.get("validation", [])
    if checks:
        vt = Table(title="Validation")
        for col in ("check", "status", "detail"):
            vt.add_column(col)
        for check in checks:
            vt.add_row(check["name"], check["status"], str(check.get("detail", ""))[:120])
        console.print(vt)
    for warning in report.get("warnings", []):
        console.print(f"[yellow]warning[/yellow]: {warning}")
    for error in report.get("errors", []):
        console.print(f"[red]error[/red]: {error}")


def list_reports(reports_dir: Path) -> list[dict[str, Any]]:
    result = []
    for path in sorted(reports_dir.glob("[0-9]*T*Z-*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        result.append({k: data.get(k) for k in ("run_id", "command", "project", "started",
                                                   "status", "exit_code", "duration_s")})
    return result
