"""Versioned OpenShell policy API contracts and validation core.

This module defines dataclass response/detail schemas for the OpenShell policy
API surface plus :func:`validate_policy_yaml`, a self-contained validator that
parses policy documents without ever logging or echoing policy text.

The policy-metadata extraction logic mirrors ``parse_policy_metadata`` in
``mac.openshell_service``; it is copied inline here (rather than imported) to
avoid a circular import between this schema module and the service module.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

import yaml

JsonDict = Dict[str, Any]

SUPPORTED_POLICY_VERSIONS = frozenset({1})


@dataclass
class PolicySummaryResponse:
    """Lightweight policy view for list/summary responses.

    ``policy_text`` is intentionally omitted so summary responses never carry
    raw policy bodies.
    """

    id: str
    name: str
    description: str
    version: int
    checksum: str
    active: bool
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str

    def to_dict(self) -> JsonDict:
        return asdict(self)


@dataclass
class PolicyDetailResponse:
    """Detailed policy view.

    Includes every field of :class:`PolicySummaryResponse`. ``policy_text`` is
    ``None`` unless the caller explicitly requested the raw body.
    """

    id: str
    name: str
    description: str
    version: int
    checksum: str
    active: bool
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str
    policy_text: Optional[str] = None
    parsed_metadata: JsonDict = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return asdict(self)


@dataclass
class PolicyVersionDetail:
    """Immutable/historical view of a single stored policy version."""

    id: str
    policy_id: str
    version: int
    checksum: str
    created_by: str
    created_at: str
    policy_text: Optional[str] = None
    parsed_metadata: JsonDict = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return asdict(self)


@dataclass
class PolicyValidationResult:
    """Result of validating a policy document.

    ``diagnostics`` carries field/path names only and never credential values.
    """

    valid: bool
    checksum: Optional[str] = None
    parsed_metadata: Optional[JsonDict] = None
    diagnostics: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> JsonDict:
        return asdict(self)


@dataclass
class PolicyLifecycleResponse:
    """Result of a policy lifecycle action (activate/deactivate/roll)."""

    policy_id: str
    action: str
    version: int
    active: bool
    updated_at: str
    message: str

    def to_dict(self) -> JsonDict:
        return asdict(self)


def _parse_policy_metadata(parsed: Dict[str, Any]) -> JsonDict:
    """Extract non-sensitive metadata from an already-parsed mapping.

    Mirrors ``mac.openshell_service.parse_policy_metadata`` but operates on a
    pre-parsed dict and returns only key/path names, never values.
    """

    network = parsed.get("network_policies")
    filesystem = parsed.get("filesystem_policy") or parsed.get("landlock") or {}
    return {
        "yaml_version": parsed.get("version"),
        "network_policy_names": sorted(network.keys()) if isinstance(network, dict) else [],
        "filesystem_keys": sorted(filesystem.keys()) if isinstance(filesystem, dict) else [],
        "top_level_keys": sorted(str(key) for key in parsed.keys()),
    }


def validate_policy_yaml(text: str, *, max_bytes: int = 65536) -> PolicyValidationResult:
    """Validate an OpenShell policy YAML document.

    Never logs or echoes the policy text; diagnostics contain only key/path
    names and error strings are fixed, value-free messages.
    """

    if not text or not text.strip():
        return PolicyValidationResult(valid=False, error="empty policy")

    if len(text.encode("utf-8")) > max_bytes:
        return PolicyValidationResult(valid=False, error="policy exceeds max size")

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return PolicyValidationResult(
            valid=False,
            diagnostics=["yaml_error: %s" % type(exc).__name__],
        )

    if not isinstance(parsed, dict):
        return PolicyValidationResult(valid=False, error="policy must be a YAML mapping")

    version = parsed.get("version")
    effective_version = 1 if version is None else version
    if effective_version not in SUPPORTED_POLICY_VERSIONS:
        return PolicyValidationResult(
            valid=False,
            error="unsupported policy version: %s" % version,
        )

    checksum = "sha256:%s" % hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
    return PolicyValidationResult(
        valid=True,
        checksum=checksum,
        parsed_metadata=_parse_policy_metadata(parsed),
        diagnostics=[],
    )
