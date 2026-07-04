"""Artifact-aware bounded phase budgets for semantic reviews.

Problem
-------
A review is made of two distinct phases that need separate iteration/time
budgets:

  discovery   – blind pass while executor evidence is withheld; mandatory
                artifact: review-independent-findings.json (schema
                mac.independent_review_findings.v1) with either non-empty
                ``findings`` or a non-empty ``no_findings_reason``.

  adjudication – evidence-aware verdict pass; mandatory artifact:
                mac-evidence.json (schema mac.worker_evidence.v1,
                evidence_type=review_verdict) with verdict one of
                {approved, rejected}.

A single iteration/time budget shared across both phases can be exhausted
entirely by investigation, leaving no capacity for the mandatory terminal
artifact.  The result is a *protocol exhaustion* failure that must never
be surfaced as a semantic code rejection (verdict=rejected) because that
would re-trigger executor work on already-accepted changes.

Design
------
``ReviewPhaseBudget`` is the single authoritative configuration object:

  - total_turns / total_seconds  – hard cap for the entire review run.
  - finalization_reserve         – turns/seconds held back from exploration
    so forced finalization always has capacity.
  - exploration budget           – total minus reserve; exploration stops
    when this is consumed.

``ReviewPhaseTracker`` drives one phase through its lifecycle:

  1. Agent explores while ``exploration_remaining > 0``.
  2. When exploration is exhausted, ``needs_forced_finalization`` becomes
     True and the host injects a forced-finalization instruction into the
     next agent turn.
  3. If the mandatory artifact is still absent after the reserve is spent,
     ``is_exhausted`` becomes True and the caller should return the
     protocol-exhaustion exit code (``EXIT_PROTOCOL_EXHAUSTION = 65``).

``classify_review_phase_result`` inspects the workspace and classifies the
outcome:

  - ``"success"``              – mandatory artifact is present and valid.
  - ``"forced_finalization"``  – artifact present but only after forced
    finalization was triggered.
  - ``"protocol_exhaustion"``  – artifact absent after all budget consumed.

Telemetry
---------
``ReviewPhaseTelemetry`` is a plain dataclass that records all durable
phase metrics; call ``to_dict()`` to embed it in mac-evidence.json.

Exit codes
----------
``EXIT_PROTOCOL_EXHAUSTION = 65``  – reviewer_protocol_failure; never
    retry the executor (attempt_count stays 1).

Compatibility
-------------
The module has no runtime dependencies on other ``mac.*`` modules so it
can be imported by both the Python task_executor and the Bash/Python
snippets inside mac-task-executor-opencode-review.  The public API is
deliberately stable (frozen dataclass + named constructor).
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = [
    "EXIT_PROTOCOL_EXHAUSTION",
    "ReviewPhaseBudget",
    "ReviewPhaseTracker",
    "ReviewPhaseTelemetry",
    "classify_review_phase_result",
    "build_forced_finalization_instruction",
    "build_forced_adjudication_instruction",
    "build_phase_telemetry",
    "load_budget_from_env",
]

# Nonzero exit code for protocol exhaustion.
# Must never be mapped to a semantic code rejection.
EXIT_PROTOCOL_EXHAUSTION: int = 65

# Default fraction of the total budget reserved for finalization.
_DEFAULT_FINALIZATION_FRACTION: float = 0.25
# Minimum absolute finalization reserve in turns.
_MIN_FINALIZATION_TURNS: int = 2
# Maximum absolute finalization reserve in turns.
_MAX_FINALIZATION_TURNS: int = 20
# Absolute minimum total turns below which no forced-finalization is applied.
_TURNS_TOO_SMALL: int = 4


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewPhaseBudget:
    """Immutable budget configuration for one review run (all phases).

    Parameters
    ----------
    total_turns:
        Hard cap on the number of agent turns across all phases.
        None means unbounded (legacy behaviour, phase tracking is still
        recorded but forced finalization is never triggered).
    total_seconds:
        Hard cap on wall-clock time across all phases.  None means
        unbounded.
    finalization_reserve_turns:
        Turns held back from exploration so the forced-finalization
        instruction always has room.  Derived from total_turns when None.
    finalization_reserve_seconds:
        Seconds reserved for forced finalization.  Derived from
        total_seconds when None.
    phase:
        Name of the phase this budget governs (e.g. "discovery" or
        "adjudication").  Used in telemetry only.
    runtime:
        Free-form runtime/executor identity string for telemetry.
    """

    total_turns: Optional[int] = None
    total_seconds: Optional[float] = None
    finalization_reserve_turns: Optional[int] = None
    finalization_reserve_seconds: Optional[float] = None
    phase: str = "review"
    runtime: str = ""

    # Derived (post-init would mutate frozen dataclass; use a cached property pattern)

    def effective_reserve_turns(self) -> Optional[int]:
        """Return the finalization reserve in turns, deriving it if necessary."""
        if self.finalization_reserve_turns is not None:
            return self.finalization_reserve_turns
        if self.total_turns is None:
            return None
        if self.total_turns < _TURNS_TOO_SMALL:
            return None
        raw = max(
            _MIN_FINALIZATION_TURNS,
            min(
                _MAX_FINALIZATION_TURNS,
                int(self.total_turns * _DEFAULT_FINALIZATION_FRACTION + 0.5),
            ),
        )
        # Never consume more than total turns for the reserve alone.
        return min(raw, self.total_turns - 1)

    def effective_reserve_seconds(self) -> Optional[float]:
        """Return the finalization reserve in seconds, deriving it if necessary."""
        if self.finalization_reserve_seconds is not None:
            return self.finalization_reserve_seconds
        if self.total_seconds is None:
            return None
        return max(30.0, self.total_seconds * _DEFAULT_FINALIZATION_FRACTION)

    def exploration_turns(self) -> Optional[int]:
        """Turns available for exploration (total minus reserve)."""
        total = self.total_turns
        reserve = self.effective_reserve_turns()
        if total is None or reserve is None:
            return total  # unbounded, or no reserve
        return max(1, total - reserve)

    def exploration_seconds(self) -> Optional[float]:
        """Seconds available for exploration (total minus reserve)."""
        total = self.total_seconds
        reserve = self.effective_reserve_seconds()
        if total is None or reserve is None:
            return total
        return max(1.0, total - reserve)

    @classmethod
    def from_env(
        cls,
        phase: str = "review",
        runtime: str = "",
        *,
        total_turns_env: str = "MAC_TASK_MAX_ITERATIONS",
        total_seconds_env: str = "MAC_EXECUTOR_AGENT_TIMEOUT",
        reserve_turns_env: str = "MAC_REVIEW_FINALIZATION_RESERVE_TURNS",
        reserve_seconds_env: str = "MAC_REVIEW_FINALIZATION_RESERVE_SECONDS",
    ) -> "ReviewPhaseBudget":
        """Construct a budget from environment variables."""
        total_turns = _parse_positive_int(os.environ.get(total_turns_env))
        total_seconds = _parse_positive_float(os.environ.get(total_seconds_env))
        reserve_turns = _parse_positive_int(os.environ.get(reserve_turns_env))
        reserve_seconds = _parse_positive_float(os.environ.get(reserve_seconds_env))
        return cls(
            total_turns=total_turns,
            total_seconds=total_seconds,
            finalization_reserve_turns=reserve_turns,
            finalization_reserve_seconds=reserve_seconds,
            phase=phase,
            runtime=runtime,
        )


def load_budget_from_env(phase: str = "review", runtime: str = "") -> ReviewPhaseBudget:
    """Convenience wrapper around ``ReviewPhaseBudget.from_env``."""
    return ReviewPhaseBudget.from_env(phase=phase, runtime=runtime)


# ---------------------------------------------------------------------------
# Phase tracker
# ---------------------------------------------------------------------------


class ReviewPhaseTracker:
    """Thread-safe lifecycle tracker for one review phase.

    Usage::

        tracker = ReviewPhaseTracker(budget)
        tracker.start()
        for turn in range(very_large_number):
            if not tracker.consume_turn():
                break                        # hard cap hit
            run_agent_turn(...)
            if tracker.needs_forced_finalization:
                inject_finalization_prompt()
            tracker.record_artifact_check(artifact_present())
            if tracker.is_done:
                break

        telemetry = tracker.finalize()
    """

    def __init__(self, budget: ReviewPhaseBudget) -> None:
        self._budget = budget
        self._lock = threading.Lock()
        self._turns_used: int = 0
        self._started_at: Optional[float] = None
        self._finished_at: Optional[float] = None
        self._artifact_found_at_turn: Optional[int] = None
        self._forced_finalization_triggered: bool = False
        self._forced_finalization_turn: Optional[int] = None
        self._exhausted: bool = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Record the start of the phase."""
        with self._lock:
            self._started_at = time.monotonic()

    def consume_turn(self) -> bool:
        """Try to consume one agent turn.

        Returns True when the turn is allowed (under budget), False when
        the hard cap is reached.  Callers should break their loop on False.
        """
        with self._lock:
            total = self._budget.total_turns
            if total is not None and self._turns_used >= total:
                self._exhausted = True
                return False
            self._turns_used += 1
            return True

    def record_artifact_check(self, artifact_present: bool) -> None:
        """Record whether the mandatory artifact exists at end of this turn."""
        with self._lock:
            if artifact_present and self._artifact_found_at_turn is None:
                self._artifact_found_at_turn = self._turns_used

    def finalize(self) -> "ReviewPhaseTelemetry":
        """Mark the phase as done and return final telemetry.

        Safe to call multiple times; subsequent calls are no-ops (return
        the same telemetry).
        """
        with self._lock:
            if self._finished_at is None:
                self._finished_at = time.monotonic()
            return self._build_telemetry_locked()

    # ------------------------------------------------------------------
    # Decision predicates
    # ------------------------------------------------------------------

    @property
    def needs_forced_finalization(self) -> bool:
        """True when exploration budget is consumed but reserve remains.

        When True, the caller should inject the forced-finalization
        instruction into the next agent turn instead of the normal prompt.
        """
        with self._lock:
            return self._needs_forced_finalization_locked()

    def _needs_forced_finalization_locked(self) -> bool:
        exploration = self._budget.exploration_turns()
        if exploration is None:
            return False  # unbounded exploration; no forced finalization
        if self._artifact_found_at_turn is not None:
            return False  # already done
        beyond_exploration = self._turns_used >= exploration
        if beyond_exploration and not self._forced_finalization_triggered:
            self._forced_finalization_triggered = True
            self._forced_finalization_turn = self._turns_used
        return beyond_exploration and self._artifact_found_at_turn is None

    @property
    def is_exhausted(self) -> bool:
        """True when the full budget (including reserve) is consumed and
        the mandatory artifact is still absent."""
        with self._lock:
            if self._artifact_found_at_turn is not None:
                return False  # success
            total = self._budget.total_turns
            if total is None:
                return False  # unbounded
            return self._turns_used >= total

    @property
    def is_time_exhausted(self) -> bool:
        """True when the wall-clock budget is consumed."""
        with self._lock:
            total_sec = self._budget.total_seconds
            if total_sec is None or self._started_at is None:
                return False
            elapsed = time.monotonic() - self._started_at
            return elapsed >= total_sec

    @property
    def is_exploration_exhausted(self) -> bool:
        """True when exploration budget is consumed (forced finalization zone)."""
        with self._lock:
            exploration = self._budget.exploration_turns()
            if exploration is None:
                return False
            return self._turns_used >= exploration

    @property
    def is_done(self) -> bool:
        """True when no more turns should be run (either success or exhaustion)."""
        with self._lock:
            return self._artifact_found_at_turn is not None or self._is_hard_exhausted_locked()

    def _is_hard_exhausted_locked(self) -> bool:
        total = self._budget.total_turns
        if total is None:
            return False
        return self._turns_used >= total

    # ------------------------------------------------------------------
    # Time-based boundary (for use in single-invocation paths)
    # ------------------------------------------------------------------

    def exploration_deadline_reached(self) -> bool:
        """True when the exploration time budget is consumed."""
        with self._lock:
            exp_sec = self._budget.exploration_seconds()
            if exp_sec is None or self._started_at is None:
                return False
            elapsed = time.monotonic() - self._started_at
            return elapsed >= exp_sec

    def total_deadline_reached(self) -> bool:
        """True when the total time budget is consumed."""
        return self.is_time_exhausted

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _build_telemetry_locked(self) -> "ReviewPhaseTelemetry":
        elapsed = None
        if self._started_at is not None and self._finished_at is not None:
            elapsed = round(self._finished_at - self._started_at, 3)
        return ReviewPhaseTelemetry(
            phase=self._budget.phase,
            runtime=self._budget.runtime,
            configured_total_turns=self._budget.total_turns,
            configured_total_seconds=self._budget.total_seconds,
            finalization_reserve_turns=self._budget.effective_reserve_turns(),
            finalization_reserve_seconds=self._budget.effective_reserve_seconds(),
            exploration_turns=self._budget.exploration_turns(),
            consumed_turns=self._turns_used,
            elapsed_seconds=elapsed,
            forced_finalization_triggered=self._forced_finalization_triggered,
            forced_finalization_turn=self._forced_finalization_turn,
            artifact_found_at_turn=self._artifact_found_at_turn,
            exhausted=self._artifact_found_at_turn is None and self._is_hard_exhausted_locked(),
        )


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------


