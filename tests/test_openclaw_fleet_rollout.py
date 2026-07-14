"""Tests for src/mac/openclaw_fleet_rollout.py.

Covers:
- RolloutPlanStep, RolloutPlan, RolloutResult data-class helpers
- build_staged_rollout_plan(): empty version, empty targets,
  canary_count < 1, canary_count > len(targets), missing node_id,
  missing host, valid single-node, valid multi-node canary/promote
  stage assignment, canary_count > 1
- execute_staged_rollout(): simulate mode (all succeed, no deploy_fn),
  deploy failure halts and marks remaining skipped, canary health-check
  failure halts and skips remaining, health_fn only called for canary
  steps (not promote), full success path with and without health_fn
- staged deploy plan contract: N nodes partition into correctly-sized
  stage batches, the plan carries the expected schema identifier, an empty
  node list returns an empty/zero-stage plan without error, and the
  health-check gate / rollback-policy fields exist with sensible defaults
"""

from __future__ import annotations

import pytest

from mac.openclaw_fleet_rollout import (
    ROLLOUT_PLAN_SCHEMA,
    RolloutPlan,
    RolloutPlanStep,
    RolloutResult,
    build_staged_rollout_plan,
    execute_staged_rollout,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _targets(*node_ids: str) -> list[dict[str, str]]:
    """Build a list of target dicts from a sequence of node IDs."""
    return [{"node_id": nid, "host": f"{nid}.example.com"} for nid in node_ids]


def _always_ok(_step: RolloutPlanStep) -> bool:
    return True


def _always_fail(_step: RolloutPlanStep) -> bool:
    return False


# ---------------------------------------------------------------------------
# RolloutPlanStep data-class
# ---------------------------------------------------------------------------


def test_rollout_plan_step_fields() -> None:
    step = RolloutPlanStep(node_id="n1", host="h1", stage="canary", status="planned")
    assert step.node_id == "n1"
    assert step.host == "h1"
    assert step.stage == "canary"
    assert step.status == "planned"


# ---------------------------------------------------------------------------
# RolloutPlan helpers
# ---------------------------------------------------------------------------


def test_rollout_plan_canary_steps_filters_correctly() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b", "c"), canary_count=1)
    assert len(plan.canary_steps) == 1
    assert plan.canary_steps[0].node_id == "a"


def test_rollout_plan_promote_steps_filters_correctly() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b", "c"), canary_count=1)
    assert len(plan.promote_steps) == 2
    assert {s.node_id for s in plan.promote_steps} == {"b", "c"}


def test_rollout_plan_step_for_node_returns_correct_step() -> None:
    plan = build_staged_rollout_plan("v1", _targets("x", "y"), canary_count=1)
    step = plan.step_for_node("y")
    assert step is not None
    assert step.node_id == "y"
    assert step.stage == "promote"


def test_rollout_plan_step_for_node_returns_none_for_missing() -> None:
    plan = build_staged_rollout_plan("v1", _targets("x"), canary_count=1)
    assert plan.step_for_node("nonexistent") is None


def test_rollout_plan_version_is_stored() -> None:
    plan = build_staged_rollout_plan("  2.0.1  ", _targets("n1"), canary_count=1)
    assert plan.version == "2.0.1"


# ---------------------------------------------------------------------------
# RolloutResult helpers
# ---------------------------------------------------------------------------


def test_rollout_result_ok_true_when_no_failures() -> None:
    result = RolloutResult(version="v1", succeeded=["n1", "n2"])
    assert result.ok is True


def test_rollout_result_ok_false_when_failures_present() -> None:
    result = RolloutResult(version="v1", failed=["n1"])
    assert result.ok is False


def test_rollout_result_default_lists_are_empty() -> None:
    result = RolloutResult(version="v1")
    assert result.succeeded == []
    assert result.failed == []
    assert result.skipped == []


# ---------------------------------------------------------------------------
# build_staged_rollout_plan – validation errors
# ---------------------------------------------------------------------------


def test_build_plan_rejects_empty_version() -> None:
    with pytest.raises(ValueError, match="version"):
        build_staged_rollout_plan("", _targets("n1"))


def test_build_plan_rejects_whitespace_only_version() -> None:
    with pytest.raises(ValueError, match="version"):
        build_staged_rollout_plan("   ", _targets("n1"))


def test_build_plan_empty_targets_returns_zero_stage_plan() -> None:
    """An empty node list yields an empty, zero-stage plan without error."""
    plan = build_staged_rollout_plan("v1", [])
    assert isinstance(plan, RolloutPlan)
    assert plan.steps == []
    assert plan.is_empty is True
    assert plan.stage_count == 0
    assert plan.canary_steps == []
    assert plan.promote_steps == []
    assert plan.version == "v1"


def test_build_plan_rejects_canary_count_below_one() -> None:
    with pytest.raises(ValueError, match="canary_count"):
        build_staged_rollout_plan("v1", _targets("n1"), canary_count=0)


def test_build_plan_rejects_canary_count_exceeds_targets() -> None:
    with pytest.raises(ValueError, match="canary_count"):
        build_staged_rollout_plan("v1", _targets("n1"), canary_count=2)


def test_build_plan_rejects_missing_node_id() -> None:
    targets = [{"node_id": "", "host": "h.example.com"}]
    with pytest.raises(ValueError, match="node_id"):
        build_staged_rollout_plan("v1", targets)


def test_build_plan_rejects_none_node_id() -> None:
    targets = [{"host": "h.example.com"}]
    with pytest.raises(ValueError, match="node_id"):
        build_staged_rollout_plan("v1", targets)


def test_build_plan_rejects_missing_host() -> None:
    targets = [{"node_id": "n1", "host": ""}]
    with pytest.raises(ValueError, match="host"):
        build_staged_rollout_plan("v1", targets)


def test_build_plan_rejects_none_host() -> None:
    targets = [{"node_id": "n1"}]
    with pytest.raises(ValueError, match="host"):
        build_staged_rollout_plan("v1", targets)


# ---------------------------------------------------------------------------
# build_staged_rollout_plan – stage assignment
# ---------------------------------------------------------------------------


def test_build_plan_single_node_is_canary() -> None:
    plan = build_staged_rollout_plan("v1", _targets("only"))
    assert len(plan.steps) == 1
    assert plan.steps[0].stage == "canary"
    assert plan.steps[0].status == "planned"


def test_build_plan_two_nodes_default_canary_count() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"))
    assert plan.steps[0].stage == "canary"
    assert plan.steps[1].stage == "promote"


def test_build_plan_canary_count_two() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b", "c", "d"), canary_count=2)
    assert plan.steps[0].stage == "canary"
    assert plan.steps[1].stage == "canary"
    assert plan.steps[2].stage == "promote"
    assert plan.steps[3].stage == "promote"


def test_build_plan_all_nodes_canary_when_canary_count_equals_len() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b"), canary_count=2)
    assert all(s.stage == "canary" for s in plan.steps)
    assert plan.promote_steps == []


def test_build_plan_preserves_node_id_and_host() -> None:
    targets = [{"node_id": "edge-01", "host": "10.0.0.1"}]
    plan = build_staged_rollout_plan("v2", targets)
    assert plan.steps[0].node_id == "edge-01"
    assert plan.steps[0].host == "10.0.0.1"


def test_build_plan_all_steps_start_as_planned() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b", "c"), canary_count=2)
    assert all(s.status == "planned" for s in plan.steps)


def test_build_plan_strips_version_whitespace() -> None:
    plan = build_staged_rollout_plan("  v3.1  ", _targets("n1"))
    assert plan.version == "v3.1"


# ---------------------------------------------------------------------------
# execute_staged_rollout – simulate mode
# ---------------------------------------------------------------------------


def test_execute_simulate_all_succeed_without_deploy_fn() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b", "c"), canary_count=1)
    called: list[str] = []

    def deploy_fn(step: RolloutPlanStep) -> bool:
        called.append(step.node_id)
        return True

    result = execute_staged_rollout(plan, deploy_fn=deploy_fn, simulate=True)
    assert result.ok
    assert set(result.succeeded) == {"a", "b", "c"}
    assert result.failed == []
    assert result.skipped == []
    assert called == [], "deploy_fn must not be called in simulate mode"


def test_execute_simulate_health_fn_not_called() -> None:
    plan = build_staged_rollout_plan("v1", _targets("a", "b"), canary_count=1)
    health_called: list[str] = []

    def health_fn(step: RolloutPlanStep) -> bool:
        health_called.append(step.node_id)
        return True

    result = execute_staged_rollout(
        plan, deploy_fn=_always_ok, health_fn=health_fn, simulate=True
    )
    assert result.ok
    assert health_called == [], "health_fn must not be called in simulate mode"


def test_execute_simulate_step_status_set_to_succeeded() -> None:
    plan = build_staged_rollout_plan("v1", _targets("n1", "n2"), canary_count=1)
    execute_staged_rollout(plan, deploy_fn=_always_ok, simulate=True)
    assert all(s.status == "succeeded" for s in plan.steps)


def test_execute_simulate_version_propagated() -> None:
    plan = build_staged_rollout_plan("3.7.1", _targets("n1"))
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, simulate=True)
    assert result.version == "3.7.1"


