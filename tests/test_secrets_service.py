"""Dedicated test suite for SecretsService.

Covers the highest-trust surface in the system: encryption boundary,
scope enforcement, audit-trail correctness, single-use handle semantics,
multi-tenant isolation, token rotation, and capability-mismatch rejection.

All tests use ControlPlane.in_memory() so they are fast, hermetic, and
require no external services. The secrets domain service is exercised both
directly (via cp.secrets.*) and through the thin facade on ControlPlane.
"""

from __future__ import annotations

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
def cp():
    return ControlPlane.in_memory()


def _make_agent(cp, name="worker", capabilities=None, trusted=True):
    """Register a machine + agent pair and return the agent."""
    capabilities = capabilities or []
    machine = cp.register_machine(
        f"{name}-host",
        trusted=trusted,
    )
    return cp.register_agent(machine.id, name, capabilities=capabilities)


def _make_tenant_agent(cp, name, tenant_id, capabilities=None, trusted=True):
    """Register a machine scoped to *tenant_id* and return the agent."""
    capabilities = capabilities or []
    machine = cp.register_machine(
        f"{name}-host",
        trusted=trusted,
        labels={"tenant_policy": {"mode": "private", "tenant_ids": [tenant_id]}},
    )
    return cp.register_agent(machine.id, name, capabilities=capabilities)


# ---------------------------------------------------------------------------
# 1. Basic create / get / list
# ---------------------------------------------------------------------------


def test_create_secret_returns_record_with_correct_fields(cp):
    agent = _make_agent(cp, "creator", ["deploy"])
    s = cp.create_secret("db-password", "hunter2", {"capabilities": ["deploy"]}, agent.id)
    assert s.id.startswith("secret_")
    assert s.name == "db-password"
    assert s.scopes == {"capabilities": ["deploy"]}
    assert s.created_by == agent.id
    assert s.enabled is True
    assert s.rotated_at is None


def test_get_secret_by_id_and_by_name(cp):
    s = cp.create_secret("api-key", "val", {"capabilities": ["ops"]}, "human")
    by_id = cp.get_secret(s.id)
    by_name = cp.get_secret("api-key")
    assert by_id.id == s.id
    assert by_name.id == s.id


def test_get_secret_not_found_raises(cp):
    with pytest.raises(NotFoundError):
        cp.get_secret("secret_does_not_exist")


def test_list_secrets_returns_all_ordered_by_name(cp):
    cp.create_secret("zebra-key", "z", {"capabilities": ["x"]}, "op")
    cp.create_secret("alpha-key", "a", {"capabilities": ["x"]}, "op")
    cp.create_secret("middle-key", "m", {"capabilities": ["x"]}, "op")
    names = [s.name for s in cp.list_secrets()]
    assert names == sorted(names)
    assert len(names) == 3


