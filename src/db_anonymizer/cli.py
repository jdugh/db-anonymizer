"""Command-line interface (Typer)."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from rich.console import Console
from rich.table import Table

from db_anonymizer import commands
from db_anonymizer.config import AppConfig, load_config
from db_anonymizer.errors import AnonymizerError, ConfigError, ExitCode
from db_anonymizer.logging_setup import setup_logging
from db_anonymizer.reporting import list_reports, print_report
from db_anonymizer.strategy import StrategyFile, load_strategy

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Copy a MySQL database while anonymizing it (see docs/).")
console = Console()
log = logging.getLogger("db_anonymizer")

ConfigOpt = Annotated[Path, typer.Option("--config", "-c", envvar="DBA_CONFIG",
                                         help="Configuration file (YAML).")]
DEFAULT_CONFIG = Path("/app/config/config.yml")


class State:
    log_level: str | None = None
    log_format: str | None = None


STATE = State()


@app.callback()
def main(
    log_level: Annotated[str | None, typer.Option("--log-level", help="DEBUG/INFO/WARNING")] = None,
    log_format: Annotated[str | None, typer.Option("--log-format", help="text/json")] = None,
) -> None:
    STATE.log_level, STATE.log_format = log_level, log_format
    setup_logging(log_level or "INFO", log_format or "text")


def _load(config: Path, with_strategy: bool = True) -> tuple[AppConfig, StrategyFile | None]:
    cfg = load_config(config)
    setup_logging(STATE.log_level or cfg.logging.level, STATE.log_format or cfg.logging.format)
    strategy = load_strategy(cfg.strategy_path) if with_strategy else None
    return cfg, strategy


def _fail(exc: BaseException) -> NoReturn:
    if isinstance(exc, AnonymizerError):
        console.print(f"[red]error[/red] ({exc.exit_code.name}): {exc}")
        raise typer.Exit(int(exc.exit_code))
    if isinstance(exc, KeyboardInterrupt):
        console.print("[red]interrupted[/red]")
        raise typer.Exit(int(ExitCode.INTERRUPTED))
    log.error("unexpected error: %s", type(exc).__name__, exc_info=True)
    console.print(f"[red]unexpected error[/red]: {type(exc).__name__} "
                  "(use --log-level DEBUG for details)")
    raise typer.Exit(int(ExitCode.UNEXPECTED))


def _guard(func: Any) -> Any:
    try:
        return func()
    except typer.Exit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _fail(exc)


# ----------------------------------------------------------------------------------------
@app.command()
def check(config: ConfigOpt = DEFAULT_CONFIG,
          destination: Annotated[bool, typer.Option(
              "--destination", help="Also check the destination (reads its secret).")] = False,
          ) -> None:
    """Verify configuration, connections, privileges and safety settings (non-destructive)."""

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        results = commands.run_check(cfg, with_destination=destination)
        table = Table(title="check")
        for col in ("check", "status", "detail"):
            table.add_column(col)
        colors = {"ok": "green", "fail": "red", "warn": "yellow"}
        for r in results:
            c = colors.get(r["status"], "white")
            table.add_row(r["check"], f"[{c}]{r['status']}[/{c}]", r["detail"])
        console.print(table)
        if any(r["status"] == "fail" for r in results):
            raise typer.Exit(int(ExitCode.SAFETY))

    _guard(run)


@app.command()
def inspect(config: ConfigOpt = DEFAULT_CONFIG,
            output: Annotated[Path | None, typer.Option(help="Write the JSON report here.")] = None,
            ) -> None:
    """Analyze the source schema (metadata only, never row data)."""

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        schema, external = commands.load_schema(cfg)
        summary = commands.schema_summary(schema, external)
        path = output or (cfg.paths.reports_dir / f"schema-{cfg.project}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        console.print(f"database={summary['database']} tables={summary['tables']} "
                      f"views={summary['views']} columns={summary['columns']} "
                      f"triggers={len(summary['triggers'])} fingerprint={summary['fingerprint']}")
        console.print(f"sensitive candidates: {len(summary['sensitive_candidates'])}, "
                      f"decisions required: {len(summary['decisions_required'])}")
        for decision in summary["decisions_required"][:50]:
            console.print(f"  - {decision}")
        console.print(f"report written to {path}")

    _guard(run)


@app.command("generate-strategy")
def generate_strategy(config: ConfigOpt = DEFAULT_CONFIG,
                      output: Annotated[Path | None, typer.Option(help="Output YAML file.")] = None,
                      force: bool = False) -> None:
    """Generate a draft strategy file from the source schema (human review required)."""
    from db_anonymizer.strategy_generator import analyze, render_draft

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        schema, _ext = commands.load_schema(cfg)
        draft, detections, decisions = analyze(schema)
        # default: the (writable) reports directory; config/ and strategies/ are read-only
        path = output or (cfg.paths.reports_dir / f"strategy-{cfg.project}.generated.yml")
        if path.exists() and not force:
            raise ConfigError(f"{path} exists (use --force to overwrite)")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_draft(draft), encoding="utf-8")
        console.print(f"draft written to {path}: {len(detections)} detections, "
                      f"{len(decisions)} decisions required (see 'todo' entries)")

    _guard(run)


@app.command()
def plan(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Light simulation: configuration, coverage and estimates, without exporting data."""

    def run() -> None:
        cfg, strategy = _load(config)
        assert strategy is not None
        result = commands.run_plan(cfg, strategy)
        console.print_json(json.dumps(result, ensure_ascii=False))
        if not result["ok"]:
            raise typer.Exit(int(ExitCode.SAFETY))

    _guard(run)


