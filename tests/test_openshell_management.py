from __future__ import annotations

from mac.openshell_collector import normalize_openshell_event
from mac.openshell_service import (
    MAX_POLICY_YAML_BYTES,
    policy_response,
    policy_transition_response,
    policy_version_response,
    validate_policy_yaml,
)
from mac.openshell_supervisor import build_supervisor_argv
from mac.services import ControlPlane


POLICY = """version: 1
network_policies:
  mac_hub:
    name: mac-hub
    endpoints:
      - host: 127.0.0.1
        port: 8789
        protocol: rest
"""


def _agent(cp: ControlPlane):
    # openshell_required is data-driven from the agent's own resources (no
    # hardcoded name allowlist), so the agent record must carry the flag.
    machine = cp.register_machine("rocky", resources={"openshell_required": True})
    return cp.register_agent(
        machine.id, "rocky", capabilities=["python"], resources={"openshell_required": True}
    )


def test_openshell_policy_crud_versions_assignment_and_status():
    cp = ControlPlane.in_memory()
    agent = _agent(cp)

    policy = cp.create_openshell_policy("default", POLICY, created_by="operator")
    assert policy.version == 1
    assert policy.checksum.startswith("sha256:")
    assert policy.parsed_metadata["network_policy_names"] == ["mac_hub"]
    summary = policy_response(policy)
    assert summary["schema"] == "mac.openshell.policy.summary.v1"
    assert summary["yaml_included"] is False
    assert "policy_text" not in summary
    detail = policy_response(policy, include_yaml=True, detail=True)
    assert detail["schema"] == "mac.openshell.policy.detail.v1"
    assert detail["policy_text"] == POLICY.strip()
    transition = policy_transition_response("created", policy)
    assert transition["schema"] == "mac.openshell.policy.transition.v1"
    assert "policy_text" not in transition["policy"]

    updated = cp.update_openshell_policy(
        policy.id,
        policy_text=POLICY + "\n# comment\n",
        updated_by="operator",
    )
    assert updated.version == 2
    versions = cp.list_openshell_policy_versions(policy.id)
    assert [version.version for version in versions] == [2, 1]
    version_summary = policy_version_response(versions[0])
    assert version_summary["schema"] == "mac.openshell.policy.version.summary.v1"
    assert "policy_text" not in version_summary
    version_detail = policy_version_response(cp.get_openshell_policy_version(policy.id, "2"), include_yaml=True)
    assert version_detail["schema"] == "mac.openshell.policy.version.detail.v1"
    assert version_detail["policy_text"].endswith("# comment")

    assignment = cp.assign_openshell_policy(policy.id, target_type="agent", target_id=agent.id)
    assert assignment.policy_version == 2
    status = cp.report_openshell_status(
        agent.id,
        status="active",
        sandbox_id="sandbox-1",
        policy_id=policy.id,
        policy_version=2,
        checksum=updated.checksum,
    )
    assert status.status == "active"

    detail = cp.get_openshell_status(agent.id)
    assert detail["required"] is True
    assert detail["effective"]["deployed"] is True
    assert detail["assignment"]["id"] == assignment.id
    assert detail["policy"]["yaml_included"] is False
    assert "policy_text" not in detail["policy"]


def test_openshell_policy_validation_contracts_are_bounded_and_redacted():
    valid = validate_policy_yaml(POLICY)
    assert valid["schema"] == "mac.openshell.policy.validation.v1"
    assert valid["valid"] is True
    assert valid["checksum"].startswith("sha256:")
    assert valid["parsed_metadata"]["network_policy_names"] == ["mac_hub"]
    assert valid["diagnostics"] == []

    empty = validate_policy_yaml("  \n")
    assert empty["valid"] is False
    assert empty["diagnostics"][0]["code"] == "empty"

    oversized = validate_policy_yaml("version: 1\n# " + ("x" * MAX_POLICY_YAML_BYTES))
    assert oversized["valid"] is False
    assert oversized["diagnostics"][0]["code"] == "oversized"

    malformed = validate_policy_yaml("version: [unterminated\npassword: fleet-secret-value")
    assert malformed["valid"] is False
    assert malformed["diagnostics"][0]["code"] == "malformed"
    assert "fleet-secret-value" not in str(malformed["diagnostics"])

    unsupported = validate_policy_yaml("---\nversion: 1\n---\nversion: 1\n")
    assert unsupported["valid"] is False
    assert unsupported["diagnostics"][0]["code"] == "unsupported_document"

    bad_field = validate_policy_yaml(
        "version: 1\nnetwork_policies:\n  bad:\n    endpoints:\n      - host: hub\n        port: 70000\n"
    )
    assert bad_field["valid"] is False
    assert bad_field["diagnostics"][0]["path"].endswith(".port")

    templated = validate_policy_yaml(
        "version: 1\nnetwork_policies:\n  mac_hub:\n    endpoints:\n      - host: __MAC_HUB_HOST__\n        port: __MAC_HUB_PORT__\n"
    )
    assert templated["valid"] is True


def test_action_events_project_command_audit_export_and_memory_summary():
    cp = ControlPlane.in_memory()
    agent = _agent(cp)
    task = cp.create_task("action task", required_capabilities=["python"])

    cp.record_command_audit(
        agent.id,
        "completed",
        ["pytest", "--token", "secret-value"],
        "/repo",
        task_id=task.id,
        command_id="cmd-1",
        returncode=0,
    )
    events = cp.list_action_events(action_type="command", task_id=task.id)
    assert events
    assert events[0].command_id == "cmd-1"
    assert events[0].outcome == "success"
    assert "<redacted>" in events[0].attributes["argv"]

    exported = cp.export_action_events_otlp(task_id=task.id)
    assert exported["event_count"] >= 1
    assert exported["resourceSpans"][0]["scopeSpans"][0]["spans"]

    summary = cp.summarize_actions_to_memory(agent_id=agent.id, write=True)
    assert summary["memory"]["record_type"] == "action_summary"


def test_openshell_collector_normalizes_denials_and_supervisor_command():
    event = normalize_openshell_event(
        {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "category": "network",
            "operation": "connect",
            "disposition": "denied",
            "policy_id": "ospol_1",
        },
        agent_id="agent_rocky",
        sandbox_id="sandbox-1",
    )
    assert event["outcome"] == "denied"
    assert event["severity"] == "warning"
    assert event["action_type"] == "openshell.network"
    assert event["sandbox_id"] == "sandbox-1"

    argv = build_supervisor_argv(
        agent_id="agent_rocky",
        policy_path="/etc/mac/policy.yaml",
        child_argv=["mac-hermes-gateway"],
        openshell_bin="/usr/bin/openshell",
    )
    assert argv[:5] == ["/usr/bin/openshell", "sandbox", "create", "--no-auto-providers", "--policy"]
    assert "--name" in argv
    assert argv[argv.index("--") + 1 :] == ["mac-hermes-gateway"]
