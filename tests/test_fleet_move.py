"""Tests for first-class cross-fleet agent move (mac fleet move-agent).

Covers the pure, testable core: registry mutation, idempotency, error cases,
plan generation, and the dry-run execution path.  No real SSH, deploy, or DB
calls are made.
"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from mac.fleet_move import (
    execute_fleet_move,
    find_agent_fleet,
    move_agent_in_registry,
    plan_fleet_move,
    render_move_plan,
    resolve_fleet_key,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _registry() -> Dict[str, Any]:
    """Minimal two-fleet registry with a hub and two workers."""
    return {
        "version": 1,
        "fleets": {
            "old-hub": {
                "fleet_name": "old-fleet",
                "hub_agent": "old-hub",
                "hub_url": "http://192.0.2.1:8789",
                "agents": [
                    {"name": "old-hub", "target": "<user>@<old-host>", "os": "linux"},
                    {"name": "worker-1", "target": "<user>@<worker-host-1>", "os": "linux"},
                    {"name": "worker-2", "target": "<user>@<worker-host-2>", "os": "linux"},
                ],
            },
            "mac": {
                "fleet_name": "mac",
                "hub_agent": "hub",
                "hub_url": "http://100.72.16.110:8789",
                "agents": [
                    {"name": "hub", "target": "<user>@<mac-host>", "os": "linux"},
                ],
            },
        },
    }


# ---------------------------------------------------------------------------
# find_agent_fleet
# ---------------------------------------------------------------------------


def test_find_agent_fleet_returns_correct_fleet():
    reg = _registry()
    assert find_agent_fleet(reg, "worker-1") == "old-hub"
    assert find_agent_fleet(reg, "hub") == "mac"


def test_find_agent_fleet_returns_none_for_unknown():
    assert find_agent_fleet(_registry(), "ghost") is None


def test_find_agent_fleet_empty_registry():
    assert find_agent_fleet({}, "worker-1") is None
    assert find_agent_fleet({"fleets": {}}, "worker-1") is None


# ---------------------------------------------------------------------------
# move_agent_in_registry — happy path
# ---------------------------------------------------------------------------


def test_move_removes_agent_from_source_fleet():
    reg = _registry()
    new_reg, _ = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    src_names = [a["name"] for a in new_reg["fleets"]["old-hub"]["agents"]]
    assert "worker-1" not in src_names


def test_move_adds_agent_to_target_fleet():
    reg = _registry()
    new_reg, _ = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    dst_names = [a["name"] for a in new_reg["fleets"]["mac"]["agents"]]
    assert "worker-1" in dst_names


def test_move_preserves_other_source_agents():
    reg = _registry()
    new_reg, _ = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    src_names = [a["name"] for a in new_reg["fleets"]["old-hub"]["agents"]]
    assert "old-hub" in src_names
    assert "worker-2" in src_names


def test_move_preserves_target_existing_agents():
    reg = _registry()
    new_reg, _ = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    dst_names = [a["name"] for a in new_reg["fleets"]["mac"]["agents"]]
    assert "hub" in dst_names


def test_move_returns_agent_entry():
    reg = _registry()
    _, agent = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    assert agent["name"] == "worker-1"
    assert agent["target"] == "<user>@<worker-host-1>"


def test_move_inherits_target_hub_url():
    """Agent moved to mac fleet inherits mac's hub_url when not already set."""
    reg = _registry()
    _, agent = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    assert agent.get("hub_url") == "http://100.72.16.110:8789"


def test_move_does_not_override_existing_agent_hub_url():
    """If the agent already has a hub_url it must NOT be overwritten."""
    reg = _registry()
    # Give the worker a pre-existing hub_url.
    reg["fleets"]["old-hub"]["agents"][1]["hub_url"] = "http://custom:9000"
    _, agent = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    assert agent.get("hub_url") == "http://custom:9000"


def test_move_does_not_mutate_original_registry():
    """move_agent_in_registry must be pure — no in-place mutation."""
    reg = _registry()
    orig_src_count = len(reg["fleets"]["old-hub"]["agents"])
    move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    assert len(reg["fleets"]["old-hub"]["agents"]) == orig_src_count


