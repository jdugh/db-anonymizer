from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from db_anonymizer import reporting
from db_anonymizer.reporting import RunReport, list_reports, print_report


def test_step_ok_and_failed_with_durations(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([100.0, 101.25, 200.0, 200.5])
    report = RunReport(run_id="20260101-000000-ab", command="dry-run", project="demo")
    monkeypatch.setattr(reporting.time, "monotonic", lambda: next(clock))
    with report.step("inspect") as record:
        record.detail = "12 tables"
    with pytest.raises(ValueError, match="boom"), report.step("validate"):
        raise ValueError("boom jane@exemple-fictif.fr")
    ok, failed = report.steps
    assert (ok.name, ok.status, ok.detail) == ("inspect", "ok", "12 tables")
    assert ok.duration_s == 1.25
    assert ok.started
    assert failed.status == "failed"
    assert failed.detail == "ValueError"  # exception type only, never the message
    assert failed.duration_s == 0.5


def test_step_records_keyboard_interrupt() -> None:
    report = RunReport(run_id="r", command="sync", project="demo")
    with pytest.raises(KeyboardInterrupt), report.step("publish"):
        raise KeyboardInterrupt
    assert report.steps[0].status == "failed"
    assert report.steps[0].detail == "KeyboardInterrupt"


def test_skip_finish_and_save(tmp_path: Path) -> None:
    report = RunReport(run_id="run-42", command="export", project="demo")
    report.skip("publish", "export only")
    report.finish("success", 0)
    path = report.save(tmp_path / "reports")
    assert path == tmp_path / "reports" / "run-42.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "_t0" not in data
    assert "_t0" not in report.to_dict()
    assert data["status"] == "success"
    assert data["exit_code"] == 0
    assert data["finished"] is not None
    assert data["steps"] == [{"name": "publish", "status": "skipped", "started":
                              data["steps"][0]["started"], "duration_s": 0.0,
                              "detail": "export only"}]


def test_save_handles_non_json_values(tmp_path: Path) -> None:
    report = RunReport(run_id="r", command="check", project="demo")
    report.artifacts["export"] = tmp_path / "x.sql.gz"
    data = json.loads(report.save(tmp_path).read_text(encoding="utf-8"))
    assert data["artifacts"]["export"].endswith("x.sql.gz")


def test_list_reports_skips_invalid(tmp_path: Path) -> None:
    a, b = "20261203T100000Z-aaaaaa", "20261203T110000Z-bbbbbb"
    RunReport(run_id=a, command="dry-run", project="demo").save(tmp_path)
    RunReport(run_id=b, command="sync", project="demo").save(tmp_path)
    (tmp_path / "20261203T120000Z-broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "schema-demo.json").write_text("{}", encoding="utf-8")  # not a run report
    runs = list_reports(tmp_path)
    assert [r["run_id"] for r in runs] == [b, a]
    assert set(runs[0]) == {"run_id", "command", "project", "started", "status", "exit_code",
                            "duration_s"}


def test_print_report_smoke() -> None:
    report = RunReport(run_id="r", command="dry-run", project="demo")
    with report.step("inspect"):
        pass
    report.transformations["faker"] = 3
    report.validation.append({"name": "schema", "status": "pass", "detail": ""})
    report.warnings.append("w1")
    report.finish("success", 0)
    console = Console(record=True, width=120)
    print_report(report.to_dict(), console)
    out = console.export_text()
    assert "inspect" in out
    assert "faker=3" in out
    assert "warning" in out
