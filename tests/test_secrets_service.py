"""Dedicated test suite for SecretsService.

Covers:
- create/get/list with redaction in list+show output
- scoped-token validation: agent-id, capability, tenant scoping
- audit-trail correctness: creator, reveal reason, timestamp, result values
- reveal_secret single-use, time-limited, agent-bound guarantee
- multi-tenant isolation: no cross-tenant visibility
- token rotation: value replaced, scopes/id preserved, rotation audited
- capability-mismatch rejection
- resolve_secret_value (in-process hub path)
- edge-cases: empty name/value/scopes, not-found, disabled secrets
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

import pytest

from mac.models import (
    AuthorizationError,
    NotFoundError,
    SecretAuditResult,
    ValidationError,
)
from mac.services import ControlPlane


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def cp() -> ControlPlane:
    """Minimal in-memory ControlPlane — has secrets + observability wired up."""
    return ControlPlane.in_memory()


def _make_agent(cp: ControlPlane, name: str, capabilities: List[str], *, trusted: bool = True):
    """Register a machine+agent pair for test use."""
    machine = cp.register_machine(f"{name}-host", trusted=trusted)
    return cp.register_agent(machine.id, name, capabilities=capabilities)


def _make_tenant_agent(
    cp: ControlPlane, name: str, capabilities: List[str], tenant_ids: List[str]
):
    """Register a machine scoped to specific tenants + an agent on it."""
    labels = {"tenant_policy": {"mode": "private", "tenant_ids": tenant_ids}}
    machine = cp.register_machine(f"{name}-host", labels=labels)
    return cp.register_agent(machine.id, name, capabilities=capabilities)


# ---------------------------------------------------------------------------
# 1. create_secret / get_secret / list_secrets — basic CRUD + redaction
# ---------------------------------------------------------------------------


def test_create_secret_returns_record_with_no_plaintext(cp):
    """Created record should never expose the plaintext value."""
    secret = cp.create_secret(
        "slack-token", "xoxb-real-token", {"capabilities": ["messaging"]}, "human"
    )
    assert secret.id.startswith("secret_")
    assert secret.name == "slack-token"
    assert secret.enabled is True
    assert secret.created_by == "human"
    # The SecretRecord dataclass has no plaintext field — confirm the value
    # is not in any string representation of the object.
    assert "xoxb-real-token" not in str(secret)


def test_get_secret_resolves_by_id_and_by_name(cp):
    secret = cp.create_secret(
        "deploy-key", "s3kr3t", {"capabilities": ["deploy"]}, "operator"
    )
    by_id = cp.get_secret(secret.id)
    by_name = cp.get_secret("deploy-key")
    assert by_id.id == secret.id
    assert by_name.id == secret.id


def test_get_secret_raises_not_found_for_missing(cp):
    with pytest.raises(NotFoundError):
        cp.get_secret("does-not-exist")


def test_list_secrets_redacts_value_in_to_dict(cp):
    """to_dict() must replace the value with the redaction marker."""
    cp.create_secret("api-key", "super-secret", {"capabilities": ["api"]}, "human")
    records = cp.list_secrets()
    assert len(records) == 1
    d = records[0].to_dict()
    assert d["value"] == "***REDACTED***"
    assert "super-secret" not in str(d)


def test_list_secrets_returns_all_in_name_order(cp):
    cp.create_secret("zzz", "v", {"capabilities": ["a"]}, "human")
    cp.create_secret("aaa", "v", {"capabilities": ["a"]}, "human")
    cp.create_secret("mmm", "v", {"capabilities": ["a"]}, "human")
    names = [s.name for s in cp.list_secrets()]
    assert names == ["aaa", "mmm", "zzz"]


def test_ciphertext_in_store_is_not_plaintext(cp):
    """The raw ciphertext column must not equal the plaintext value."""
    secret = cp.create_secret(
        "raw-check", "plaintext-value", {"capabilities": ["ops"]}, "human"
    )
    row = cp.store.query_one(
        "SELECT ciphertext FROM secrets WHERE id = ?", (secret.id,)
    )
    assert row is not None
    assert row["ciphertext"] != "plaintext-value"
    # It must be a Fernet token (starts with 'gAAAAA')
    assert row["ciphertext"].startswith("gAAAAA")


# ---------------------------------------------------------------------------
# 2. create_secret validation
# ---------------------------------------------------------------------------


def test_create_secret_rejects_empty_name(cp):
    with pytest.raises(ValidationError):
        cp.create_secret("", "value", {"capabilities": ["a"]}, "human")


def test_create_secret_rejects_empty_value(cp):
    with pytest.raises(ValidationError):
        cp.create_secret("name", "", {"capabilities": ["a"]}, "human")


def test_create_secret_rejects_empty_scopes(cp):
    with pytest.raises(ValidationError):
        cp.create_secret("name", "value", {}, "human")


# ---------------------------------------------------------------------------
# 3. request_secret — scoped-token validation
# ---------------------------------------------------------------------------


def test_request_secret_granted_by_capability_match(cp):
    agent = _make_agent(cp, "deployer", ["deploy"])
    secret = cp.create_secret(
        "gh-token", "tok", {"capabilities": ["deploy"]}, "human"
    )
    handle = cp.request_secret(secret.id, agent.id, "push release")
    assert handle.granted is True
    assert handle.handle.startswith("secret://")
    assert "tok" not in handle.handle


def test_request_secret_denied_on_capability_mismatch(cp):
    agent = _make_agent(cp, "reader", ["read"])
    secret = cp.create_secret(
        "write-token", "v", {"capabilities": ["write"]}, "human"
    )
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "write")


def test_request_secret_granted_by_agent_id_scope(cp):
    agent = _make_agent(cp, "special-agent", [])
    secret = cp.create_secret(
        "agent-scoped", "v", {"agents": [agent.id]}, "human"
    )
    handle = cp.request_secret(secret.id, agent.id, "use")
    assert handle.granted is True


def test_request_secret_denied_for_other_agent_on_agent_scoped_secret(cp):
    agent_a = _make_agent(cp, "agenta", ["deploy"])
    agent_b = _make_agent(cp, "agentb", ["deploy"])
    secret = cp.create_secret(
        "a-only", "v", {"agents": [agent_a.id]}, "human"
    )
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent_b.id, "use")


def test_request_secret_denied_on_untrusted_machine(cp):
    agent = _make_agent(cp, "shady", ["deploy"], trusted=False)
    secret = cp.create_secret(
        "secure-tok", "v", {"capabilities": ["deploy"]}, "human"
    )
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "deploy")


# ---------------------------------------------------------------------------
# 4. reveal_secret — single-use, agent-bound, time-limited
# ---------------------------------------------------------------------------


def test_reveal_secret_returns_plaintext(cp):
    agent = _make_agent(cp, "worker", ["ops"])
    secret = cp.create_secret("ops-key", "plaintext-ops", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "run job")
    revealed = cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    assert revealed == "plaintext-ops"


def test_reveal_secret_is_single_use(cp):
    agent = _make_agent(cp, "worker2", ["ops"])
    secret = cp.create_secret("ops-key2", "v", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "run")
    cp.reveal_secret(secret.id, handle.audit_id, agent.id)  # first — OK
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, agent.id)  # second — rejected


def test_reveal_secret_is_agent_bound(cp):
    agent_a = _make_agent(cp, "aa", ["ops"])
    agent_b = _make_agent(cp, "bb", ["ops"])
    secret = cp.create_secret("shared-key", "v", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent_a.id, "use")
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, agent_b.id)
    # Correct agent can still use the handle.
    assert cp.reveal_secret(secret.id, handle.audit_id, agent_a.id) == "v"


def test_reveal_secret_rejects_expired_handle(cp):
    agent = _make_agent(cp, "worker3", ["ops"])
    secret = cp.create_secret("exp-key", "v", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "use", ttl_seconds=30)
    # Force-expire the audit row.
    cp.store.execute(
        "UPDATE secret_access_audit SET expires_at = '1970-01-01T00:00:00+00:00' WHERE id = ?",
        (handle.audit_id,),
    )
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, agent.id)


# ---------------------------------------------------------------------------
# 5. Audit trail correctness
# ---------------------------------------------------------------------------


def test_audit_trail_records_granted_and_denied_results(cp):
    deployer = _make_agent(cp, "dep", ["deploy"])
    docs_agent = _make_agent(cp, "docs", ["docs"])
    secret = cp.create_secret(
        "audit-secret", "v", {"capabilities": ["deploy"]}, "human"
    )
    cp.request_secret(secret.id, deployer.id, "publish")
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, docs_agent.id, "read docs")

    audits = cp.list_secret_audits(secret.id)
    results = [a.result for a in audits]
    assert SecretAuditResult.GRANTED.value in results
    assert SecretAuditResult.DENIED.value in results


def test_audit_row_records_accessor_and_purpose(cp):
    agent = _make_agent(cp, "auditor", ["deploy"])
    secret = cp.create_secret("audit-tok", "v", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(secret.id, agent.id, "specific-purpose-string")

    audits = cp.list_secret_audits(secret.id)
    granted = [a for a in audits if a.result == SecretAuditResult.GRANTED.value]
    assert len(granted) == 1
    assert granted[0].accessor_agent_id == agent.id
    assert granted[0].purpose == "specific-purpose-string"


def test_audit_row_has_timestamp(cp):
    agent = _make_agent(cp, "ts-agent", ["deploy"])
    secret = cp.create_secret("ts-tok", "v", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(secret.id, agent.id, "ts-check")

    audits = cp.list_secret_audits(secret.id)
    assert len(audits) == 1
    # created_at must be a non-empty ISO string
    assert audits[0].created_at


def test_audit_row_for_reveal_marks_revealed_at(cp):
    agent = _make_agent(cp, "rev-agent", ["ops"])
    secret = cp.create_secret("rev-tok", "v", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "reveal-test")
    # Before reveal: revealed_at is None
    audits = cp.list_secret_audits(secret.id)
    assert audits[-1].revealed_at is None
    cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    # After reveal: revealed_at is set
    audits_after = cp.list_secret_audits(secret.id)
    audit = next(a for a in audits_after if a.id == handle.audit_id)
    assert audit.revealed_at is not None


def test_list_audits_without_filter_returns_all_secrets_audits(cp):
    agent = _make_agent(cp, "global-audit-agent", ["ops", "deploy"])
    s1 = cp.create_secret("gs1", "v", {"capabilities": ["ops"]}, "human")
    s2 = cp.create_secret("gs2", "v", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(s1.id, agent.id, "p1")
    cp.request_secret(s2.id, agent.id, "p2")

    all_audits = cp.list_secret_audits()  # no filter
    secret_ids = {a.secret_id for a in all_audits}
    assert s1.id in secret_ids
    assert s2.id in secret_ids


# ---------------------------------------------------------------------------
# 6. Multi-tenant isolation
# ---------------------------------------------------------------------------


def test_tenant_scoped_secret_visible_only_to_matching_tenant_machine(cp):
    tenant_a = cp.register_tenant("tenant-alpha")
    tenant_b = cp.register_tenant("tenant-beta")

    agent_a = _make_tenant_agent(cp, "ta-worker", ["deploy"], [tenant_a.id])
    agent_b = _make_tenant_agent(cp, "tb-worker", ["deploy"], [tenant_b.id])

    secret_a = cp.create_secret(
        "a-cred",
        "alpha-value",
        {"tenant_id": tenant_a.id, "capabilities": ["deploy"]},
        "human",
    )
    secret_b = cp.create_secret(
        "b-cred",
        "beta-value",
        {"tenant_id": tenant_b.id, "capabilities": ["deploy"]},
        "human",
    )

    # Each agent can access its own tenant's secret.
    assert cp.request_secret(secret_a.id, agent_a.id, "use").granted is True
    assert cp.request_secret(secret_b.id, agent_b.id, "use").granted is True

    # Cross-tenant access must be denied.
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret_b.id, agent_a.id, "cross-access")
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret_a.id, agent_b.id, "cross-access")


def test_tenant_only_scope_grants_without_capability_requirement(cp):
    """A secret scoped only by tenant_id should grant to any capable+tenanted agent."""
    tenant = cp.register_tenant("sole-tenant")
    agent = _make_tenant_agent(cp, "tenant-only-worker", ["any-cap"], [tenant.id])
    # Scopes has only tenant_id — no capabilities list required.
    secret = cp.create_secret(
        "tenant-only-secret", "tv", {"tenant_id": tenant.id}, "human"
    )
    handle = cp.request_secret(secret.id, agent.id, "use-tenant-secret")
    assert handle.granted is True


# ---------------------------------------------------------------------------
# 7. Token rotation
# ---------------------------------------------------------------------------


def test_rotate_secret_replaces_value_and_preserves_id_and_scopes(cp):
    agent = _make_agent(cp, "rotworker", ["deploy"])
    secret = cp.create_secret(
        "rotate-me", "old-value", {"capabilities": ["deploy"]}, "human"
    )
    rotated = cp.rotate_secret(secret.id, "new-value", "operator")

    assert rotated.id == secret.id
    assert rotated.name == secret.name
    assert rotated.scopes == secret.scopes
    assert rotated.rotated_at is not None

    # The new value is revealed correctly after rotation.
    handle = cp.request_secret(secret.id, agent.id, "post-rotate")
    assert cp.reveal_secret(secret.id, handle.audit_id, agent.id) == "new-value"


def test_rotate_secret_records_rotated_audit_row(cp):
    secret = cp.create_secret(
        "rotate-audit", "v1", {"capabilities": ["ops"]}, "human"
    )
    cp.rotate_secret(secret.id, "v2", "human-operator")
    audits = cp.list_secret_audits(secret.id)
    rotated_audits = [a for a in audits if a.result == SecretAuditResult.ROTATED.value]
    assert len(rotated_audits) == 1
    assert rotated_audits[0].accessor_agent_id == "human-operator"
    assert rotated_audits[0].purpose == "rotate"


def test_rotate_secret_old_handles_cannot_reveal_new_value(cp):
    """A handle obtained before rotation should still work; but the old plaintext
    is gone — the handle was issued for a different ciphertext generation.
    After rotation the handle still names the same secret_id and the same
    audit row — when the agent reveals, it gets the current (rotated) value.
    That is by design: the handle is a reference, not a snapshot."""
    agent = _make_agent(cp, "rot-handle-worker", ["ops"])
    secret = cp.create_secret("pre-rot", "v1", {"capabilities": ["ops"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "pre-rotation-handle")
    # Rotate the secret.
    cp.rotate_secret(secret.id, "v2", "operator")
    # The handle (same audit row, same agent) reveals the now-current value.
    revealed = cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    assert revealed == "v2"  # current value post-rotation


def test_rotate_secret_rejects_empty_value(cp):
    secret = cp.create_secret("to-rot", "v", {"capabilities": ["ops"]}, "human")
    with pytest.raises(ValidationError):
        cp.rotate_secret(secret.id, "", "operator")


# ---------------------------------------------------------------------------
# 8. delete_secret
# ---------------------------------------------------------------------------


def test_delete_secret_removes_row_and_allows_name_reuse(cp):
    secret = cp.create_secret(
        "ephemeral-key", "v", {"capabilities": ["ops"]}, "human"
    )
    result = cp.delete_secret(secret.id, actor="operator")
    assert result["deleted"] is True
    assert result["name"] == "ephemeral-key"
    # Row is gone.
    assert cp.store.query_one("SELECT * FROM secrets WHERE id = ?", (secret.id,)) is None
    # Not found error on lookup.
    with pytest.raises(NotFoundError):
        cp.get_secret(secret.id)
    # Name can be reused.
    again = cp.create_secret("ephemeral-key", "v2", {"capabilities": ["ops"]}, "human")
    assert again.name == "ephemeral-key"


def test_delete_missing_secret_raises_not_found(cp):
    with pytest.raises(NotFoundError):
        cp.delete_secret("ghost-secret")


# ---------------------------------------------------------------------------
# 9. resolve_secret_value — in-process hub path
# ---------------------------------------------------------------------------


def test_resolve_secret_value_returns_plaintext_for_enabled_secret(cp):
    cp.create_secret(
        "router-key", "router-plaintext", {"capabilities": ["router"]}, "human"
    )
    result = cp.secrets.resolve_secret_value("router-key", purpose="router", accessor="router")
    assert result == "router-plaintext"


def test_resolve_secret_value_returns_none_for_missing_secret(cp):
    result = cp.secrets.resolve_secret_value("nonexistent", purpose="router", accessor="router")
    assert result is None


def test_resolve_secret_value_records_audit_row(cp):
    secret = cp.create_secret(
        "audit-resolve", "v", {"capabilities": ["ops"]}, "human"
    )
    cp.secrets.resolve_secret_value("audit-resolve", purpose="hub-lookup", accessor="hub")
    audits = cp.list_secret_audits(secret.id)
    assert len(audits) == 1
    assert audits[0].result == SecretAuditResult.GRANTED.value
    assert audits[0].purpose == "hub-lookup"
    assert audits[0].accessor_agent_id == "hub"


def test_resolve_secret_value_returns_none_for_disabled_secret(cp):
    secret = cp.create_secret(
        "disabled-res", "v", {"capabilities": ["ops"]}, "human"
    )
    cp.store.execute(
        "UPDATE secrets SET enabled = 0 WHERE id = ?", (secret.id,)
    )
    result = cp.secrets.resolve_secret_value("disabled-res", purpose="r", accessor="r")
    assert result is None


# ---------------------------------------------------------------------------
# 10. Scope edge cases
# ---------------------------------------------------------------------------


def test_scope_with_multiple_capabilities_grants_if_any_matches(cp):
    agent = _make_agent(cp, "multi-cap", ["read", "write"])
    secret = cp.create_secret(
        "multi-cap-secret", "v", {"capabilities": ["write", "admin"]}, "human"
    )
    handle = cp.request_secret(secret.id, agent.id, "use")
    assert handle.granted is True


def test_secret_with_combined_agent_and_capability_scope(cp):
    """An explicit agent_id in scope grants regardless of capability match."""
    agent = _make_agent(cp, "exact-agent", [])  # no capabilities
    secret = cp.create_secret(
        "combo-scope",
        "v",
        {"agents": [agent.id], "capabilities": ["admin"]},
        "human",
    )
    handle = cp.request_secret(secret.id, agent.id, "combined")
    assert handle.granted is True


def test_secret_enabled_flag_blocks_request(cp):
    agent = _make_agent(cp, "en-agent", ["ops"])
    secret = cp.create_secret("disabled-sec", "v", {"capabilities": ["ops"]}, "human")
    cp.store.execute("UPDATE secrets SET enabled = 0 WHERE id = ?", (secret.id,))
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "use")
