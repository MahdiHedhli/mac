"""DB-backed OpenShell policy and deployment status service."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from mac.models import (
    JsonDict,
    NotFoundError,
    OpenShellPolicy,
    OpenShellPolicyAssignment,
    OpenShellPolicyVersion,
    OpenShellStatus,
    ValidationError,
    ensure_json_object,
    json_dumps,
    json_loads,
    new_id,
    utcnow,
)
from mac.openshell_policy import render_policy as render_template_policy
from mac.openshell_runtime import (
    DEFAULT_REQUIRED_AGENT_NAMES as DEFAULT_REQUIRED_AGENT_NAMES,
    openshell_required_for_identity,
)

MAX_POLICY_YAML_BYTES = 256 * 1024
_DIAGNOSTIC_LIMIT = 25
_SUPPORTED_TOP_LEVEL_KEYS = frozenset(
    {"version", "filesystem_policy", "landlock", "process", "network_policies"}
)
_SUPPORTED_LANDLOCK_COMPATIBILITY = frozenset({"hard_requirement", "best_effort"})


def policy_checksum(policy_text: str) -> str:
    return "sha256:%s" % hashlib.sha256(policy_text.encode("utf-8")).hexdigest()


def _diagnostic(
    diagnostics: List[JsonDict],
    code: str,
    message: str,
    path: str = "$",
    *,
    severity: str = "error",
) -> bool:
    if len(diagnostics) >= _DIAGNOSTIC_LIMIT:
        return False
    diagnostics.append(
        {
            "code": code[:64],
            "severity": severity[:16],
            "path": path[:256],
            "message": message[:240],
        }
    )
    return True


def _path(parent: str, key: Any) -> str:
    text = str(key)
    if text.replace("_", "").replace("-", "").isalnum() and text[:1].isalpha():
        return "%s.%s" % (parent, text)
    return "%s[%r]" % (parent, text[:80])


def _index_path(parent: str, index: int) -> str:
    return "%s[%d]" % (parent, index)


def _is_placeholder(value: Any) -> bool:
    text = str(value or "")
    return text.startswith("__") and text.endswith("__") and len(text) > 4


def _policy_metadata(parsed: Dict[str, Any]) -> JsonDict:
    network = parsed.get("network_policies")
    filesystem = parsed.get("filesystem_policy") or {}
    landlock = parsed.get("landlock") or {}
    process = parsed.get("process") or {}
    return {
        "yaml_version": parsed.get("version"),
        "network_policy_names": sorted(str(key) for key in network.keys())
        if isinstance(network, dict)
        else [],
        "filesystem_keys": sorted(str(key) for key in filesystem.keys())
        if isinstance(filesystem, dict)
        else [],
        "landlock_keys": sorted(str(key) for key in landlock.keys())
        if isinstance(landlock, dict)
        else [],
        "process_keys": sorted(str(key) for key in process.keys())
        if isinstance(process, dict)
        else [],
        "top_level_keys": sorted(str(key) for key in parsed.keys()),
    }


def _validate_string_list(
    value: Any,
    path: str,
    diagnostics: List[JsonDict],
    *,
    code: str = "invalid_type",
) -> None:
    if not isinstance(value, list):
        _diagnostic(diagnostics, code, "expected a YAML list", path)
        return
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            _diagnostic(
                diagnostics,
                "invalid_value",
                "expected a non-empty string",
                _index_path(path, index),
            )


def _validate_filesystem_policy(value: Any, diagnostics: List[JsonDict]) -> None:
    path = "$.filesystem_policy"
    if value is None:
        return
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    include_workdir = value.get("include_workdir")
    if include_workdir is not None and not isinstance(include_workdir, bool):
        _diagnostic(
            diagnostics,
            "invalid_type",
            "expected a boolean",
            _path(path, "include_workdir"),
        )
    for key in ("read_only", "read_write"):
        if key in value:
            _validate_string_list(value[key], _path(path, key), diagnostics)


def _validate_landlock(value: Any, diagnostics: List[JsonDict]) -> None:
    path = "$.landlock"
    if value is None:
        return
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    compatibility = value.get("compatibility")
    if compatibility is not None:
        if (
            not isinstance(compatibility, str)
            or compatibility not in _SUPPORTED_LANDLOCK_COMPATIBILITY
        ):
            _diagnostic(
                diagnostics,
                "unsupported_value",
                "unsupported Landlock compatibility mode",
                _path(path, "compatibility"),
            )


def _validate_process(value: Any, diagnostics: List[JsonDict]) -> None:
    path = "$.process"
    if value is None:
        return
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    for key in ("run_as_user", "run_as_group"):
        if key in value and (not isinstance(value[key], str) or not value[key].strip()):
            _diagnostic(
                diagnostics,
                "invalid_value",
                "expected a non-empty string",
                _path(path, key),
            )


def _validate_endpoint(value: Any, path: str, diagnostics: List[JsonDict]) -> None:
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    host = value.get("host")
    if not isinstance(host, str) or not host.strip():
        _diagnostic(diagnostics, "invalid_value", "expected a non-empty host", _path(path, "host"))
    port = value.get("port")
    if _is_placeholder(port):
        return
    if not isinstance(port, int) or isinstance(port, bool) or port < 1 or port > 65535:
        _diagnostic(
            diagnostics,
            "invalid_value",
            "expected an integer TCP port from 1 to 65535",
            _path(path, "port"),
        )


def _validate_network_policy(value: Any, path: str, diagnostics: List[JsonDict]) -> None:
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    endpoints = value.get("endpoints")
    if endpoints is not None:
        if not isinstance(endpoints, list):
            _diagnostic(
                diagnostics,
                "invalid_type",
                "expected endpoint declarations to be a YAML list",
                _path(path, "endpoints"),
            )
        else:
            for index, endpoint in enumerate(endpoints):
                _validate_endpoint(endpoint, _index_path(_path(path, "endpoints"), index), diagnostics)
    binaries = value.get("binaries")
    if binaries is not None:
        if not isinstance(binaries, list):
            _diagnostic(diagnostics, "invalid_type", "expected a YAML list", _path(path, "binaries"))
        else:
            for index, binary in enumerate(binaries):
                item_path = _index_path(_path(path, "binaries"), index)
                if not isinstance(binary, dict):
                    _diagnostic(diagnostics, "invalid_type", "expected a YAML object", item_path)
                    continue
                if not isinstance(binary.get("path"), str) or not binary.get("path", "").strip():
                    _diagnostic(
                        diagnostics,
                        "invalid_value",
                        "expected a non-empty path",
                        _path(item_path, "path"),
                    )


def _validate_network_policies(value: Any, diagnostics: List[JsonDict]) -> None:
    path = "$.network_policies"
    if value is None:
        return
    if not isinstance(value, dict):
        _diagnostic(diagnostics, "invalid_type", "expected a YAML object", path)
        return
    for name, policy in value.items():
        _validate_network_policy(policy, _path(path, name), diagnostics)


def validate_policy_yaml(policy_text: Optional[str]) -> JsonDict:
    """Validate an OpenShell execution policy YAML document.

    Diagnostics are structural and bounded: they include paths and generic
    messages, never YAML line text or values that could contain credentials.
    """

    raw = "" if policy_text is None else str(policy_text)
    text = raw.strip()
    size_bytes = len(text.encode("utf-8"))
    checksum = policy_checksum(text) if text else None
    diagnostics: List[JsonDict] = []
    parsed_metadata: JsonDict = {}
    diagnostics_truncated = False

    if not text:
        _diagnostic(diagnostics, "empty", "OpenShell policy YAML is empty")
        return {
            "schema": "mac.openshell.policy.validation.v1",
            "valid": False,
            "checksum": checksum,
            "size_bytes": size_bytes,
            "max_size_bytes": MAX_POLICY_YAML_BYTES,
            "parsed_metadata": parsed_metadata,
            "diagnostics": diagnostics,
            "diagnostics_truncated": diagnostics_truncated,
        }
    if size_bytes > MAX_POLICY_YAML_BYTES:
        _diagnostic(
            diagnostics,
            "oversized",
            "OpenShell policy YAML exceeds the configured size limit",
        )
        return {
            "schema": "mac.openshell.policy.validation.v1",
            "valid": False,
            "checksum": checksum,
            "size_bytes": size_bytes,
            "max_size_bytes": MAX_POLICY_YAML_BYTES,
            "parsed_metadata": parsed_metadata,
            "diagnostics": diagnostics,
            "diagnostics_truncated": diagnostics_truncated,
        }

    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            message = "OpenShell policy YAML is malformed at line %d, column %d" % (
                int(mark.line) + 1,
                int(mark.column) + 1,
            )
        else:
            message = "OpenShell policy YAML is malformed"
        _diagnostic(diagnostics, "malformed", message)
        return {
            "schema": "mac.openshell.policy.validation.v1",
            "valid": False,
            "checksum": checksum,
            "size_bytes": size_bytes,
            "max_size_bytes": MAX_POLICY_YAML_BYTES,
            "parsed_metadata": parsed_metadata,
            "diagnostics": diagnostics,
            "diagnostics_truncated": diagnostics_truncated,
        }
    if len(documents) != 1:
        _diagnostic(
            diagnostics,
            "unsupported_document",
            "OpenShell policy YAML must contain exactly one document",
        )
        return {
            "schema": "mac.openshell.policy.validation.v1",
            "valid": False,
            "checksum": checksum,
            "size_bytes": size_bytes,
            "max_size_bytes": MAX_POLICY_YAML_BYTES,
            "parsed_metadata": parsed_metadata,
            "diagnostics": diagnostics,
            "diagnostics_truncated": diagnostics_truncated,
        }
    parsed = documents[0]
    if parsed is None:
        _diagnostic(diagnostics, "empty", "OpenShell policy YAML is empty")
    elif not isinstance(parsed, dict):
        _diagnostic(
            diagnostics,
            "unsupported_document",
            "OpenShell policy must parse to a YAML object",
        )
    else:
        parsed_metadata = _policy_metadata(parsed)
        for key in parsed.keys():
            if str(key) not in _SUPPORTED_TOP_LEVEL_KEYS:
                added = _diagnostic(
                    diagnostics,
                    "unsupported_field",
                    "unsupported top-level OpenShell policy field",
                    _path("$", key),
                )
                diagnostics_truncated = diagnostics_truncated or not added
        version = parsed.get("version")
        if version is not None and version not in (1, "1"):
            _diagnostic(
                diagnostics,
                "unsupported_version",
                "unsupported OpenShell policy version",
                "$.version",
            )
        _validate_filesystem_policy(parsed.get("filesystem_policy"), diagnostics)
        _validate_landlock(parsed.get("landlock"), diagnostics)
        _validate_process(parsed.get("process"), diagnostics)
        _validate_network_policies(parsed.get("network_policies"), diagnostics)
        diagnostics_truncated = diagnostics_truncated or len(diagnostics) >= _DIAGNOSTIC_LIMIT

    return {
        "schema": "mac.openshell.policy.validation.v1",
        "valid": not diagnostics,
        "checksum": checksum,
        "size_bytes": size_bytes,
        "max_size_bytes": MAX_POLICY_YAML_BYTES,
        "parsed_metadata": parsed_metadata,
        "diagnostics": diagnostics,
        "diagnostics_truncated": diagnostics_truncated,
    }


def _first_validation_message(result: JsonDict) -> Tuple[str, str]:
    diagnostics = result.get("diagnostics")
    if isinstance(diagnostics, list) and diagnostics:
        diagnostic = diagnostics[0] if isinstance(diagnostics[0], dict) else {}
        return str(diagnostic.get("code") or "invalid"), str(diagnostic.get("message") or "invalid policy")
    return "invalid", "invalid policy"


def parse_policy_metadata(policy_text: str) -> JsonDict:
    result = validate_policy_yaml(policy_text)
    if not result["valid"]:
        code, message = _first_validation_message(result)
        if code == "unsupported_document" and "YAML object" in message:
            raise ValidationError("OpenShell policy must parse to a YAML object")
        if code == "empty":
            raise ValidationError("OpenShell policy text is required")
        if code == "oversized":
            raise ValidationError("OpenShell policy text is too large")
        if code == "malformed":
            raise ValidationError("invalid OpenShell policy YAML: %s" % message)
        raise ValidationError("invalid OpenShell policy YAML: %s" % message)
    parsed = result["parsed_metadata"]
    if not isinstance(parsed, dict):
        return {}
    return parsed


def policy_response(
    policy: OpenShellPolicy,
    *,
    include_yaml: bool = False,
    detail: bool = False,
) -> JsonDict:
    data = {
        "schema": "mac.openshell.policy.detail.v1"
        if detail
        else "mac.openshell.policy.summary.v1",
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "parsed_metadata": policy.parsed_metadata,
        "version": policy.version,
        "checksum": policy.checksum,
        "created_by": policy.created_by,
        "updated_by": policy.updated_by,
        "active": policy.active,
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
        "deleted_at": policy.deleted_at,
        "yaml_included": bool(include_yaml),
    }
    if include_yaml:
        data["policy_text"] = policy.policy_text
    return data


def policy_version_response(
    version: OpenShellPolicyVersion,
    *,
    include_yaml: bool = False,
) -> JsonDict:
    data = {
        "schema": "mac.openshell.policy.version.detail.v1"
        if include_yaml
        else "mac.openshell.policy.version.summary.v1",
        "id": version.id,
        "policy_id": version.policy_id,
        "version": version.version,
        "parsed_metadata": version.parsed_metadata,
        "checksum": version.checksum,
        "created_by": version.created_by,
        "created_at": version.created_at,
        "yaml_included": bool(include_yaml),
    }
    if include_yaml:
        data["policy_text"] = version.policy_text
    return data


def policy_transition_response(
    action: str,
    policy: OpenShellPolicy,
    *,
    include_yaml: bool = False,
) -> JsonDict:
    return {
        "schema": "mac.openshell.policy.transition.v1",
        "action": action,
        "id": policy.id,
        "policy_id": policy.id,
        "name": policy.name,
        "version": policy.version,
        "checksum": policy.checksum,
        "active": policy.active,
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
        "policy": policy_response(policy, include_yaml=include_yaml, detail=True),
    }


class OpenShellService:
    def __init__(self, store: Any, *, get_agent: Any) -> None:
        self.store = store
        self._get_agent = get_agent

    def create_policy(
        self,
        name: str,
        policy_text: str,
        *,
        description: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        created_by: str = "human",
        policy_id: Optional[str] = None,
    ) -> OpenShellPolicy:
        name_value = self._validate_name(name)
        text_value = self._validate_policy_text(policy_text)
        parsed = parse_policy_metadata(text_value)
        parsed.update(ensure_json_object(metadata))
        checksum = policy_checksum(text_value)
        now = utcnow()
        row_id = policy_id or new_id("ospol")
        version_id = new_id("ospolv")
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO openshell_policies (
                    id, name, description, policy_text, parsed_metadata,
                    version, checksum, created_by, updated_by, active,
                    created_at, updated_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, ?, NULL)
                """,
                (
                    row_id,
                    name_value,
                    str(description or ""),
                    text_value,
                    json_dumps(parsed),
                    checksum,
                    str(created_by or "human"),
                    str(created_by or "human"),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO openshell_policy_versions (
                    id, policy_id, version, policy_text, parsed_metadata,
                    checksum, created_by, created_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    row_id,
                    text_value,
                    json_dumps(parsed),
                    checksum,
                    str(created_by or "human"),
                    now,
                ),
            )
        return self.get_policy(row_id)

    def list_policies(self, *, include_deleted: bool = False) -> List[OpenShellPolicy]:
        sql = "SELECT * FROM openshell_policies"
        params: List[Any] = []
        if not include_deleted:
            sql += " WHERE active = 1"
        sql += " ORDER BY active DESC, name, version DESC"
        return [self._policy_from_row(row) for row in self.store.query_all(sql, tuple(params))]

    def get_policy(self, policy_id_or_name: str, *, include_deleted: bool = False) -> OpenShellPolicy:
        row = self.store.query_one(
            """
            SELECT * FROM openshell_policies
            WHERE id = ? OR name = ?
            ORDER BY active DESC
            LIMIT 1
            """,
            (policy_id_or_name, policy_id_or_name),
        )
        if row is None or (not include_deleted and not bool(row["active"])):
            raise NotFoundError("OpenShell policy not found: %s" % policy_id_or_name)
        return self._policy_from_row(row)

    def update_policy(
        self,
        policy_id_or_name: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        policy_text: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        updated_by: str = "human",
    ) -> OpenShellPolicy:
        current = self.get_policy(policy_id_or_name)
        name_value = self._validate_name(name) if name is not None else current.name
        description_value = str(description) if description is not None else current.description
        text_value = (
            self._validate_policy_text(policy_text)
            if policy_text is not None
            else current.policy_text
        )
        parsed = parse_policy_metadata(text_value)
        if metadata is None:
            parsed.update(current.parsed_metadata)
            for key, value in parse_policy_metadata(text_value).items():
                parsed[key] = value
        else:
            parsed.update(ensure_json_object(metadata))
        checksum = policy_checksum(text_value)
        version = current.version
        bump_version = text_value != current.policy_text or checksum != current.checksum
        if bump_version:
            version += 1
        now = utcnow()
        with self.store.transaction() as conn:
            conn.execute(
                """
                UPDATE openshell_policies
                SET name = ?, description = ?, policy_text = ?,
                    parsed_metadata = ?, version = ?, checksum = ?,
                    updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name_value,
                    description_value,
                    text_value,
                    json_dumps(parsed),
                    version,
                    checksum,
                    str(updated_by or "human"),
                    now,
                    current.id,
                ),
            )
            if bump_version:
                conn.execute(
                    """
                    INSERT INTO openshell_policy_versions (
                        id, policy_id, version, policy_text, parsed_metadata,
                        checksum, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id("ospolv"),
                        current.id,
                        version,
                        text_value,
                        json_dumps(parsed),
                        checksum,
                        str(updated_by or "human"),
                        now,
                    ),
                )
        return self.get_policy(current.id)

    def delete_policy(self, policy_id_or_name: str, *, actor: str = "human") -> OpenShellPolicy:
        policy = self.get_policy(policy_id_or_name)
        now = utcnow()
        with self.store.transaction() as conn:
            conn.execute(
                """
                UPDATE openshell_policies
                SET active = 0, deleted_at = ?, updated_at = ?, updated_by = ?
                WHERE id = ?
                """,
                (now, now, str(actor or "human"), policy.id),
            )
            conn.execute(
                """
                UPDATE openshell_policy_assignments
                SET active = 0, updated_at = ?
                WHERE policy_id = ? AND active = 1
                """,
                (now, policy.id),
            )
        return self.get_policy(policy.id, include_deleted=True)

    def versions(self, policy_id_or_name: str) -> List[OpenShellPolicyVersion]:
        policy = self.get_policy(policy_id_or_name, include_deleted=True)
        rows = self.store.query_all(
            """
            SELECT * FROM openshell_policy_versions
            WHERE policy_id = ?
            ORDER BY version DESC
            """,
            (policy.id,),
        )
        return [self._version_from_row(row) for row in rows]

    def get_version(self, policy_id_or_name: str, version_ref: str) -> OpenShellPolicyVersion:
        policy = self.get_policy(policy_id_or_name, include_deleted=True)
        version_number: Optional[int] = None
        try:
            version_number = int(str(version_ref))
        except (TypeError, ValueError):
            version_number = None
        row = self.store.query_one(
            """
            SELECT * FROM openshell_policy_versions
            WHERE policy_id = ? AND (id = ? OR version = ?)
            ORDER BY version DESC
            LIMIT 1
            """,
            (policy.id, str(version_ref), version_number),
        )
        if row is None:
            raise NotFoundError("OpenShell policy version not found: %s" % version_ref)
        return self._version_from_row(row)

    def validate_policy(self, policy_text: Optional[str]) -> JsonDict:
        return validate_policy_yaml(policy_text)

    def render_policy(
        self,
        policy_id_or_name: str,
        *,
        agent_user: Optional[str] = None,
        hub_host: Optional[str] = None,
        hub_port: Optional[int] = None,
        model_gateway_host: Optional[str] = None,
        shared_services: Optional[Dict[str, int]] = None,
    ) -> JsonDict:
        policy = self.get_policy(policy_id_or_name)
        rendered = policy.policy_text
        if agent_user or hub_host or hub_port or model_gateway_host or shared_services:
            rendered = render_template_policy(
                policy.policy_text,
                agent_user=agent_user or os.environ.get("USER") or "mac",
                hub_host=hub_host or "127.0.0.1",
                hub_port=int(hub_port or 8789),
                model_gateway_host=model_gateway_host,
                shared_services=shared_services or {},
            )
        return {
            "schema": "mac.openshell.policy.render.v1",
            "policy_id": policy.id,
            "version": policy.version,
            "checksum": policy_checksum(rendered),
            "policy_text": rendered,
        }

    def assign_policy(
        self,
        policy_id_or_name: str,
        *,
        target_type: str,
        target_id: str,
        created_by: str = "human",
    ) -> OpenShellPolicyAssignment:
        policy = self.get_policy(policy_id_or_name)
        target_type_value = str(target_type or "agent").strip().lower()
        target_id_value = str(target_id or "").strip()
        if target_type_value not in {"agent", "fleet", "host"}:
            raise ValidationError("unsupported OpenShell assignment target_type: %s" % target_type)
        if not target_id_value:
            raise ValidationError("OpenShell assignment requires target_id")
        if target_type_value == "agent":
            self._get_agent(target_id_value)
        now = utcnow()
        assignment_id = new_id("ospola")
        with self.store.transaction() as conn:
            conn.execute(
                """
                UPDATE openshell_policy_assignments
                SET active = 0, updated_at = ?
                WHERE target_type = ? AND target_id = ? AND active = 1
                """,
                (now, target_type_value, target_id_value),
            )
            conn.execute(
                """
                INSERT INTO openshell_policy_assignments (
                    id, policy_id, policy_version, target_type, target_id,
                    active, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    assignment_id,
                    policy.id,
                    policy.version,
                    target_type_value,
                    target_id_value,
                    str(created_by or "human"),
                    now,
                    now,
                ),
            )
        return self.get_assignment(assignment_id)

    def get_assignment(self, assignment_id: str) -> OpenShellPolicyAssignment:
        row = self.store.query_one(
            "SELECT * FROM openshell_policy_assignments WHERE id = ?",
            (assignment_id,),
        )
        if row is None:
            raise NotFoundError("OpenShell assignment not found: %s" % assignment_id)
        return self._assignment_from_row(row)

    def list_assignments(
        self,
        *,
        policy_id: Optional[str] = None,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        active_only: bool = True,
    ) -> List[OpenShellPolicyAssignment]:
        clauses: List[str] = []
        params: List[Any] = []
        if policy_id is not None:
            policy = self.get_policy(policy_id, include_deleted=True)
            clauses.append("policy_id = ?")
            params.append(policy.id)
        if target_type is not None:
            clauses.append("target_type = ?")
            params.append(str(target_type))
        if target_id is not None:
            clauses.append("target_id = ?")
            params.append(str(target_id))
        if active_only:
            clauses.append("active = 1")
        sql = "SELECT * FROM openshell_policy_assignments"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, id DESC"
        return [self._assignment_from_row(row) for row in self.store.query_all(sql, tuple(params))]

    def active_assignment_for_agent(self, agent_id: str) -> Optional[OpenShellPolicyAssignment]:
        rows = self.list_assignments(target_type="agent", target_id=agent_id, active_only=True)
        return rows[0] if rows else None

    def report_agent_status(
        self,
        agent_id: str,
        *,
        status: str,
        required: Optional[bool] = None,
        active: bool = True,
        sandbox_id: Optional[str] = None,
        policy_id: Optional[str] = None,
        policy_version: Optional[int] = None,
        checksum: Optional[str] = None,
        supervisor_pid: Optional[int] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> OpenShellStatus:
        self._get_agent(agent_id)
        status_value = str(status or "").strip().lower()
        if status_value not in {"active", "starting", "inactive", "degraded", "failed", "unknown"}:
            raise ValidationError("unsupported OpenShell status: %s" % status)
        if policy_id:
            self.get_policy(policy_id, include_deleted=True)
        required_value = self.agent_requires_openshell(agent_id) if required is None else bool(required)
        now = utcnow()
        existing = self.store.query_one(
            "SELECT agent_id FROM openshell_agent_status WHERE agent_id = ?",
            (agent_id,),
        )
        values = (
            status_value,
            1 if required_value else 0,
            1 if active else 0,
            sandbox_id,
            policy_id,
            policy_version,
            checksum,
            supervisor_pid,
            json_dumps(ensure_json_object(detail)),
            now,
            agent_id,
        )
        if existing is None:
            self.store.execute(
                """
                INSERT INTO openshell_agent_status (
                    status, required, active, sandbox_id, policy_id,
                    policy_version, checksum, supervisor_pid, detail,
                    reported_at, agent_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
        else:
            self.store.execute(
                """
                UPDATE openshell_agent_status
                SET status = ?, required = ?, active = ?, sandbox_id = ?,
                    policy_id = ?, policy_version = ?, checksum = ?,
                    supervisor_pid = ?, detail = ?, reported_at = ?
                WHERE agent_id = ?
                """,
                values,
            )
        row = self.store.query_one(
            "SELECT * FROM openshell_agent_status WHERE agent_id = ?",
            (agent_id,),
        )
        if row is None:
            raise NotFoundError("OpenShell status not found for agent: %s" % agent_id)
        return self._status_from_row(row)

    def agent_status(self, agent_id: str) -> JsonDict:
        agent = self._get_agent(agent_id)
        assignment = self.active_assignment_for_agent(agent_id)
        policy = self.get_policy(assignment.policy_id) if assignment else None
        row = self.store.query_one(
            "SELECT * FROM openshell_agent_status WHERE agent_id = ?",
            (agent_id,),
        )
        deployed = self._status_from_row(row) if row is not None else None
        required = self.agent_requires_openshell(agent_id)
        return {
            "schema": "mac.openshell.agent_status.v1",
            "agent_id": agent_id,
            "agent_name": getattr(agent, "name", None),
            "required": required,
            "assignment": assignment.to_dict() if assignment else None,
            "policy": policy_response(policy, include_yaml=False, detail=False) if policy else None,
            "deployed_status": deployed.to_dict() if deployed else None,
            "effective": {
                "assigned": assignment is not None,
                "deployed": deployed is not None and deployed.status == "active",
                "fail_closed": required and not (deployed is not None and deployed.status == "active"),
            },
        }

    def materialize_assigned_policy(self, agent_id: str, path: Path) -> JsonDict:
        assignment = self.active_assignment_for_agent(agent_id)
        if assignment is None:
            raise NotFoundError("no OpenShell policy assigned to agent: %s" % agent_id)
        policy = self.get_policy(assignment.policy_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(policy.policy_text, encoding="utf-8")
        path.chmod(0o600)
        return {
            "path": str(path),
            "policy_id": policy.id,
            "version": policy.version,
            "checksum": policy.checksum,
        }

    def agent_requires_openshell(self, agent_id: str) -> bool:
        try:
            agent = self._get_agent(agent_id)
        except Exception:
            name = agent_id
            resources: JsonDict = {}
        else:
            name = str(getattr(agent, "name", "") or agent_id)
            resources = ensure_json_object(getattr(agent, "resources", {}) or {})
        return openshell_required_for_identity(
            agent_id=agent_id,
            agent_name=name,
            resources=resources,
        )

    def file_fallback_policy(self) -> Optional[Path]:
        explicit = os.environ.get("MAC_OPENSHELL_POLICY")
        if explicit and Path(explicit).is_file():
            return Path(explicit)
        deployed = Path.home() / ".mac" / "openshell-policy.yaml"
        if deployed.is_file():
            return deployed
        bundled = Path(__file__).resolve().parent / "openshell" / "default-policy.yaml"
        return bundled if bundled.is_file() else None

    def _validate_name(self, value: Optional[str]) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValidationError("OpenShell policy name is required")
        if len(text) > 120:
            raise ValidationError("OpenShell policy name is too long")
        return text

    def _validate_policy_text(self, value: Optional[str]) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValidationError("OpenShell policy text is required")
        parse_policy_metadata(text)
        return text

    def _policy_from_row(self, row: Any) -> OpenShellPolicy:
        return OpenShellPolicy(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            policy_text=row["policy_text"],
            parsed_metadata=json_loads(row["parsed_metadata"], {}),
            version=int(row["version"]),
            checksum=row["checksum"],
            created_by=row["created_by"],
            updated_by=row["updated_by"],
            active=bool(row["active"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            deleted_at=row["deleted_at"],
        )

    def _version_from_row(self, row: Any) -> OpenShellPolicyVersion:
        return OpenShellPolicyVersion(
            id=row["id"],
            policy_id=row["policy_id"],
            version=int(row["version"]),
            policy_text=row["policy_text"],
            parsed_metadata=json_loads(row["parsed_metadata"], {}),
            checksum=row["checksum"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )

    def _assignment_from_row(self, row: Any) -> OpenShellPolicyAssignment:
        return OpenShellPolicyAssignment(
            id=row["id"],
            policy_id=row["policy_id"],
            policy_version=int(row["policy_version"]),
            target_type=row["target_type"],
            target_id=row["target_id"],
            active=bool(row["active"]),
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _status_from_row(self, row: Any) -> OpenShellStatus:
        return OpenShellStatus(
            agent_id=row["agent_id"],
            status=row["status"],
            required=bool(row["required"]),
            active=bool(row["active"]),
            sandbox_id=row["sandbox_id"],
            policy_id=row["policy_id"],
            policy_version=row["policy_version"],
            checksum=row["checksum"],
            supervisor_pid=row["supervisor_pid"],
            detail=json_loads(row["detail"], {}),
            reported_at=row["reported_at"],
        )
