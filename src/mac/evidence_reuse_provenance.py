"""Durable provenance records for evidence reuse decisions."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from mac.evidence_validators import GIT_SHA_RE
from mac.gitops import redact_git_remote_auth_in_text
from mac.models import JsonDict, ValidationError, ensure_json_object

EVIDENCE_REUSE_PROVENANCE_SCHEMA = "mac.evidence_reuse_provenance.v1"
EVIDENCE_REUSE_PROVENANCE_KEY = "evidence_reuse"
EVIDENCE_REUSE_HISTORY_EVENT = "task.evidence_reuse_decision"


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_git_remote_auth_in_text(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_value(item) for key, item in value.items()}
    return value


def _object_from_result(value: Any, field: str) -> JsonDict:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    elif hasattr(value, "_asdict") and callable(value._asdict):
        value = value._asdict()
    if not isinstance(value, dict):
        raise ValidationError("%s must be an object" % field)
    return ensure_json_object(_redact_value(value))


def _required_string(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            "evidence reuse provenance %s must be a non-empty string" % key
        )
    return redact_git_remote_auth_in_text(value.strip())


def _required_attempt(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("evidence reuse provenance original.attempt must be an integer")
    try:
        attempt = int(value)
    except (TypeError, ValueError):
        raise ValidationError("evidence reuse provenance original.attempt must be an integer")
    if attempt < 0:
        raise ValidationError("evidence reuse provenance original.attempt must be >= 0")
    return attempt


def normalize_evidence_reuse_provenance(raw: Any) -> JsonDict:
    """Validate and return the canonical, credential-redacted reuse record."""

    if not isinstance(raw, dict):
        raise ValidationError("evidence reuse provenance must be an object")
    data = ensure_json_object(_redact_value(raw))
    schema = str(data.get("schema") or "").strip()
    if schema != EVIDENCE_REUSE_PROVENANCE_SCHEMA:
        raise ValidationError(
            "evidence reuse provenance schema must be %s"
            % EVIDENCE_REUSE_PROVENANCE_SCHEMA
        )

    original = data.get("original")
    if not isinstance(original, dict):
        raise ValidationError("evidence reuse provenance original must be an object")
    repo = data.get("repo")
    if not isinstance(repo, dict):
        raise ValidationError("evidence reuse provenance repo must be an object")
    classifier = data.get("classifier")
    if not isinstance(classifier, dict):
        raise ValidationError("evidence reuse provenance classifier must be an object")
    verifier = data.get("verifier")
    if not isinstance(verifier, dict):
        raise ValidationError("evidence reuse provenance verifier must be an object")

    head_sha = str(repo.get("head_sha") or "").strip()
    if not GIT_SHA_RE.match(head_sha):
        raise ValidationError("evidence reuse provenance repo.head_sha must be a git SHA")

    verifier_ok = verifier.get("ok")
    if not isinstance(verifier_ok, bool):
        raise ValidationError("evidence reuse provenance verifier.ok must be a boolean")

    failures = data.get("invariant_failure_reasons")
    if failures is None:
        failures = (
            verifier.get("problems")
            if isinstance(verifier.get("problems"), list)
            else []
        )
    if not isinstance(failures, list) or any(
        not isinstance(item, str) for item in failures
    ):
        raise ValidationError(
            "evidence reuse provenance invariant_failure_reasons must be a list of strings"
        )
    if verifier_ok is False and not [item for item in failures if item.strip()]:
        raise ValidationError(
            "failed evidence reuse provenance requires invariant_failure_reasons"
        )

    return {
        "schema": EVIDENCE_REUSE_PROVENANCE_SCHEMA,
        "reused_evidence_id": _required_string(data, "reused_evidence_id"),
        "original": {
            "executor_id": _required_string(original, "executor_id"),
            "attempt": _required_attempt(original.get("attempt")),
        },
        "repo": {
            "remote_ref": _required_string(repo, "remote_ref"),
            "head_sha": head_sha,
            **(
                {
                    "remote_url": redact_git_remote_auth_in_text(
                        str(repo.get("remote_url") or "").strip()
                    )
                }
                if str(repo.get("remote_url") or "").strip()
                else {}
            ),
        },
        "classifier": ensure_json_object(classifier),
        "verifier": ensure_json_object(verifier),
        "invariant_failure_reasons": [
            redact_git_remote_auth_in_text(item.strip())
            for item in failures
            if item.strip()
        ],
        "next_action": _required_string(data, "next_action"),
    }


def build_evidence_reuse_provenance(
    *,
    reused_evidence_id: str,
    original_executor_id: str,
    original_attempt: int,
    remote_ref: str,
    head_sha: str,
    classifier_result: Mapping[str, Any],
    verifier_result: Any,
    next_action: str,
    invariant_failure_reasons: Optional[list[str]] = None,
    remote_url: Optional[str] = None,
) -> JsonDict:
    """Construct the shared worker-evidence/task-history reuse provenance shape."""

    classifier = _object_from_result(classifier_result, "classifier_result")
    verifier = _object_from_result(verifier_result, "verifier_result")
    failures = invariant_failure_reasons
    if failures is None and isinstance(verifier.get("problems"), list):
        failures = [str(item) for item in verifier.get("problems") or []]
    record: Dict[str, Any] = {
        "schema": EVIDENCE_REUSE_PROVENANCE_SCHEMA,
        "reused_evidence_id": reused_evidence_id,
        "original": {
            "executor_id": original_executor_id,
            "attempt": original_attempt,
        },
        "repo": {
            "remote_ref": remote_ref,
            "head_sha": head_sha,
            **({"remote_url": remote_url} if remote_url else {}),
        },
        "classifier": classifier,
        "verifier": verifier,
        "invariant_failure_reasons": failures or [],
        "next_action": next_action,
    }
    return normalize_evidence_reuse_provenance(record)


def normalize_evidence_reuse_metadata(metadata: Mapping[str, Any]) -> JsonDict:
    """Normalize provenance when it appears in evidence metadata.

    Worker manifests carry the record at
    ``metadata["verification"]["evidence_reuse"]``.  A top-level
    ``metadata["evidence_reuse"]`` is also normalized for log-style evidence
    that still needs to expose the same durable shape.
    """

    data = ensure_json_object(dict(metadata))
    if EVIDENCE_REUSE_PROVENANCE_KEY in data:
        data[EVIDENCE_REUSE_PROVENANCE_KEY] = normalize_evidence_reuse_provenance(
            data[EVIDENCE_REUSE_PROVENANCE_KEY]
        )
    verification = data.get("verification")
    if isinstance(verification, dict) and EVIDENCE_REUSE_PROVENANCE_KEY in verification:
        normalized_verification = ensure_json_object(dict(verification))
        normalized_verification[EVIDENCE_REUSE_PROVENANCE_KEY] = (
            normalize_evidence_reuse_provenance(
                normalized_verification[EVIDENCE_REUSE_PROVENANCE_KEY]
            )
        )
        data["verification"] = normalized_verification
    return data