# ---------------------------------------------------------------------------
# execute_staged_rollout – deploy failure halts and skips
# ---------------------------------------------------------------------------


def test_execute_canary_deploy_failure_halts_and_skips_rest() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_fail)
    assert "c1" in result.failed
    assert set(result.skipped) == {"p1", "p2"}
    assert result.succeeded == []
    assert not result.ok


def test_execute_promote_deploy_failure_halts_remaining_promote_steps() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    fail_nodes = {"p1"}

    def deploy_fn(step: RolloutPlanStep) -> bool:
        return step.node_id not in fail_nodes

    result = execute_staged_rollout(plan, deploy_fn=deploy_fn)
    assert "c1" in result.succeeded
    assert "p1" in result.failed
    assert "p2" in result.skipped
    assert not result.ok


def test_execute_deploy_failure_sets_step_status_failed() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    execute_staged_rollout(plan, deploy_fn=_always_fail)
    assert plan.steps[0].status == "failed"


def test_execute_skipped_steps_have_status_skipped() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    execute_staged_rollout(plan, deploy_fn=_always_fail)
    assert plan.steps[1].status == "skipped"
    assert plan.steps[2].status == "skipped"


# ---------------------------------------------------------------------------
# execute_staged_rollout – canary health-check failure
# ---------------------------------------------------------------------------


