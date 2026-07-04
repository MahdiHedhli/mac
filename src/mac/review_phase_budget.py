"""Bounded review-phase budget and tracker.

Provides an agent-agnostic capability so that a review session's iteration (or
time) budget cannot be consumed entirely by investigation while leaving
mandatory protocol artifacts unwritten.

Design
------
A *ReviewPhaseBudget* declares two numbers:
  * ``total_iterations`` / ``total_seconds`` — the full allowance for one
    review phase (discovery OR adjudication).
  * ``finalization_reserve_iterations`` / ``finalization_reserve_seconds`` —
    the slice carved out at the *end* of that allowance; when the remaining
    budget drops to or below this value the phase must switch to a
    forced-finalization instruction and then stop exploration.

A *ReviewPhaseTracker* wraps one budget, records consumed turns/time, and
decides when the phase enters the finalization window.  It also serialises a
``mac.review_phase_telemetry.v1`` dict capturing all parameters and outcomes
so they are durable and comparable across agents and runtimes.

Integration contract
--------------------
The tracker is stateless from the outside; callers are expected to:
  1. Create a budget with ``ReviewPhaseBudget(...)``.
  2. Create a tracker with ``ReviewPhaseTracker(budget)``.
  3. Before each exploration step: call ``tracker.should_finalize()``; when
     True, switch to the forced-finalization prompt.
  4. After the phase ends: call ``tracker.record_phase_end(...)`` so the
     tracker knows whether mandatory output was produced.
  5. Call ``tracker.telemetry()`` to obtain the serialisable record.

Failure classification
-----------------------
``protocol_exhaustion`` — exploration exhausted the finalization reserve and
  mandatory output was still absent.  This is **not** a semantic code
  rejection; the caller must surface it as ``reviewer_protocol_failure``.
``forced_finalization_ran`` — the tracker switched to finalization mode before
  the budget was fully consumed.
``complete`` — mandatory output was present before or after forced
  finalization.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

TELEMETRY_SCHEMA = "mac.review_phase_telemetry.v1"

# Failure reason codes exposed in telemetry
REASON_EXHAUSTION = "protocol_exhaustion"
REASON_COMPLETE = "complete"
REASON_FORCED_FINALIZATION = "forced_finalization_ran"


# ---------------------------------------------------------------------------
# Budget definition
# ---------------------------------------------------------------------------


@dataclass
class ReviewPhaseBudget:
    """Immutable description of a single review phase's resource envelope.

    Either iteration-based **or** time-based bounds may be supplied; both are
    accepted but the iteration bound takes precedence when ``consume_iteration``
    is used, and the time bound takes precedence when ``elapsed_seconds`` is
    checked.  When both are supplied the tracker reports exhaustion on
    whichever limit is hit first.

    Parameters
    ----------
    total_iterations:
        Maximum number of agent turns allowed for the exploration sub-phase.
        ``None`` means unbounded.
    finalization_reserve_iterations:
        Number of turns reserved for forced finalization.  When
        ``remaining_iterations <= finalization_reserve_iterations`` the
        tracker signals ``should_finalize()``.
    total_seconds:
        Wall-clock budget in seconds.  ``None`` means unbounded.
    finalization_reserve_seconds:
        Seconds reserved for forced finalization.  When
        ``elapsed_seconds >= total_seconds - finalization_reserve_seconds``
        the tracker signals ``should_finalize()``.
    phase:
        Logical phase name, e.g. ``"discovery"`` or ``"adjudication"``.
    runtime_id:
        Executor runtime identifier (e.g. ``"hermes"``, ``"opencode"``).
    executor_id:
        Agent or process identity.
    model_route:
        Model route identifier used by the reviewer.
    source_revision:
        Source commit SHA or version identifier for traceability.
    """

    total_iterations: Optional[int] = None
    finalization_reserve_iterations: int = 0
    total_seconds: Optional[float] = None
    finalization_reserve_seconds: float = 0.0
    phase: str = "adjudication"
    runtime_id: str = ""
    executor_id: str = ""
    model_route: str = ""
    source_revision: str = ""

    def __post_init__(self) -> None:
        if self.total_iterations is not None and self.total_iterations < 1:
            raise ValueError("total_iterations must be >= 1")
        if self.finalization_reserve_iterations < 0:
            raise ValueError("finalization_reserve_iterations must be >= 0")
        if self.total_seconds is not None and self.total_seconds <= 0:
            raise ValueError("total_seconds must be > 0")
        if self.finalization_reserve_seconds < 0:
            raise ValueError("finalization_reserve_seconds must be >= 0")

    @classmethod
    def from_max_iterations(
        cls,
        max_iterations: int,
        *,
        reserve_fraction: float = 0.2,
        phase: str = "adjudication",
        runtime_id: str = "",
        executor_id: str = "",
        model_route: str = "",
        source_revision: str = "",
    ) -> "ReviewPhaseBudget":
        """Convenience constructor: derive reserve from a flat iteration count.

        ``reserve_fraction`` (default 0.2) of ``max_iterations`` is reserved
        for finalization; the floor is always 1.
        """
        reserve = max(1, int(max_iterations * reserve_fraction))
        return cls(
            total_iterations=max_iterations,
            finalization_reserve_iterations=reserve,
            phase=phase,
            runtime_id=runtime_id,
            executor_id=executor_id,
            model_route=model_route,
            source_revision=source_revision,
        )

    @classmethod
    def from_max_seconds(
        cls,
        max_seconds: float,
        *,
        reserve_fraction: float = 0.2,
        phase: str = "adjudication",
        runtime_id: str = "",
        executor_id: str = "",
        model_route: str = "",
        source_revision: str = "",
    ) -> "ReviewPhaseBudget":
        """Convenience constructor: derive time reserve from total seconds."""
        reserve = max_seconds * reserve_fraction
        return cls(
            total_seconds=max_seconds,
            finalization_reserve_seconds=reserve,
            phase=phase,
            runtime_id=runtime_id,
            executor_id=executor_id,
            model_route=model_route,
            source_revision=source_revision,
        )


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------


@dataclass
class ReviewPhaseTracker:
    """Stateful tracker for one review phase.

    Thread-safety: not designed for concurrent access; callers should use one
    tracker per agent invocation.
    """

    budget: ReviewPhaseBudget
    _consumed_iterations: int = field(default=0, init=False)
    _start_time: float = field(default_factory=time.monotonic, init=False)
    _end_time: Optional[float] = field(default=None, init=False)
    _forced_finalization_ran: bool = field(default=False, init=False)
    _artifact_present: bool = field(default=False, init=False)
    _artifact_valid: bool = field(default=False, init=False)
    _failure_reason: str = field(default="", init=False)
    _finalization_trigger: str = field(default="", init=False)

    # Durable notes to include in telemetry
    _notes: List[str] = field(default_factory=list, init=False)

    # ---------- read-only properties ----------------------------------------

    @property
    def consumed_iterations(self) -> int:
        return self._consumed_iterations

    @property
    def elapsed_seconds(self) -> float:
        end = self._end_time if self._end_time is not None else time.monotonic()
        return end - self._start_time

    @property
    def remaining_iterations(self) -> Optional[int]:
        if self.budget.total_iterations is None:
            return None
        return max(0, self.budget.total_iterations - self._consumed_iterations)

    @property
    def remaining_seconds(self) -> Optional[float]:
        if self.budget.total_seconds is None:
            return None
        return max(0.0, self.budget.total_seconds - self.elapsed_seconds)

    # ---------- exploration control -----------------------------------------

    def consume_iteration(self) -> bool:
        """Record one consumed iteration.

        Returns ``True`` when the iteration was within the total budget and the
        caller may continue exploration, ``False`` when the budget is fully
        exhausted (caller should stop immediately).
        """
        if (
            self.budget.total_iterations is not None
            and self._consumed_iterations >= self.budget.total_iterations
        ):
            return False
        self._consumed_iterations += 1
        return True

    def exploration_deadline_passed(self) -> bool:
        """Return True when the exploration window has been consumed.

        Returns ``True`` when the remaining capacity is at or below the
        finalization reserve on *either* dimension (iterations or seconds).
        """
        # Iteration check
        if self.budget.total_iterations is not None:
            remaining = self.budget.total_iterations - self._consumed_iterations
            if remaining <= self.budget.finalization_reserve_iterations:
                return True
        # Time check
        if self.budget.total_seconds is not None:
            remaining_s = self.budget.total_seconds - self.elapsed_seconds
            if remaining_s <= self.budget.finalization_reserve_seconds:
                return True
        return False

    def should_finalize(self) -> bool:
        """Return True when the phase must switch to forced finalization.

        Equivalent to ``exploration_deadline_passed()``, but also records the
        trigger for telemetry.
        """
        passed = self.exploration_deadline_passed()
        if passed and not self._forced_finalization_ran:
            self._forced_finalization_ran = True
            self._finalization_trigger = self._compute_trigger_reason()
        return passed

    def _compute_trigger_reason(self) -> str:
        reasons: List[str] = []
        if self.budget.total_iterations is not None:
            remaining = self.budget.total_iterations - self._consumed_iterations
            if remaining <= self.budget.finalization_reserve_iterations:
                reasons.append("iteration_reserve")
        if self.budget.total_seconds is not None:
            remaining_s = self.budget.total_seconds - self.elapsed_seconds
            if remaining_s <= self.budget.finalization_reserve_seconds:
                reasons.append("time_reserve")
        return ",".join(reasons) if reasons else "none"

    # ---------- phase completion recording ----------------------------------

    def record_phase_end(
        self,
        *,
        artifact_present: bool,
        artifact_valid: bool,
    ) -> str:
        """Record the phase outcome and classify the result.

        Parameters
        ----------
        artifact_present:
            Whether the mandatory terminal artifact exists (e.g.
            ``review-independent-findings.json`` for discovery or
            ``mac-evidence.json`` for adjudication).
        artifact_valid:
            Whether the artifact passes schema / structural validation.

        Returns the failure reason code (one of ``REASON_*`` constants).
        """
        self._end_time = time.monotonic()
        self._artifact_present = artifact_present
        self._artifact_valid = artifact_valid

        if artifact_present and artifact_valid:
            self._failure_reason = REASON_COMPLETE
        elif self._forced_finalization_ran:
            # Forced finalization ran but still no valid output.
            self._failure_reason = REASON_EXHAUSTION
        else:
            # Phase ended without forcing finalization — still missing output.
            self._failure_reason = REASON_EXHAUSTION
        return self._failure_reason

    def add_note(self, note: str) -> None:
        """Append a free-text note to the telemetry record."""
        self._notes.append(str(note))

    # ---------- telemetry ---------------------------------------------------

    def telemetry(self) -> Dict[str, Any]:
        """Serialisable telemetry dict (``mac.review_phase_telemetry.v1``).

        Records the full audit trail for one review phase: configured budget,
        consumed resources, reserve thresholds, whether forced finalization
        ran, runtime/executor identity, model route, source revision, and
        artifact presence/validity.
        """
        return {
            "schema": TELEMETRY_SCHEMA,
            "phase": self.budget.phase,
            "runtime_id": self.budget.runtime_id,
            "executor_id": self.budget.executor_id,
            "model_route": self.budget.model_route,
            "source_revision": self.budget.source_revision,
            # --- configured budget ---
            "budget": {
                "total_iterations": self.budget.total_iterations,
                "finalization_reserve_iterations": self.budget.finalization_reserve_iterations,
                "total_seconds": self.budget.total_seconds,
                "finalization_reserve_seconds": self.budget.finalization_reserve_seconds,
            },
            # --- consumed resources ---
            "consumed_iterations": self._consumed_iterations,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            # --- finalization control ---
            "forced_finalization_ran": self._forced_finalization_ran,
            "finalization_trigger": self._finalization_trigger,
            # --- artifact outcome ---
            "artifact_present": self._artifact_present,
            "artifact_valid": self._artifact_valid,
            # --- classified result ---
            "failure_reason": self._failure_reason,
            "protocol_exhaustion": self._failure_reason == REASON_EXHAUSTION,
            "complete": self._failure_reason == REASON_COMPLETE,
            # --- notes ---
            "notes": list(self._notes),
        }

    def is_exhausted(self) -> bool:
        """Return True when the phase ended in protocol_exhaustion."""
        return self._failure_reason == REASON_EXHAUSTION

    def is_complete(self) -> bool:
        """Return True when the phase ended with valid mandatory output."""
        return self._failure_reason == REASON_COMPLETE


# ---------------------------------------------------------------------------
# Helpers used by task_executor integration
# ---------------------------------------------------------------------------


def budget_from_task_metadata(
    task: Dict[str, Any],
    phase: str,
    *,
    default_total_iterations: Optional[int] = None,
    default_reserve_fraction: float = 0.2,
    runtime_id: str = "",
    executor_id: str = "",
    model_route: str = "",
    source_revision: str = "",
) -> ReviewPhaseBudget:
    """Build a ReviewPhaseBudget from task metadata, with sensible defaults.

    Reads ``review_max_iterations`` (or ``max_iterations`` for non-review
    tasks) from ``metadata`` and ``metadata.runtime``.  Falls back to
    ``default_total_iterations`` when the metadata value is absent or invalid.

    Parameters
    ----------
    task:
        The full task dict (with a ``metadata`` sub-dict).
    phase:
        ``"discovery"`` or ``"adjudication"``.
    default_total_iterations:
        Used when the task provides no iteration cap.  ``None`` means
        unbounded (discovery phase defaults to unbounded when unset).
    default_reserve_fraction:
        Fraction of the total to reserve for finalization (default 0.2).
    runtime_id, executor_id, model_route, source_revision:
        Identity fields for telemetry.
    """
    metadata = task.get("metadata") if isinstance(task, dict) else {}
    if not isinstance(metadata, dict):
        metadata = {}
    is_review = isinstance(metadata.get("review_context"), dict)
    key = "review_max_iterations" if is_review else "max_iterations"
    value = metadata.get(key)
    if value is None:
        runtime = metadata.get("runtime") if isinstance(metadata.get("runtime"), dict) else {}
        value = runtime.get(key)  # type: ignore[union-attr]
    try:
        resolved = int(value)  # type: ignore[arg-type]
        if not (1 <= resolved <= 500):
            resolved = None
    except (TypeError, ValueError):
        resolved = None
    total_iterations = resolved if resolved is not None else default_total_iterations
    if total_iterations is not None:
        return ReviewPhaseBudget.from_max_iterations(
            total_iterations,
            reserve_fraction=default_reserve_fraction,
            phase=phase,
            runtime_id=runtime_id,
            executor_id=executor_id,
            model_route=model_route,
            source_revision=source_revision,
        )
    return ReviewPhaseBudget(
        phase=phase,
        runtime_id=runtime_id,
        executor_id=executor_id,
        model_route=model_route,
        source_revision=source_revision,
    )


def classify_review_phase_failure(tracker: ReviewPhaseTracker) -> Dict[str, Any]:
    """Return a structured failure record for a review phase that did not complete.

    ``verdict`` is set to ``reviewer_protocol_failure`` — never
    ``rejected`` — so a missing output is never conflated with a semantic
    code rejection.
    """
    tel = tracker.telemetry()
    return {
        "schema": "mac.review_phase_failure.v1",
        "verdict": "reviewer_protocol_failure",
        "phase": tel["phase"],
        "failure_reason": tel["failure_reason"],
        "forced_finalization_ran": tel["forced_finalization_ran"],
        "consumed_iterations": tel["consumed_iterations"],
        "elapsed_seconds": tel["elapsed_seconds"],
        "budget": tel["budget"],
        "telemetry": tel,
    }


__all__ = [
    "TELEMETRY_SCHEMA",
    "REASON_EXHAUSTION",
    "REASON_COMPLETE",
    "REASON_FORCED_FINALIZATION",
    "ReviewPhaseBudget",
    "ReviewPhaseTracker",
    "budget_from_task_metadata",
    "classify_review_phase_failure",
]