@dataclass
class ReviewPhaseTelemetry:
    """Durable per-phase metrics for embedding in mac-evidence.json."""

    phase: str
    runtime: str
    configured_total_turns: Optional[int]
    configured_total_seconds: Optional[float]
    finalization_reserve_turns: Optional[int]
    finalization_reserve_seconds: Optional[float]
    exploration_turns: Optional[int]
    consumed_turns: int
    elapsed_seconds: Optional[float]
    forced_finalization_triggered: bool
    forced_finalization_turn: Optional[int]
    artifact_found_at_turn: Optional[int]
    exhausted: bool

    # Additional fields injected by the caller
    artifact_valid: Optional[bool] = None
    failure_reason: Optional[str] = None
    model_route: str = ""
    source_revision: str = ""

    def outcome(self) -> str:
        """Classify the phase outcome as a short string."""
        if self.exhausted:
            return "protocol_exhaustion"
        if self.artifact_found_at_turn is None:
            return "incomplete"
        if self.forced_finalization_triggered:
            return "forced_finalization"
        return "success"

    def to_dict(self) -> Dict[str, Any]:
        """Serialise to a JSON-safe dict for embedding in mac-evidence.json."""
        d = asdict(self)
        d["outcome"] = self.outcome()
        return d


def build_phase_telemetry(
    tracker: ReviewPhaseTracker,
    *,
    artifact_valid: Optional[bool] = None,
    failure_reason: Optional[str] = None,
    model_route: str = "",
    source_revision: str = "",
) -> ReviewPhaseTelemetry:
    """Finalise a tracker and attach caller-supplied metadata."""
    tel = tracker.finalize()
    tel.artifact_valid = artifact_valid
    tel.failure_reason = failure_reason
    tel.model_route = model_route
    tel.source_revision = source_revision
    return tel