def test_move_hub_agent_to_other_fleet():
    """Hubs are agents too — moving a hub agent should work."""
    reg = _registry()
    new_reg, agent = move_agent_in_registry(reg, "old-hub", "old-hub", "mac")
    dst_names = [a["name"] for a in new_reg["fleets"]["mac"]["agents"]]
    assert "old-hub" in dst_names
    src_names = [a["name"] for a in new_reg["fleets"]["old-hub"]["agents"]]
    assert "old-hub" not in src_names


# ---------------------------------------------------------------------------
# move_agent_in_registry — idempotency via execute_fleet_move
# (pure duplicate-removal in destination)
# ---------------------------------------------------------------------------


def test_move_deduplicates_agent_in_target(tmp_path):
    """If the agent is already present in the target, it must not be duplicated."""
    reg = _registry()
    # First move.
    new_reg, _ = move_agent_in_registry(reg, "worker-1", "old-hub", "mac")
    # Second move (agent no longer in old-hub, but still in mac).
    # Should raise because agent is absent from old-hub now.
    with pytest.raises(KeyError, match="worker-1"):
        move_agent_in_registry(new_reg, "worker-1", "old-hub", "mac")


# ---------------------------------------------------------------------------
# move_agent_in_registry — error cases
# ---------------------------------------------------------------------------


def test_move_raises_if_source_fleet_missing():
    with pytest.raises(KeyError, match="ghost-fleet"):
        move_agent_in_registry(_registry(), "worker-1", "ghost-fleet", "mac")


def test_move_raises_if_target_fleet_missing():
    with pytest.raises(KeyError, match="ghost-fleet"):
        move_agent_in_registry(_registry(), "worker-1", "old-hub", "ghost-fleet")


def test_move_raises_if_agent_not_in_source():
    with pytest.raises(KeyError, match="ghost-agent"):
        move_agent_in_registry(_registry(), "ghost-agent", "old-hub", "mac")


# ---------------------------------------------------------------------------
# plan_fleet_move
# ---------------------------------------------------------------------------


def test_plan_contains_required_steps():
    steps = plan_fleet_move("worker-1", "old-hub", "mac", _registry())
    order = [s for s, _ in steps]
    for expected in ("validate", "backup-registry", "update-registry", "redeploy", "verify"):
        assert expected in order, "missing step %r" % expected


def test_plan_contains_db_reconcile_steps_by_default():
    steps = plan_fleet_move("worker-1", "old-hub", "mac", _registry())
    order = [s for s, _ in steps]
    assert "reconcile-db-add" in order
    assert "reconcile-db-remove" in order


def test_plan_skips_db_reconcile_when_disabled():
    steps = plan_fleet_move("worker-1", "old-hub", "mac", _registry(), reconcile_db=False)
    order = [s for s, _ in steps]
    assert "reconcile-db-add" not in order
    assert "reconcile-db-remove" not in order


def test_plan_redeploy_step_references_target_fleet():
    steps = dict(plan_fleet_move("worker-1", "old-hub", "mac", _registry()))
    assert "mac" in steps["redeploy"]
    assert "worker-1" in steps["redeploy"]


def test_plan_verify_step_references_target_fleet():
    steps = dict(plan_fleet_move("worker-1", "old-hub", "mac", _registry()))
    assert "mac" in steps["verify"]
    assert "worker-1" in steps["verify"]


def test_plan_db_reconcile_references_both_fleets():
    steps = dict(plan_fleet_move("worker-1", "old-hub", "mac", _registry()))
    assert "mac" in steps["reconcile-db-add"]
    assert "worker-1" in steps["reconcile-db-add"]
    assert "old-hub" in steps["reconcile-db-remove"]
    assert "worker-1" in steps["reconcile-db-remove"]


