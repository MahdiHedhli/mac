"""Dedicated test suite for SecretsService.

Covers the highest-trust surface in the system: encryption boundary,
scope enforcement, audit-trail correctness, single-use handle semantics,
multi-tenant isolation, token rotation, and capability-mismatch rejection.

All tests use ControlPlane.in_memory() so they are fast, hermetic, and
require no external services. The secrets domain service is exercised both
directly (via cp.secrets.*) and through the thin facade on ControlPlane.
"""

from __future__ import annotations

import time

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


def test_get_secret_raises_not_found_for_unknown(cp):
    with pytest.raises(NotFoundError):
        cp.get_secret("no-such-secret")


def test_list_secrets_returns_all_and_ordered_by_name(cp):
    cp.create_secret("zebra-key", "z", {"capabilities": ["a"]}, "op")
    cp.create_secret("alpha-key", "a", {"capabilities": ["b"]}, "op")
    names = [s.name for s in cp.list_secrets()]
    assert names == sorted(names)


def test_list_secrets_empty_when_none_created(cp):
    assert cp.list_secrets() == []


# ---------------------------------------------------------------------------
# 2. Validation
# ---------------------------------------------------------------------------


def test_create_secret_requires_name_and_value(cp):
    with pytest.raises(ValidationError):
        cp.create_secret("", "val", {"capabilities": ["x"]}, "op")
    with pytest.raises(ValidationError):
        cp.create_secret("k", "", {"capabilities": ["x"]}, "op")


def test_create_secret_requires_scopes(cp):
    with pytest.raises(ValidationError):
        cp.create_secret("k", "v", {}, "op")


# ---------------------------------------------------------------------------
# 3. Redaction — plaintext must never appear in list/show output
# ---------------------------------------------------------------------------


def test_to_dict_redacts_plaintext_value(cp):
    cp.create_secret("tok", "super-secret", {"capabilities": ["x"]}, "op")
    record = cp.list_secrets()[0]
    d = record.to_dict()
    assert d["value"] == "***REDACTED***"
    assert "super-secret" not in str(d)


def test_ciphertext_differs_from_plaintext(cp):
    cp.create_secret("enc-test", "plaintext-value", {"capabilities": ["x"]}, "op")
    row = cp.store.query_one("SELECT ciphertext FROM secrets WHERE name = ?", ("enc-test",))
    assert row["ciphertext"] != "plaintext-value"
    # Fernet tokens are base64url and start with gAAA
    assert row["ciphertext"].startswith("gAAA")


# ---------------------------------------------------------------------------
# 4. Scope enforcement — capability-based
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
    s = cp.create_secret("ci-token", "abc", {"capabilities": ["deploy"]}, "op")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent.id, "docs reader")


def test_request_secret_granted_when_scoped_by_agent_id(cp):
    agent = _make_agent(cp, "special", [])
    s = cp.create_secret(
        "agent-scoped",
        "secret-val",
        {"agents": [agent.id]},
        "op",
    )
    handle = cp.request_secret(s.id, agent.id, "special use")
    assert handle.granted is True


def test_request_secret_denied_on_untrusted_machine(cp):
    agent = _make_agent(cp, "untrusted", ["deploy"], trusted=False)
    s = cp.create_secret("guarded", "val", {"capabilities": ["deploy"]}, "op")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent.id, "test")


# ---------------------------------------------------------------------------
# 5. Reveal — single-use, time-limited
# ---------------------------------------------------------------------------


def test_reveal_secret_returns_plaintext_on_valid_handle(cp):
    agent = _make_agent(cp, "rev", ["deploy"])
    s = cp.create_secret("reveal-me", "plaintext", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "reveal test")
    revealed = cp.reveal_secret(s.id, handle.audit_id, agent.id)
    assert revealed == "plaintext"


def test_reveal_secret_handle_is_single_use(cp):
    agent = _make_agent(cp, "once", ["deploy"])
    s = cp.create_secret("one-shot", "val", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "use once")
    cp.reveal_secret(s.id, handle.audit_id, agent.id)
    # Second reveal must fail
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent.id)


def test_reveal_secret_rejects_wrong_agent(cp):
    agent_a = _make_agent(cp, "agent-a", ["deploy"])
    agent_b = _make_agent(cp, "agent-b", ["deploy"])
    s = cp.create_secret("shared", "val", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent_a.id, "use a")
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent_b.id)


def test_reveal_secret_rejects_expired_handle(cp):
    agent = _make_agent(cp, "exp", ["deploy"])
    s = cp.create_secret("expire-test", "val", {"capabilities": ["deploy"]}, "op")
    # Request with TTL of 1 second
    handle = cp.request_secret(s.id, agent.id, "short-lived", ttl_seconds=1)
    time.sleep(1.1)
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(s.id, handle.audit_id, agent.id)


# ---------------------------------------------------------------------------
# 6. Audit trail correctness
# ---------------------------------------------------------------------------