# ---------------------------------------------------------------------------
# Artifact validation helpers
# ---------------------------------------------------------------------------


def _check_discovery_artifact(workspace: Path) -> bool:
    """Return True when the independent-findings artifact is present and valid."""
    path = workspace / "review-independent-findings.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("schema") != "mac.independent_review_findings.v1":
        return False
    findings = data.get("findings")
    no_reason = str(data.get("no_findings_reason") or "").strip()
    return bool((isinstance(findings, list) and findings) or no_reason)


def _check_adjudication_artifact(workspace: Path) -> bool:
    """Return True when the review-verdict artifact is present and valid."""
    path = workspace / "mac-evidence.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    schema_ok = str(data.get("schema") or "").strip() == "mac.worker_evidence.v1"
    status_ok = str(data.get("status") or "").strip().lower() == "complete"
    kind_ok = str(data.get("evidence_type") or "").strip().lower() == "review_verdict"
    verdict_ok = str(data.get("verdict") or "").strip().lower() in {"approved", "rejected"}
    return schema_ok and status_ok and kind_ok and verdict_ok


def classify_review_phase_result(
    workspace: Path,
    phase: str,
    tracker: ReviewPhaseTracker,
) -> str:
    """Classify the outcome of a review phase.

    Returns one of:
      ``"success"``            – artifact present and valid.
      ``"forced_finalization"`` – artifact present but forced finalization ran.
      ``"protocol_exhaustion"`` – artifact absent after full budget consumed.
      ``"incomplete"``          – budget not fully consumed, artifact absent.
    """
    tel = tracker.finalize()
    if phase == "discovery":
        artifact_ok = _check_discovery_artifact(workspace)
    else:
        artifact_ok = _check_adjudication_artifact(workspace)

    if not artifact_ok:
        if tel.exhausted:
            return "protocol_exhaustion"
        return "incomplete"
    if tel.forced_finalization_triggered:
        return "forced_finalization"
    return "success"


