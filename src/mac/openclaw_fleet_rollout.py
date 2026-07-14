"""Staged edge-node fleet rollout plan for OpenClaw.

Provides a data class for a rollout plan step, a function to build a staged
deploy plan from a list of edge-node targets, and a function to execute
(or simulate) a staged rollout with canary/promote logic.

Stages:
  canary   — first node, gated before wider promotion
  promote  — remaining nodes rolled out after canary health passes

Status values: planned, active, succeeded, failed, skipped, held

Target-set holds
  A *hold* freezes a set of target nodes so a rollout leaves them
  untouched.  Holds are reference-counted per node, keyed by an
  ``owner`` and ``reason``, so independent operators can hold the same
  node without clobbering one another (pre-existing hold preservation).
  :meth:`RolloutHoldLedger.apply_hold_set` places one owner's hold across
  a set of nodes atomically — either every node in the set gains that
  hold or none does — and applying the same owner/reason twice is a
  no-op (idempotent recovery).  A node stays held until every distinct
  hold on it is released.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

# Exported plan schema identifier. Mirrors the ``mac.<module>.vN``
# convention used by adjacent fleet modules (e.g. ``SETUP_SPEC_SCHEMA``
# in fleet_setup.py). Consumers pin plan compatibility against this value.
ROLLOUT_PLAN_SCHEMA = "mac.openclaw_fleet_rollout.v1"


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class RolloutPlanStep:
    """A single node's position in a staged OpenClaw fleet rollout."""

    node_id: str
    host: str
    stage: str  # "canary" | "promote"
    status: str  # "planned" | "active" | "succeeded" | "failed" | "skipped"


@dataclass
class RolloutPlan:
    """Complete staged rollout plan for an OpenClaw fleet."""

    version: str
    steps: List[RolloutPlanStep] = field(default_factory=list)

    # Derived helpers -------------------------------------------------------

    @property
    def canary_steps(self) -> List[RolloutPlanStep]:
        return [s for s in self.steps if s.stage == "canary"]

    @property
    def promote_steps(self) -> List[RolloutPlanStep]:
        return [s for s in self.steps if s.stage == "promote"]

    def step_for_node(self, node_id: str) -> Optional[RolloutPlanStep]:
        for step in self.steps:
            if step.node_id == node_id:
                return step
        return None


@dataclass
class RolloutResult:
    """Summary of a completed (or stopped) rollout execution."""

    version: str
    succeeded: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


# ---------------------------------------------------------------------------
# Target-set holds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldKey:
    """Identity of a single hold placed on one node.

    Two holds collide (are "the same hold") only when both their *owner* and
    *reason* match.  Distinct owners — or the same owner with different
    reasons — coexist so that one operator releasing its hold never lifts a
    hold another operator still needs.
    """

    owner: str
    reason: str


@dataclass
class HoldSetResult:
    """Outcome of an :meth:`RolloutHoldLedger.apply_hold_set` /
    :meth:`RolloutHoldLedger.release_hold_set` call.

    ``changed`` lists nodes whose *held/free* state actually flipped as a
    result of this call.  ``unchanged`` lists nodes the call touched but that
    were already in the requested state (a repeated apply, or a release of a
    hold this owner did not hold) — the signal that a recovery re-run was a
    no-op rather than a fresh mutation.
    """

    owner: str
    reason: str
    changed: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)

    @property
    def no_op(self) -> bool:
        """True when the call changed nothing (an idempotent replay)."""
        return not self.changed


