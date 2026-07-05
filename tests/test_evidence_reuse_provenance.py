from __future__ import annotations

import json

import pytest

from mac.evidence_reuse_provenance import (
    EVIDENCE_REUSE_HISTORY_EVENT,
    EVIDENCE_REUSE_PROVENANCE_KEY,
    EVIDENCE_REUSE_PROVENANCE_SCHEMA,
    build_evidence_reuse_provenance,
    normalize_evidence_reuse_metadata,
)
from mac.evidence_reuse_verifier import REUSE_VERIFIER_SCHEMA
from mac.models import ValidationError
from mac.services import ControlPlane


GOOD_SHA = "a" * 40
SECRET_REMOTE = "https://x-access-token:super-secret-token@github.com/org/repo.git"


@pytest.fixture()
def cp() -> ControlPlane:
    return ControlPlane.in_memory()


def _register_agent(cp: ControlPlane, name: str):
    machine = cp.register_machine(
        "%s-host" % name, resources={"cpu": 4, "memory_gb": 8}
    )
    return cp.register_agent(machine.id, name, capabilities=["python"])


def _repo_metadata() -> dict:
    return {
        "returncode": 0,
        "verification": {
            "schema": "mac.worker_evidence.v1",
            "status": "complete",
            "evidence_type": "repo_change",
            "repo": {
                "head_sha": GOOD_SHA,
                "pushed": True,
                "remote_ref": "refs/heads/task/example",
                "dirty": False,
                "files_changed": ["README.md"],
            },
            "tests": [{"command": "pytest", "returncode": 0}],
        },
    }


def _classifier() -> dict:
    return {
        "schema": "mac.review_failure_classification.v1",
        "failure_class": "review_clone_failed",
        "is_infrastructure": True,
        "detail": "clone failed from %s" % SECRET_REMOTE,
    }


def _verifier(ok: bool = False) -> dict:
    return {
        "schema": REUSE_VERIFIER_SCHEMA,
        "ok": ok,
        "problems": [] if ok else ["remote_sha_equality failed for %s" % SECRET_REMOTE],
        "checks": [
            {
                "name": "remote_sha_equality",
                "status": "pass" if ok else "fail",
                "reason": "remote_sha_matches" if ok else "remote_sha_mismatch",
                "detail": SECRET_REMOTE,
            }
        ],
    }


def test_build_evidence_reuse_provenance_records_required_fields_and_redacts() -> None:
    provenance = build_evidence_reuse_provenance(
        reused_evidence_id="ev_123",
        original_executor_id="agent_worker",
        original_attempt=2,
        remote_ref="refs/heads/mac/task-123",
        head_sha=GOOD_SHA,
        remote_url=SECRET_REMOTE,
        classifier_result=_classifier(),
        verifier_result=_verifier(ok=False),
        next_action="dispatch_fresh_execution",
    )

    assert provenance["schema"] == EVIDENCE_REUSE_PROVENANCE_SCHEMA
    assert provenance["reused_evidence_id"] == "ev_123"
    assert provenance["original"] == {"executor_id": "agent_worker", "attempt": 2}
    assert provenance["repo"]["remote_ref"] == "refs/heads/mac/task-123"
    assert provenance["repo"]["head_sha"] == GOOD_SHA
    assert provenance["next_action"] == "dispatch_fresh_execution"
    assert provenance["invariant_failure_reasons"]

    encoded = json.dumps(provenance, sort_keys=True)
    assert "super-secret-token" not in encoded
    assert "x-access-token:<redacted>@github.com" in encoded


def test_normalize_evidence_reuse_metadata_handles_worker_manifest_location() -> None:
    provenance = build_evidence_reuse_provenance(
        reused_evidence_id="ev_123",
        original_executor_id="agent_worker",
        original_attempt=1,
        remote_ref="refs/heads/mac/task-123",
        head_sha=GOOD_SHA,
        classifier_result=_classifier(),
        verifier_result=_verifier(ok=True),
        next_action="reuse_prior_evidence",
    )
    metadata = normalize_evidence_reuse_metadata(
        {
            "verification": {
                "schema": "mac.worker_evidence.v1",
                "status": "complete",
                "evidence_type": "no_change",
                EVIDENCE_REUSE_PROVENANCE_KEY: provenance,
            }
        }
    )

    stored = metadata["verification"][EVIDENCE_REUSE_PROVENANCE_KEY]
    assert stored["schema"] == EVIDENCE_REUSE_PROVENANCE_SCHEMA
    assert stored["verifier"]["ok"] is True
    assert stored["invariant_failure_reasons"] == []


def test_normalize_evidence_reuse_provenance_rejects_failed_without_reasons() -> None:
    provenance = {
        "schema": EVIDENCE_REUSE_PROVENANCE_SCHEMA,
        "reused_evidence_id": "ev_123",
        "original": {"executor_id": "agent_worker", "attempt": 1},
        "repo": {"remote_ref": "refs/heads/mac/task-123", "head_sha": GOOD_SHA},
        "classifier": _classifier(),
        "verifier": {"schema": REUSE_VERIFIER_SCHEMA, "ok": False, "problems": []},
        "invariant_failure_reasons": [],
        "next_action": "dispatch_fresh_execution",
    }

    with pytest.raises(ValidationError, match="requires invariant_failure_reasons"):
        normalize_evidence_reuse_metadata({EVIDENCE_REUSE_PROVENANCE_KEY: provenance})


def test_control_plane_records_reuse_provenance_in_history_and_evidence(cp) -> None:
    worker = _register_agent(cp, "reuse-worker")
    task = cp.create_task("reuse provenance", required_capabilities=["python"])
    cp.claim_task(task.id, worker.id)
    cp.start_task(task.id, worker.id)
    evidence = cp.add_evidence(
        task.id,
        "test",
        "artifact://executor",
        "executor evidence",
        worker.id,
        metadata=_repo_metadata(),
        sync_beads=False,
    )

    provenance = cp.record_evidence_reuse_decision(
        task.id,
        evidence.id,
        actor="review-finalizer",
        classifier_result=_classifier(),
        verifier_result=_verifier(ok=True),
        next_action="reuse_prior_evidence",
        original_attempt=task.attempt_count,
    )

    reused = cp.add_evidence(
        task.id,
        "log",
        "artifact://reuse",
        "reuse decision",
        worker.id,
        metadata={
            "verification": {
                "schema": "mac.worker_evidence.v1",
                "status": "complete",
                "evidence_type": "no_change",
                EVIDENCE_REUSE_PROVENANCE_KEY: provenance,
            }
        },
        sync_beads=False,
    )

    detail = cp.task_detail(task.id)
    event = [
        item
        for item in detail["history"]
        if item["event_type"] == EVIDENCE_REUSE_HISTORY_EVENT
    ][0]
    assert (
        event["detail"][EVIDENCE_REUSE_PROVENANCE_KEY]["reused_evidence_id"]
        == evidence.id
    )
    assert (
        event["detail"][EVIDENCE_REUSE_PROVENANCE_KEY]["original"]["executor_id"]
        == worker.id
    )

    stored_reuse = [item for item in detail["evidence"] if item["id"] == reused.id][
        0
    ]["metadata"]["verification"][EVIDENCE_REUSE_PROVENANCE_KEY]
    assert stored_reuse["next_action"] == "reuse_prior_evidence"
    assert stored_reuse["repo"]["remote_ref"] == "refs/heads/task/example"