# ---------------------------------------------------------------------------
# Forced-finalization instruction builders
# ---------------------------------------------------------------------------


def build_forced_finalization_instruction(
    workspace: Path,
    assignment: Dict[str, Any],
    remaining_turns: Optional[int],
) -> str:
    """Build a forced-finalization prompt for the blind-discovery phase.

    Injected when exploration budget is consumed and the mandatory
    review-independent-findings.json has not yet been written.
    """
    exp_id = str(assignment.get("experiment_id") or "").strip()
    arm = str(assignment.get("arm") or "").strip()
    turns_msg = ""
    if remaining_turns is not None:
        turns_msg = " You have %d turn(s) remaining." % remaining_turns
    return (
        "FORCED FINALIZATION — EXPLORATION BUDGET CONSUMED.%s\n"
        "You MUST now write %s/review-independent-findings.json using schema "
        "mac.independent_review_findings.v1 (experiment_id=%s, arm=%s). "
        "Include findings (may be empty list) and a non-empty no_findings_reason "
        "when findings is empty. Do not wait for more investigation — record your "
        "best current assessment. Failing to write this file will be classified as "
        "reviewer_protocol_failure, NOT a code rejection, and the executor will "
        "NOT be re-run."
        % (turns_msg, str(workspace), exp_id, arm)
    )