class RolloutHoldLedger:
    """Reference-counted, per-node hold registry for a target set.

    Holds are stored per node as a set of :class:`HoldKey` values.  A node is
    "held" while it carries at least one hold.  The ledger guarantees:

    * **Atomic set application.** :meth:`apply_hold_set` validates every node
      up front; if any node id is empty the whole call raises and no node is
      mutated.
    * **Pre-existing hold preservation.** Applying or releasing one
      ``(owner, reason)`` hold never disturbs holds recorded under a different
      owner or reason.
    * **Idempotent recovery.** Re-applying a hold already present, or
      releasing a hold that is absent, leaves state untouched and is reported
      via :attr:`HoldSetResult.unchanged` / :attr:`HoldSetResult.no_op`, so an
      interrupted operation can safely be replayed to convergence.
    """

    def __init__(self) -> None:
        self._holds: Dict[str, set] = {}

    # Introspection --------------------------------------------------------

    def is_held(self, node_id: str) -> bool:
        """Return True when *node_id* carries at least one hold."""
        return bool(self._holds.get(node_id))

    def holds_on(self, node_id: str) -> List[HoldKey]:
        """Return the holds currently on *node_id* (sorted, copy-safe)."""
        return sorted(self._holds.get(node_id, set()), key=lambda k: (k.owner, k.reason))

    def held_nodes(self) -> List[str]:
        """Return every currently-held node id, sorted."""
        return sorted(node for node, keys in self._holds.items() if keys)

    # Mutation -------------------------------------------------------------

    def apply_hold_set(
        self,
        node_ids: List[str],
        *,
        owner: str,
        reason: str,
    ) -> HoldSetResult:
        """Atomically place an ``(owner, reason)`` hold across *node_ids*.

        Either every node in the set gains the hold or — if validation fails —
        none does.  Nodes that already carry this exact hold are left as-is and
        reported in :attr:`HoldSetResult.unchanged`; a call that adds no new
        hold is a no-op (idempotent recovery replay).

        Raises:
            ValueError: If *owner* or *reason* is empty, or any node id is
                empty.  Raised before any mutation, preserving atomicity.
        """
        owner = str(owner or "").strip()
        reason = str(reason or "").strip()
        if not owner:
            raise ValueError("hold owner is required")
        if not reason:
            raise ValueError("hold reason is required")

        normalized: List[str] = []
        for index, raw in enumerate(node_ids):
            node_id = str(raw or "").strip()
            if not node_id:
                raise ValueError("hold target at index %d has an empty node_id" % index)
            normalized.append(node_id)

        key = HoldKey(owner=owner, reason=reason)
        result = HoldSetResult(owner=owner, reason=reason)
        for node_id in normalized:
            keys = self._holds.setdefault(node_id, set())
            if key in keys:
                result.unchanged.append(node_id)
            else:
                keys.add(key)
                result.changed.append(node_id)
        return result

    def release_hold_set(
        self,
        node_ids: List[str],
        *,
        owner: str,
        reason: str,
    ) -> HoldSetResult:
        """Atomically remove one ``(owner, reason)`` hold from *node_ids*.

        Only the matching hold is removed; holds recorded by other owners or
        under other reasons are preserved, so a node can remain held after this
        call.  Releasing a hold that is not present is a no-op and reported via
        :attr:`HoldSetResult.unchanged`, making recovery replays safe.

        Raises:
            ValueError: If *owner* or *reason* is empty, or any node id is
                empty.  Raised before any mutation, preserving atomicity.
        """
        owner = str(owner or "").strip()
        reason = str(reason or "").strip()
        if not owner:
            raise ValueError("hold owner is required")
        if not reason:
            raise ValueError("hold reason is required")

        normalized: List[str] = []
        for index, raw in enumerate(node_ids):
            node_id = str(raw or "").strip()
            if not node_id:
                raise ValueError("hold target at index %d has an empty node_id" % index)
            normalized.append(node_id)

        key = HoldKey(owner=owner, reason=reason)
        result = HoldSetResult(owner=owner, reason=reason)
        for node_id in normalized:
            keys = self._holds.get(node_id)
            if keys and key in keys:
                keys.discard(key)
                if not keys:
                    del self._holds[node_id]
                result.changed.append(node_id)
            else:
                result.unchanged.append(node_id)
        return result


# ---------------------------------------------------------------------------
# Plan builder
# ---------------------------------------------------------------------------


