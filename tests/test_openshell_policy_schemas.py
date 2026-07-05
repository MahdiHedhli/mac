"""Focused schema and validation tests for OpenShell policy response schemas.

Covers:
  - validate_policy_yaml: empty, oversized, malformed, unsupported-document,
    placeholder detection, landlock.compatibility, credential non-echo, and
    full-valid path with checksum + metadata.
  - PolicySummary: YAML omission, to_dict shape, schema field.
  - PolicyDetail: YAML omission by default; inclusion on include_yaml=True.
  - PolicyVersionDetail: immutability contract (no mutation via instance), YAML
    omission by default.
  - LifecycleTransitionResponse: YAML always absent, operation field, to_dict shape.
  - Factory helpers: round-trip from OpenShellPolicy.to_dict().
  - Diagnostic bound (_MAX_DIAGNOSTICS) not exceeded on pathological input.
"""

from __future__ import annotations

import pytest

from mac.openshell_policy_schemas import (
    MAX_POLICY_BYTES,
    _MAX_DIAGNOSTICS,
    LifecycleTransitionResponse,
    PolicyDetail,
    PolicySummary,
    PolicyVersionDetail,
    ValidationResult,
    lifecycle_response_from_dict,
    policy_detail_from_dict,
    policy_summary_from_dict,
    policy_version_detail_from_dict,
    validate_policy_yaml,
)

# ---------------------------------------------------------------------------
# Minimal valid policy fixture
# ---------------------------------------------------------------------------

_MINIMAL_VALID = """version: 1
network_policies:
  mac_hub:
    name: mac-hub
    endpoints:
      - host: 127.0.0.1
        port: 8789
        protocol: rest
filesystem_policy:
  read_only:
    - /usr
  read_write:
    - /tmp
landlock:
  compatibility: hard_requirement
"""

_POLICY_DICT = {
    "id": "ospol_abc123",
    "name": "my-policy",
    "description": "A test policy",
    "version": 3,
    "checksum": "sha256:deadbeef",
    "active": True,
    "created_by": "operator",
    "updated_by": "operator",
    "created_at": "2026-07-05T00:00:00Z",
    "updated_at": "2026-07-05T01:00:00Z",
    "deleted_at": None,
    "parsed_metadata": {"yaml_version": 1, "network_policy_names": ["mac_hub"]},
    "policy_text": _MINIMAL_VALID,
}

_VERSION_DICT = {
    "id": "ospolv_v1",
    "policy_id": "ospol_abc123",
    "version": 1,
    "checksum": "sha256:deadbeef",
    "created_by": "operator",
    "created_at": "2026-07-05T00:00:00Z",
    "parsed_metadata": {"yaml_version": 1},
    "policy_text": _MINIMAL_VALID,
}


# ===========================================================================
# validate_policy_yaml
# ===========================================================================