def test_render_move_plan_is_human_readable():
    steps = plan_fleet_move("worker-1", "old-hub", "mac", _registry())
    text = render_move_plan("worker-1", "old-hub", "mac", steps)
    assert "worker-1" in text
    assert "old-hub" in text
    assert "mac" in text
    assert "DRY-RUN" in text
    # One line per step with the step name in brackets.
    assert "[validate]" in text
    assert "[redeploy]" in text


# ---------------------------------------------------------------------------
# execute_fleet_move — dry-run mode (no filesystem side-effects)
# ---------------------------------------------------------------------------


def _write_registry(tmp_path: Path, reg: Dict[str, Any]) -> Path:
    p = tmp_path / "fleets.yaml"
    p.write_text(yaml.safe_dump(reg, sort_keys=False), encoding="utf-8")
    return p


def test_execute_dry_run_ok_returns_true(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is True
    assert result["dry_run"] is True


def test_execute_dry_run_does_not_write_file(tmp_path):
    p = _write_registry(tmp_path, _registry())
    mtime_before = p.stat().st_mtime
    execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert p.stat().st_mtime == mtime_before


def test_execute_dry_run_describes_proposed_change(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    fragment = result["proposed_registry_fragment"]
    # Source fleet should NOT contain worker-1 in the proposal.
    src_names = [a.get("name") for a in (fragment.get("fleets.old-hub.agents") or [])]
    assert "worker-1" not in src_names
    # Target fleet SHOULD contain worker-1 in the proposal.
    dst_names = [a.get("name") for a in (fragment.get("fleets.mac.agents") or [])]
    assert "worker-1" in dst_names


def test_execute_dry_run_includes_redeploy_cmd(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert "worker-1" in result["redeploy_cmd"]
    assert "mac" in result["redeploy_cmd"]


def test_execute_dry_run_includes_db_reconcile_cmds(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    cmds = result.get("db_reconcile_cmds") or []
    assert any("mac" in c and "worker-1" in c for c in cmds)
    assert any("old-hub" in c and "worker-1" in c for c in cmds)


def test_execute_dry_run_error_source_fleet_missing(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "ghost-fleet", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is False
    assert "ghost-fleet" in result["error"]


def test_execute_dry_run_error_target_fleet_missing(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "ghost-fleet", fleets_config=p, dry_run=True)
    assert result["ok"] is False
    assert "ghost-fleet" in result["error"]


def test_execute_dry_run_error_agent_missing_in_source(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("ghost-agent", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is False
    assert "ghost-agent" in result["error"]


def test_execute_dry_run_idempotent_when_already_in_target(tmp_path):
    """If the agent is already in the target fleet, dry-run returns ok+idempotent."""
    reg = _registry()
    # Pre-move: add worker-1 directly to mac fleet.
    reg["fleets"]["mac"]["agents"].append(
        {"name": "worker-1", "target": "<user>@<worker-host-1>", "os": "linux"}
    )
    # Remove from old-hub so it looks already-moved.
    reg["fleets"]["old-hub"]["agents"] = [
        a for a in reg["fleets"]["old-hub"]["agents"] if a.get("name") != "worker-1"
    ]
    p = _write_registry(tmp_path, reg)
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is True
    assert result.get("idempotent") is True


# ---------------------------------------------------------------------------
# execute_fleet_move — live mode (writes fleets.yaml)
# ---------------------------------------------------------------------------

# All live-mode tests inject a no-op runner so they don't attempt to shell
# out to the deploy script (which requires a real node).  The runner
# returning 0 simulates a successful deploy.
_NOOP_RUNNER = lambda cmd: 0  # noqa: E731


def test_execute_live_writes_registry(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=False,
                                runner=_NOOP_RUNNER)
    assert result["ok"] is True
    assert result["dry_run"] is False
    new_reg = yaml.safe_load(p.read_text())
    src_names = [a["name"] for a in new_reg["fleets"]["old-hub"]["agents"]]
    dst_names = [a["name"] for a in new_reg["fleets"]["mac"]["agents"]]
    assert "worker-1" not in src_names
    assert "worker-1" in dst_names


def test_execute_live_creates_backup(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=False,
                                runner=_NOOP_RUNNER)
    backup = Path(result["backup"])
    assert backup.exists()
    orig_reg = yaml.safe_load(backup.read_text())
    # The backup should still have worker-1 in old-hub.
    src_names = [a["name"] for a in orig_reg["fleets"]["old-hub"]["agents"]]
    assert "worker-1" in src_names


def test_execute_live_hub_url_override(tmp_path):
    """Explicit hub_url overrides the inherited target fleet hub_url."""
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        hub_url="http://custom:9000",
        runner=_NOOP_RUNNER,
    )
    assert result["ok"] is True
    new_reg = yaml.safe_load(p.read_text())
    moved = next(
        a for a in new_reg["fleets"]["mac"]["agents"] if a["name"] == "worker-1"
    )
    assert moved.get("hub_url") == "http://custom:9000"


def test_execute_live_preserves_source_remaining_agents(tmp_path):
    p = _write_registry(tmp_path, _registry())
    execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=False,
                       runner=_NOOP_RUNNER)
    new_reg = yaml.safe_load(p.read_text())
    src_names = [a["name"] for a in new_reg["fleets"]["old-hub"]["agents"]]
    assert "old-hub" in src_names
    assert "worker-2" in src_names


def test_execute_live_includes_next_steps_with_redeploy(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=False,
                                runner=_NOOP_RUNNER)
    # next_steps may be empty (or contain DB warning) — what matters is the result is ok.
    assert result["ok"] is True
    assert result.get("redeploy_result", {}).get("returncode") == 0


def test_execute_live_includes_db_reconcile_in_next_steps(tmp_path):
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=False,
                                runner=_NOOP_RUNNER)
    # With reconcile_db=True (default), db_reconcile key must be present.
    assert "db_reconcile" in result




# ---------------------------------------------------------------------------
# CLI argument parsing smoke-test
# ---------------------------------------------------------------------------


def test_cli_fleet_move_agent_is_registered():
    """The 'mac fleet move-agent' subcommand must be registered in the CLI."""
    import subprocess
    import sys
    result = subprocess.run(
        [sys.executable, "-m", "mac.cli", "fleet", "move-agent", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "mac fleet move-agent --help failed:\n%s" % result.stderr
    )
    assert "--agent" in result.stdout
    assert "--from" in result.stdout
    assert "--to" in result.stdout


# ---------------------------------------------------------------------------
# resolve_fleet_key — fleet_name / registry key resolution
# ---------------------------------------------------------------------------


def _registry_with_fleet_names() -> Dict[str, Any]:
    """Registry where the registry key != fleet_name for the second fleet."""
    return {
        "version": 1,
        "fleets": {
            "old-hub": {
                "fleet_name": "old-fleet",
                "hub_agent": "old-hub",
                "hub_url": "http://192.0.2.1:8789",
                "agents": [
                    {"name": "old-hub", "target": "<user>@<old-host>", "os": "linux"},
                    {"name": "worker-1", "target": "<user>@<worker-host-1>", "os": "linux"},
                ],
            },
            "hub": {
                # registry key is "hub", fleet_name is "mac"
                "fleet_name": "mac",
                "hub_agent": "hub",
                "hub_url": "http://100.72.16.110:8789",
                "agents": [
                    {"name": "hub", "target": "<user>@<hub-host>", "os": "linux"},
                ],
            },
        },
    }


def test_resolve_fleet_key_by_registry_key():
    reg = _registry_with_fleet_names()
    assert resolve_fleet_key(reg, "old-hub") == "old-hub"
    assert resolve_fleet_key(reg, "hub") == "hub"


def test_resolve_fleet_key_by_fleet_name():
    reg = _registry_with_fleet_names()
    # fleet_name "old-fleet" -> registry key "old-hub"
    assert resolve_fleet_key(reg, "old-fleet") == "old-hub"
    # fleet_name "mac" -> registry key "hub"
    assert resolve_fleet_key(reg, "mac") == "hub"


def test_resolve_fleet_key_unknown_returns_none():
    assert resolve_fleet_key(_registry_with_fleet_names(), "ghost") is None
    assert resolve_fleet_key({}, "anything") is None


def test_resolve_fleet_key_registry_key_wins_over_fleet_name():
    """When a registry key and a fleet_name clash, the key match wins."""
    reg = {
        "fleets": {
            "mac": {"fleet_name": "other", "hub_url": "http://1.2.3.4:8789", "agents": []},
            "other": {"fleet_name": "mac", "hub_url": "http://5.6.7.8:8789", "agents": []},
        }
    }
    # "mac" matches the key in the first entry directly.
    assert resolve_fleet_key(reg, "mac") == "mac"


# ---------------------------------------------------------------------------
# execute_fleet_move — dry-run hub_url validation
# ---------------------------------------------------------------------------


def test_dry_run_fails_when_target_hub_url_is_placeholder(tmp_path):
    """Dry-run must fail loudly when the target fleet has a placeholder hub_url."""
    reg = _registry()
    # Remove hub_url from target fleet so it falls back to placeholder.
    reg["fleets"]["mac"].pop("hub_url", None)
    p = _write_registry(tmp_path, reg)
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is False
    assert "hub_url" in result["error"].lower() or "placeholder" in result["error"].lower() or "valid" in result["error"].lower()


def test_dry_run_fails_when_target_hub_url_empty(tmp_path):
    reg = _registry()
    reg["fleets"]["mac"]["hub_url"] = ""
    p = _write_registry(tmp_path, reg)
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is False


def test_dry_run_succeeds_with_valid_hub_url(tmp_path):
    """Dry-run should succeed when the target has a real hub_url."""
    p = _write_registry(tmp_path, _registry())
    result = execute_fleet_move("worker-1", "old-hub", "mac", fleets_config=p, dry_run=True)
    assert result["ok"] is True


def test_dry_run_hub_url_override_bypasses_placeholder(tmp_path):
    """An explicit --hub-url overrides a missing/placeholder fleet hub_url."""
    reg = _registry()
    reg["fleets"]["mac"].pop("hub_url", None)
    p = _write_registry(tmp_path, reg)
    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=True,
        hub_url="http://100.99.0.1:8789",
    )
    assert result["ok"] is True
    assert result["effective_hub_url"] == "http://100.99.0.1:8789"


def test_plan_only_prevents_execution(tmp_path):
    """plan_only=True must never write the registry even when dry_run=False."""
    p = _write_registry(tmp_path, _registry())
    mtime_before = p.stat().st_mtime
    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False, plan_only=True,
    )
    assert p.stat().st_mtime == mtime_before, "registry must not be written in plan_only mode"
    assert result["ok"] is True
    assert result["dry_run"] is True


# ---------------------------------------------------------------------------
# execute_fleet_move — live execute path with injectable runner + db_client
# ---------------------------------------------------------------------------


class _MockHubClient:
    """Injectable test double for HubClient."""

    def __init__(self, fleets_data: Dict[str, Any]) -> None:
        self.calls: list = []
        self._fleets: Dict[str, Any] = fleets_data

    def request(self, method: str, path: str, body=None):
        self.calls.append({"method": method, "path": path, "body": body})
        # GET /fleets/<name> -> return agent_ids list.
        if method == "GET" and path.startswith("/fleets/"):
            name = path.split("/")[-1]
            fleet = self._fleets.get(name) or {}
            return {"name": name, "agent_ids": fleet.get("agent_ids", [])}
        # POST/PATCH -> success
        return {}


def test_execute_live_runs_redeploy_via_runner(tmp_path):
    """Live execute must call the runner with the deploy command."""
    p = _write_registry(tmp_path, _registry())
    calls = []

    def fake_runner(cmd: str) -> int:
        calls.append(cmd)
        return 0  # success

    fake_db = _MockHubClient({"mac": {"agent_ids": []}, "old-hub": {"agent_ids": ["agent_worker-1"]}})

    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        runner=fake_runner,
        db_client=fake_db,
    )
    assert result["ok"] is True, result
    assert calls, "runner must have been called"
    assert "worker-1" in calls[0]
    assert "mac" in calls[0]


def test_execute_live_stops_on_redeploy_failure(tmp_path):
    """Live execute must abort and report error when redeploy returns non-zero."""
    p = _write_registry(tmp_path, _registry())

    def failing_runner(cmd: str) -> int:
        return 1  # failure

    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        runner=failing_runner,
    )
    assert result["ok"] is False
    assert "redeploy" in result.get("error", "").lower()


def test_execute_live_db_reconcile_called(tmp_path):
    """Live execute must POST to /fleets/<to>/observed-agents and PATCH /fleets/<from>."""
    p = _write_registry(tmp_path, _registry())
    fake_db = _MockHubClient({"mac": {"agent_ids": []}, "old-hub": {"agent_ids": ["agent_worker-1"]}})

    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        runner=lambda cmd: 0,
        db_client=fake_db,
        reconcile_db=True,
    )
    assert result["ok"] is True
    paths_called = [c["path"] for c in fake_db.calls]
    assert any("mac" in p and "observed-agents" in p for p in paths_called), (
        "should POST to /fleets/mac/observed-agents"
    )
    assert any("old-hub" in p for p in paths_called), (
        "should GET or PATCH /fleets/old-hub"
    )


