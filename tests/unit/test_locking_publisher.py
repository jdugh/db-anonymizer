from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from dba_factories import DEST_UUID, app_config

from db_anonymizer.errors import LockBusyError, SafetyError
from db_anonymizer.locking import JOURNAL_NAME, LOCK_NAME, PublicationJournal, run_lock
from db_anonymizer.publisher import Publisher, PublishPermit, issue_permit


# --------------------------------------------------------------------------------------
# run lock
# --------------------------------------------------------------------------------------
def test_run_lock_writes_holder_and_is_reusable(tmp_path: Path) -> None:
    with run_lock(tmp_path / "ws", "run-1"):
        pass
    # read after release: on Windows the locked byte cannot be read by another handle
    holder = json.loads((tmp_path / "ws" / LOCK_NAME).read_text(encoding="utf-8"))
    assert holder["run_id"] == "run-1"
    assert holder["pid"] == os.getpid()
    with run_lock(tmp_path / "ws", "run-2"):  # released after the first block
        pass


def test_run_lock_concurrent_second_raises(tmp_path: Path) -> None:
    with (run_lock(tmp_path, "first"),
          pytest.raises(LockBusyError, match="another execution is running"),
          run_lock(tmp_path, "second")):
        pytest.fail("second lock acquired while the first is held")
    holder = json.loads((tmp_path / LOCK_NAME).read_text(encoding="utf-8"))
    assert holder["run_id"] == "first"  # the refused run did not overwrite the holder


# --------------------------------------------------------------------------------------
# publication journal
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("state", [None, "published", "restored", "acknowledged"])
def test_journal_clear_states(tmp_path: Path, state: str | None) -> None:
    journal = PublicationJournal(tmp_path)
    if state is not None:
        journal.write(run_id="r1", state=state)
    journal.ensure_clear()


@pytest.mark.parametrize("state", ["started", "backup_done", "destination_modified",
                                   "restore_failed"])
def test_journal_uncertain_states_block(tmp_path: Path, state: str) -> None:
    journal = PublicationJournal(tmp_path)
    journal.write(run_id="r1", state=state)
    with pytest.raises(SafetyError, match=f"state '{state}'"):
        journal.ensure_clear()


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"published"', ""])
def test_journal_corrupted_blocks(tmp_path: Path, content: str) -> None:
    (tmp_path / JOURNAL_NAME).write_text(content, encoding="utf-8")
    journal = PublicationJournal(tmp_path)
    assert journal.read() == {"state": "corrupted"}
    with pytest.raises(SafetyError, match="corrupted"):
        journal.ensure_clear()


def test_journal_missing_state_blocks(tmp_path: Path) -> None:
    (tmp_path / JOURNAL_NAME).write_text('{"run_id": "r1"}', encoding="utf-8")
    with pytest.raises(SafetyError):
        PublicationJournal(tmp_path).ensure_clear()


def test_journal_empty_object_blocks(tmp_path: Path) -> None:
    (tmp_path / JOURNAL_NAME).write_text("{}", encoding="utf-8")
    with pytest.raises(SafetyError):
        PublicationJournal(tmp_path).ensure_clear()


def test_journal_acknowledge_unblocks_and_keeps_history(tmp_path: Path) -> None:
    journal = PublicationJournal(tmp_path)
    journal.write(run_id="r1", state="restore_failed", backup_id="b1")
    with pytest.raises(SafetyError):
        journal.ensure_clear()
    journal.acknowledge()
    journal.ensure_clear()
    data = journal.read()
    assert data is not None
    assert data["state"] == "acknowledged"
    assert data["run_id"] == "r1"
    assert data["backup_id"] == "b1"
    assert "updated" in data


def test_journal_write_over_corrupted_file(tmp_path: Path) -> None:
    (tmp_path / JOURNAL_NAME).write_text("garbage", encoding="utf-8")
    journal = PublicationJournal(tmp_path)
    journal.write(run_id="r2", state="published")
    data = journal.read()
    assert data is not None
    assert data["state"] == "published"
    assert "corrupted" not in json.dumps(data)
    assert not (tmp_path / "publication.journal.tmp").exists()


# --------------------------------------------------------------------------------------
# publisher permit
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("token", [None, object(), "token"])
def test_publisher_refuses_forged_permit(tmp_path: Path, token: object) -> None:
    permit = PublishPermit("run-1", "dst-db:3306/crm_preprod", DEST_UUID, token)
    with pytest.raises(SafetyError, match="invalid publish permit"):
        Publisher(app_config(), permit, tmp_path, PublicationJournal(tmp_path))


def test_publisher_accepts_issued_permit(tmp_path: Path) -> None:
    permit = issue_permit("run-1", "dst-db:3306/crm_preprod", DEST_UUID)
    publisher = Publisher(app_config(), permit, tmp_path, PublicationJournal(tmp_path))
    assert publisher.result.state == "not_started"
    assert "_token" not in repr(permit)


def test_publisher_requires_destination(tmp_path: Path) -> None:
    cfg = app_config()
    cfg_without_dest = cfg.model_copy(update={"destination": None})
    permit = issue_permit("run-1", "x", DEST_UUID)
    with pytest.raises(SafetyError, match="no destination"):
        Publisher(cfg_without_dest, permit, tmp_path, PublicationJournal(tmp_path))