def test_execute_canary_health_failure_halts_and_skips_promote() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    result = execute_staged_rollout(
        plan, deploy_fn=_always_ok, health_fn=_always_fail
    )
    assert "c1" in result.failed
    assert set(result.skipped) == {"p1", "p2"}
    assert result.succeeded == []
    assert not result.ok


def test_execute_canary_health_failure_step_status_is_failed() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_fail)
    assert plan.steps[0].status == "failed"


def test_execute_canary_health_failure_with_multiple_canaries_halts_early() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "c2", "p1"), canary_count=2)
    call_count = [0]

    def health_fn(step: RolloutPlanStep) -> bool:
        call_count[0] += 1
        return False  # fail first canary

    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=health_fn)
    assert "c1" in result.failed
    assert call_count[0] == 1, "health_fn should be called once then halt"
    assert set(result.skipped) == {"c2", "p1"}


# ---------------------------------------------------------------------------
# execute_staged_rollout – health_fn only called for canary steps
# ---------------------------------------------------------------------------


def test_execute_health_fn_not_called_for_promote_steps() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    health_calls: list[str] = []

    def health_fn(step: RolloutPlanStep) -> bool:
        health_calls.append(step.node_id)
        return True

    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=health_fn)
    assert result.ok
    assert health_calls == ["c1"], "health_fn must only be called for canary steps"


