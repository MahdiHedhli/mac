"""Tests for the bounded review-phase budget and tracker capability.

Covers:
 - ReviewPhaseBudget construction (iteration-based, time-based, both, defaults)
 - ReviewPhaseTracker exploration control (consume_iteration, exploration_deadline_passed, should_finalize)
 - Forced finalization tracking and trigger reason recording
 - Phase outcome classification (complete, exhaustion, forced+missing)
 - Telemetry dict contents and schema
 - budget_from_task_metadata helper (with / without metadata)
 - classify_review_phase_failure verdict isolation (never 'rejected')
 - Integration with task_executor prompt builders (build_review_prompt, build_blind_review_discovery_prompt)
 - Integration with _blind_review_protocol (phase_tracker kwarg)
 - Regression: missing discovery output classified as protocol_exhaustion not rejection
 - Regression: missing adjudication verdict classified as protocol_exhaustion not rejection
 - Regression: executor attempt_count unaffected by reviewer protocol failure
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from mac.review_phase_budget import (
    REASON_COMPLETE,
    REASON_EXHAUSTION,
    TELEMETRY_SCHEMA,
    ReviewPhaseBudget,
    ReviewPhaseTracker,
    budget_from_task_metadata,
    classify_review_phase_failure,
)


# ---------------------------------------------------------------------------
# ReviewPhaseBudget construction
# ---------------------------------------------------------------------------


class TestReviewPhaseBudgetConstruction:
    def test_iteration_only_defaults(self) -> None:
        b = ReviewPhaseBudget(total_iterations=10, finalization_reserve_iterations=2)
        assert b.total_iterations == 10
        assert b.finalization_reserve_iterations == 2
        assert b.total_seconds is None
        assert b.finalization_reserve_seconds == 0.0
        assert b.phase == "adjudication"

    def test_time_only_defaults(self) -> None:
        b = ReviewPhaseBudget(total_seconds=60.0, finalization_reserve_seconds=10.0)
        assert b.total_iterations is None
        assert b.finalization_reserve_iterations == 0
        assert b.total_seconds == 60.0
        assert b.finalization_reserve_seconds == 10.0

    def test_both_dimensions(self) -> None:
        b = ReviewPhaseBudget(
            total_iterations=20,
            finalization_reserve_iterations=4,
            total_seconds=120.0,
            finalization_reserve_seconds=20.0,
            phase="discovery",
            runtime_id="hermes",
            executor_id="agent_test",
            model_route="inference-hub/claude",
            source_revision="abc123",
        )
        assert b.total_iterations == 20
        assert b.total_seconds == 120.0
        assert b.phase == "discovery"
        assert b.runtime_id == "hermes"
        assert b.executor_id == "agent_test"
        assert b.model_route == "inference-hub/claude"
        assert b.source_revision == "abc123"

    def test_unbounded_budget(self) -> None:
        b = ReviewPhaseBudget()
        assert b.total_iterations is None
        assert b.total_seconds is None
        assert b.finalization_reserve_iterations == 0
        assert b.finalization_reserve_seconds == 0.0

    def test_invalid_total_iterations(self) -> None:
        with pytest.raises(ValueError, match="total_iterations"):
            ReviewPhaseBudget(total_iterations=0)

    def test_invalid_finalization_reserve_iterations(self) -> None:
        with pytest.raises(ValueError, match="finalization_reserve_iterations"):
            ReviewPhaseBudget(finalization_reserve_iterations=-1)

    def test_invalid_total_seconds(self) -> None:
        with pytest.raises(ValueError, match="total_seconds"):
            ReviewPhaseBudget(total_seconds=0.0)

    def test_invalid_finalization_reserve_seconds(self) -> None:
        with pytest.raises(ValueError, match="finalization_reserve_seconds"):
            ReviewPhaseBudget(finalization_reserve_seconds=-1.0)

    def test_from_max_iterations_derives_reserve(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(10, reserve_fraction=0.3)
        assert b.total_iterations == 10
        assert b.finalization_reserve_iterations == 3  # floor(10 * 0.3)

    def test_from_max_iterations_minimum_reserve_is_1(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(1)
        assert b.finalization_reserve_iterations == 1

    def test_from_max_iterations_kwargs_forwarded(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(
            12,
            phase="discovery",
            runtime_id="opencode",
            executor_id="agent_x",
            model_route="hub/gpt4",
            source_revision="deadbeef",
        )
        assert b.phase == "discovery"
        assert b.runtime_id == "opencode"
        assert b.executor_id == "agent_x"

    def test_from_max_seconds_derives_reserve(self) -> None:
        b = ReviewPhaseBudget.from_max_seconds(100.0, reserve_fraction=0.25)
        assert b.total_seconds == 100.0
        assert b.finalization_reserve_seconds == 25.0

    def test_from_max_seconds_kwargs_forwarded(self) -> None:
        b = ReviewPhaseBudget.from_max_seconds(
            60.0,
            phase="discovery",
            runtime_id="k8s",
        )
        assert b.phase == "discovery"
        assert b.runtime_id == "k8s"


# ---------------------------------------------------------------------------
# ReviewPhaseTracker — exploration control
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerExploration:
    def test_consume_iteration_within_budget(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=1)
        t = ReviewPhaseTracker(b)
        for _ in range(5):
            assert t.consume_iteration() is True
        # Exhausted
        assert t.consume_iteration() is False

    def test_consume_iteration_unbounded(self) -> None:
        b = ReviewPhaseBudget()
        t = ReviewPhaseTracker(b)
        for _ in range(1000):
            assert t.consume_iteration() is True
        assert t.consumed_iterations == 1000

    def test_remaining_iterations(self) -> None:
        b = ReviewPhaseBudget(total_iterations=8, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        t.consume_iteration()
        assert t.remaining_iterations == 6

    def test_remaining_iterations_unbounded(self) -> None:
        b = ReviewPhaseBudget()
        t = ReviewPhaseTracker(b)
        assert t.remaining_iterations is None

    def test_remaining_seconds_unbounded(self) -> None:
        b = ReviewPhaseBudget()
        t = ReviewPhaseTracker(b)
        assert t.remaining_seconds is None

    def test_remaining_seconds_decreases(self) -> None:
        b = ReviewPhaseBudget(total_seconds=9999.0, finalization_reserve_seconds=100.0)
        t = ReviewPhaseTracker(b)
        rem = t.remaining_seconds
        assert rem is not None
        assert rem > 9000.0  # should be nearly 9999 at start

    def test_exploration_deadline_false_before_limit(self) -> None:
        b = ReviewPhaseBudget(total_iterations=9999, finalization_reserve_iterations=100)
        t = ReviewPhaseTracker(b)
        # Only consumed 0, deadline should be far away
        assert t.exploration_deadline_passed() is False

    def test_exploration_deadline_iteration_based(self) -> None:
        b = ReviewPhaseBudget(total_iterations=10, finalization_reserve_iterations=3)
        t = ReviewPhaseTracker(b)
        # Consume until 7 used => remaining == 3 => at reserve threshold
        for _ in range(7):
            t.consume_iteration()
        assert t.exploration_deadline_passed() is True

    def test_exploration_deadline_time_based(self) -> None:
        b = ReviewPhaseBudget(total_seconds=0.01, finalization_reserve_seconds=0.005)
        t = ReviewPhaseTracker(b)
        time.sleep(0.02)  # exceed budget
        assert t.exploration_deadline_passed() is True

    def test_should_finalize_sets_forced_flag(self) -> None:
        b = ReviewPhaseBudget(total_iterations=3, finalization_reserve_iterations=3)
        t = ReviewPhaseTracker(b)
        # Reserve == total so finalize immediately
        assert t.should_finalize() is True
        # Flag is now set
        assert t._forced_finalization_ran is True

    def test_should_finalize_records_trigger_once(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        t.consume_iteration()
        t.consume_iteration()  # remaining == 2 == reserve
        assert t.should_finalize() is True
        trigger = t._finalization_trigger
        assert "iteration_reserve" in trigger
        # Calling again doesn't change trigger
        t.should_finalize()
        assert t._finalization_trigger == trigger

    def test_should_finalize_false_early(self) -> None:
        b = ReviewPhaseBudget(total_iterations=100, finalization_reserve_iterations=5)
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        assert t.should_finalize() is False
        assert t._forced_finalization_ran is False

    def test_time_trigger_in_finalization_trigger(self) -> None:
        b = ReviewPhaseBudget(total_seconds=0.001, finalization_reserve_seconds=0.0005)
        t = ReviewPhaseTracker(b)
        time.sleep(0.002)
        t.should_finalize()
        assert "time_reserve" in t._finalization_trigger


# ---------------------------------------------------------------------------
# ReviewPhaseTracker — phase outcome classification
# ---------------------------------------------------------------------------


class TestReviewPhaseTrackerOutcomes:
    def test_complete_when_artifact_valid(self) -> None:
        b = ReviewPhaseBudget(total_iterations=10, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        reason = t.record_phase_end(artifact_present=True, artifact_valid=True)
        assert reason == REASON_COMPLETE
        assert t.is_complete() is True
        assert t.is_exhausted() is False

    def test_exhaustion_when_artifact_missing(self) -> None:
        b = ReviewPhaseBudget(total_iterations=10, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        reason = t.record_phase_end(artifact_present=False, artifact_valid=False)
        assert reason == REASON_EXHAUSTION
        assert t.is_exhausted() is True
        assert t.is_complete() is False

    def test_exhaustion_when_artifact_present_but_invalid(self) -> None:
        b = ReviewPhaseBudget(total_iterations=10, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        reason = t.record_phase_end(artifact_present=True, artifact_valid=False)
        assert reason == REASON_EXHAUSTION

    def test_exhaustion_after_forced_finalization_still_missing(self) -> None:
        b = ReviewPhaseBudget(total_iterations=3, finalization_reserve_iterations=3)
        t = ReviewPhaseTracker(b)
        t.should_finalize()  # triggers forced finalization
        assert t._forced_finalization_ran is True
        reason = t.record_phase_end(artifact_present=False, artifact_valid=False)
        assert reason == REASON_EXHAUSTION

    def test_complete_after_forced_finalization_success(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        t.consume_iteration()
        t.consume_iteration()
        t.should_finalize()  # remaining == 2 == reserve
        reason = t.record_phase_end(artifact_present=True, artifact_valid=True)
        assert reason == REASON_COMPLETE
        assert t.is_complete() is True

    def test_elapsed_seconds_recorded(self) -> None:
        b = ReviewPhaseBudget(total_seconds=10.0, finalization_reserve_seconds=1.0)
        t = ReviewPhaseTracker(b)
        time.sleep(0.01)
        t.record_phase_end(artifact_present=True, artifact_valid=True)
        assert t.elapsed_seconds >= 0.005

    def test_add_note_appears_in_telemetry(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5)
        t = ReviewPhaseTracker(b)
        t.add_note("debug note A")
        t.add_note("debug note B")
        t.record_phase_end(artifact_present=True, artifact_valid=True)
        tel = t.telemetry()
        assert "debug note A" in tel["notes"]
        assert "debug note B" in tel["notes"]


# ---------------------------------------------------------------------------
# Telemetry dict
# ---------------------------------------------------------------------------


class TestTelemetry:
    def test_telemetry_schema(self) -> None:
        b = ReviewPhaseBudget(
            total_iterations=12,
            finalization_reserve_iterations=2,
            phase="discovery",
            runtime_id="hermes",
            executor_id="agent_natasha",
            model_route="inference-hub/claude-sonnet",
            source_revision="abcdef01",
        )
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        t.record_phase_end(artifact_present=True, artifact_valid=True)
        tel = t.telemetry()
        assert tel["schema"] == TELEMETRY_SCHEMA
        assert tel["phase"] == "discovery"
        assert tel["runtime_id"] == "hermes"
        assert tel["executor_id"] == "agent_natasha"
        assert tel["model_route"] == "inference-hub/claude-sonnet"
        assert tel["source_revision"] == "abcdef01"
        assert tel["consumed_iterations"] == 1
        assert tel["artifact_present"] is True
        assert tel["artifact_valid"] is True
        assert tel["complete"] is True
        assert tel["protocol_exhaustion"] is False
        assert tel["forced_finalization_ran"] is False
        assert tel["budget"]["total_iterations"] == 12
        assert tel["budget"]["finalization_reserve_iterations"] == 2

    def test_telemetry_exhaustion_fields(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        for _ in range(3):
            t.consume_iteration()
        t.should_finalize()
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        tel = t.telemetry()
        assert tel["protocol_exhaustion"] is True
        assert tel["complete"] is False
        assert tel["forced_finalization_ran"] is True
        assert "iteration_reserve" in tel["finalization_trigger"]

    def test_telemetry_is_json_serialisable(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(10, phase="adjudication")
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=True, artifact_valid=True)
        tel = t.telemetry()
        # Should not raise
        json.dumps(tel)


# ---------------------------------------------------------------------------
# budget_from_task_metadata
# ---------------------------------------------------------------------------


class TestBudgetFromTaskMetadata:
    def _task(self, **meta: Any) -> Dict[str, Any]:
        return {"id": "task_test", "metadata": meta}

    def test_review_max_iterations_used_for_review_tasks(self) -> None:
        task = self._task(
            review_context={"executor_evidence_id": "ev"},
            review_max_iterations=12,
        )
        b = budget_from_task_metadata(task, "discovery")
        assert b.total_iterations == 12
        assert b.finalization_reserve_iterations >= 1

    def test_max_iterations_used_for_non_review_tasks(self) -> None:
        task = self._task(max_iterations=20)
        b = budget_from_task_metadata(task, "adjudication")
        assert b.total_iterations == 20

    def test_runtime_fallback(self) -> None:
        task = self._task(
            review_context={"executor_evidence_id": "ev"},
            runtime={"review_max_iterations": 8},
        )
        b = budget_from_task_metadata(task, "discovery")
        assert b.total_iterations == 8

    def test_invalid_iteration_ignored(self) -> None:
        task = self._task(review_max_iterations="bad")
        b = budget_from_task_metadata(task, "adjudication")
        assert b.total_iterations is None

    def test_out_of_range_iteration_ignored(self) -> None:
        task = self._task(review_max_iterations=999)
        b = budget_from_task_metadata(task, "adjudication")
        assert b.total_iterations is None

    def test_zero_iteration_ignored(self) -> None:
        task = self._task(review_max_iterations=0)
        b = budget_from_task_metadata(task, "adjudication")
        assert b.total_iterations is None

    def test_default_total_iterations_applied(self) -> None:
        task: Dict[str, Any] = {}
        b = budget_from_task_metadata(task, "adjudication", default_total_iterations=30)
        assert b.total_iterations == 30

    def test_identity_kwargs_forwarded(self) -> None:
        task = self._task(review_max_iterations=10)
        b = budget_from_task_metadata(
            task,
            "discovery",
            runtime_id="hermes",
            executor_id="agent_bullwinkle",
            model_route="hub/claude",
            source_revision="cafebabe",
        )
        assert b.runtime_id == "hermes"
        assert b.executor_id == "agent_bullwinkle"
        assert b.model_route == "hub/claude"
        assert b.source_revision == "cafebabe"

    def test_non_dict_task_returns_unbounded(self) -> None:
        b = budget_from_task_metadata("not-a-dict", "discovery")  # type: ignore[arg-type]
        assert b.total_iterations is None

    def test_none_metadata_returns_unbounded(self) -> None:
        task: Dict[str, Any] = {"id": "task_test", "metadata": None}
        b = budget_from_task_metadata(task, "discovery")
        assert b.total_iterations is None

    def test_phase_forwarded_to_budget(self) -> None:
        task = self._task(review_max_iterations=5)
        b = budget_from_task_metadata(task, "discovery")
        assert b.phase == "discovery"

    def test_custom_reserve_fraction(self) -> None:
        task = self._task(
            review_context={"executor_evidence_id": "ev"},
            review_max_iterations=10,
        )
        b = budget_from_task_metadata(task, "adjudication", default_reserve_fraction=0.5)
        assert b.finalization_reserve_iterations == 5


# ---------------------------------------------------------------------------
# classify_review_phase_failure
# ---------------------------------------------------------------------------


class TestClassifyReviewPhaseFailure:
    def test_verdict_is_never_rejected(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        assert failure["verdict"] == "reviewer_protocol_failure"
        assert failure["verdict"] != "rejected"

    def test_failure_contains_phase_and_reason(self) -> None:
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=2, phase="discovery")
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        assert failure["phase"] == "discovery"
        assert failure["failure_reason"] == REASON_EXHAUSTION

    def test_failure_embeds_telemetry(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(10, phase="adjudication")
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        assert "telemetry" in failure
        assert failure["telemetry"]["schema"] == TELEMETRY_SCHEMA

    def test_failure_records_consumed_and_elapsed(self) -> None:
        b = ReviewPhaseBudget(total_iterations=8, finalization_reserve_iterations=2)
        t = ReviewPhaseTracker(b)
        t.consume_iteration()
        t.consume_iteration()
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        assert failure["consumed_iterations"] == 2
        assert failure["elapsed_seconds"] >= 0.0

    def test_schema_is_set(self) -> None:
        b = ReviewPhaseBudget()
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=True, artifact_valid=True)
        failure = classify_review_phase_failure(t)
        assert failure["schema"] == "mac.review_phase_failure.v1"


# ---------------------------------------------------------------------------
# Integration: build_review_prompt with phase_budget
# ---------------------------------------------------------------------------


class TestBuildReviewPromptIntegration:
    def _task(self, **meta: Any) -> Dict[str, Any]:
        return {"id": "task_test", "metadata": meta}

    def test_no_budget_unchanged(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task()
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        prompt = build_review_prompt(task, tmp_path, rc)
        assert "bounded budget" not in prompt
        assert "mac-evidence.json" in prompt

    def test_iteration_budget_injected(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task()
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        b = ReviewPhaseBudget(total_iterations=12, finalization_reserve_iterations=2)
        prompt = build_review_prompt(task, tmp_path, rc, phase_budget=b)
        assert "iteration budget=12, reserve=2" in prompt
        assert "reviewer_protocol_failure" in prompt
        assert "NOT as a code rejection" in prompt

    def test_time_budget_injected(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task()
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        b = ReviewPhaseBudget(total_seconds=300.0, finalization_reserve_seconds=60.0)
        prompt = build_review_prompt(task, tmp_path, rc, phase_budget=b)
        assert "time budget=300s, reserve=60s" in prompt

    def test_both_budget_dimensions_injected(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task()
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        b = ReviewPhaseBudget(
            total_iterations=10,
            finalization_reserve_iterations=2,
            total_seconds=120.0,
            finalization_reserve_seconds=20.0,
        )
        prompt = build_review_prompt(task, tmp_path, rc, phase_budget=b)
        assert "iteration budget=10, reserve=2" in prompt
        assert "time budget=120s, reserve=20s" in prompt

    def test_budget_note_before_summary_markers(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task()
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=1)
        prompt = build_review_prompt(task, tmp_path, rc, phase_budget=b)
        budget_pos = prompt.index("bounded budget")
        summary_pos = prompt.index("MAC TASK SUMMARY")
        assert budget_pos < summary_pos

    def test_blind_adjudication_still_has_blind_instructions(self, tmp_path: Path) -> None:
        from mac.task_executor import build_review_prompt

        task = self._task(
            review_experiment={
                "schema": "mac.review_experiment.v1",
                "experiment_id": "exp-1",
                "arm": "blind",
                "blind": True,
            }
        )
        rc = {"executor_evidence_id": "ev", "review_id": "rev"}
        b = ReviewPhaseBudget(total_iterations=12, finalization_reserve_iterations=2)
        prompt = build_review_prompt(task, tmp_path, rc, phase_budget=b)
        assert "adjudication phase" in prompt
        assert "review-independent-findings.json" in prompt


# ---------------------------------------------------------------------------
# Integration: build_blind_review_discovery_prompt with phase_budget
# ---------------------------------------------------------------------------


class TestBuildBlindReviewDiscoveryPromptIntegration:
    def _assignment(self) -> Dict[str, Any]:
        return {
            "schema": "mac.review_experiment.v1",
            "experiment_id": "exp-blind-1",
            "arm": "blind",
            "blind": True,
        }

    def test_no_budget_unchanged(self, tmp_path: Path) -> None:
        from mac.task_executor import build_blind_review_discovery_prompt

        prompt = build_blind_review_discovery_prompt({}, tmp_path, self._assignment())
        assert "bounded budget" not in prompt
        assert "review-independent-findings.json" in prompt

    def test_iteration_budget_injected(self, tmp_path: Path) -> None:
        from mac.task_executor import build_blind_review_discovery_prompt

        b = ReviewPhaseBudget(total_iterations=8, finalization_reserve_iterations=2)
        prompt = build_blind_review_discovery_prompt(
            {}, tmp_path, self._assignment(), phase_budget=b
        )
        assert "iteration budget=8, reserve=2" in prompt
        assert "reviewer_protocol_failure" in prompt
        assert "NOT as a code rejection" in prompt

    def test_time_budget_injected(self, tmp_path: Path) -> None:
        from mac.task_executor import build_blind_review_discovery_prompt

        b = ReviewPhaseBudget(total_seconds=200.0, finalization_reserve_seconds=40.0)
        prompt = build_blind_review_discovery_prompt(
            {}, tmp_path, self._assignment(), phase_budget=b
        )
        assert "time budget=200s, reserve=40s" in prompt

    def test_budget_note_before_last_instruction(self, tmp_path: Path) -> None:
        from mac.task_executor import build_blind_review_discovery_prompt

        b = ReviewPhaseBudget(total_iterations=6, finalization_reserve_iterations=1)
        prompt = build_blind_review_discovery_prompt(
            {}, tmp_path, self._assignment(), phase_budget=b
        )
        # The budget note should appear before the final "Read the original task" line.
        # "executor-task.json" appears both early (Section 2) and at the end (last section).
        # Verify the budget note is between the discovery instruction and the final line.
        budget_pos = prompt.index("bounded budget")
        # Find the LAST occurrence of executor-task.json (the final instruction)
        last_task_json_pos = prompt.rfind("executor-task.json")
        assert budget_pos < last_task_json_pos

    def test_no_evidence_instruction_present(self, tmp_path: Path) -> None:
        from mac.task_executor import build_blind_review_discovery_prompt

        b = ReviewPhaseBudget(total_iterations=5, finalization_reserve_iterations=1)
        prompt = build_blind_review_discovery_prompt(
            {}, tmp_path, self._assignment(), phase_budget=b
        )
        # The discovery prompt must include the instruction that executor-evidence.json is withheld
        assert "executor-evidence.json" in prompt
        # The prompt must include the instruction NOT to create mac-evidence.json
        assert "Do not create mac-evidence.json" in prompt


# ---------------------------------------------------------------------------
# Integration: _blind_review_protocol with phase_tracker
# ---------------------------------------------------------------------------


class TestBlindReviewProtocolWithTracker:
    def _assignment(self) -> Dict[str, Any]:
        return {"experiment_id": "exp-test", "arm": "blind", "blind": True}

    def _fake_result(self, returncode: int = 0) -> Any:
        return SimpleNamespace(returncode=returncode, stdout="stdout text", stderr="")

    def _write_valid_findings(self, workspace: Path, assignment: Dict[str, Any]) -> None:
        findings = {
            "schema": "mac.independent_review_findings.v1",
            "experiment_id": assignment["experiment_id"],
            "arm": assignment["arm"],
            "findings": [],
            "no_findings_reason": "no defects found",
        }
        (workspace / "review-independent-findings.json").write_text(
            json.dumps(findings), encoding="utf-8"
        )

    def test_without_tracker_behaves_as_before(self, tmp_path: Path) -> None:
        from mac.task_executor import _blind_review_protocol

        assignment = self._assignment()
        self._write_valid_findings(tmp_path, assignment)
        result = _blind_review_protocol(
            tmp_path,
            assignment,
            self._fake_result(0),
            duration_ms=123.0,
            evidence_hidden=True,
        )
        assert result["schema"] == "mac.review_protocol.v1"
        assert result["protocol_compliant"] is True
        assert "phase_telemetry" not in result

    def test_tracker_records_complete_outcome(self, tmp_path: Path) -> None:
        from mac.task_executor import _blind_review_protocol

        assignment = self._assignment()
        self._write_valid_findings(tmp_path, assignment)
        b = ReviewPhaseBudget.from_max_iterations(12, phase="discovery")
        tracker = ReviewPhaseTracker(b)
        result = _blind_review_protocol(
            tmp_path,
            assignment,
            self._fake_result(0),
            duration_ms=450.0,
            evidence_hidden=True,
            phase_tracker=tracker,
        )
        assert result["schema"] == "mac.review_protocol.v1"
        assert result["protocol_compliant"] is True
        assert "phase_telemetry" in result
        tel = result["phase_telemetry"]
        assert tel["schema"] == TELEMETRY_SCHEMA
        assert tel["complete"] is True
        assert tel["artifact_valid"] is True

    def test_tracker_records_exhaustion_when_findings_missing(self, tmp_path: Path) -> None:
        from mac.task_executor import _blind_review_protocol

        assignment = self._assignment()
        # No findings file written
        b = ReviewPhaseBudget.from_max_iterations(12, phase="discovery")
        tracker = ReviewPhaseTracker(b)
        result = _blind_review_protocol(
            tmp_path,
            assignment,
            self._fake_result(0),
            duration_ms=450.0,
            evidence_hidden=True,
            phase_tracker=tracker,
        )
        # protocol_exhaustion should be set and compliant should be False
        assert result.get("protocol_exhaustion") is True
        assert result["protocol_compliant"] is False
        tel = result["phase_telemetry"]
        assert tel["protocol_exhaustion"] is True

    def test_exhaustion_never_implies_code_rejection(self, tmp_path: Path) -> None:
        """Regression: missing discovery output must never become a semantic rejection."""
        from mac.task_executor import _blind_review_protocol

        assignment = self._assignment()
        b = ReviewPhaseBudget.from_max_iterations(5, phase="discovery")
        tracker = ReviewPhaseTracker(b)
        result = _blind_review_protocol(
            tmp_path,
            assignment,
            self._fake_result(1),  # non-zero return
            duration_ms=100.0,
            evidence_hidden=True,
            phase_tracker=tracker,
        )
        # The result must never carry 'verdict=rejected' — that's a semantic verdict
        assert "verdict" not in result
        # The failure reason must be protocol-scoped
        tel = result.get("phase_telemetry", {})
        if tel:
            assert tel["failure_reason"] != "rejected"

    def test_tracker_forced_finalization_reflected(self, tmp_path: Path) -> None:
        from mac.task_executor import _blind_review_protocol

        assignment = self._assignment()
        b = ReviewPhaseBudget(total_iterations=3, finalization_reserve_iterations=3)
        tracker = ReviewPhaseTracker(b)
        tracker.should_finalize()  # simulate forced finalization
        self._write_valid_findings(tmp_path, assignment)  # but findings were written
        result = _blind_review_protocol(
            tmp_path,
            assignment,
            self._fake_result(0),
            duration_ms=50.0,
            evidence_hidden=True,
            phase_tracker=tracker,
        )
        tel = result["phase_telemetry"]
        assert tel["forced_finalization_ran"] is True
        assert tel["complete"] is True


# ---------------------------------------------------------------------------
# Regression: executor attempt_count unaffected by reviewer protocol failure
# ---------------------------------------------------------------------------


class TestAttemptCountIsolation:
    """Reviewer protocol failures must never re-execute executor work."""

    def test_attempt_count_not_incremented_by_protocol_failure(self) -> None:
        """classify_review_phase_failure never includes attempt_count modification."""
        b = ReviewPhaseBudget.from_max_iterations(8, phase="adjudication")
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        # The failure record must not contain any retry/attempt fields
        assert "attempt_count" not in failure
        assert "retry" not in str(failure)
        assert failure["verdict"] == "reviewer_protocol_failure"

    def test_protocol_exhaustion_verdict_is_distinct_from_rejected(self) -> None:
        b = ReviewPhaseBudget.from_max_iterations(5)
        t = ReviewPhaseTracker(b)
        t.record_phase_end(artifact_present=False, artifact_valid=False)
        failure = classify_review_phase_failure(t)
        assert failure["verdict"] != "rejected"
        assert "protocol" in failure["verdict"]