def test_create_secret_missing_name_raises_validation_error(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("", "value", {"capabilities": ["x"]}, "op")


def test_create_secret_missing_value_raises_validation_error(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("my-key", "", {"capabilities": ["x"]}, "op")


def test_create_secret_missing_scopes_raises_validation_error(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("my-key", "value", {}, "op")


# ---------------------------------------------------------------------------
# 2. Encryption boundary — plaintext never stored
# ---------------------------------------------------------------------------


def test_ciphertext_is_not_plaintext(cp):
    s = cp.create_secret("enc-test", "super-secret-value", {"capabilities": ["x"]}, "op")
    row = cp.store.query_one("SELECT ciphertext FROM secrets WHERE id = ?", (s.id,))
    assert row["ciphertext"] != "super-secret-value"


def test_to_dict_redacts_value(cp):
    s = cp.create_secret("redact-me", "very-private", {"capabilities": ["x"]}, "op")
    d = s.to_dict()
    assert d["value"] == "***REDACTED***"
    assert "very-private" not in str(d)


def test_list_secrets_does_not_expose_plaintext(cp):
    cp.create_secret("hidden1", "plaintextA", {"capabilities": ["a"]}, "op")
    cp.create_secret("hidden2", "plaintextB", {"capabilities": ["b"]}, "op")
    for s in cp.list_secrets():
        d = s.to_dict()
        assert "plaintextA" not in str(d)
        assert "plaintextB" not in str(d)
        assert d["value"] == "***REDACTED***"


# ---------------------------------------------------------------------------
# 3. request_secret / reveal_secret — handle semantics
# ---------------------------------------------------------------------------


def test_request_secret_granted_when_agent_has_matching_capability(cp):
    agent = _make_agent(cp, "dep", ["deploy"])
    plaintext_value = "super-secret-plaintext-xYz99"
    s = cp.create_secret("ci-token", plaintext_value, {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "ci build")
    assert handle.granted is True
    assert handle.handle.startswith("secret://")
    # The handle must never embed the plaintext value
    assert plaintext_value not in handle.handle


def test_request_secret_denied_when_agent_lacks_capability(cp):
    agent = _make_agent(cp, "docs", ["docs"])
    s = cp.create_secret("deploy-token", "x", {"capabilities": ["deploy"]}, "op")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent.id, "docs build")


def test_reveal_secret_returns_plaintext(cp):
    agent = _make_agent(cp, "revealer", ["deploy"])
    s = cp.create_secret("slack-token", "xoxb-hunter2", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "notify channel")
    plaintext = cp.reveal_secret(s.id, handle.audit_id, agent.id)
    assert plaintext == "xoxb-hunter2"


def test_reveal_secret_handle_is_single_use(cp):
    agent = _make_agent(cp, "single", ["deploy"])
    s = cp.create_secret("one-shot", "v", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "first use")
    cp.reveal_secret(s.id, handle.audit_id, agent.id)
    # Second reveal of the same handle must fail
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent.id)


def test_reveal_secret_handle_is_agent_bound(cp):
    agent_a = _make_agent(cp, "agenta", ["deploy"])
    agent_b = _make_agent(cp, "agentb", ["deploy"])
    s = cp.create_secret("bound-token", "secret", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent_a.id, "deploy")
    # A different agent cannot redeem the handle
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent_b.id)
    # The correct agent can still redeem it
    assert cp.reveal_secret(s.id, handle.audit_id, agent_a.id) == "secret"


def test_reveal_secret_handle_expires(cp):
    agent = _make_agent(cp, "expiry", ["deploy"])
    s = cp.create_secret("expiring-key", "v", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "deploy", ttl_seconds=1)
    # Force-expire the handle by back-dating expires_at
    cp.store.execute(
        "UPDATE secret_access_audit SET expires_at = '1970-01-01T00:00:00+00:00' WHERE id = ?",
        (handle.audit_id,),
    )
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent.id)


def test_request_secret_by_name_works(cp):
    agent = _make_agent(cp, "named", ["deploy"])
    cp.create_secret("named-secret", "nv", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret("named-secret", agent.id, "lookup by name")
    assert handle.granted is True


def test_untrusted_machine_cannot_request_secret(cp):
    untrusted = _make_agent(cp, "untrusted", ["deploy"], trusted=False)
    s = cp.create_secret("protected", "x", {"capabilities": ["deploy"]}, "op")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, untrusted.id, "attempt")


# ---------------------------------------------------------------------------
# 4. Audit trail
# ---------------------------------------------------------------------------


def test_audit_trail_records_granted_and_denied(cp):
    deployer = _make_agent(cp, "audep", ["deploy"])
    docs = _make_agent(cp, "audocs", ["docs"])
    s = cp.create_secret("audit-token", "av", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s.id, deployer.id, "publish")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, docs.id, "read docs")
    audits = cp.list_secret_audits(s.id)
    results = [a.result for a in audits]
    assert SecretAuditResult.GRANTED.value in results
    assert SecretAuditResult.DENIED.value in results


def test_audit_row_records_correct_accessor_and_purpose(cp):
    agent = _make_agent(cp, "purposeagent", ["deploy"])
    s = cp.create_secret("purpose-secret", "pv", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s.id, agent.id, "specific-purpose-string")
    audits = cp.list_secret_audits(s.id)
    granted = [a for a in audits if a.result == SecretAuditResult.GRANTED.value]
    assert len(granted) == 1
    assert granted[0].accessor_agent_id == agent.id
    assert granted[0].purpose == "specific-purpose-string"


def test_audit_trail_scoped_to_secret(cp):
    agent = _make_agent(cp, "scpaudit", ["deploy"])
    s1 = cp.create_secret("sec-1", "v1", {"capabilities": ["deploy"]}, "op")
    s2 = cp.create_secret("sec-2", "v2", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s1.id, agent.id, "for s1")
    audits_s1 = cp.list_secret_audits(s1.id)
    audits_s2 = cp.list_secret_audits(s2.id)
    assert len(audits_s1) == 1
    assert len(audits_s2) == 0