def test_audit_trail_records_granted_and_denied_accesses(cp):
    agent_ok = _make_agent(cp, "audok", ["deploy"])
    agent_no = _make_agent(cp, "audno", ["reader"])
    s = cp.create_secret("audit-secret", "v", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s.id, agent_ok.id, "good access")
    with pytest.raises(AuthorizationError):
        cp.request_secret(s.id, agent_no.id, "bad access")
    audits = cp.list_secret_audits(s.id)
    results = [a.result for a in audits]
    assert SecretAuditResult.GRANTED.value in results
    assert SecretAuditResult.DENIED.value in results


def test_audit_trail_records_creator(cp):
    agent = _make_agent(cp, "aud-creator", ["deploy"])
    s = cp.create_secret("aud-secret", "v", {"capabilities": ["deploy"]}, agent.id)
    assert s.created_by == agent.id


def test_audit_trail_records_reveal_timestamp(cp):
    agent = _make_agent(cp, "aud-rev", ["deploy"])
    s = cp.create_secret("ts-test", "v", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "ts-purpose")
    cp.reveal_secret(s.id, handle.audit_id, agent.id)
    audits = cp.list_secret_audits(s.id)
    grant_audit = next(a for a in audits if a.result == SecretAuditResult.GRANTED.value)
    assert grant_audit.revealed_at is not None


def test_audit_trail_records_purpose(cp):
    agent = _make_agent(cp, "aud-purp", ["deploy"])
    s = cp.create_secret("purp-secret", "v", {"capabilities": ["deploy"]}, "op")
    cp.request_secret(s.id, agent.id, "deploy production release")
    audits = cp.list_secret_audits(s.id)
    assert any(a.purpose == "deploy production release" for a in audits)


def test_list_audits_without_filter_returns_all_secrets_audits(cp):
    agent = _make_agent(cp, "multi-aud", ["x"])
    s1 = cp.create_secret("s1", "v1", {"capabilities": ["x"]}, "op")
    s2 = cp.create_secret("s2", "v2", {"capabilities": ["x"]}, "op")
    cp.request_secret(s1.id, agent.id, "use s1")
    cp.request_secret(s2.id, agent.id, "use s2")
    all_audits = cp.list_secret_audits()
    secret_ids = {a.secret_id for a in all_audits}
    assert s1.id in secret_ids
    assert s2.id in secret_ids


# ---------------------------------------------------------------------------
# 7. Multi-tenant isolation
# ---------------------------------------------------------------------------


def test_tenant_scoped_secret_visible_only_to_matching_tenant_agent(cp):
    tenant_a = cp.register_tenant("tenant-alpha")
    tenant_b = cp.register_tenant("tenant-beta")
    agent_a = _make_tenant_agent(cp, "alpha-agent", tenant_a.id, ["deploy"])
    agent_b = _make_tenant_agent(cp, "beta-agent", tenant_b.id, ["deploy"])
    s_a = cp.create_secret(
        "alpha-secret",
        "alpha-val",
        {"tenant_id": tenant_a.id, "capabilities": ["deploy"]},
        "op",
    )
    # Tenant A agent can access secret scoped to tenant A
    assert cp.request_secret(s_a.id, agent_a.id, "a-access").granted is True
    # Tenant B agent cannot access secret scoped to tenant A
    with pytest.raises(AuthorizationError):
        cp.request_secret(s_a.id, agent_b.id, "b-access")


def test_cross_tenant_isolation_with_multiple_secrets(cp):
    tenant_a = cp.register_tenant("t-a")
    tenant_b = cp.register_tenant("t-b")
    agent_a = _make_tenant_agent(cp, "worker-a", tenant_a.id, ["deploy"])
    agent_b = _make_tenant_agent(cp, "worker-b", tenant_b.id, ["deploy"])
    s_a = cp.create_secret("a-cred", "val-a", {"tenant_id": tenant_a.id, "capabilities": ["deploy"]}, "op")
    s_b = cp.create_secret("b-cred", "val-b", {"tenant_id": tenant_b.id, "capabilities": ["deploy"]}, "op")
    # A can access its own, not B's
    assert cp.request_secret(s_a.id, agent_a.id, "a-to-a").granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(s_b.id, agent_a.id, "a-to-b")
    # B can access its own, not A's
    assert cp.request_secret(s_b.id, agent_b.id, "b-to-b").granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(s_a.id, agent_b.id, "b-to-a")


def test_tenant_only_scope_grants_any_agent_on_matching_tenant_machine(cp):
    """A secret scoped only by tenant_id grants any agent on that tenant's machine."""
    tenant = cp.register_tenant("t-only")
    agent = _make_tenant_agent(cp, "t-only-agent", tenant.id, [])  # no capabilities
    s = cp.create_secret("tenant-only-secret", "val", {"tenant_id": tenant.id}, "op")
    handle = cp.request_secret(s.id, agent.id, "tenant-only access")
    assert handle.granted is True


