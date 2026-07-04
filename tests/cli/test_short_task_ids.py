from __future__ import annotations

import io
import json
import sys

from mac import cli
from mac.cli import main
from mac.services import ControlPlane
from mac.store import SQLiteStore


TASK_ID = "task_d95bcaeec22242b8b3b4f729025d1c0b"
AMBIGUOUS_TASK_ID = "task_d95bcaee" + ("1" * 24)
OTHER_TASK_ID = "task_aaaaaaaa" + ("0" * 24)


def _cp(tmp_path) -> ControlPlane:
    return ControlPlane(SQLiteStore(str(tmp_path / "mac.db")))


def _run(tmp_path, *args):
    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        rc = main(["--db", str(tmp_path / "mac.db"), *args])
    finally:
        sys.stdout = old
    raw = out.getvalue().strip()
    return rc, json.loads(raw) if raw else None


def _run_text(tmp_path, *args):
    out = io.StringIO()
    old_stdout = sys.stdout
    old_json = cli._OUTPUT_JSON
    cli._set_output_json(False)
    sys.stdout = out
    try:
        rc = main(["--db", str(tmp_path / "mac.db"), *args])
    finally:
        sys.stdout = old_stdout
        cli._set_output_json(old_json)
    return rc, out.getvalue().strip()


def test_task_list_shows_short_unique_ids_by_default(tmp_path):
    cp = _cp(tmp_path)
    cp.create_task("short listed task", _task_id=TASK_ID)
    cp.create_task("other listed task", _task_id=OTHER_TASK_ID)

    rc, text = _run_text(tmp_path, "task", "list", "--all")

    assert rc == 0
    assert "task_d95bcaee" in text
    assert TASK_ID not in text
    assert "task_aaaaaaaa" in text
    assert OTHER_TASK_ID not in text


def test_task_list_full_ids_preserves_text_output_for_scripts(tmp_path):
    cp = _cp(tmp_path)
    cp.create_task("full listed task", _task_id=TASK_ID)

    rc, text = _run_text(tmp_path, "task", "list", "--all", "--full-ids")

    assert rc == 0
    assert TASK_ID in text


def test_task_show_accepts_unambiguous_prefix(tmp_path):
    cp = _cp(tmp_path)
    cp.create_task("prefix show task", _task_id=TASK_ID)

    rc, detail = _run(tmp_path, "task", "show", "task_d95bcaee")

    assert rc == 0
    assert detail["task"]["id"] == TASK_ID


def test_task_summary_accepts_unambiguous_prefix(tmp_path):
    cp = _cp(tmp_path)
    cp.create_task("prefix summary task", _task_id=TASK_ID)

    rc, text = _run_text(tmp_path, "task", "summary", "task_d95bcaee")

    assert rc == 0
    assert TASK_ID in text
    assert "prefix summary task" in text


def test_task_prefix_ambiguous_error_lists_candidates(tmp_path, capsys):
    cp = _cp(tmp_path)
    cp.create_task("first ambiguous task", _task_id=TASK_ID)
    cp.create_task("second ambiguous task", _task_id=AMBIGUOUS_TASK_ID)

    rc, detail = _run(tmp_path, "task", "show", "task_d95bcaee")

    assert rc == 1
    assert detail is None
    err = capsys.readouterr().err
    assert "ambiguous task id prefix task_d95bcaee matches:" in err
    assert TASK_ID in err
    assert AMBIGUOUS_TASK_ID in err


def test_task_claim_accepts_unambiguous_prefix_and_returns_full_id(tmp_path):
    cp = _cp(tmp_path)
    machine = cp.register_machine("claim-host")
    agent = cp.register_agent(machine.id, "claim-worker", agent_id="agent_claim_worker")
    cp.create_task("prefix claim task", _task_id=TASK_ID)

    rc, result = _run(tmp_path, "task", "claim", "task_d95bcaee", agent.id)

    assert rc == 0
    assert result["task"]["id"] == TASK_ID
    assert result["task"]["state"] == "claimed"
    assert result["lease_id"].startswith("lease_")


def test_task_close_accepts_unambiguous_prefix_and_returns_full_id(tmp_path):
    cp = _cp(tmp_path)
    cp.create_task("prefix close task", _task_id=TASK_ID)

    rc, result = _run(tmp_path, "task", "close", "task_d95bcaee", "--cancelled")

    assert rc == 0
    assert result["id"] == TASK_ID
    assert result["state"] == "cancelled"