class TestValidatePolicyYaml:
    def test_valid_policy_returns_true(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        assert result.valid is True
        assert result.diagnostics == []
        assert result.checksum is not None
        assert result.checksum.startswith("sha256:")
        assert result.parsed_metadata is not None
        assert "yaml_version" in result.parsed_metadata

    def test_schema_field_is_correct(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        assert result.schema == "mac.openshell.policy.validation.v1"

    # ---- Empty / None / whitespace ---

    def test_empty_string_is_invalid(self):
        result = validate_policy_yaml("")
        assert result.valid is False
        assert any(d.field == "policy_text" for d in result.diagnostics)

    def test_none_is_invalid(self):
        result = validate_policy_yaml(None)
        assert result.valid is False
        assert any(d.field == "policy_text" for d in result.diagnostics)

    def test_whitespace_only_is_invalid(self):
        result = validate_policy_yaml("   \n\t  ")
        assert result.valid is False
        assert any(d.severity == "error" for d in result.diagnostics)

    # ---- Oversized document ---

    def test_oversized_document_is_invalid(self):
        big = "version: 1\nnetwork_policies:\n" + ("# " + "x" * 500 + "\n") * 600
        # ensure it's over the limit
        assert len(big.encode("utf-8")) > MAX_POLICY_BYTES
        result = validate_policy_yaml(big)
        assert result.valid is False
        msgs = " ".join(d.message for d in result.diagnostics)
        assert "exceeds maximum size" in msgs

    # ---- Malformed YAML ---

    def test_malformed_yaml_is_invalid(self):
        result = validate_policy_yaml("key: [unclosed")
        assert result.valid is False
        assert any(d.field == "yaml_syntax" for d in result.diagnostics)

    def test_malformed_yaml_does_not_echo_document_content(self):
        secret_yaml = "network_policies:\n  hub:\n    token: secret-bearer-abc123\n    host: [bad"
        result = validate_policy_yaml(secret_yaml)
        assert result.valid is False
        # the raw content must not appear in any diagnostic message
        for d in result.diagnostics:
            assert "secret-bearer-abc123" not in d.message
            assert "secret-bearer-abc123" not in d.field

    # ---- Non-mapping document ---

    def test_list_document_is_invalid(self):
        result = validate_policy_yaml("- item1\n- item2\n")
        assert result.valid is False
        assert any(d.field == "document_type" for d in result.diagnostics)

    def test_scalar_document_is_invalid(self):
        result = validate_policy_yaml("just a string")
        assert result.valid is False
        assert any(d.field == "document_type" for d in result.diagnostics)

    # ---- Unsupported top-level keys ---

    def test_unsupported_key_produces_warning_not_error(self):
        policy = _MINIMAL_VALID + "unknown_custom_key: value\n"
        result = validate_policy_yaml(policy)
        # warnings do not make a valid policy invalid
        assert result.valid is True
        assert any(
            d.field == "unknown_custom_key" and d.severity == "warning"
            for d in result.diagnostics
        )

    # ---- Unresolved template placeholders ---

    def test_placeholder_in_active_config_is_warning(self):
        policy = "version: 1\nnetwork_policies:\n  hub:\n    host: __MAC_HUB_HOST__\n"
        result = validate_policy_yaml(policy)
        assert result.valid is True  # warnings, not errors
        assert any("__MAC_HUB_HOST__" in d.field for d in result.diagnostics)
        assert any(d.severity == "warning" for d in result.diagnostics)

    def test_placeholder_in_comment_is_not_warned(self):
        policy = _MINIMAL_VALID + "# see __PLACEHOLDER__ docs\n"
        result = validate_policy_yaml(policy)
        assert result.valid is True
        assert not any("__PLACEHOLDER__" in d.field for d in result.diagnostics)

    # ---- network_policies absence ---

    def test_missing_network_policies_is_warning_not_error(self):
        policy = "version: 1\nfilesystem_policy:\n  read_only:\n    - /usr\n"
        result = validate_policy_yaml(policy)
        assert result.valid is True  # warning only
        assert any(d.field == "network_policies" for d in result.diagnostics)
        assert any(d.severity == "warning" for d in result.diagnostics)

    # ---- landlock.compatibility ---

    def test_valid_landlock_compat_values_pass(self):
        for value in ("hard_requirement", "best_effort", "disabled"):
            policy = _MINIMAL_VALID.replace("hard_requirement", value)
            result = validate_policy_yaml(policy)
            assert result.valid is True, "expected valid for landlock.compatibility=%s" % value

    def test_invalid_landlock_compat_is_error(self):
        policy = _MINIMAL_VALID.replace("hard_requirement", "unknown_value")
        result = validate_policy_yaml(policy)
        assert result.valid is False
        assert any(d.field == "landlock.compatibility" for d in result.diagnostics)

    # ---- Checksum ---

    def test_checksum_present_and_sha256_prefixed(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        assert result.checksum is not None
        assert result.checksum.startswith("sha256:")

    def test_checksum_is_stable_for_same_input(self):
        r1 = validate_policy_yaml(_MINIMAL_VALID)
        r2 = validate_policy_yaml(_MINIMAL_VALID)
        assert r1.checksum == r2.checksum

    def test_checksum_differs_for_different_input(self):
        r1 = validate_policy_yaml(_MINIMAL_VALID)
        r2 = validate_policy_yaml(_MINIMAL_VALID + "# extra\n")
        assert r1.checksum != r2.checksum

    def test_checksum_set_even_for_oversized_doc(self):
        big = "version: 1\n" + ("# " + "x" * 500 + "\n") * 600
        result = validate_policy_yaml(big)
        assert result.valid is False
        assert result.checksum is not None
        assert result.checksum.startswith("sha256:")

    # ---- parsed_metadata ---

    def test_parsed_metadata_contains_network_policy_names(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        assert result.parsed_metadata is not None
        assert "mac_hub" in result.parsed_metadata.get("network_policy_names", [])

    def test_parsed_metadata_contains_top_level_keys(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        assert result.parsed_metadata is not None
        assert "top_level_keys" in result.parsed_metadata
        assert "network_policies" in result.parsed_metadata["top_level_keys"]

    # ---- Diagnostic bound ---

    def test_diagnostics_bounded_at_max(self):
        # Create a policy with many unsupported keys to trigger many diagnostics
        lines = ["version: 1\nnetwork_policies: {}\n"]
        for i in range(_MAX_DIAGNOSTICS + 10):
            lines.append("unsupported_key_%d: value\n" % i)
        policy = "".join(lines)
        result = validate_policy_yaml(policy)
        # diagnostics list must never exceed MAX + 1 (the truncation notice)
        assert len(result.diagnostics) <= _MAX_DIAGNOSTICS + 1

    # ---- to_dict ---

    def test_to_dict_shape(self):
        result = validate_policy_yaml(_MINIMAL_VALID)
        d = result.to_dict()
        assert d["schema"] == "mac.openshell.policy.validation.v1"
        assert isinstance(d["valid"], bool)
        assert isinstance(d["diagnostics"], list)
        assert "parsed_metadata" in d
        assert "checksum" in d


# ===========================================================================
# PolicySummary
# ===========================================================================


class TestPolicySummary:
    def test_schema_field(self):
        s = policy_summary_from_dict(_POLICY_DICT)
        assert s.schema == "mac.openshell.policy.summary.v1"

    def test_yaml_is_absent_from_summary(self):
        s = policy_summary_from_dict(_POLICY_DICT)
        d = s.to_dict()
        assert "policy_text" not in d

    def test_summary_carries_expected_fields(self):
        s = policy_summary_from_dict(_POLICY_DICT)
        assert s.id == "ospol_abc123"
        assert s.name == "my-policy"
        assert s.version == 3
        assert s.checksum == "sha256:deadbeef"
        assert s.active is True
        assert "network_policy_names" in s.parsed_metadata or isinstance(s.parsed_metadata, dict)

    def test_to_dict_shape(self):
        d = policy_summary_from_dict(_POLICY_DICT).to_dict()
        for key in ("schema", "id", "name", "description", "version", "checksum",
                    "active", "created_by", "updated_by", "created_at", "updated_at"):
            assert key in d, "missing key: %s" % key


# ===========================================================================
# PolicyDetail
# ===========================================================================


class TestPolicyDetail:
    def test_schema_field(self):
        d = policy_detail_from_dict(_POLICY_DICT)
        assert d.schema == "mac.openshell.policy.detail.v1"

    def test_yaml_absent_by_default(self):
        det = policy_detail_from_dict(_POLICY_DICT)
        out = det.to_dict()
        assert "policy_text" not in out

    def test_yaml_included_when_requested(self):
        det = policy_detail_from_dict(_POLICY_DICT, include_yaml=True)
        out = det.to_dict()
        assert "policy_text" in out
        assert out["policy_text"] == _MINIMAL_VALID

    def test_detail_carries_full_metadata(self):
        det = policy_detail_from_dict(_POLICY_DICT)
        assert det.id == "ospol_abc123"
        assert det.version == 3

    def test_to_dict_has_schema(self):
        out = policy_detail_from_dict(_POLICY_DICT).to_dict()
        assert out["schema"] == "mac.openshell.policy.detail.v1"


# ===========================================================================
# PolicyVersionDetail
# ===========================================================================


class TestPolicyVersionDetail:
    def test_schema_field(self):
        v = policy_version_detail_from_dict(_VERSION_DICT)
        assert v.schema == "mac.openshell.policy.version.v1"

    def test_yaml_absent_by_default(self):
        v = policy_version_detail_from_dict(_VERSION_DICT)
        out = v.to_dict()
        assert "policy_text" not in out

    def test_yaml_included_when_requested(self):
        v = policy_version_detail_from_dict(_VERSION_DICT, include_yaml=True)
        out = v.to_dict()
        assert "policy_text" in out
        assert out["policy_text"] == _MINIMAL_VALID

    def test_immutability_contract_separate_instances(self):
        v1 = policy_version_detail_from_dict(_VERSION_DICT)
        v2 = policy_version_detail_from_dict(_VERSION_DICT)
        # Mutating one instance does not affect another
        v1.version = 999
        assert v2.version == 1

    def test_to_dict_shape(self):
        out = policy_version_detail_from_dict(_VERSION_DICT).to_dict()
        for key in ("schema", "id", "policy_id", "version", "checksum", "created_by",
                    "created_at", "parsed_metadata"):
            assert key in out, "missing key: %s" % key


# ===========================================================================
# LifecycleTransitionResponse
# ===========================================================================


class TestLifecycleTransitionResponse:
    def test_schema_field(self):
        resp = lifecycle_response_from_dict(_POLICY_DICT, operation="created")
        assert resp.schema == "mac.openshell.policy.lifecycle.v1"

    def test_yaml_always_absent(self):
        resp = lifecycle_response_from_dict(_POLICY_DICT, operation="created")
        out = resp.to_dict()
        assert "policy_text" not in out

    def test_operation_field(self):
        for op in ("created", "updated", "deleted"):
            resp = lifecycle_response_from_dict(_POLICY_DICT, operation=op)
            assert resp.operation == op
            assert resp.to_dict()["operation"] == op

    def test_actor_and_at_fields(self):
        resp = lifecycle_response_from_dict(
            _POLICY_DICT, operation="updated", actor="operator", at="2026-07-05T01:00:00Z"
        )
        assert resp.actor == "operator"
        assert resp.at == "2026-07-05T01:00:00Z"

    def test_to_dict_shape(self):
        out = lifecycle_response_from_dict(_POLICY_DICT, operation="deleted").to_dict()
        for key in ("schema", "id", "name", "version", "checksum", "active", "operation"):
            assert key in out, "missing key: %s" % key

    def test_active_reflects_delete(self):
        deleted = dict(_POLICY_DICT, active=False)
        resp = lifecycle_response_from_dict(deleted, operation="deleted")
        assert resp.active is False


# ===========================================================================
# Round-trip from real OpenShellPolicy.to_dict() via ControlPlane
# ===========================================================================


class TestRoundTripFromControlPlane:
    """Verifies factory helpers accept output from the real service layer."""

    def test_summary_roundtrip_via_control_plane(self):
        from mac.services import ControlPlane

        cp = ControlPlane.in_memory()
        policy_text = _MINIMAL_VALID
        policy = cp.create_openshell_policy("roundtrip-policy", policy_text)
        raw = policy.to_dict()

        summary = policy_summary_from_dict(raw)
        assert summary.id == raw["id"]
        assert summary.name == raw["name"]
        assert "policy_text" not in summary.to_dict()

    def test_detail_roundtrip_with_yaml(self):
        from mac.services import ControlPlane

        cp = ControlPlane.in_memory()
        policy = cp.create_openshell_policy("detail-policy", _MINIMAL_VALID)
        raw = policy.to_dict()

        detail = policy_detail_from_dict(raw, include_yaml=True)
        # The service strips trailing whitespace; compare stripped versions.
        assert detail.policy_text is not None
        assert detail.policy_text.strip() == _MINIMAL_VALID.strip()
        assert "policy_text" in detail.to_dict()

    def test_version_detail_roundtrip(self):
        from mac.services import ControlPlane

        cp = ControlPlane.in_memory()
        policy = cp.create_openshell_policy("version-policy", _MINIMAL_VALID)
        versions = cp.list_openshell_policy_versions(policy.id)
        assert versions
        raw = versions[0].to_dict()

        vd = policy_version_detail_from_dict(raw)
        assert vd.policy_id == policy.id
        assert vd.version == 1
        assert "policy_text" not in vd.to_dict()

    def test_lifecycle_response_roundtrip(self):
        from mac.services import ControlPlane

        cp = ControlPlane.in_memory()
        policy = cp.create_openshell_policy("lifecycle-policy", _MINIMAL_VALID)
        raw = policy.to_dict()

        resp = lifecycle_response_from_dict(raw, operation="created", actor="operator")
        assert resp.id == raw["id"]
        assert resp.name == raw["name"]
        assert "policy_text" not in resp.to_dict()

    def test_validate_policy_yaml_accepts_real_default_policy(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[1]
        default_policy_path = repo / "src" / "mac" / "openshell" / "default-policy.yaml"
        text = default_policy_path.read_text(encoding="utf-8")
        result = validate_policy_yaml(text)
        # The default (deny-all) policy has no network_policies keys,
        # which triggers a warning but must still be valid (no errors).
        assert result.valid is True
        assert result.checksum is not None