# ---------------------------------------------------------------------------
# 8. Token rotation
# ---------------------------------------------------------------------------


def test_rotate_secret_updates_value_preserves_id_and_scopes(cp):
    agent = _make_agent(cp, "rotator", ["deploy"])
    s = cp.create_secret("rotate-me", "old-value", {"capabilities": ["deploy"]}, "op")
    original_id = s.id
    rotated = cp.rotate_secret("rotate-me", "new-value", "operator")
    assert rotated.id == original_id
    assert rotated.scopes == s.scopes
    assert rotated.rotated_at is not None
    # New value is now revealed
    handle = cp.request_secret(rotated.id, agent.id, "post-rotation use")
    assert cp.reveal_secret(rotated.id, handle.audit_id, agent.id) == "new-value"


def test_rotate_secret_old_value_is_gone(cp):
    agent = _make_agent(cp, "old-gone", ["deploy"])
    cp.create_secret("old-val-test", "first-value", {"capabilities": ["deploy"]}, "op")
    cp.rotate_secret("old-val-test", "second-value", "op")
    # Old plaintext must not be in the DB
    row = cp.store.query_one("SELECT ciphertext FROM secrets WHERE name = ?", ("old-val-test",))
    # Decrypt the stored ciphertext using the service to confirm it's the new value
    svc = cp.secrets
    assert svc._decrypt(row["ciphertext"]) == "second-value"


def test_rotate_secret_adds_audit_entry(cp):
    cp.create_secret("rot-audit", "v1", {"capabilities": ["x"]}, "op")
    cp.rotate_secret("rot-audit", "v2", "operator")
    audits = cp.list_secret_audits(cp.get_secret("rot-audit").id)
    assert any(a.result == SecretAuditResult.ROTATED.value for a in audits)


def test_rotate_secret_requires_new_value(cp):
    cp.create_secret("rot-empty", "v", {"capabilities": ["x"]}, "op")
    with pytest.raises(ValidationError):
        cp.rotate_secret("rot-empty", "", "op")


# ---------------------------------------------------------------------------
# 9. Delete
# ---------------------------------------------------------------------------


def test_delete_secret_removes_row_allows_name_reuse(cp):
    s = cp.create_secret("disposable", "val", {"capabilities": ["x"]}, "op")
    result = cp.delete_secret("disposable", actor="operator")
    assert result["deleted"] is True
    assert result["name"] == "disposable"
    assert cp.store.query_one("SELECT * FROM secrets WHERE id = ?", (s.id,)) is None
    # Name can be reused
    s2 = cp.create_secret("disposable", "new-val", {"capabilities": ["y"]}, "op")
    assert s2.name == "disposable"
    assert s2.id != s.id


def test_delete_secret_raises_not_found_when_absent(cp):
    with pytest.raises(NotFoundError):
        cp.delete_secret("does-not-exist")


# ---------------------------------------------------------------------------
# 10. resolve_secret_value (in-process hub access)
# ---------------------------------------------------------------------------


def test_resolve_secret_value_returns_plaintext_for_enabled_secret(cp):
    cp.create_secret("hub-key", "hub-plaintext", {"capabilities": ["router"]}, "op")
    value = cp.secrets.resolve_secret_value("hub-key", purpose="router", accessor="router")
    assert value == "hub-plaintext"


def test_resolve_secret_value_returns_none_for_missing_secret(cp):
    value = cp.secrets.resolve_secret_value("nonexistent", purpose="router", accessor="router")
    assert value is None


def test_resolve_secret_value_is_audited(cp):
    cp.create_secret("router-upstream-key", "val", {"capabilities": ["router"]}, "op")
    s = cp.get_secret("router-upstream-key")
    cp.secrets.resolve_secret_value("router-upstream-key", purpose="router", accessor="router")
    audits = cp.list_secret_audits(s.id)
    assert len(audits) >= 1
    assert any(a.result == SecretAuditResult.GRANTED.value for a in audits)


# ---------------------------------------------------------------------------
# 11. handle URI format
# ---------------------------------------------------------------------------


def test_secret_handle_uri_format(cp):
    agent = _make_agent(cp, "uri-agent", ["deploy"])
    s = cp.create_secret("uri-test", "v", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "uri check")
    # URI must be secret://<secret_id>#<audit_id>
    assert handle.handle == "secret://%s#%s" % (s.id, handle.audit_id)


def test_secret_handle_does_not_contain_plaintext(cp):
    agent = _make_agent(cp, "noplain", ["deploy"])
    s = cp.create_secret("leak-check", "MUST_NOT_LEAK", {"capabilities": ["deploy"]}, "op")
    handle = cp.request_secret(s.id, agent.id, "leak test")
    assert "MUST_NOT_LEAK" not in handle.handle
    assert "MUST_NOT_LEAK" not in str(handle)