def build_staged_rollout_plan(
    version: str,
    targets: List[Dict[str, str]],
    *,
    canary_count: int = 1,
) -> RolloutPlan:
    """Build a staged deploy plan from a list of edge-node targets.

    Each entry in *targets* must have at minimum ``node_id`` and ``host``
    keys.  The first *canary_count* nodes become the "canary" stage; the
    remainder become the "promote" stage.

    Args:
        version: Artifact version being rolled out.
        targets: Ordered list of ``{"node_id": ..., "host": ...}`` dicts.
        canary_count: Number of leading nodes to treat as canary.  Must be
            >= 1 and <= len(targets).  Defaults to 1.

    Returns:
        A :class:`RolloutPlan` with all steps set to ``"planned"``.

    Raises:
        ValueError: If *targets* is empty, *canary_count* is out of range,
            or a target entry is missing required keys.
    """
    if not version or not version.strip():
        raise ValueError("rollout version is required")
    if not targets:
        raise ValueError("at least one target node is required")
    canary_count = int(canary_count)
    if canary_count < 1:
        raise ValueError("canary_count must be at least 1")
    if canary_count > len(targets):
        raise ValueError(
            "canary_count (%d) exceeds number of targets (%d)" % (canary_count, len(targets))
        )

    steps: List[RolloutPlanStep] = []
    for index, target in enumerate(targets):
        node_id = str(target.get("node_id") or "").strip()
        host = str(target.get("host") or "").strip()
        if not node_id:
            raise ValueError("target at index %d is missing 'node_id'" % index)
        if not host:
            raise ValueError("target at index %d is missing 'host'" % index)
        stage = "canary" if index < canary_count else "promote"
        steps.append(RolloutPlanStep(node_id=node_id, host=host, stage=stage, status="planned"))

    return RolloutPlan(version=version.strip(), steps=steps)


# ---------------------------------------------------------------------------
# Rollout executor / simulator
# ---------------------------------------------------------------------------


def execute_staged_rollout(
    plan: RolloutPlan,
    *,
    deploy_fn: Callable[[RolloutPlanStep], bool],
    health_fn: Optional[Callable[[RolloutPlanStep], bool]] = None,
    simulate: bool = False,
    hold_ledger: Optional["RolloutHoldLedger"] = None,
) -> RolloutResult:
    """Execute (or simulate) a staged rollout following canary/promote logic.

    Canary phase:
      Each canary step is deployed in order.  After every successful canary
      deployment *health_fn* is called (when provided); a failing health check
      marks the step as ``"failed"`` and halts the rollout — all remaining
      steps are marked ``"skipped"``.

    Promote phase:
      Entered only when all canary steps succeed.  Each promote step is
      deployed in sequence; a deploy failure stops further promotion and marks
      remaining steps ``"skipped"``.

    Args:
        plan: The :class:`RolloutPlan` returned by
            :func:`build_staged_rollout_plan`.
        deploy_fn: Callable that accepts a :class:`RolloutPlanStep` and
            returns ``True`` on success.  When *simulate* is ``True`` this
            function is never called.
        health_fn: Optional callable that accepts a :class:`RolloutPlanStep`
            and returns ``True`` when the node is healthy.  Only invoked after
            canary steps.  When *simulate* is ``True`` this is never called.
        simulate: When ``True`` all held-free steps are marked
            ``"succeeded"`` without calling *deploy_fn* or *health_fn*.
        hold_ledger: Optional :class:`RolloutHoldLedger`.  Any step whose node
            is held is left untouched (never deployed or simulated), marked
            ``"held"``, and reported in :attr:`RolloutResult.held`; a held node
            never halts the rollout or blocks the promote phase.

    Returns:
        A :class:`RolloutResult` summarising which nodes succeeded, failed,
        or were skipped.
    """
    result = RolloutResult(version=plan.version)
    halted = False

    for step in plan.steps:
        if hold_ledger is not None and hold_ledger.is_held(step.node_id):
            step.status = "held"
            result.held.append(step.node_id)
            continue

        if halted:
            step.status = "skipped"
            result.skipped.append(step.node_id)
            continue

        step.status = "active"

        if simulate:
            step.status = "succeeded"
            result.succeeded.append(step.node_id)
            continue

        deploy_ok = deploy_fn(step)
        if not deploy_ok:
            step.status = "failed"
            result.failed.append(step.node_id)
            halted = True
            continue

        if step.stage == "canary" and health_fn is not None:
            healthy = health_fn(step)
            if not healthy:
                step.status = "failed"
                result.failed.append(step.node_id)
                halted = True
                continue

        step.status = "succeeded"
        result.succeeded.append(step.node_id)

    return result
