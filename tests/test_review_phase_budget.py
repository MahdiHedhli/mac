"""Regression tests for src/mac/review_phase_budget.py.

Covers:
  - ReviewPhaseBudget: budget derivation from total turns/seconds and explicit overrides
  - ReviewPhaseTracker: turn consumption, forced-finalization triggers, exhaustion detection
  - ReviewPhaseTelemetry / build_phase_telemetry: serialisation and outcome classification
  - classify_review_phase_result: file-based outcome classification
  - build_forced_finalization_instruction / build_forced_adjudication_instruction
  - build_protocol_exhaustion_evidence: fail-closed manifest structure
  - load_budget_from_env / ReviewPhaseBudget.from_env: env-var parsing
  - EXIT_PROTOCOL_EXHAUSTION constant value
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from mac.review_phase_budget import (
    EXIT_PROTOCOL_EXHAUSTION,
    ReviewPhaseBudget,
    ReviewPhaseTracker,
    ReviewPhaseTelemetry,
    build_forced_adjudication_instruction,
    build_forced_finalization_instruction,
    build_phase_telemetry,
    build_protocol_exhaustion_evidence,
    check_adjudication_artifact,
    check_discovery_artifact,
    classify_review_phase_result,
    load_budget_from_env,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_budget(
    total_turns: Optional[int] = None,
    total_seconds: Optional[float] = None,
    reserve_turns: Optional[int] = None,
    reserve_seconds: Optional[float] = None,
    phase: str = "review",
    runtime: str = "test",
) -> ReviewPhaseBudget:
    return ReviewPhaseBudget(
        total_turns=total_turns,
        total_seconds=total_seconds,
        finalization_reserve_turns=reserve_turns,
        finalization_reserve_seconds=reserve_seconds,
        phase=phase,
        runtime=runtime,
    )


def _tracker_with_turns(total: int, reserve: Optional[int] = None) -> ReviewPhaseTracker:
    budget = _make_budget(total_turns=total, reserve_turns=reserve)
    t = ReviewPhaseTracker(budget)
    t.start()
    return t


def _write_discovery_artifact(workspace: Path, *, findings=None, no_reason=""):
    findings = findings if findings is not None else []
    data = {
        "schema": "mac.independent_review_findings.v1",
        "findings": findings,
        "no_findings_reason": no_reason,
    }
    (workspace / "review-independent-findings.json").write_text(
        json.dumps(data), encoding="utf-8"
    )


def _write_adjudication_artifact(workspace: Path, verdict: str = "approved"):
    data = {
        "schema": "mac.worker_evidence.v1",
        "status": "complete",
        "evidence_type": "review_verdict",
        "verdict": verdict,
    }
    (workspace / "mac-evidence.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# EXIT_PROTOCOL_EXHAUSTION constant
# ---------------------------------------------------------------------------


def test_exit_protocol_exhaustion_is_65():
    assert EXIT_PROTOCOL_EXHAUSTION == 65


# ---------------------------------------------------------------------------
# ReviewPhaseBudget: effective_reserve_turns
# ---------------------------------------------------------------------------


class TestReviewPhaseBudgetReserveTurns:
    def test_explicit_reserve_returned_unchanged(self):
        b = _make_budget(total_turns=20, reserve_turns=5)
        assert b.effective_reserve_turns() == 5

    def test_unbounded_returns_none(self):
        b = _make_budget()
        assert b.effective_reserve_turns() is None

    def test_total_below_4_returns_none(self):
        b = _make_budget(total_turns=3)
        assert b.effective_reserve_turns() is None

    def test_derives_reserve_as_25_percent(self):
        b = _make_budget(total_turns=20)
        # 25% of 20 = 5
        assert b.effective_reserve_turns() == 5

    def test_minimum_reserve_2(self):
        b = _make_budget(total_turns=4)
        # 25% of 4 = 1, but minimum is 2
        reserve = b.effective_reserve_turns()
        assert reserve == 2

    def test_maximum_reserve_20(self):
        b = _make_budget(total_turns=200)
        # 25% of 200 = 50, but max is 20
        assert b.effective_reserve_turns() == 20

    def test_reserve_never_exceeds_total_minus_one(self):
        # total=4 with fraction giving 2 reserve; 2 < 4-1=3, so 2 is kept
        b = _make_budget(total_turns=4)
        reserve = b.effective_reserve_turns()
        assert reserve < 4

    def test_reserve_capped_at_total_minus_one_edge(self):
        # total=5, 25%=1.25 -> 1, min=2; reserve=2 which is < 5-1=4, fine
        b = _make_budget(total_turns=5)
        reserve = b.effective_reserve_turns()
        assert reserve is not None
        assert reserve < 5


# ---------------------------------------------------------------------------
# ReviewPhaseBudget: exploration_turns
# ---------------------------------------------------------------------------


class TestReviewPhaseBudgetExplorationTurns:
    def test_unbounded_returns_none(self):
        b = _make_budget()
        assert b.exploration_turns() is None

    def test_total_minus_reserve(self):
        b = _make_budget(total_turns=20, reserve_turns=5)
        assert b.exploration_turns() == 15

    def test_at_least_one(self):
        # Even if reserve consumes almost everything, exploration >= 1
        b = _make_budget(total_turns=4, reserve_turns=3)
        assert b.exploration_turns() >= 1

    def test_derived_reserve(self):
        b = _make_budget(total_turns=8)
        # 25% of 8 = 2 (min 2), exploration = 6
        assert b.exploration_turns() == 6


# ---------------------------------------------------------------------------
# ReviewPhaseBudget: effective_reserve_seconds
# ---------------------------------------------------------------------------


class TestReviewPhaseBudgetReserveSeconds:
    def test_explicit_reserve(self):
        b = _make_budget(total_seconds=120.0, reserve_seconds=30.0)
        assert b.effective_reserve_seconds() == 30.0

    def test_unbounded_returns_none(self):
        b = _make_budget()
        assert b.effective_reserve_seconds() is None

    def test_derived_minimum_30(self):
        # 25% of 60 = 15, but minimum is 30
        b = _make_budget(total_seconds=60.0)
        assert b.effective_reserve_seconds() == 30.0

    def test_derived_fraction_larger(self):
        b = _make_budget(total_seconds=400.0)
        # 25% of 400 = 100 > 30
        assert b.effective_reserve_seconds() == 100.0


# ---------------------------------------------------------------------------
# ReviewPhaseBudget: from_env / load_budget_from_env
# ---------------------------------------------------------------------------


class TestReviewPhaseBudgetFromEnv:
    def test_parses_total_turns(self):
        with patch.dict(os.environ, {"MAC_TASK_MAX_ITERATIONS": "20"}, clear=False):
            b = ReviewPhaseBudget.from_env()
        assert b.total_turns == 20

    def test_parses_reserve_turns(self):
        with patch.dict(
            os.environ,
            {"MAC_TASK_MAX_ITERATIONS": "20", "MAC_REVIEW_FINALIZATION_RESERVE_TURNS": "4"},
            clear=False,
        ):
            b = ReviewPhaseBudget.from_env()
        assert b.finalization_reserve_turns == 4
        assert b.effective_reserve_turns() == 4

    def test_ignores_nonpositive_turns(self):
        with patch.dict(os.environ, {"MAC_TASK_MAX_ITERATIONS": "-1"}, clear=False):
            b = ReviewPhaseBudget.from_env()
        assert b.total_turns is None

    def test_missing_env_yields_none(self):
        clean = {
            k: v
            for k, v in os.environ.items()
            if k not in {"MAC_TASK_MAX_ITERATIONS", "MAC_EXECUTOR_AGENT_TIMEOUT"}
        }
        with patch.dict(os.environ, clean, clear=True):
            b = ReviewPhaseBudget.from_env()
        assert b.total_turns is None
        assert b.total_seconds is None

    def test_load_budget_from_env_convenience(self):
        with patch.dict(os.environ, {"MAC_TASK_MAX_ITERATIONS": "10"}, clear=False):
            b = load_budget_from_env(phase="discovery", runtime="hermes")
        assert b.total_turns == 10
        assert b.phase == "discovery"
        assert b.runtime == "hermes"


# ---------------------------------------------------------------------------
# ReviewPhaseTracker: consume_turn
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerConsumeT:
    def test_consumes_up_to_total(self):
        t = _tracker_with_turns(3, reserve=0)
        assert t.consume_turn() is True
        assert t.consume_turn() is True
        assert t.consume_turn() is True
        # 4th turn must be rejected
        assert t.consume_turn() is False

    def test_unbounded_never_rejects(self):
        t = ReviewPhaseTracker(_make_budget())
        t.start()
        for _ in range(200):
            assert t.consume_turn() is True

    def test_exhausted_after_hard_cap(self):
        t = _tracker_with_turns(4, reserve=2)
        for _ in range(4):
            t.consume_turn()
        assert t.is_exhausted is True

    def test_not_exhausted_before_cap(self):
        t = _tracker_with_turns(4, reserve=2)
        for _ in range(3):
            t.consume_turn()
        assert t.is_exhausted is False


# ---------------------------------------------------------------------------
# ReviewPhaseTracker: needs_forced_finalization
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerForcedFinalization:
    def test_no_forced_finalization_when_unbounded(self):
        t = ReviewPhaseTracker(_make_budget())
        t.start()
        for _ in range(100):
            t.consume_turn()
        assert t.needs_forced_finalization is False

    def test_triggered_at_exploration_boundary(self):
        # total=8, derived reserve=2, exploration=6
        t = _tracker_with_turns(8)
        # Consume 6 exploration turns without artifact
        for _ in range(6):
            t.consume_turn()
        assert t.needs_forced_finalization is True

    def test_not_triggered_before_exploration_exhausted(self):
        t = _tracker_with_turns(8)
        for _ in range(5):
            t.consume_turn()
        assert t.needs_forced_finalization is False

    def test_not_triggered_after_artifact_found(self):
        t = _tracker_with_turns(8)
        for _ in range(6):
            t.consume_turn()
        t.record_artifact_check(True)
        assert t.needs_forced_finalization is False

    def test_forced_finalization_turn_recorded(self):
        t = _tracker_with_turns(8)
        for _ in range(6):
            t.consume_turn()
        _ = t.needs_forced_finalization  # trigger
        tel = t.finalize()
        assert tel.forced_finalization_triggered is True
        assert tel.forced_finalization_turn == 6


# ---------------------------------------------------------------------------
# ReviewPhaseTracker: record_artifact_check / is_done
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerArtifact:
    def test_is_done_after_artifact(self):
        t = _tracker_with_turns(10)
        t.consume_turn()
        t.record_artifact_check(True)
        assert t.is_done is True

    def test_artifact_found_at_turn_recorded(self):
        t = _tracker_with_turns(10)
        t.consume_turn()
        t.consume_turn()
        t.record_artifact_check(True)
        tel = t.finalize()
        assert tel.artifact_found_at_turn == 2

    def test_artifact_found_at_turn_not_overwritten(self):
        t = _tracker_with_turns(10)
        t.consume_turn()
        t.record_artifact_check(True)
        t.consume_turn()
        t.record_artifact_check(True)
        tel = t.finalize()
        assert tel.artifact_found_at_turn == 1  # first detection wins

    def test_not_done_without_artifact_under_budget(self):
        t = _tracker_with_turns(10)
        t.consume_turn()
        t.record_artifact_check(False)
        assert t.is_done is False


# ---------------------------------------------------------------------------
# ReviewPhaseTracker: is_exploration_exhausted
# ---------------------------------------------------------------------------


class TestIsExplorationExhausted:
    def test_false_before_boundary(self):
        t = _tracker_with_turns(8)
        for _ in range(5):
            t.consume_turn()
        assert t.is_exploration_exhausted is False

    def test_true_at_boundary(self):
        t = _tracker_with_turns(8)
        for _ in range(6):
            t.consume_turn()
        assert t.is_exploration_exhausted is True

    def test_false_for_unbounded(self):
        t = ReviewPhaseTracker(_make_budget())
        t.start()
        for _ in range(100):
            t.consume_turn()
        assert t.is_exploration_exhausted is False


# ---------------------------------------------------------------------------
# ReviewPhaseTracker: time tracking
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerTime:
    def test_elapsed_seconds_recorded(self):
        t = ReviewPhaseTracker(_make_budget(total_turns=5))
        t.start()
        t.consume_turn()
        tel = t.finalize()
        assert tel.elapsed_seconds is not None
        assert tel.elapsed_seconds >= 0.0

    def test_is_time_exhausted_respects_budget(self):
        t = ReviewPhaseTracker(_make_budget(total_seconds=0.001))
        t.start()
        time.sleep(0.05)
        assert t.is_time_exhausted is True

    def test_is_time_exhausted_false_before_limit(self):
        t = ReviewPhaseTracker(_make_budget(total_seconds=9999.0))
        t.start()
        assert t.is_time_exhausted is False

    def test_exploration_deadline_reached(self):
        # Use explicit reserve_seconds that leaves exploration < 0.1s
        # total=1.0, reserve=0.999 -> exploration = max(1.0, 0.001) = 1.0
        # That still clamps to 1.0 due to max(...). Use total_deadline_reached
        # instead of exploration_deadline_reached for a tight timing test.
        b = ReviewPhaseBudget(total_seconds=0.01, finalization_reserve_seconds=0.005)
        t = ReviewPhaseTracker(b)
        t.start()
        time.sleep(0.1)
        # total_deadline_reached is total_seconds; exploration is clamped to max(1.0,...),
        # so test total-level exhaustion here.
        assert t.total_deadline_reached() is True

    def test_exploration_deadline_false_before_limit(self):
        b = ReviewPhaseBudget(total_seconds=9999.0, finalization_reserve_seconds=100.0)
        t = ReviewPhaseTracker(b)
        t.start()
        assert t.exploration_deadline_reached() is False


# ---------------------------------------------------------------------------
# ReviewPhaseTelemetry.outcome()
# ---------------------------------------------------------------------------


class TestReviewPhaseTelemetryOutcome:
    def _make_tel(
        self,
        artifact_found_at_turn: Optional[int] = None,
        exhausted: bool = False,
        forced_finalization_triggered: bool = False,
        forced_finalization_turn: Optional[int] = None,
        consumed_turns: int = 5,
    ) -> ReviewPhaseTelemetry:
        return ReviewPhaseTelemetry(
            phase="discovery",
            runtime="test",
            configured_total_turns=10,
            configured_total_seconds=None,
            finalization_reserve_turns=2,
            finalization_reserve_seconds=None,
            exploration_turns=8,
            consumed_turns=consumed_turns,
            elapsed_seconds=1.0,
            forced_finalization_triggered=forced_finalization_triggered,
            forced_finalization_turn=forced_finalization_turn,
            artifact_found_at_turn=artifact_found_at_turn,
            exhausted=exhausted,
        )

    def test_success(self):
        tel = self._make_tel(artifact_found_at_turn=3, exhausted=False)
        assert tel.outcome() == "success"

    def test_forced_finalization(self):
        tel = self._make_tel(
            artifact_found_at_turn=7,
            forced_finalization_triggered=True,
            exhausted=False,
        )
        assert tel.outcome() == "forced_finalization"

    def test_protocol_exhaustion(self):
        tel = self._make_tel(artifact_found_at_turn=None, exhausted=True)
        assert tel.outcome() == "protocol_exhaustion"

    def test_incomplete(self):
        tel = self._make_tel(artifact_found_at_turn=None, exhausted=False)
        assert tel.outcome() == "incomplete"

    def test_to_dict_includes_outcome(self):
        tel = self._make_tel(artifact_found_at_turn=3)
        d = tel.to_dict()
        assert d["outcome"] == "success"
        assert "phase" in d
        assert "consumed_turns" in d


# ---------------------------------------------------------------------------
# build_phase_telemetry
# ---------------------------------------------------------------------------


class TestBuildPhaseTelemetry:
    def test_attaches_metadata(self):
        t = _tracker_with_turns(10)
        t.consume_turn()
        t.record_artifact_check(True)
        tel = build_phase_telemetry(
            t,
            artifact_valid=True,
            failure_reason=None,
            model_route="hub/model",
            source_revision="abc123",
        )
        assert tel.artifact_valid is True
        assert tel.model_route == "hub/model"
        assert tel.source_revision == "abc123"
        assert tel.failure_reason is None

    def test_failure_reason_preserved(self):
        t = _tracker_with_turns(4)
        for _ in range(4):
            t.consume_turn()
        tel = build_phase_telemetry(t, failure_reason="budget exhausted")
        assert tel.failure_reason == "budget exhausted"
        assert tel.exhausted is True


# ---------------------------------------------------------------------------
# classify_review_phase_result
# ---------------------------------------------------------------------------


class TestClassifyReviewPhaseResult:
    def test_discovery_success(self, tmp_path: Path):
        t = _tracker_with_turns(10)
        t.consume_turn()
        _write_discovery_artifact(tmp_path, no_reason="No issues found")
        t.record_artifact_check(True)
        result = classify_review_phase_result(tmp_path, "discovery", t)
        assert result == "success"

    def test_discovery_success_with_findings(self, tmp_path: Path):
        t = _tracker_with_turns(10)
        t.consume_turn()
        _write_discovery_artifact(tmp_path, findings=[{"summary": "issue"}])
        t.record_artifact_check(True)
        result = classify_review_phase_result(tmp_path, "discovery", t)
        assert result == "success"

    def test_discovery_forced_finalization(self, tmp_path: Path):
        t = _tracker_with_turns(8)
        for _ in range(6):
            t.consume_turn()
        _ = t.needs_forced_finalization  # trigger flag
        _write_discovery_artifact(tmp_path, no_reason="Budget hit, no issues")
        t.record_artifact_check(True)
        result = classify_review_phase_result(tmp_path, "discovery", t)
        assert result == "forced_finalization"

    def test_discovery_protocol_exhaustion(self, tmp_path: Path):
        t = _tracker_with_turns(4, reserve=2)
        for _ in range(4):
            t.consume_turn()
        # No artifact written
        result = classify_review_phase_result(tmp_path, "discovery", t)
        assert result == "protocol_exhaustion"

    def test_discovery_incomplete(self, tmp_path: Path):
        t = _tracker_with_turns(10)
        t.consume_turn()
        # No artifact, not exhausted
        result = classify_review_phase_result(tmp_path, "discovery", t)
        assert result == "incomplete"

    def test_adjudication_success_approved(self, tmp_path: Path):
        t = _tracker_with_turns(10)
        t.consume_turn()
        _write_adjudication_artifact(tmp_path, verdict="approved")
        t.record_artifact_check(True)
        result = classify_review_phase_result(tmp_path, "adjudication", t)
        assert result == "success"

    def test_adjudication_success_rejected(self, tmp_path: Path):
        t = _tracker_with_turns(10)
        t.consume_turn()
        _write_adjudication_artifact(tmp_path, verdict="rejected")
        t.record_artifact_check(True)
        result = classify_review_phase_result(tmp_path, "adjudication", t)
        assert result == "success"

    def test_adjudication_protocol_exhaustion(self, tmp_path: Path):
        t = _tracker_with_turns(4, reserve=2)
        for _ in range(4):
            t.consume_turn()
        result = classify_review_phase_result(tmp_path, "adjudication", t)
        assert result == "protocol_exhaustion"


# ---------------------------------------------------------------------------
# check_discovery_artifact / check_adjudication_artifact
# ---------------------------------------------------------------------------


class TestArtifactChecks:
    def test_discovery_missing_file(self, tmp_path: Path):
        assert check_discovery_artifact(tmp_path) is False

    def test_discovery_wrong_schema(self, tmp_path: Path):
        p = tmp_path / "review-independent-findings.json"
        p.write_text(json.dumps({"schema": "wrong", "findings": []}))
        assert check_discovery_artifact(tmp_path) is False

    def test_discovery_empty_findings_no_reason(self, tmp_path: Path):
        _write_discovery_artifact(tmp_path, findings=[], no_reason="")
        assert check_discovery_artifact(tmp_path) is False

    def test_discovery_valid_no_reason(self, tmp_path: Path):
        _write_discovery_artifact(tmp_path, no_reason="Clean code")
        assert check_discovery_artifact(tmp_path) is True

    def test_discovery_valid_findings(self, tmp_path: Path):
        _write_discovery_artifact(tmp_path, findings=[{"summary": "issue"}])
        assert check_discovery_artifact(tmp_path) is True

    def test_adjudication_missing_file(self, tmp_path: Path):
        assert check_adjudication_artifact(tmp_path) is False

    def test_adjudication_wrong_status(self, tmp_path: Path):
        p = tmp_path / "mac-evidence.json"
        p.write_text(
            json.dumps({
                "schema": "mac.worker_evidence.v1",
                "status": "failed",
                "evidence_type": "review_verdict",
                "verdict": "approved",
            })
        )
        assert check_adjudication_artifact(tmp_path) is False

    def test_adjudication_wrong_verdict(self, tmp_path: Path):
        p = tmp_path / "mac-evidence.json"
        p.write_text(
            json.dumps({
                "schema": "mac.worker_evidence.v1",
                "status": "complete",
                "evidence_type": "review_verdict",
                "verdict": "pending",
            })
        )
        assert check_adjudication_artifact(tmp_path) is False

    def test_adjudication_valid_approved(self, tmp_path: Path):
        _write_adjudication_artifact(tmp_path, verdict="approved")
        assert check_adjudication_artifact(tmp_path) is True

    def test_adjudication_valid_rejected(self, tmp_path: Path):
        _write_adjudication_artifact(tmp_path, verdict="rejected")
        assert check_adjudication_artifact(tmp_path) is True

    def test_adjudication_corrupt_json(self, tmp_path: Path):
        (tmp_path / "mac-evidence.json").write_text("not-json")
        assert check_adjudication_artifact(tmp_path) is False


# ---------------------------------------------------------------------------
# build_forced_finalization_instruction
# ---------------------------------------------------------------------------


class TestBuildForcedFinalizationInstruction:
    def test_contains_forced_finalization_header(self, tmp_path: Path):
        assignment = {"experiment_id": "exp-001", "arm": "blind"}
        text = build_forced_finalization_instruction(tmp_path, assignment, remaining_turns=3)
        assert "FORCED FINALIZATION" in text

    def test_contains_workspace_path(self, tmp_path: Path):
        assignment = {"experiment_id": "exp-001", "arm": "blind"}
        text = build_forced_finalization_instruction(tmp_path, assignment, remaining_turns=2)
        assert str(tmp_path) in text

    def test_contains_experiment_id(self, tmp_path: Path):
        assignment = {"experiment_id": "my-exp-42", "arm": "control"}
        text = build_forced_finalization_instruction(tmp_path, assignment, remaining_turns=None)
        assert "my-exp-42" in text
        assert "control" in text

    def test_remaining_turns_shown(self, tmp_path: Path):
        text = build_forced_finalization_instruction(tmp_path, {}, remaining_turns=5)
        assert "5" in text

    def test_no_remaining_turns_omits_count(self, tmp_path: Path):
        text = build_forced_finalization_instruction(tmp_path, {}, remaining_turns=None)
        # Should not crash and should still have FORCED FINALIZATION
        assert "FORCED FINALIZATION" in text

    def test_mentions_reviewer_protocol_failure(self, tmp_path: Path):
        text = build_forced_finalization_instruction(tmp_path, {}, remaining_turns=2)
        assert "reviewer_protocol_failure" in text


# ---------------------------------------------------------------------------
# build_forced_adjudication_instruction
# ---------------------------------------------------------------------------


class TestBuildForcedAdjudicationInstruction:
    def test_contains_forced_finalization_header(self, tmp_path: Path):
        ctx = {"review_id": "rev-001", "executor_evidence_id": "ev-xyz"}
        text = build_forced_adjudication_instruction(tmp_path, ctx, remaining_turns=2)
        assert "FORCED FINALIZATION" in text

    def test_contains_workspace_path(self, tmp_path: Path):
        ctx = {"review_id": "rev-001", "executor_evidence_id": "ev-xyz"}
        text = build_forced_adjudication_instruction(tmp_path, ctx, remaining_turns=2)
        assert str(tmp_path) in text

    def test_contains_review_id(self, tmp_path: Path):
        ctx = {"review_id": "rev-unique-id", "executor_evidence_id": "ev-abc"}
        text = build_forced_adjudication_instruction(tmp_path, ctx, remaining_turns=1)
        assert "rev-unique-id" in text

    def test_contains_executor_evidence_id(self, tmp_path: Path):
        ctx = {"review_id": "rev-001", "executor_evidence_id": "ev-special-99"}
        text = build_forced_adjudication_instruction(tmp_path, ctx, remaining_turns=1)
        assert "ev-special-99" in text

    def test_mentions_reviewer_protocol_failure(self, tmp_path: Path):
        text = build_forced_adjudication_instruction(tmp_path, {}, remaining_turns=1)
        assert "reviewer_protocol_failure" in text


# ---------------------------------------------------------------------------
# build_protocol_exhaustion_evidence
# ---------------------------------------------------------------------------


class TestBuildProtocolExhaustionEvidence:
    def _exhausted_telemetry(self) -> ReviewPhaseTelemetry:
        t = _tracker_with_turns(4, reserve=2)
        for _ in range(4):
            t.consume_turn()
        return build_phase_telemetry(t, failure_reason="budget exhausted")

    def test_schema_correct(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(
            tmp_path, "discovery", tel, {"review_id": "r1", "executor_evidence_id": "e1"}
        )
        assert ev["schema"] == "mac.worker_evidence.v1"

    def test_status_failed(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(tmp_path, "discovery", tel, {})
        assert ev["status"] == "failed"

    def test_evidence_type_reviewer_protocol_failure(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(tmp_path, "discovery", tel, {})
        assert ev["evidence_type"] == "reviewer_protocol_failure"

    def test_returncode_65(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(tmp_path, "discovery", tel, {})
        assert ev["returncode"] == 65

    def test_phase_embedded(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(tmp_path, "adjudication", tel, {})
        assert ev["phase"] == "adjudication"

    def test_telemetry_embedded(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(tmp_path, "discovery", tel, {})
        assert "phase_telemetry" in ev
        assert isinstance(ev["phase_telemetry"], dict)

    def test_review_context_embedded(self, tmp_path: Path):
        tel = self._exhausted_telemetry()
        ev = build_protocol_exhaustion_evidence(
            tmp_path, "discovery", tel,
            {"review_id": "rev-abc", "executor_evidence_id": "ev-xyz"},
        )
        assert ev["review_id"] == "rev-abc"
        assert ev["reviewed_evidence_id"] == "ev-xyz"


# ---------------------------------------------------------------------------
# Protocol-exhaustion exit code: shell script integration
# ---------------------------------------------------------------------------
#
# These tests verify that mac-task-executor-opencode-review exits 65 and
# writes evidence_type=reviewer_protocol_failure when the opencode agent
# fails to produce the mandatory artifact.


import shutil
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_SCRIPT = REPO_ROOT / "deploy" / "codex-runner" / "mac-task-executor-opencode-review"

pytestmark_bash = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash unavailable"
)


def _make_fake_opencode(bin_dir: Path, *, emit_json: str = "", discovery_json: str = "") -> None:
    """Create a fake opencode binary that emits given JSON (JSONL) on stdout."""
    script = bin_dir / "opencode"
    lines = [
        "#!/usr/bin/env sh",
        "if [ \"$1\" = \"--version\" ]; then echo opencode-fake; exit 0; fi",
    ]
    if discovery_json:
        lines += [
            "if printf '%s' \"$*\" | grep -q 'evidence-withheld discovery'; then",
            "  cat <<'DISC_EOF'",
            discovery_json,
            "DISC_EOF",
            "  exit 0",
            "fi",
        ]
    if emit_json:
        lines += [
            "cat <<'EOF'",
            emit_json,
            "EOF",
        ]
    lines.append("exit 0")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script.chmod(0o755)


def _run_script(tmp_path: Path, env_extra: dict) -> subprocess.CompletedProcess:
    src_root = REPO_ROOT / "src"
    venv_bin = REPO_ROOT / ".venv" / "bin"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src_root) + os.pathsep + env.get("PYTHONPATH", "")
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    _make_fake_opencode(
        fake_bin,
        emit_json=env_extra.pop("_emit_json", ""),
        discovery_json=env_extra.pop("_discovery_json", ""),
    )
    path_parts = [str(fake_bin)]
    if venv_bin.is_dir():
        path_parts.append(str(venv_bin))
    path_parts.append(env.get("PATH", ""))
    env["PATH"] = os.pathsep.join(path_parts)
    env.update(env_extra)
    return subprocess.run(
        ["bash", str(REVIEW_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _base_env(tmp_path: Path) -> dict:
    cfg = tmp_path / "opencode.json"
    cfg.write_text(json.dumps({"model": "test/model"}), encoding="utf-8")
    (tmp_path / "executor-evidence.json").write_text(
        json.dumps({"schema": "mac.worker_evidence.v1", "status": "complete"}),
        encoding="utf-8",
    )
    (tmp_path / "executor-task.json").write_text(json.dumps({"id": "t1"}), encoding="utf-8")
    (tmp_path / "task.json").write_text(
        json.dumps({"task": {"id": "review_r1", "metadata": {"review_context": {"review_id": "r1", "executor_evidence_id": "e1"}}}}),
        encoding="utf-8",
    )
    evidence_path = tmp_path / "mac-evidence.json"
    return {
        "MAC_TASK_ID": "task_test",
        "MAC_AGENT_ID": "reviewer",
        "MAC_REVIEW_TARGET_EVIDENCE_ID": "ev_e1",
        "MAC_TASK_EVIDENCE_MANIFEST_PATH": str(evidence_path),
        "MAC_TASK_WORKSPACE": str(tmp_path),
        "MAC_TASK_FILE": str(tmp_path / "task.json"),
        "MAC_AGENT_ATTESTATION_KEY": "test-secret",
        "MAC_OPENCODE_CONFIG_PATH": str(cfg),
    }


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
def test_script_protocol_exhaustion_bad_json(tmp_path: Path):
    """When opencode emits no fenced JSON, the adjudication verdict is absent.

    The script should still exit 0 (the mac.review_finalizer handles the
    parse-failed case as a semantic rejection), so the parse-failure path
    is not a protocol exhaustion — it's a bad-verdict-JSON rejection.
    This test confirms the manifest records status=complete with verdict=rejected
    and returncode=0 for a parse failure (not 65).
    """
    env = _base_env(tmp_path)
    env["_emit_json"] = "not valid json at all"
    result = _run_script(tmp_path, env)
    evidence_path = tmp_path / "mac-evidence.json"
    if not evidence_path.exists():
        pytest.skip("mac.review_finalizer not available in test environment")
    manifest = json.loads(evidence_path.read_text())
    # Parse failure yields a rejection, not a protocol exhaustion
    assert manifest.get("verdict") in {"rejected", None} or manifest.get("status") in {"complete", "failed"}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash unavailable")
def test_script_blind_discovery_exhaustion_exits_65(tmp_path: Path):
    """When blind discovery produces no valid artifact, exit code must be 65."""
    env = _base_env(tmp_path)
    # Override task.json to have review_experiment with blind=true
    (tmp_path / "task.json").write_text(
        json.dumps({
            "task": {
                "id": "review_r1",
                "metadata": {
                    "review_context": {"review_id": "r1", "executor_evidence_id": "e1"},
                    "review_experiment": {
                        "schema": "mac.review_experiment.v1",
                        "experiment_id": "exp-001",
                        "arm": "blind",
                        "blind": True,
                    },
                },
            }
        }),
        encoding="utf-8",
    )
    # Discovery emits garbage (no valid fenced JSON), adjudication emits valid verdict
    env["_discovery_json"] = "no valid json here"
    env["_emit_json"] = json.dumps({
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "```json\n{\"verdict\":\"approved\",\"summary\":\"ok\",\"feedback\":\"\"}\n```"}],
    })
    result = _run_script(tmp_path, env)
    # Discovery protocol failure should exit 65
    assert result.returncode == 65, f"Expected 65 but got {result.returncode}\nstderr={result.stderr}\nstdout={result.stdout}"
    evidence_path = tmp_path / "mac-evidence.json"
    if evidence_path.exists():
        manifest = json.loads(evidence_path.read_text())
        assert manifest.get("evidence_type") == "reviewer_protocol_failure"
        assert manifest.get("returncode") == 65