def build_forced_adjudication_instruction(
    workspace: Path,
    review_context: Dict[str, Any],
    remaining_turns: Optional[int],
) -> str:
    """Build a forced-finalization prompt for the adjudication phase.

    Injected when exploration budget is consumed and mac-evidence.json
    (with a valid review verdict) has not yet been written.
    """
    review_id = str(review_context.get("review_id") or "").strip()
    executor_ev_id = str(review_context.get("executor_evidence_id") or "").strip()
    turns_msg = ""
    if remaining_turns is not None:
        turns_msg = " You have %d turn(s) remaining." % remaining_turns
    return (
        "FORCED FINALIZATION — EXPLORATION BUDGET CONSUMED.%s\n"
        "You MUST now write %s/mac-evidence.json using schema mac.worker_evidence.v1 "
        "with status=complete, evidence_type=review_verdict, "
        "reviewed_evidence_id=%s, review_id=%s, and verdict=approved or "
        "verdict=rejected. Do not wait for more investigation — issue your best "
        "current verdict based on what you have already reviewed. Failing to write a "
        "valid verdict will be classified as reviewer_protocol_failure, NOT a code "
        "rejection, and the executor will NOT be re-run."
        % (turns_msg, str(workspace), executor_ev_id, review_id)
    )


# ---------------------------------------------------------------------------
# Single-invocation helpers (for executor paths that run one agent process)
# ---------------------------------------------------------------------------


def check_discovery_artifact(workspace: Path) -> bool:
    """Public alias for callers that need the discovery artifact check."""
    return _check_discovery_artifact(workspace)


def check_adjudication_artifact(workspace: Path) -> bool:
    """Public alias for callers that need the adjudication artifact check."""
    return _check_adjudication_artifact(workspace)


def build_protocol_exhaustion_evidence(
    workspace: Path,
    phase: str,
    telemetry: ReviewPhaseTelemetry,
    review_context: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a fail-closed mac-evidence.json payload for protocol exhaustion.

    This manifest records the failure as ``reviewer_protocol_failure`` so
    it is never misread as a semantic code rejection, and the executor
    attempt_count is not incremented.
    """
    return {
        "schema": "mac.worker_evidence.v1",
        "status": "failed",
        "evidence_type": "reviewer_protocol_failure",
        "phase": phase,
        "failure_reason": (
            "budget exhausted in %s phase without producing mandatory artifact"
            % phase
        ),
        "review_id": str(review_context.get("review_id") or ""),
        "reviewed_evidence_id": str(review_context.get("executor_evidence_id") or ""),
        "returncode": EXIT_PROTOCOL_EXHAUSTION,
        "phase_telemetry": telemetry.to_dict(),
    }


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _parse_positive_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        v = int(value)
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None


def _parse_positive_float(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        v = float(value)
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None
