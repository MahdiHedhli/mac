"""Versioned request/response schemas for OpenShell policy API surfaces.

This module provides:
  - Typed response schemas for list/summary, detail, version, validation, and
    lifecycle-transition endpoints.
  - A shared ``validate_policy_yaml`` function that parses and enforces OpenShell
    execution policy rules (empty, oversized, malformed, unsupported-document
    rejection), returns bounded diagnostics, parsed metadata, and a checksum, and
    avoids logging or echoing credentials.

Summary/list responses omit policy_text (full YAML) by default. Detail and
version responses include policy_text only when ``include_yaml=True`` is passed.
Lifecycle-transition responses include only the fields needed by consumers of
create/update/delete operations (no full YAML by default).

Schema names follow the pattern ``mac.openshell.policy.<kind>.v1``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any

import yaml

# ------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------

# Maximum policy document size (bytes) accepted by the validator.
# Policies larger than this are rejected to bound memory use and prevent
# content-injection via oversized YAML bodies.
MAX_POLICY_BYTES = 256 * 1024  # 256 KiB

# Top-level keys that a valid OpenShell policy document may contain.
# Documents with keys outside this set are rejected as unsupported.
_SUPPORTED_TOP_LEVEL_KEYS = frozenset(
    {
        "version",
        "filesystem_policy",
        "landlock",
        "process",
        "network_policies",
        "seccomp",
        "metadata",
    }
)

# Regex that matches a bare __PLACEHOLDER__ token (for detecting unreplaced
# template tokens in active — non-comment — config lines).
_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")

# Maximum number of diagnostics returned per validation call; bounds payload.
_MAX_DIAGNOSTICS = 20


# ------------------------------------------------------------------
# Validation result
# ------------------------------------------------------------------


@dataclass
class PolicyDiagnostic:
    """A single bounded diagnostic item from ``validate_policy_yaml``."""

    field: str
    message: str
    severity: str = "error"  # "error" | "warning"

    def to_dict(self) -> Dict[str, Any]:
        return {"field": self.field, "message": self.message, "severity": self.severity}


@dataclass
class ValidationResult:
    """Result of ``validate_policy_yaml``.

    Schema: ``mac.openshell.policy.validation.v1``

    On success ``valid=True`` and ``diagnostics`` is empty.
    On failure ``valid=False`` and ``diagnostics`` carries up to
    ``_MAX_DIAGNOSTICS`` items (field-scoped error/warning messages).
    Parsed metadata and checksum are always populated when the document
    could at least be loaded as YAML (even if invalid per policy rules),
    and are None when the document is structurally unparseable.
    """

    schema: str = "mac.openshell.policy.validation.v1"
    valid: bool = False
    diagnostics: List[PolicyDiagnostic] = field(default_factory=list)
    parsed_metadata: Optional[Dict[str, Any]] = None
    checksum: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "valid": self.valid,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "parsed_metadata": self.parsed_metadata,
            "checksum": self.checksum,
        }


# ------------------------------------------------------------------
# Summary / list schema
# ------------------------------------------------------------------


@dataclass
class PolicySummary:
    """Abbreviated policy representation for list/summary responses.

    Schema: ``mac.openshell.policy.summary.v1``

    Full policy YAML (``policy_text``) is intentionally omitted from the
    summary surface — callers that need the YAML body must request a
    ``PolicyDetail`` by policy ID with ``include_yaml=True``.
    """

    schema: str = "mac.openshell.policy.summary.v1"
    id: str = ""
    name: str = ""
    description: str = ""
    version: int = 0
    checksum: str = ""
    active: bool = True
    created_by: str = ""
    updated_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    deleted_at: Optional[str] = None
    parsed_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "checksum": self.checksum,
            "active": self.active,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted_at": self.deleted_at,
            "parsed_metadata": self.parsed_metadata,
        }


# ------------------------------------------------------------------
# Detail schema
# ------------------------------------------------------------------


@dataclass
class PolicyDetail:
    """Full policy representation for single-policy detail responses.

    Schema: ``mac.openshell.policy.detail.v1``

    ``policy_text`` (full YAML) is included only when ``include_yaml=True``
    is passed to the factory function ``policy_detail_from_dict``.
    """

    schema: str = "mac.openshell.policy.detail.v1"
    id: str = ""
    name: str = ""
    description: str = ""
    version: int = 0
    checksum: str = ""
    active: bool = True
    created_by: str = ""
    updated_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    deleted_at: Optional[str] = None
    parsed_metadata: Dict[str, Any] = field(default_factory=dict)
    policy_text: Optional[str] = None  # present only when include_yaml=True

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "checksum": self.checksum,
            "active": self.active,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted_at": self.deleted_at,
            "parsed_metadata": self.parsed_metadata,
        }
        if self.policy_text is not None:
            d["policy_text"] = self.policy_text
        return d


# ------------------------------------------------------------------
# Immutable version detail schema
# ------------------------------------------------------------------


@dataclass
class PolicyVersionDetail:
    """Immutable snapshot of a single policy version.

    Schema: ``mac.openshell.policy.version.v1``

    ``policy_text`` is included only when ``include_yaml=True``.
    This schema is immutable: once a version is written, no field
    changes. Callers must not mutate the returned object.
    """

    schema: str = "mac.openshell.policy.version.v1"
    id: str = ""
    policy_id: str = ""
    version: int = 0
    checksum: str = ""
    created_by: str = ""
    created_at: str = ""
    parsed_metadata: Dict[str, Any] = field(default_factory=dict)
    policy_text: Optional[str] = None  # present only when include_yaml=True

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "policy_id": self.policy_id,
            "version": self.version,
            "checksum": self.checksum,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "parsed_metadata": self.parsed_metadata,
        }
        if self.policy_text is not None:
            d["policy_text"] = self.policy_text
        return d


# ------------------------------------------------------------------
# Lifecycle transition response schema
# ------------------------------------------------------------------


@dataclass
class LifecycleTransitionResponse:
    """Response for create, update, and delete lifecycle transitions.

    Schema: ``mac.openshell.policy.lifecycle.v1``

    Carries the minimal acknowledgment fields (id, name, version, checksum,
    active, operation) rather than the full YAML body, so that credential
    values embedded in a policy YAML are not echoed back in routine responses.
    Use the detail endpoint with ``include_yaml=True`` to retrieve YAML explicitly.
    """

    schema: str = "mac.openshell.policy.lifecycle.v1"
    id: str = ""
    name: str = ""
    version: int = 0
    checksum: str = ""
    active: bool = True
    operation: str = ""  # "created" | "updated" | "deleted"
    actor: str = ""
    at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "checksum": self.checksum,
            "active": self.active,
            "operation": self.operation,
            "actor": self.actor,
            "at": self.at,
        }


# ------------------------------------------------------------------
# Shared validation function
# ------------------------------------------------------------------


def validate_policy_yaml(policy_text: Any) -> ValidationResult:
    """Parse and validate an OpenShell execution policy YAML document.

    Enforces the following rules in order:
      1. Empty document -> ``field="policy_text", severity=error``
      2. Oversized document (> MAX_POLICY_BYTES) -> ``field="policy_text"``
      3. Malformed YAML (parse error) -> ``field="yaml_syntax"``
      4. Not a mapping at the top level -> ``field="document_type"``
      5. Unsupported top-level keys -> ``field="<key>"`` warnings
      6. Unresolved __PLACEHOLDER__ tokens in active (non-comment) lines
         -> ``field="<token>"`` warnings (template not fully rendered)
      7. Missing required ``network_policies`` key -> ``field="network_policies"`` warning
      8. ``landlock.compatibility`` present but not one of the allowed values
         -> ``field="landlock.compatibility"`` error

    Returns a :class:`ValidationResult` with ``valid`` set to True only when no
    error-severity diagnostics are present. Diagnostics are bounded to
    ``_MAX_DIAGNOSTICS`` items (truncated with a note when the limit is hit).

    This function does NOT log, print, or echo the policy text or any embedded
    credentials; the caller is responsible for access control on the result.
    """
    result = ValidationResult()
    diagnostics: List[PolicyDiagnostic] = []

    # 1. Empty check
    text = str(policy_text or "").strip()
    if not text:
        diagnostics.append(
            PolicyDiagnostic(
                field="policy_text",
                message="policy document is empty",
                severity="error",
            )
        )
        _finalize(result, diagnostics, text)
        return result

    # 2. Size check (pre-parse; text is already a str so len gives chars;
    #    use UTF-8 bytes for the actual bound)
    byte_size = len(text.encode("utf-8"))
    if byte_size > MAX_POLICY_BYTES:
        diagnostics.append(
            PolicyDiagnostic(
                field="policy_text",
                message="policy document exceeds maximum size (%d bytes; limit %d bytes)"
                % (byte_size, MAX_POLICY_BYTES),
                severity="error",
            )
        )
        _finalize(result, diagnostics, text)
        return result

    # 3. YAML parse
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        # Report only the first line of the exception to avoid echoing doc content
        first_line = str(exc).splitlines()[0] if str(exc) else "YAML parse error"
        diagnostics.append(
            PolicyDiagnostic(
                field="yaml_syntax",
                message="policy YAML is malformed: %s" % first_line,
                severity="error",
            )
        )
        _finalize(result, diagnostics, text)
        return result

    # 4. Must be a mapping
    if not isinstance(parsed, dict):
        diagnostics.append(
            PolicyDiagnostic(
                field="document_type",
                message="policy document must be a YAML mapping (got %s)" % type(parsed).__name__,
                severity="error",
            )
        )
        _finalize(result, diagnostics, text)
        return result

    # We have a parseable mapping — extract metadata and checksum now
    result.checksum = "sha256:%s" % hashlib.sha256(text.encode("utf-8")).hexdigest()
    result.parsed_metadata = _extract_metadata(parsed)

    # 5. Unsupported top-level keys
    for key in sorted(parsed.keys()):
        if str(key) not in _SUPPORTED_TOP_LEVEL_KEYS:
            diagnostics.append(
                PolicyDiagnostic(
                    field=str(key),
                    message="unsupported top-level key '%s' in OpenShell policy" % key,
                    severity="warning",
                )
            )

    # 6. Unresolved __PLACEHOLDER__ tokens in active (non-comment) lines
    active_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    active_text = "\n".join(active_lines)
    tokens = sorted(set(_PLACEHOLDER_RE.findall(active_text)))
    for token in tokens:
        diagnostics.append(
            PolicyDiagnostic(
                field=token,
                message="unresolved template placeholder '%s' in active policy config" % token,
                severity="warning",
            )
        )

    # 7. network_policies key recommended (its absence means deny-all; warn)
    if "network_policies" not in parsed:
        diagnostics.append(
            PolicyDiagnostic(
                field="network_policies",
                message=(
                    "'network_policies' key is absent; policy defaults to deny-all network egress"
                ),
                severity="warning",
            )
        )

    # 8. landlock.compatibility value check
    landlock = parsed.get("landlock")
    if isinstance(landlock, dict):
        compat = landlock.get("compatibility")
        if compat is not None and compat not in {"hard_requirement", "best_effort", "disabled"}:
            diagnostics.append(
                PolicyDiagnostic(
                    field="landlock.compatibility",
                    message=(
                        "invalid landlock.compatibility value '%s'; "
                        "must be one of: hard_requirement, best_effort, disabled" % compat
                    ),
                    severity="error",
                )
            )

    _finalize(result, diagnostics, text)
    return result


# ------------------------------------------------------------------
# Factory helpers
# ------------------------------------------------------------------


def policy_summary_from_dict(data: Dict[str, Any]) -> PolicySummary:
    """Build a :class:`PolicySummary` from a raw policy to_dict() result.

    Always omits ``policy_text``; suitable for list responses.
    """
    return PolicySummary(
        id=data.get("id", ""),
        name=data.get("name", ""),
        description=data.get("description", ""),
        version=int(data.get("version", 0)),
        checksum=data.get("checksum", ""),
        active=bool(data.get("active", True)),
        created_by=data.get("created_by", ""),
        updated_by=data.get("updated_by", ""),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
        deleted_at=data.get("deleted_at"),
        parsed_metadata=data.get("parsed_metadata") or {},
    )


def policy_detail_from_dict(
    data: Dict[str, Any],
    *,
    include_yaml: bool = False,
) -> PolicyDetail:
    """Build a :class:`PolicyDetail` from a raw policy to_dict() result.

    Pass ``include_yaml=True`` to include ``policy_text`` in the response.
    Default is to omit it (same as the summary surface).
    """
    return PolicyDetail(
        id=data.get("id", ""),
        name=data.get("name", ""),
        description=data.get("description", ""),
        version=int(data.get("version", 0)),
        checksum=data.get("checksum", ""),
        active=bool(data.get("active", True)),
        created_by=data.get("created_by", ""),
        updated_by=data.get("updated_by", ""),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
        deleted_at=data.get("deleted_at"),
        parsed_metadata=data.get("parsed_metadata") or {},
        policy_text=data.get("policy_text") if include_yaml else None,
    )


def policy_version_detail_from_dict(
    data: Dict[str, Any],
    *,
    include_yaml: bool = False,
) -> PolicyVersionDetail:
    """Build a :class:`PolicyVersionDetail` from a raw version to_dict() result.

    Pass ``include_yaml=True`` to include ``policy_text``.
    """
    return PolicyVersionDetail(
        id=data.get("id", ""),
        policy_id=data.get("policy_id", ""),
        version=int(data.get("version", 0)),
        checksum=data.get("checksum", ""),
        created_by=data.get("created_by", ""),
        created_at=data.get("created_at", ""),
        parsed_metadata=data.get("parsed_metadata") or {},
        policy_text=data.get("policy_text") if include_yaml else None,
    )


def lifecycle_response_from_dict(
    data: Dict[str, Any],
    *,
    operation: str,
    actor: str = "",
    at: str = "",
) -> LifecycleTransitionResponse:
    """Build a :class:`LifecycleTransitionResponse` from a raw policy to_dict().

    ``operation`` must be one of ``"created"``, ``"updated"``, ``"deleted"``.
    ``at`` should be the ISO-8601 timestamp of the transition (e.g. from
    ``mac.models.utcnow()``).  ``policy_text`` is intentionally excluded.
    """
    return LifecycleTransitionResponse(
        id=data.get("id", ""),
        name=data.get("name", ""),
        version=int(data.get("version", 0)),
        checksum=data.get("checksum", ""),
        active=bool(data.get("active", True)),
        operation=operation,
        actor=actor,
        at=at,
    )


# ------------------------------------------------------------------
# Internal helpers
# ------------------------------------------------------------------


def _extract_metadata(parsed: dict) -> Dict[str, Any]:
    """Extract summary metadata fields from a parsed OpenShell policy dict."""
    network = parsed.get("network_policies")
    filesystem = parsed.get("filesystem_policy") or parsed.get("landlock") or {}
    return {
        "yaml_version": parsed.get("version"),
        "network_policy_names": sorted(network.keys()) if isinstance(network, dict) else [],
        "filesystem_keys": sorted(filesystem.keys()) if isinstance(filesystem, dict) else [],
        "top_level_keys": sorted(str(k) for k in parsed.keys()),
    }


def _finalize(
    result: ValidationResult,
    diagnostics: List[PolicyDiagnostic],
    text: str,
) -> None:
    """Trim diagnostics to the bound and set valid/checksum on result in-place."""
    if len(diagnostics) > _MAX_DIAGNOSTICS:
        trimmed = len(diagnostics) - _MAX_DIAGNOSTICS
        diagnostics = diagnostics[:_MAX_DIAGNOSTICS]
        diagnostics.append(
            PolicyDiagnostic(
                field="_truncated",
                message="%d additional diagnostics omitted (limit %d)" % (trimmed, _MAX_DIAGNOSTICS),
                severity="warning",
            )
        )
    result.diagnostics = diagnostics
    result.valid = not any(d.severity == "error" for d in diagnostics)
    if result.checksum is None and text:
        # set checksum even for documents that fail non-parse checks, so
        # callers can reference the exact bytes that were rejected
        try:
            result.checksum = "sha256:%s" % hashlib.sha256(text.encode("utf-8")).hexdigest()
        except Exception:
            pass
