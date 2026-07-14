"""Tests for src/mac/fleet_node_install.py.

Covers:
- InstallPhase / InstallPlan / InstallResult data-class helpers
- build_install_plan(): empty node_id, empty host, unknown phase,
  duplicate phase, empty phases override, default full-phase plan,
  custom phase subset, all phases start "planned"
- execute_install_plan(): simulate mode (all succeed, no run_fn),
  full success path, first failure halts and marks remaining skipped,
  ordering of succeeded/failed/skipped accumulation
- module public-symbol contract guard
"""

from __future__ import annotations

import pytest

from mac.fleet_node_install import (
    FLEET_NODE_INSTALL_SCHEMA,
    INSTALL_PHASES,
    PHASE_STATUSES,
    InstallPhase,
    InstallPlan,
    InstallResult,
    build_install_plan,
    execute_install_plan,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _always_ok(_step: InstallPhase) -> bool:
    return True


def _always_fail(_step: InstallPhase) -> bool:
    return False


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------


def test_schema_constant_value() -> None:
    assert FLEET_NODE_INSTALL_SCHEMA == "mac.fleet_node_install.v1"


def test_install_phases_ordered_expected() -> None:
    assert INSTALL_PHASES == (
        "preflight",
        "provision",
        "install",
        "configure",
        "verify",
        "activate",
    )


def test_phase_statuses_expected() -> None:
    assert set(PHASE_STATUSES) == {
        "planned",
        "active",
        "succeeded",
        "failed",
        "skipped",
    }


# ---------------------------------------------------------------------------
# InstallPhase data-class
# ---------------------------------------------------------------------------


def test_install_phase_fields() -> None:
    step = InstallPhase(phase="install", status="planned", detail="pkg=1.2")
    assert step.phase == "install"
    assert step.status == "planned"
    assert step.detail == "pkg=1.2"


def test_install_phase_detail_defaults_none() -> None:
    step = InstallPhase(phase="verify", status="planned")
    assert step.detail is None


# ---------------------------------------------------------------------------
# InstallPlan helpers
# ---------------------------------------------------------------------------


def test_build_plan_default_uses_all_phases() -> None:
    plan = build_install_plan("n1", "n1.example.com")
    assert [p.phase for p in plan.phases] == list(INSTALL_PHASES)
    assert all(p.status == "planned" for p in plan.phases)


def test_build_plan_stores_node_and_host_and_version() -> None:
    plan = build_install_plan("  n1  ", "  n1.example.com  ")
    assert plan.node_id == "n1"
    assert plan.host == "n1.example.com"
    assert plan.version == FLEET_NODE_INSTALL_SCHEMA


def test_plan_phase_for_name_returns_step() -> None:
    plan = build_install_plan("n1", "h1")
    step = plan.phase_for_name("configure")
    assert step is not None
    assert step.phase == "configure"


def test_plan_phase_for_name_returns_none_for_missing() -> None:
    plan = build_install_plan("n1", "h1", phases=["preflight"])
    assert plan.phase_for_name("activate") is None


def test_plan_pending_accessor() -> None:
    plan = build_install_plan("n1", "h1")
    assert len(plan.pending) == len(INSTALL_PHASES)
    plan.phases[0].status = "succeeded"
    assert len(plan.pending) == len(INSTALL_PHASES) - 1


def test_plan_succeeded_failed_skipped_accessors() -> None:
    plan = build_install_plan("n1", "h1", phases=["preflight", "install", "verify"])
    plan.phases[0].status = "succeeded"
    plan.phases[1].status = "failed"
    plan.phases[2].status = "skipped"
    assert [s.phase for s in plan.succeeded] == ["preflight"]
    assert [s.phase for s in plan.failed] == ["install"]
    assert [s.phase for s in plan.skipped] == ["verify"]


# ---------------------------------------------------------------------------
# InstallResult helpers
# ---------------------------------------------------------------------------


def test_install_result_ok_true_when_no_failures() -> None:
    result = InstallResult(version="v1", node_id="n1", succeeded=["install"])
    assert result.ok is True


def test_install_result_ok_false_when_failures() -> None:
    result = InstallResult(version="v1", node_id="n1", failed=["install"])
    assert result.ok is False


def test_install_result_default_lists_empty() -> None:
    result = InstallResult(version="v1", node_id="n1")
    assert result.succeeded == []
    assert result.failed == []
    assert result.skipped == []


# ---------------------------------------------------------------------------
# build_install_plan – validation errors
# ---------------------------------------------------------------------------


def test_build_plan_rejects_empty_node_id() -> None:
    with pytest.raises(ValueError, match="node_id"):
        build_install_plan("", "h1")


def test_build_plan_rejects_whitespace_node_id() -> None:
    with pytest.raises(ValueError, match="node_id"):
        build_install_plan("   ", "h1")


def test_build_plan_rejects_empty_host() -> None:
    with pytest.raises(ValueError, match="host"):
        build_install_plan("n1", "")


def test_build_plan_rejects_whitespace_host() -> None:
    with pytest.raises(ValueError, match="host"):
        build_install_plan("n1", "   ")


def test_build_plan_rejects_unknown_phase() -> None:
    with pytest.raises(ValueError, match="unknown phase"):
        build_install_plan("n1", "h1", phases=["preflight", "bogus"])


def test_build_plan_rejects_duplicate_phase() -> None:
    with pytest.raises(ValueError, match="duplicate phase"):
        build_install_plan("n1", "h1", phases=["install", "install"])


def test_build_plan_rejects_empty_phase_override() -> None:
    with pytest.raises(ValueError, match="at least one phase"):
        build_install_plan("n1", "h1", phases=[])


def test_build_plan_accepts_custom_phase_subset() -> None:
    plan = build_install_plan("n1", "h1", phases=["preflight", "activate"])
    assert [p.phase for p in plan.phases] == ["preflight", "activate"]


# ---------------------------------------------------------------------------
# execute_install_plan
# ---------------------------------------------------------------------------


def test_execute_simulate_marks_all_succeeded_without_run_fn() -> None:
    plan = build_install_plan("n1", "h1")

    def boom(_step: InstallPhase) -> bool:  # pragma: no cover - must not run
        raise AssertionError("run_fn must not be called in simulate mode")

    result = execute_install_plan(plan, run_fn=boom, simulate=True)
    assert result.ok
    assert result.succeeded == list(INSTALL_PHASES)
    assert result.failed == []
    assert result.skipped == []
    assert all(p.status == "succeeded" for p in plan.phases)


def test_execute_full_success_path() -> None:
    plan = build_install_plan("n1", "h1")
    result = execute_install_plan(plan, run_fn=_always_ok)
    assert result.ok
    assert result.succeeded == list(INSTALL_PHASES)


def test_execute_first_failure_halts_and_skips_remaining() -> None:
    plan = build_install_plan("n1", "h1")

    def run_fn(step: InstallPhase) -> bool:
        return step.phase != "install"

    result = execute_install_plan(plan, run_fn=run_fn)
    assert not result.ok
    assert result.succeeded == ["preflight", "provision"]
    assert result.failed == ["install"]
    assert result.skipped == ["configure", "verify", "activate"]


def test_execute_marks_step_statuses_on_halt() -> None:
    plan = build_install_plan("n1", "h1", phases=["preflight", "install", "verify"])

    def run_fn(step: InstallPhase) -> bool:
        return step.phase == "preflight"

    execute_install_plan(plan, run_fn=run_fn)
    assert plan.phase_for_name("preflight").status == "succeeded"
    assert plan.phase_for_name("install").status == "failed"
    assert plan.phase_for_name("verify").status == "skipped"


def test_execute_result_preserves_node_and_version() -> None:
    plan = build_install_plan("node-9", "h9")
    result = execute_install_plan(plan, run_fn=_always_ok)
    assert result.node_id == "node-9"
    assert result.version == FLEET_NODE_INSTALL_SCHEMA


def test_execute_immediate_first_phase_failure_skips_all_rest() -> None:
    plan = build_install_plan("n1", "h1")
    result = execute_install_plan(plan, run_fn=_always_fail)
    assert result.failed == ["preflight"]
    assert result.skipped == list(INSTALL_PHASES[1:])
    assert result.succeeded == []


# ---------------------------------------------------------------------------
# Module contract guard
# ---------------------------------------------------------------------------


def test_module_exposes_required_public_symbols() -> None:
    import mac.fleet_node_install as module

    required = (
        "FLEET_NODE_INSTALL_SCHEMA",
        "INSTALL_PHASES",
        "PHASE_STATUSES",
        "InstallPhase",
        "InstallPlan",
        "InstallResult",
        "build_install_plan",
        "execute_install_plan",
    )
    missing = [name for name in required if not hasattr(module, name)]
    assert not missing, f"missing public symbols: {missing}"
    assert callable(build_install_plan)
    assert callable(execute_install_plan)
    assert isinstance(InstallPhase, type)
    assert isinstance(InstallPlan, type)
    assert isinstance(InstallResult, type)