def test_execute_health_fn_called_for_each_canary_step() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "c2", "p1"), canary_count=2)
    health_calls: list[str] = []

    def health_fn(step: RolloutPlanStep) -> bool:
        health_calls.append(step.node_id)
        return True

    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=health_fn)
    assert result.ok
    assert health_calls == ["c1", "c2"]


# ---------------------------------------------------------------------------
# execute_staged_rollout – full success path
# ---------------------------------------------------------------------------


def test_execute_full_success_all_nodes_succeed() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2", "p3"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_ok)
    assert result.ok
    assert set(result.succeeded) == {"c1", "p1", "p2", "p3"}
    assert result.failed == []
    assert result.skipped == []


def test_execute_full_success_without_health_fn() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.ok
    assert set(result.succeeded) == {"c1", "p1"}


def test_execute_full_success_step_statuses_all_succeeded() -> None:
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_ok)
    assert all(s.status == "succeeded" for s in plan.steps)


def test_execute_full_success_result_version_matches_plan() -> None:
    plan = build_staged_rollout_plan("edge-2026.7", _targets("c1"))
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.version == "edge-2026.7"


# ---------------------------------------------------------------------------
# execute_staged_rollout – canary-only plan
# ---------------------------------------------------------------------------


def test_execute_canary_only_plan_all_succeed() -> None:
    """A plan where canary_count == len(targets) has no promote steps."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "c2"), canary_count=2)
    assert plan.promote_steps == []
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_ok)
    assert result.ok
    assert set(result.succeeded) == {"c1", "c2"}
    assert result.skipped == []
    assert result.failed == []


def test_execute_canary_only_plan_simulate() -> None:
    """Simulate mode works correctly for canary-only plans."""
    plan = build_staged_rollout_plan("v2", _targets("c1"), canary_count=1)
    assert plan.promote_steps == []
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, simulate=True)
    assert result.ok
    assert result.succeeded == ["c1"]


def test_execute_canary_only_plan_health_failure() -> None:
    """Health check failure in canary-only plan skips no promote but marks failed."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "c2"), canary_count=2)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_fail)
    assert "c1" in result.failed
    assert "c2" in result.skipped
    assert not result.ok


# ---------------------------------------------------------------------------
# execute_staged_rollout – mixed success/failure ordering
# ---------------------------------------------------------------------------


def test_execute_mixed_success_first_promote_fails_second_skipped() -> None:
    """Among promote steps, failure at first skips subsequent ones."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2", "p3"), canary_count=1)
    fail_nodes = {"p1"}

    def deploy_fn(step: RolloutPlanStep) -> bool:
        return step.node_id not in fail_nodes

    result = execute_staged_rollout(plan, deploy_fn=deploy_fn)
    assert "c1" in result.succeeded
    assert "p1" in result.failed
    assert set(result.skipped) == {"p2", "p3"}
    assert not result.ok


def test_execute_mixed_success_canary_succeeds_first_promote_fails() -> None:
    """Canary succeeds but first promote node fails; remaining promote skipped."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    fail_nodes = {"p1"}

    def deploy_fn(step: RolloutPlanStep) -> bool:
        return step.node_id not in fail_nodes

    result = execute_staged_rollout(plan, deploy_fn=deploy_fn, health_fn=_always_ok)
    assert result.succeeded == ["c1"]
    assert result.failed == ["p1"]
    assert result.skipped == ["p2"]
    assert not result.ok


# ---------------------------------------------------------------------------
# RolloutResult – accumulation
# ---------------------------------------------------------------------------