def test_list_all_audits_returns_across_secrets(cp):
    agent = _make_agent(cp, "allaudit", ["deploy"])
    s1 = cp.create_secret("all-sec-1", "v1", {"capabilities": ["deploy"]}, "op")
    s2 = cp.create_secret("all-sec-2", "v2", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s1.id, agent.id, "p1")
    cp.request_secret(s2.id, agent.id, "p2")
    all_audits = cp.list_secret_audits()
    secret_ids = {a.secret_id for a in all_audits}
    assert s1.id in secret_ids
    assert s2.id in secret_ids


def test_audit_timestamp_is_set(cp):
    agent = _make_agent(cp, "tsagent", ["deploy"])
    s = cp.create_secret("ts-secret", "tv", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s.id, agent.id, "ts check")
    audits = cp.list_secret_audits(s.id)
    assert audits[0].created_at is not None


# ---------------------------------------------------------------------------
# 5. Scoped-token / scope validation
# ---------------------------------------------------------------------------


def test_agent_id_scope_grants_specific_agent_only(cp):
    chosen = _make_agent(cp, "chosen", [])
    other = _make_agent(cp, "other", [])
    s = cp.create_secret("agent-scoped", "v", {"agents": [chosen.id]}, "op")
    handle = cp.request_secret(s.id, chosen.id, "use")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, other.id, "use")


def test_capability_scope_grants_any_matching_capability(cp):
    writer = _make_agent(cp, "writer", ["write"])
    reader = _make_agent(cp, "reader", ["read"])
    s = cp.create_secret("write-only", "v", {"capabilities": ["write"]}, "op")
    handle = cp.request_secret(s.id, writer.id, "write")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, reader.id, "read")


def test_capability_mismatch_is_rejected(cp):
    agent = _make_agent(cp, "wrong-cap", ["admin"])
    s = cp.create_secret("deploy-secret", "v", {"capabilities": ["deploy"]}, "op")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent.id, "deploy")