def _pipeline(config: Path, mode: str, confirm: str | None = None, scheduled: bool = False,
              keep_workspace: bool = False) -> None:
    from db_anonymizer.orchestrator import Pipeline, RunOptions

    cfg, strategy = _load(config)
    assert strategy is not None
    pipeline = Pipeline(cfg, strategy, RunOptions(mode=mode, confirm=confirm,  # type: ignore[arg-type]
                                                  scheduled=scheduled,
                                                  keep_workspace=keep_workspace))
    error: BaseException | None = None
    try:
        pipeline.run()
    except BaseException as exc:  # noqa: BLE001
        error = exc
        if pipeline.report.exit_code is None:
            code = exc.exit_code if isinstance(exc, AnonymizerError) else (
                ExitCode.INTERRUPTED if isinstance(exc, KeyboardInterrupt) else ExitCode.UNEXPECTED)
            pipeline.report.errors.append(str(exc) if isinstance(exc, AnonymizerError)
                                          else type(exc).__name__)
            pipeline.report.finish("failed", int(code))
    path = pipeline.report.save(cfg.paths.reports_dir)
    print_report(pipeline.report.to_dict(), console)
    console.print(f"report: {path}")
    if error is not None:
        _fail(error)


@app.command("dry-run")
def dry_run(config: ConfigOpt = DEFAULT_CONFIG,
            keep_workspace: bool = typer.Option(False, help="Keep the workspace DB (debug).")
            ) -> None:
    """Full workflow without touching the destination (dump produced then deleted)."""
    _guard(lambda: _pipeline(config, "dry-run", keep_workspace=keep_workspace))