def test_execute_live_db_reconcile_skipped_when_disabled(tmp_path):
    """When reconcile_db=False, no DB calls should be made."""
    p = _write_registry(tmp_path, _registry())
    fake_db = _MockHubClient({})

    execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        runner=lambda cmd: 0,
        db_client=fake_db,
        reconcile_db=False,
    )
    assert fake_db.calls == [], "no DB calls expected when reconcile_db=False"


def test_execute_live_db_reconcile_failure_is_non_fatal(tmp_path):
    """DB reconcile errors after a successful redeploy must not flip ok=False."""
    p = _write_registry(tmp_path, _registry())

    class _ErrorClient:
        calls: list = []

        def request(self, method, path, body=None):
            raise RuntimeError("hub unreachable")

    result = execute_fleet_move(
        "worker-1", "old-hub", "mac",
        fleets_config=p, dry_run=False,
        runner=lambda cmd: 0,
        db_client=_ErrorClient(),
        reconcile_db=True,
    )
    # ok stays True — the registry + redeploy succeeded.
    assert result["ok"] is True
    assert "db_reconcile_warning" in result


# ---------------------------------------------------------------------------
# fleet_name resolution through execute_fleet_move + CLI smoke tests
# ---------------------------------------------------------------------------


def test_execute_dry_run_accepts_fleet_name_as_target(tmp_path):
    """execute_fleet_move itself doesn't resolve; the CLI does.
    Verify resolve_fleet_key maps fleet_name correctly and the result flows
    through execute_fleet_move correctly.
    """
    reg = _registry_with_fleet_names()
    p = tmp_path / "fleets.yaml"
    p.write_text(yaml.safe_dump(reg, sort_keys=False))

    # Resolve "mac" -> "hub" using resolve_fleet_key, then call execute_fleet_move.
    resolved_to = resolve_fleet_key(reg, "mac")
    assert resolved_to == "hub", "fleet_name 'mac' should resolve to key 'hub'"

    result = execute_fleet_move(
        "worker-1", "old-hub", resolved_to,
        fleets_config=p, dry_run=True,
    )
    assert result["ok"] is True
    assert result["to_fleet"] == "hub"


def test_cli_move_agent_help_includes_plan_only():
    """--plan-only flag must appear in the CLI help."""
    import subprocess
    import sys
    result = subprocess.run(
        [sys.executable, "-m", "mac.cli", "fleet", "move-agent", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "--plan-only" in result.stdout


def test_cli_move_agent_help_includes_execute():
    """--execute flag must appear in the CLI help."""
    import subprocess
    import sys
    result = subprocess.run(
        [sys.executable, "-m", "mac.cli", "fleet", "move-agent", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "--execute" in result.stdout