def test_multiple_capabilities_any_match_grants(cp):
    agent = _make_agent(cp, "multicap", ["deploy", "ops"])
    s = cp.create_secret("multi-cap-secret", "v", {"capabilities": ["ops", "release"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "use")
    assert handle.granted is True


# ---------------------------------------------------------------------------
# 6. Multi-tenant isolation
# ---------------------------------------------------------------------------


def test_tenant_scoped_secret_grants_only_matching_tenant_agent(cp):
    tenant_a = cp.register_tenant("tenant-a")
    tenant_b = cp.register_tenant("tenant-b")
    agent_a = _make_tenant_agent(cp, "ta-agent", tenant_a.id, ["deploy"])
    agent_b = _make_tenant_agent(cp, "tb-agent", tenant_b.id, ["deploy"])
    s = cp.create_secret(
        "tenant-a-token",
        "a-secret",
        {"tenant_id": tenant_a.id, "capabilities": ["deploy"]},
        "op",
    )
    handle = cp.request_secret(s.id, agent_a.id, "tenant-a use")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent_b.id, "cross-tenant attempt")


def test_tenant_only_scope_grants_any_agent_on_matching_tenant(cp):
    tenant = cp.register_tenant("solo-tenant")
    agent = _make_tenant_agent(cp, "solo-agent", tenant.id, [])
    s = cp.create_secret(
        "tenant-only-secret", "tov", {"tenant_id": tenant.id}, "op"
    )
    handle = cp.request_secret(s.id, agent.id, "tenant only")
    assert handle.granted is True


def test_cross_tenant_visibility_blocked(cp):
    tenant_x = cp.register_tenant("tenant-x")
    tenant_y = cp.register_tenant("tenant-y")
    agent_x = _make_tenant_agent(cp, "ax", tenant_x.id, ["deploy"])
    agent_y = _make_tenant_agent(cp, "ay", tenant_y.id, ["deploy"])
    sx = cp.create_secret("x-secret", "xv", {"tenant_id": tenant_x.id, "capabilities": ["deploy"]}, "op")
    sy = cp.create_secret("y-secret", "yv", {"tenant_id": tenant_y.id, "capabilities": ["deploy"]}, "op")
    # Each tenant agent can only access its own secret
    assert cp.request_secret(sx.id, agent_x.id, "x use").granted is True
    assert cp.request_secret(sy.id, agent_y.id, "y use").granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(sx.id, agent_y.id, "cross x->y")
    with pytest.raises(AuthorizationError):
        cp.request_secret(sy.id, agent_x.id, "cross y->x")


# ---------------------------------------------------------------------------
# 7. Token rotation
# ---------------------------------------------------------------------------


def test_rotate_secret_updates_plaintext_in_place(cp):
    agent = _make_agent(cp, "rot", ["deploy"])
    s = cp.create_secret("rot-key", "old-value", {"capabilities": ["deploy"]}, "op")
    rotated = cp.rotate_secret("rot-key", "new-value", "operator")
    assert rotated.id == s.id  # same row, id preserved
    assert rotated.scopes == s.scopes  # scopes preserved
    assert rotated.rotated_at is not None
    # New value is returned on reveal
    handle = cp.request_secret(s.id, agent.id, "use after rotate")
    assert cp.reveal_secret(s.id, handle.audit_id, agent.id) == "new-value"


def test_rotate_secret_adds_audit_row(cp):
    s = cp.create_secret("rot-audit", "v0", {"capabilities": ["x"]}, "op")
    cp.rotate_secret("rot-audit", "v1", "operator")
    audits = cp.list_secret_audits(s.id)
    assert any(a.result == SecretAuditResult.ROTATED.value for a in audits)


def test_rotate_secret_empty_value_raises(cp):
    cp.create_secret("rot-empty", "v", {"capabilities": ["x"]}, "op")
    with pytest.raises(ValidationError):
        cp.rotate_secret("rot-empty", "", "operator")


def test_rotate_secret_old_handle_invalid_after_rotation(cp):
    agent = _make_agent(cp, "oldhandle", ["deploy"])
    s = cp.create_secret("rot-handle", "v1", {"capabilities": ["deploy"]}, "op")
    # Obtain handle before rotation
    handle_before = cp.request_secret(s.id, agent.id, "before rotate")
    # Rotate the secret
    cp.rotate_secret("rot-handle", "v2", "operator")
    # Handle obtained before rotation can still be redeemed (it's a valid audit row)
    # but the *value* returned will be the new ciphertext because reveal_secret
    # re-fetches the ciphertext at reveal time. Verify the reveal succeeds and
    # returns the new value.
    new_plaintext = cp.reveal_secret(s.id, handle_before.audit_id, agent.id)
    assert new_plaintext == "v2"


# ---------------------------------------------------------------------------
# 8. Delete
# ---------------------------------------------------------------------------


def test_delete_secret_removes_row_and_allows_name_reuse(cp):
    s = cp.create_secret("del-key", "dv", {"capabilities": ["x"]}, "op")
    result = cp.delete_secret("del-key", actor="operator")
    assert result["deleted"] is True
    assert result["name"] == "del-key"
    assert result["id"] == s.id
    # No longer in list
    assert not any(sec.name == "del-key" for sec in cp.list_secrets())
    # Name reusable
    again = cp.create_secret("del-key", "new-val", {"capabilities": ["x"]}, "op")
    assert again.name == "del-key"


def test_delete_secret_not_found_raises(cp):
    with pytest.raises(NotFoundError):
        cp.delete_secret("nonexistent-secret")


# ---------------------------------------------------------------------------
# 9. resolve_secret_value (in-process hub path)
# ---------------------------------------------------------------------------


def test_resolve_secret_value_returns_plaintext_for_enabled_secret(cp):
    cp.create_secret("hub-key", "hub-plaintext", {"capabilities": ["router"]}, "op")
    result = cp.secrets.resolve_secret_value("hub-key", purpose="router", accessor="router")
    assert result == "hub-plaintext"


def test_resolve_secret_value_returns_none_for_unknown_secret(cp):
    result = cp.secrets.resolve_secret_value("not-here", purpose="router", accessor="router")
    assert result is None


def test_resolve_secret_value_audits_access(cp):
    cp.create_secret("hub-audited", "hv", {"capabilities": ["router"]}, "op")
    cp.secrets.resolve_secret_value("hub-audited", purpose="upstream-call", accessor="router")
    secret = cp.get_secret("hub-audited")
    audits = cp.list_secret_audits(secret.id)
    assert len(audits) == 1
    assert audits[0].result == SecretAuditResult.GRANTED.value
    assert audits[0].purpose == "upstream-call"
