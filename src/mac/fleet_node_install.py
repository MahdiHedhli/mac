"""Fleet-node installation phase library.

A fleet node is brought online by walking an ordered set of install phases
(preflight → provision → install → configure → verify → activate).  Humans can
step through these interactively, but LLM agents and orchestration tooling need
a stable, inspectable plan they can build, hand off, and execute (or simulate)
without carrying state across a long prompt sequence.  This module mirrors the
``dataclass + plan builder + executor`` pattern of the adjacent
``openclaw_fleet_rollout`` module.

Phases (ordered):
  preflight  — validate reachability / prerequisites before any change
  provision  — allocate and prepare the host
  install    — install the node software
  configure  — apply node configuration
  verify     — confirm the installed node is healthy
  activate   — bring the node into the active fleet

Status values: planned, active, succeeded, failed, skipped
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

# Exported plan schema identifier. Mirrors the ``mac.<module>.vN`` convention
# used by adjacent fleet modules (``SETUP_SPEC_SCHEMA`` in fleet_setup.py,
# ``ROLLOUT_PLAN_SCHEMA`` in openclaw_fleet_rollout.py). Consumers pin plan
# compatibility against this value.
FLEET_NODE_INSTALL_SCHEMA = "mac.fleet_node_install.v1"

# Canonical ordered install phases. The tuple order defines execution order.
INSTALL_PHASES: Tuple[str, ...] = (
    "preflight",
    "provision",
    "install",
    "configure",
    "verify",
    "activate",
)

# Well-defined status values a phase step may take.
PHASE_STATUSES: Tuple[str, ...] = (
    "planned",
    "active",
    "succeeded",
    "failed",
    "skipped",
)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class InstallPhase:
    """A single phase within a fleet-node install plan."""

    phase: str  # one of INSTALL_PHASES
    status: str  # one of PHASE_STATUSES
    detail: Optional[str] = None


@dataclass
class InstallPlan:
    """Ordered install plan for a single fleet node."""

    version: str
    node_id: str
    host: str
    phases: List[InstallPhase] = field(default_factory=list)

    # Derived helpers -------------------------------------------------------

    def phase_for_name(self, name: str) -> Optional[InstallPhase]:
        """Return the :class:`InstallPhase` named *name*, or ``None``."""
        for step in self.phases:
            if step.phase == name:
                return step
        return None

    @property
    def pending(self) -> List[InstallPhase]:
        """Phases not yet resolved (still ``planned`` or ``active``)."""
        return [s for s in self.phases if s.status in ("planned", "active")]

    @property
    def succeeded(self) -> List[InstallPhase]:
        """Phases that completed successfully."""
        return [s for s in self.phases if s.status == "succeeded"]

    @property
    def failed(self) -> List[InstallPhase]:
        """Phases that failed."""
        return [s for s in self.phases if s.status == "failed"]

    @property
    def skipped(self) -> List[InstallPhase]:
        """Phases skipped after an earlier failure halted execution."""
        return [s for s in self.phases if s.status == "skipped"]


@dataclass
class InstallResult:
    """Summary of a completed (or halted) install execution."""

    version: str
    node_id: str
    succeeded: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


# ---------------------------------------------------------------------------
# Plan builder
# ---------------------------------------------------------------------------


def build_install_plan(
    node_id: str,
    host: str,
    *,
    phases: Optional[List[str]] = None,
) -> InstallPlan:
    """Build a fleet-node install plan with every phase set to ``"planned"``.

    Args:
        node_id: Identifier of the node being installed. Must be non-empty.
        host: Target host for the node. Must be non-empty.
        phases: Optional ordered subset/override of phase names. Each entry
            must be a known phase from :data:`INSTALL_PHASES` and must not
            repeat. Defaults to the full :data:`INSTALL_PHASES` order.

    Returns:
        An :class:`InstallPlan` whose phase steps are all ``"planned"``.

    Raises:
        ValueError: If *node_id* or *host* is empty/blank, or *phases* contains
            an unknown or duplicate phase name.
    """
    node_id = str(node_id or "").strip()
    host = str(host or "").strip()
    if not node_id:
        raise ValueError("node_id is required")
    if not host:
        raise ValueError("host is required")

    if phases is None:
        selected: Tuple[str, ...] = INSTALL_PHASES
    else:
        selected = tuple(phases)
        if not selected:
            raise ValueError("at least one phase is required")
        seen: set[str] = set()
        for name in selected:
            if name not in INSTALL_PHASES:
                raise ValueError("unknown phase: %s" % name)
            if name in seen:
                raise ValueError("duplicate phase: %s" % name)
            seen.add(name)

    steps = [InstallPhase(phase=name, status="planned") for name in selected]
    return InstallPlan(
        version=FLEET_NODE_INSTALL_SCHEMA,
        node_id=node_id,
        host=host,
        phases=steps,
    )


# ---------------------------------------------------------------------------
# Install executor / simulator
# ---------------------------------------------------------------------------


def execute_install_plan(
    plan: InstallPlan,
    *,
    run_fn: Callable[[InstallPhase], bool],
    simulate: bool = False,
) -> InstallResult:
    """Execute (or simulate) an install plan phase by phase, in order.

    Each phase is marked ``"active"`` then resolved to ``"succeeded"`` or
    ``"failed"`` based on *run_fn*. The first failure halts execution and every
    remaining phase is marked ``"skipped"``.

    Args:
        plan: The :class:`InstallPlan` returned by :func:`build_install_plan`.
        run_fn: Callable that accepts an :class:`InstallPhase` and returns
            ``True`` on success. When *simulate* is ``True`` this is never
            called.
        simulate: When ``True`` every phase is marked ``"succeeded"`` without
            invoking *run_fn*.

    Returns:
        An :class:`InstallResult` summarising which phases succeeded, failed,
        or were skipped.
    """
    result = InstallResult(version=plan.version, node_id=plan.node_id)
    halted = False

    for step in plan.phases:
        if halted:
            step.status = "skipped"
            result.skipped.append(step.phase)
            continue

        step.status = "active"

        if simulate:
            step.status = "succeeded"
            result.succeeded.append(step.phase)
            continue

        if run_fn(step):
            step.status = "succeeded"
            result.succeeded.append(step.phase)
        else:
            step.status = "failed"
            result.failed.append(step.phase)
            halted = True

    return result