@app.command()
def export(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Produce an anonymized dump in exports/ (destination untouched)."""
    _guard(lambda: _pipeline(config, "export"))


@app.command()
def sync(config: ConfigOpt = DEFAULT_CONFIG,
         confirm: Annotated[str | None, typer.Option(
             help="Required: <database>@<server_uuid prefix> shown by 'check --destination'.")
         ] = None,
         scheduled: Annotated[bool, typer.Option(
             help="Scheduled run (requires sync.schedule_enabled: true).")] = False) -> None:
    """Anonymize and publish into the destination (backup + automatic restore on failure)."""
    _guard(lambda: _pipeline(config, "sync", confirm=confirm, scheduled=scheduled))


@app.command()
def validate(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Read-only checks of the destination database (already anonymized)."""

    def run() -> None:
        cfg, strategy = _load(config)
        assert strategy is not None
        report = commands.validate_database(cfg, strategy, "destination")
        for check_ in report.checks:
            color = {"pass": "green", "fail": "red", "warn": "yellow"}[check_.status]
            console.print(f"[{color}]{check_.status:4}[/{color}] {check_.name} {check_.detail}")
        commands.ensure_valid(report)

    _guard(run)


@app.command("mark-destination")
def mark_destination(config: ConfigOpt = DEFAULT_CONFIG,
                     confirm: Annotated[str | None, typer.Option()] = None) -> None:
    """Create the sentinel table that authorizes the destination as an anonymizer target."""

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        target = commands.mark_destination(cfg, confirm)
        console.print(f"destination marked: {target}")

    _guard(run)


@app.command()
def restore(config: ConfigOpt = DEFAULT_CONFIG,
            backup: Annotated[str | None, typer.Option(help="Backup id (see --list).")] = None,
            confirm: Annotated[str | None, typer.Option()] = None,
            list_: Annotated[bool, typer.Option("--list", help="List backups.")] = False) -> None:
    """Restore the destination from a backup (explicit and protected)."""
    from db_anonymizer.backup import list_backups

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        if list_ or not backup:
            for record in list_backups(cfg):
                console.print(f"{record.backup_id}  {record.created}  {record.size} bytes  "
                              f"{'encrypted' if record.encrypted else ''}")
            return
        commands.run_restore(cfg, backup, confirm)
        console.print(f"destination restored from {backup}")

    _guard(run)


@app.command()
def reports(config: ConfigOpt = DEFAULT_CONFIG,
            run_id: Annotated[str | None, typer.Argument(help="Show one report.")] = None,
            as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """List execution reports, or show one."""

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        if run_id:
            path = (cfg.paths.reports_dir / f"{Path(run_id).name}.json")
            if not path.is_file():
                raise ConfigError(f"report {run_id} not found")
            data = json.loads(path.read_text(encoding="utf-8"))
            if as_json:
                sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            else:
                print_report(data, console)
            return
        table = Table(title="reports")
        for col in ("run_id", "command", "status", "exit", "started", "duration (s)"):
            table.add_column(col)
        for r in list_reports(cfg.paths.reports_dir)[:50]:
            table.add_row(r["run_id"], r["command"], r["status"], str(r["exit_code"]),
                          str(r["started"]), str(r["duration_s"]))
        console.print(table)

    _guard(run)


@app.command()
def cleanup(config: ConfigOpt = DEFAULT_CONFIG,
            acknowledge_publication: Annotated[bool, typer.Option(
                "--acknowledge-publication",
                help="Mark an interrupted/failed publication as handled.")] = False) -> None:
    """Remove temporary files and leftover workspace databases."""

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        console.print_json(json.dumps(commands.run_cleanup(cfg, acknowledge_publication)))

    _guard(run)


@app.command("update-ban")
def update_ban(config: ConfigOpt = DEFAULT_CONFIG,
               departments: Annotated[str, typer.Option(
                   help="Comma-separated department codes, e.g. 69,01,38")] = "") -> None:
    """Download (or refresh) BAN CSV files for the given departments (public data only)."""
    from db_anonymizer.geographic import BanDownloadError, download_departments

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        deps = [d.strip() for d in departments.split(",") if d.strip()]
        if not deps:
            raise ConfigError("--departments is required (e.g. --departments 69,01)")
        raw, _ = commands.ban_paths(cfg)
        try:
            manifest = download_departments(deps, raw)
        except (BanDownloadError, ValueError) as exc:
            raise ConfigError(f"BAN download failed: {exc}") from exc
        console.print_json(json.dumps(manifest.to_dict(), default=str))

    _guard(run)


@app.command("build-ban-index")
def build_ban_index(config: ConfigOpt = DEFAULT_CONFIG,
                    source_dir: Annotated[Path | None, typer.Option(
                        help="Directory of adresses-XX.csv.gz files (default: <ban_dir>/raw)")
                    ] = None) -> None:
    """Build the local spatial index (SQLite R*Tree) from downloaded BAN files."""
    from db_anonymizer.geographic import BanIndexError, build_index

    def run() -> None:
        cfg, _ = _load(config, with_strategy=False)
        raw, index = commands.ban_paths(cfg)
        try:
            stats = build_index(source_dir or raw, index)
        except (BanIndexError, ValueError) as exc:
            raise ConfigError(f"BAN index build failed: {exc}") from exc
        console.print(f"BAN index built: {index} ({stats})")

    _guard(run)


if __name__ == "__main__":  # pragma: no cover
    app()
