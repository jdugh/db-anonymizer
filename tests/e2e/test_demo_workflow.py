"""End-to-end tests against the demo stack (docker-compose.demo.yml). Fictitious data only.

Run: pytest -m e2e tests/e2e   (requires Docker; the stack is (re)created by the fixture)
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.demo.yml")]
ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}


def sh(args: list[str], check: bool = False, timeout: int = 900
       ) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(args, cwd=ROOT, env=ENV, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"{args} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc


def anonymizer(*args: str, config: str | None = None) -> subprocess.CompletedProcess[str]:
    extra = ["-e", f"DBA_CONFIG=/app/config/{config}"] if config else []
    return sh([*COMPOSE, "run", "--rm", "-T", *extra, "anonymizer", *args])


def sql(service: str, query: str, database: str = "") -> list[list[str]]:
    cmd = ('MYSQL_PWD="$(cat /run/secrets/demo_root_password)" mysql -uroot -N -B '
           f'{database} -e "$Q"')
    proc = sh([*COMPOSE, "exec", "-T", "-e", f"Q={query}", service, "sh", "-c", cmd], check=True)
    return [line.split("\t") for line in proc.stdout.splitlines() if line.strip()]


def dest_checksums() -> dict[str, str]:
    tables = [r[0] for r in sql("demo-destination",
                                "SHOW FULL TABLES WHERE Table_type='BASE TABLE'", "crm_preprod")]
    if not tables:
        return {}
    rows = sql("demo-destination", "CHECKSUM TABLE " + ", ".join(f"`{t}`" for t in tables),
               "crm_preprod")
    return {r[0]: r[1] for r in rows}


@pytest.fixture(scope="module")
def stack() -> Iterator[str]:
    sh([*COMPOSE, "down", "-v"], timeout=300)
    sh(["docker", "build", "--target", "runtime", "-t", "db-anonymizer:0.1.0", "."], check=True,
       timeout=1800)
    sh([*COMPOSE, "up", "-d", "--wait", "demo-source", "demo-destination", "workspace-db"],
       check=True, timeout=600)
    uuid = sql("demo-destination", "SELECT @@server_uuid")[0][0]
    ENV["DEMO_DEST_SERVER_UUID"] = uuid
    token = f"crm_preprod@{uuid[:8]}"
    assert anonymizer("build-ban-index", "--source-dir", "/data/demo-ban").returncode == 0
    marked = anonymizer("mark-destination", "--confirm", token)
    assert marked.returncode == 0, marked.stdout + marked.stderr
    yield token
    sh([*COMPOSE, "down", "-v"], timeout=300)


def test_check_passes(stack: str) -> None:
    result = anonymizer("check", "--destination")
    assert result.returncode == 0, result.stdout


def test_dry_run_does_not_modify_destination(stack: str) -> None:
    before = dest_checksums()
    result = anonymizer("dry-run")
    assert result.returncode == 0, result.stdout
    assert dest_checksums() == before


def test_dry_run_never_needs_destination_secret(stack: str) -> None:
    cfg = (ROOT / "config" / "demo.yml").read_text(encoding="utf-8")
    broken = cfg.replace("password_file: /run/secrets/destination_db_password",
                         "password_file: /run/secrets/does-not-exist")
    assert broken != cfg
    path = ROOT / "config" / "e2e-no-dest-secret.yml"
    path.write_text(broken, encoding="utf-8")
    try:
        result = anonymizer("dry-run", config=path.name)
        assert result.returncode == 0, result.stdout
        # sync must, on the contrary, fail because it needs the secret
        result = anonymizer("sync", "--confirm", stack, config=path.name)
        assert result.returncode != 0
    finally:
        path.unlink()


def test_export_contains_no_original_emails(stack: str) -> None:
    result = anonymizer("export")
    assert result.returncode == 0, result.stdout
    dumps = sorted((ROOT / "exports" / "demo-crm").glob("*-anonymized.sql.gz"),
                   key=lambda p: p.stat().st_mtime)
    with gzip.open(dumps[-1], "rt", encoding="utf-8") as handle:
        content = handle.read()
    originals = [r[0] for r in sql("demo-source", "SELECT email FROM users UNION "
                                   "SELECT email FROM contacts WHERE email IS NOT NULL", "crm")]
    assert originals
    leaked = [e for e in originals if e in content]
    assert not leaked, f"{len(leaked)} original emails found in the anonymized dump"
    assert "CREATE TRIGGER" not in content and "DEFINER=" not in content


def test_sync_publishes_consistent_anonymized_data(stack: str) -> None:
    source_before = sql("demo-source", "CHECKSUM TABLE users, contacts, properties, cases", "crm")
    result = anonymizer("sync", "--confirm", stack)
    assert result.returncode == 0, result.stdout
    assert sql("demo-source", "CHECKSUM TABLE users, contacts, properties, cases", "crm") \
        == source_before
    rows = sql("demo-destination", "SELECT COUNT(*), SUM(email LIKE '%@example.invalid') "
               "FROM users", "crm_preprod")
    assert rows[0][0] == rows[0][1] == "20"
    # emails shared between users and contacts in the source stay shared after anonymization
    shared_src = sql("demo-source", "SELECT COUNT(*) FROM contacts c JOIN users u "
                     "ON u.email = c.email WHERE u.id <> 1", "crm")[0][0]
    shared_dst = sql("demo-destination", "SELECT COUNT(*) FROM contacts c JOIN users u "
                     "ON u.email = c.email WHERE u.id <> 1", "crm_preprod")[0][0]
    assert shared_src == shared_dst != "0"
    assert sql("demo-destination", "SELECT COUNT(*) FROM sessions", "crm_preprod")[0][0] == "0"
    tables = {r[0] for r in sql("demo-destination", "SHOW TABLES", "crm_preprod")}
    assert "audit_log" not in tables and "_dba_target" in tables
    assert sql("demo-destination", "SELECT COUNT(*) FROM information_schema.TRIGGERS "
               "WHERE TRIGGER_SCHEMA='crm_preprod'")[0][0] == "0"
    # addresses: every geocoded property moved at least ~500 m (same ids in both databases)
    src = {r[0]: (float(r[1]), float(r[2])) for r in sql(
        "demo-source", "SELECT id, latitude, longitude FROM properties "
        "WHERE latitude IS NOT NULL", "crm")}
    dst = {r[0]: (float(r[1]), float(r[2])) for r in sql(
        "demo-destination", "SELECT id, latitude, longitude FROM properties "
        "WHERE latitude IS NOT NULL", "crm_preprod")}
    assert src and all(k in dst for k in src)
    from pyproj import Geod

    geod = Geod(ellps="WGS84")
    distances = [geod.inv(src[k][1], src[k][0], dst[k][1], dst[k][0])[2] for k in src]
    assert min(distances) >= 499 and max(distances) <= 5001


def test_validate_destination(stack: str) -> None:
    result = anonymizer("validate")
    assert result.returncode == 0, result.stdout


def test_new_uncategorized_column_blocks(stack: str) -> None:
    sql("demo-source", "ALTER TABLE users ADD COLUMN secret_note VARCHAR(50) NULL", "crm")
    try:
        result = anonymizer("dry-run")
        assert result.returncode == 3, result.stdout
        assert "users.secret_note" in result.stdout
    finally:
        sql("demo-source", "ALTER TABLE users DROP COLUMN secret_note", "crm")


def test_failed_publication_restores_destination(stack: str) -> None:
    # 1. explicit, protected restore of the pre-sync state (taken by the previous sync)
    manifests = sorted((ROOT / "backups" / "demo-crm").glob("*.json"),
                       key=lambda p: json.loads(p.read_text())["created"])
    backup_id = json.loads(manifests[-1].read_text())["backup_id"]
    assert anonymizer("restore", "--backup", backup_id).returncode == 3  # no --confirm
    assert anonymizer("restore", "--backup", backup_id, "--confirm", stack).returncode == 0
    before = {r[0] for r in sql("demo-destination", "SHOW TABLES", "crm_preprod")}
    assert before == {"_dba_target", "old_preprod_data"}
    # 2. a missing privilege (needed for the dump's view) is refused BEFORE any destruction
    sql("demo-destination", "REVOKE CREATE VIEW ON crm_preprod.* FROM 'anon_writer'@'%'")
    try:
        result = anonymizer("sync", "--confirm", stack)
        assert result.returncode == 3, result.stdout
        assert "CREATE VIEW" in result.stdout
    finally:
        sql("demo-destination", "GRANT CREATE VIEW ON crm_preprod.* TO 'anon_writer'@'%'")
    assert {r[0] for r in sql("demo-destination", "SHOW TABLES", "crm_preprod")} == before
    # 3. fault injection DURING the import: the server refuses the large INSERT lines of the
    #    anonymized dump (the small pre-sync backup still fits) -> automatic restore
    sql("demo-destination", "SET GLOBAL max_allowed_packet = 4096")
    try:
        result = anonymizer("sync", "--confirm", stack)
        assert result.returncode == 6, result.stdout
    finally:
        sql("demo-destination", "SET GLOBAL max_allowed_packet = 67108864")
    after = {r[0] for r in sql("demo-destination", "SHOW TABLES", "crm_preprod")}
    assert after == before
    journal = json.loads((ROOT / "workspace" / "publication.journal.json").read_text())
    assert journal["state"] == "restored"
    # a restored state is final: the next sync is allowed and succeeds
    assert anonymizer("sync", "--confirm", stack).returncode == 0


def test_concurrent_execution_is_refused(stack: str) -> None:
    holder = subprocess.Popen(
        [*COMPOSE, "run", "--rm", "-T", "--entrypoint", "python", "anonymizer", "-c",
         "import time, pathlib\n"
         "from db_anonymizer.locking import run_lock\n"
         "with run_lock(pathlib.Path('/data/workspace'), 'holder'):\n"
         "    print('LOCKED', flush=True); time.sleep(40)\n"],
        cwd=ROOT, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert holder.stdout is not None
        deadline = time.time() + 120
        while time.time() < deadline:
            if "LOCKED" in holder.stdout.readline():
                break
        result = anonymizer("dry-run")
        assert result.returncode == 5, result.stdout
    finally:
        holder.kill()
        holder.wait()


def test_no_secret_or_personal_data_in_reports(stack: str) -> None:
    secrets = [p.read_text(encoding="utf-8").strip()
               for p in (ROOT / "demo" / "secrets").glob("*.txt")]
    emails = [r[0] for r in sql("demo-source", "SELECT email FROM users", "crm")]
    phones = [r[0] for r in sql("demo-source", "SELECT phone FROM users WHERE phone IS NOT NULL",
                                "crm")]
    for report in (ROOT / "reports").glob("*.json"):
        text = report.read_text(encoding="utf-8")
        for needle in [*secrets, *emails, *phones]:
            assert needle not in text, f"sensitive value found in {report.name}"