def test_rollout_result_accumulation_succeeded_list_ordered() -> None:
    """Succeeded nodes are accumulated in rollout execution order."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.succeeded == ["c1", "p1", "p2"]


def test_rollout_result_accumulation_failed_and_skipped() -> None:
    """Failed node is recorded first, then skipped nodes accumulate in order."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1", "p2", "p3"), canary_count=1)
    fail_nodes = {"p1"}

    def deploy_fn(step: RolloutPlanStep) -> bool:
        return step.node_id not in fail_nodes

    result = execute_staged_rollout(plan, deploy_fn=deploy_fn)
    assert result.failed == ["p1"]
    assert result.skipped == ["p2", "p3"]


def test_rollout_result_accumulation_version_preserved_throughout() -> None:
    """Version attribute on RolloutResult matches plan version after execution."""
    plan = build_staged_rollout_plan("fleet-v9.0", _targets("c1", "p1", "p2"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.version == "fleet-v9.0"


def test_rollout_result_accumulation_empty_failed_means_ok() -> None:
    """RolloutResult.ok reflects the emptiness of the failed list post-execution."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.failed == []
    assert result.ok is True


# ---------------------------------------------------------------------------
# Module contract (audit regression guard)
# ---------------------------------------------------------------------------


def test_module_exposes_required_public_symbols() -> None:
    """The deliverable must expose the five symbols its consumers depend on.

    Guards the openclaw_fleet_rollout module contract that parent rollout
    tooling relies on: the two builder/executor callables and the three
    data-class types. A missing or renamed symbol should fail here.
    """
    import mac.openclaw_fleet_rollout as module

    required = (
        "RolloutPlan",
        "RolloutPlanStep",
        "RolloutResult",
        "build_staged_rollout_plan",
        "execute_staged_rollout",
    )
    missing = [name for name in required if not hasattr(module, name)]
    assert not missing, f"missing public symbols: {missing}"

    assert callable(build_staged_rollout_plan)
    assert callable(execute_staged_rollout)
    assert isinstance(RolloutPlan, type)
    assert isinstance(RolloutPlanStep, type)
    assert isinstance(RolloutResult, type)


# ---------------------------------------------------------------------------
# Task-required coverage: staged deploy plan contract
#
# The four checks below map directly to the deliverable's acceptance
# criteria for the staged deploy plan:
#   (1) N nodes partition into correctly-sized stage batches
#   (2) the returned plan carries the expected schema identifier
#   (3) an empty node list returns an empty / zero-stage plan without error
#   (4) health-check gate and rollback-policy fields exist with sane defaults
# ---------------------------------------------------------------------------


# (1) Stage-batch partitioning ----------------------------------------------


@pytest.mark.parametrize(
    ("total", "canary_count", "expected_canary", "expected_promote"),
    [
        (1, 1, 1, 0),
        (2, 1, 1, 1),
        (5, 1, 1, 4),
        (5, 2, 2, 3),
        (5, 5, 5, 0),
        (10, 3, 3, 7),
    ],
)
def test_plan_partitions_nodes_into_correctly_sized_stage_batches(
    total: int, canary_count: int, expected_canary: int, expected_promote: int
) -> None:
    """N nodes split into canary/promote batches of the expected sizes."""
    node_ids = [f"n{i}" for i in range(total)]
    plan = build_staged_rollout_plan("v1", _targets(*node_ids), canary_count=canary_count)

    assert len(plan.steps) == total
    assert len(plan.canary_steps) == expected_canary
    assert len(plan.promote_steps) == expected_promote
    # Every node lands in exactly one batch and none are lost or duplicated.
    assert len(plan.canary_steps) + len(plan.promote_steps) == total
    batched_ids = [s.node_id for s in plan.canary_steps + plan.promote_steps]
    assert sorted(batched_ids) == sorted(node_ids)


def test_plan_stage_batches_preserve_input_order_within_stage() -> None:
    """Nodes keep their input order inside each stage batch."""
    plan = build_staged_rollout_plan(
        "v1", _targets("a", "b", "c", "d", "e"), canary_count=2
    )
    assert [s.node_id for s in plan.canary_steps] == ["a", "b"]
    assert [s.node_id for s in plan.promote_steps] == ["c", "d", "e"]


def test_plan_stage_count_reflects_populated_batches() -> None:
    """stage_count is 1 for canary-only plans and 2 when promote is populated."""
    canary_only = build_staged_rollout_plan("v1", _targets("a"), canary_count=1)
    assert canary_only.stage_count == 1

    two_stage = build_staged_rollout_plan("v1", _targets("a", "b"), canary_count=1)
    assert two_stage.stage_count == 2


# (2) Plan schema identifier -------------------------------------------------


def test_plan_carries_expected_schema_identifier() -> None:
    """The returned plan carries the module's schema identifier."""
    plan = build_staged_rollout_plan("v1", _targets("a", "b"))
    assert plan.schema == ROLLOUT_PLAN_SCHEMA
    assert plan.schema == "mac.openclaw_fleet_rollout.v1"


def test_empty_plan_also_carries_schema_identifier() -> None:
    """Even a zero-stage plan reports the schema identifier."""
    plan = build_staged_rollout_plan("v1", [])
    assert plan.schema == ROLLOUT_PLAN_SCHEMA


# (3) Empty node list --------------------------------------------------------


def test_empty_node_list_returns_empty_plan_without_error() -> None:
    """An empty node list produces an empty/zero-stage plan, not an exception."""
    plan = build_staged_rollout_plan("release-1", [])
    assert plan.steps == []
    assert plan.is_empty is True
    assert plan.stage_count == 0


def test_empty_plan_executes_as_a_no_op() -> None:
    """Executing an empty plan succeeds trivially with empty result buckets."""
    plan = build_staged_rollout_plan("release-1", [])
    result = execute_staged_rollout(plan, deploy_fn=_always_ok)
    assert result.ok is True
    assert result.succeeded == []
    assert result.failed == []
    assert result.skipped == []


# (4) Health-check gate and rollback-policy defaults -------------------------


def test_plan_health_check_gate_and_rollback_policy_defaults() -> None:
    """health_check_gate and rollback_policy are present with sensible defaults."""
    plan = build_staged_rollout_plan("v1", _targets("a", "b"))
    assert plan.health_check_gate is True
    assert plan.rollback_policy == "on-failure"


def test_plan_gate_and_policy_defaults_on_empty_plan() -> None:
    """The gate/policy defaults also apply to a zero-stage plan."""
    plan = build_staged_rollout_plan("v1", [])
    assert plan.health_check_gate is True
    assert plan.rollback_policy == "on-failure"


def test_plan_gate_and_policy_are_overridable() -> None:
    """Callers can override the gate/policy fields while keeping defaults sane."""
    plan = build_staged_rollout_plan(
        "v1",
        _targets("a", "b"),
        health_check_gate=False,
        rollback_policy="manual",
    )
    assert plan.health_check_gate is False
    assert plan.rollback_policy == "manual"


def test_disabled_health_gate_skips_health_fn_after_canary() -> None:
    """When the gate is disabled, health_fn is not consulted for canary steps."""
    plan = build_staged_rollout_plan(
        "v1", _targets("c1", "p1"), canary_count=1, health_check_gate=False
    )
    calls: list[str] = []

    def health_fn(step: RolloutPlanStep) -> bool:
        calls.append(step.node_id)
        return False  # would halt the rollout if the gate were active

    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=health_fn)
    assert calls == []  # gate disabled -> never called
    assert result.ok is True
    assert result.succeeded == ["c1", "p1"]


def test_enabled_health_gate_consults_health_fn_after_canary() -> None:
    """With the default gate enabled, a failing canary health check halts."""
    plan = build_staged_rollout_plan("v1", _targets("c1", "p1"), canary_count=1)
    assert plan.health_check_gate is True
    result = execute_staged_rollout(plan, deploy_fn=_always_ok, health_fn=_always_fail)
    assert "c1" in result.failed
    assert "p1" in result.skipped
    assert result.ok is False
