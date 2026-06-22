"""Dedicated test suite for SecretsService.

Coverage goals:
  - set / reveal / redaction in list+show output
  - scoped-token validation (agents, capabilities, tenant_ids)
  - audit-trail correctness (creator, reveal reason, timestamp ordering)
  - multi-tenant isolation (no cross-tenant visibility)
  - token rotation
  - capability-mismatch rejection
  - disabled-secret gating
  - single-use and agent-bound handle enforcement
  - TTL expiry
  - untrusted-machine gating
  - resolve_secret_value (in-process hub path)
  - delete (hard-scrub + name reuse)
  - ValidationError on missing fields
  - list_audits with and without secret filter
"""

from __future__ import annotations

import pytest
from mac.models import AuthorizationError, NotFoundError, ValidationError, utcnow
from mac.services import ControlPlane


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def cp():
    """Fresh in-memory ControlPlane for every test."""
    return ControlPlane.in_memory()


def _make_agent(cp, name, capabilities=None, *, trusted=True):
    """Register a machine (trusted=trusted) + agent and return the agent."""
    machine = cp.register_machine(
        "%s-host" % name,
        trusted=trusted,
        resources={"cpu": 2, "memory_gb": 4},
    )
    return cp.register_agent(machine.id, name, capabilities=capabilities or [])


def _make_tenant_agent(cp, name, tenant_id, capabilities=None):
    """Register an agent on a machine locked to a specific tenant."""
    machine = cp.register_machine(
        "%s-host" % name,
        labels={"tenant_policy": {"mode": "private", "tenant_ids": [tenant_id]}},
        resources={"cpu": 2, "memory_gb": 4},
    )
    return cp.register_agent(machine.id, name, capabilities=capabilities or [])


# ---------------------------------------------------------------------------
# 1. Basic create / get / list
# ---------------------------------------------------------------------------


def test_create_secret_returns_record_with_correct_fields(cp):
    secret = cp.create_secret(
        "slack-token",
        "xoxb-1234-secret",
        {"capabilities": ["messaging"]},
        "operator",
    )
    assert secret.id.startswith("secret_")
    assert secret.name == "slack-token"
    assert secret.created_by == "operator"
    assert secret.enabled is True
    assert secret.rotated_at is None
    assert secret.scopes == {"capabilities": ["messaging"]}


def test_get_secret_by_id_and_by_name(cp):
    secret = cp.create_secret(
        "by-name-test", "val", {"capabilities": ["deploy"]}, "human"
    )
    by_id = cp.get_secret(secret.id)
    by_name = cp.get_secret("by-name-test")
    assert by_id.id == secret.id
    assert by_name.id == secret.id


def test_list_secrets_returns_all_ordered_by_name(cp):
    cp.create_secret("z-last", "v", {"capabilities": ["c"]}, "h")
    cp.create_secret("a-first", "v", {"capabilities": ["c"]}, "h")
    cp.create_secret("m-middle", "v", {"capabilities": ["c"]}, "h")
    names = [s.name for s in cp.list_secrets()]
    assert names == ["a-first", "m-middle", "z-last"]


def test_get_secret_not_found_raises(cp):
    with pytest.raises(NotFoundError):
        cp.get_secret("nonexistent-secret")


# ---------------------------------------------------------------------------
# 2. Redaction — plaintext must never appear in list/show output
# ---------------------------------------------------------------------------


def test_list_secrets_redacts_value(cp):
    cp.create_secret("deploy-key", "super-secret", {"capabilities": ["deploy"]}, "human")
    record = cp.list_secrets()[0]
    d = record.to_dict()
    assert d["value"] == "***REDACTED***"
    # plaintext must not be in any dict value
    assert "super-secret" not in str(d)


def test_secret_not_stored_plaintext_in_db(cp):
    cp.create_secret("db-test", "raw-plaintext", {"capabilities": ["deploy"]}, "human")
    row = cp.store.query_one(
        "SELECT ciphertext FROM secrets WHERE name = 'db-test'"
    )
    assert row is not None
    assert row["ciphertext"] != "raw-plaintext"
    # ciphertext should be a Fernet token (starts with 'gAAAAA')
    assert row["ciphertext"].startswith("gAAAAA")


# ---------------------------------------------------------------------------
# 3. Scoped-token validation — agents list
# ---------------------------------------------------------------------------


def test_agent_id_scope_grants_named_agent(cp):
    allowed = _make_agent(cp, "allowed-agent")
    denied = _make_agent(cp, "denied-agent")
    secret = cp.create_secret(
        "agent-scoped", "val", {"agents": [allowed.id]}, "human"
    )
    handle = cp.request_secret(secret.id, allowed.id, "use secret")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, denied.id, "snoop")


def test_capability_scope_grants_matching_agent(cp):
    deployer = _make_agent(cp, "cap-deployer", ["deploy"])
    reviewer = _make_agent(cp, "cap-reviewer", ["review"])
    secret = cp.create_secret(
        "cap-scoped", "val", {"capabilities": ["deploy"]}, "human"
    )
    handle = cp.request_secret(secret.id, deployer.id, "deploy")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, reviewer.id, "review")


def test_capability_mismatch_is_rejected(cp):
    agent = _make_agent(cp, "ml-agent", ["ml"])
    secret = cp.create_secret(
        "deploy-token", "val", {"capabilities": ["deploy"]}, "human"
    )
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "unauthorized")


# ---------------------------------------------------------------------------
# 4. Multi-tenant isolation
# ---------------------------------------------------------------------------


def test_tenant_scoped_secret_visible_only_to_right_tenant(cp):
    tenant_a = cp.register_tenant("tenant-a")
    tenant_b = cp.register_tenant("tenant-b")
    agent_a = _make_tenant_agent(cp, "agent-a", tenant_a.id)
    agent_b = _make_tenant_agent(cp, "agent-b", tenant_b.id)
    secret = cp.create_secret(
        "tenant-a-secret", "only-for-a", {"tenant_id": tenant_a.id}, "human"
    )
    handle = cp.request_secret(secret.id, agent_a.id, "use")
    assert handle.granted is True
    assert cp.reveal_secret(secret.id, handle.audit_id, agent_a.id) == "only-for-a"
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent_b.id, "cross-tenant-snoop")


def test_tenant_ids_list_scope(cp):
    tenant_x = cp.register_tenant("tenant-x")
    tenant_y = cp.register_tenant("tenant-y")
    tenant_z = cp.register_tenant("tenant-z")
    agent_x = _make_tenant_agent(cp, "agent-x", tenant_x.id)
    agent_z = _make_tenant_agent(cp, "agent-z", tenant_z.id)
    secret = cp.create_secret(
        "multi-tenant-secret",
        "shared-val",
        {"tenant_ids": [tenant_x.id, tenant_y.id]},
        "human",
    )
    handle = cp.request_secret(secret.id, agent_x.id, "use")
    assert handle.granted is True
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent_z.id, "denied")


def test_agent_on_denied_mode_machine_cannot_see_tenant_scoped_secret(cp):
    """A machine with tenant_policy.mode='denied' blocks access to tenant-scoped
    secrets even when the machine is otherwise trusted and the agent has matching
    capabilities, because _machine_allows_tenant returns False for mode=denied."""
    tenant = cp.register_tenant("priv-tenant")
    machine = cp.register_machine(
        "denied-host",
        trusted=True,
        labels={"tenant_policy": {"mode": "denied"}},
        resources={"cpu": 2, "memory_gb": 4},
    )
    agent = cp.register_agent(machine.id, "denied-agent", capabilities=["deploy"])
    secret = cp.create_secret(
        "tenant-secret-denied", "val", {"tenant_id": tenant.id}, "human"
    )
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "snoop")


# ---------------------------------------------------------------------------
# 5. Reveal — single-use, time-limited, agent-bound
# ---------------------------------------------------------------------------


def test_reveal_returns_correct_plaintext(cp):
    agent = _make_agent(cp, "revealer", ["deploy"])
    secret = cp.create_secret("reveal-test", "plaintext-value", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "reveal test")
    value = cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    assert value == "plaintext-value"


def test_reveal_is_single_use(cp):
    agent = _make_agent(cp, "single-use-agent", ["deploy"])
    secret = cp.create_secret("once-only", "secret-val", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "first use")
    cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, agent.id)


def test_reveal_is_agent_bound(cp):
    owner = _make_agent(cp, "handle-owner", ["deploy"])
    thief = _make_agent(cp, "handle-thief", ["deploy"])
    secret = cp.create_secret("bound-secret", "val", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, owner.id, "use")
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, thief.id)
    # Owner still redeems successfully
    assert cp.reveal_secret(secret.id, handle.audit_id, owner.id) == "val"


def test_reveal_handle_ttl_expiry(cp):
    agent = _make_agent(cp, "ttl-agent", ["deploy"])
    secret = cp.create_secret("ttl-secret", "val", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "use", ttl_seconds=5)
    # Force expiry by backdating the expires_at field
    cp.store.execute(
        "UPDATE secret_access_audit SET expires_at = '1970-01-01T00:00:00+00:00' WHERE id = ?",
        (handle.audit_id,),
    )
    with pytest.raises(AuthorizationError):
        cp.reveal_secret(secret.id, handle.audit_id, agent.id)


def test_reveal_handle_url_does_not_leak_plaintext(cp):
    agent = _make_agent(cp, "url-check-agent", ["deploy"])
    secret = cp.create_secret("url-secret", "very-secret-password", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "use")
    assert handle.handle.startswith("secret://")
    assert "very-secret-password" not in handle.handle


# ---------------------------------------------------------------------------
# 6. Audit trail correctness
# ---------------------------------------------------------------------------


def test_audit_trail_records_granted_and_denied(cp):
    deployer = _make_agent(cp, "audit-deployer", ["deploy"])
    other = _make_agent(cp, "audit-other", ["review"])
    secret = cp.create_secret(
        "audit-secret", "val", {"capabilities": ["deploy"]}, "human"
    )
    cp.request_secret(secret.id, deployer.id, "deploy-purpose")
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, other.id, "snoop-purpose")
    audits = cp.list_secret_audits(secret.id)
    results = [a.result for a in audits]
    assert "granted" in results
    assert "denied" in results


def test_audit_trail_records_reveal_timestamp(cp):
    agent = _make_agent(cp, "reveal-audit-agent", ["deploy"])
    secret = cp.create_secret("ts-secret", "val", {"capabilities": ["deploy"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "use")
    cp.reveal_secret(secret.id, handle.audit_id, agent.id)
    row = cp.store.query_one(
        "SELECT revealed_at FROM secret_access_audit WHERE id = ?", (handle.audit_id,)
    )
    assert row["revealed_at"] is not None


def test_audit_records_purpose_and_accessor(cp):
    agent = _make_agent(cp, "purpose-agent", ["deploy"])
    secret = cp.create_secret("purpose-secret", "val", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(secret.id, agent.id, "publish release v1.2")
    audits = cp.list_secret_audits(secret.id)
    grant = next(a for a in audits if a.result == "granted")
    assert grant.purpose == "publish release v1.2"
    assert grant.accessor_agent_id == agent.id


def test_list_audits_without_filter_returns_all_secrets(cp):
    agent = _make_agent(cp, "multi-secret-agent", ["deploy"])
    s1 = cp.create_secret("s1", "v1", {"capabilities": ["deploy"]}, "human")
    s2 = cp.create_secret("s2", "v2", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(s1.id, agent.id, "use s1")
    cp.request_secret(s2.id, agent.id, "use s2")
    all_audits = cp.list_secret_audits()
    secret_ids = {a.secret_id for a in all_audits}
    assert s1.id in secret_ids
    assert s2.id in secret_ids


def test_list_audits_with_filter_returns_only_that_secret(cp):
    agent = _make_agent(cp, "filter-agent", ["deploy"])
    s1 = cp.create_secret("filter-s1", "v1", {"capabilities": ["deploy"]}, "human")
    s2 = cp.create_secret("filter-s2", "v2", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(s1.id, agent.id, "use s1")
    cp.request_secret(s2.id, agent.id, "use s2")
    filtered = cp.list_secret_audits(s1.id)
    assert all(a.secret_id == s1.id for a in filtered)


# ---------------------------------------------------------------------------
# 7. Token rotation
# ---------------------------------------------------------------------------


def test_rotate_updates_plaintext_in_place(cp):
    agent = _make_agent(cp, "rotate-agent", ["deploy"])
    secret = cp.create_secret("rotate-me", "old-value", {"capabilities": ["deploy"]}, "human")
    rotated = cp.rotate_secret(secret.id, "new-value", "operator")
    assert rotated.id == secret.id  # same row
    assert rotated.rotated_at is not None
    handle = cp.request_secret(secret.id, agent.id, "post-rotate use")
    assert cp.reveal_secret(secret.id, handle.audit_id, agent.id) == "new-value"


def test_rotate_preserves_scopes_and_created_by(cp):
    secret = cp.create_secret(
        "preserved-scopes", "v1", {"capabilities": ["deploy"]}, "alice"
    )
    rotated = cp.rotate_secret(secret.id, "v2", "bob")
    assert rotated.scopes == {"capabilities": ["deploy"]}
    assert rotated.created_by == "alice"


def test_rotate_writes_audit_row_with_rotated_result(cp):
    secret = cp.create_secret("rotate-audit", "v1", {"capabilities": ["deploy"]}, "human")
    cp.rotate_secret(secret.id, "v2", "bob-operator")
    audits = cp.list_secret_audits(secret.id)
    rotation_audits = [a for a in audits if a.result == "rotated"]
    assert len(rotation_audits) == 1
    assert rotation_audits[0].accessor_agent_id == "bob-operator"
    assert rotation_audits[0].purpose == "rotate"


def test_rotate_by_name_works(cp):
    cp.create_secret("named-rotate", "orig", {"capabilities": ["deploy"]}, "human")
    rotated = cp.rotate_secret("named-rotate", "updated", "operator")
    assert rotated.name == "named-rotate"


def test_rotate_empty_value_raises_validation_error(cp):
    secret = cp.create_secret("cant-rotate-empty", "val", {"capabilities": ["deploy"]}, "h")
    with pytest.raises(ValidationError):
        cp.rotate_secret(secret.id, "", "operator")


# ---------------------------------------------------------------------------
# 8. Delete (hard-scrub + name reuse)
# ---------------------------------------------------------------------------


def test_delete_removes_secret_row(cp):
    secret = cp.create_secret("delete-me", "val", {"capabilities": ["deploy"]}, "human")
    result = cp.delete_secret(secret.id, actor="operator")
    assert result["deleted"] is True
    assert result["name"] == "delete-me"
    assert cp.store.query_one("SELECT * FROM secrets WHERE id = ?", (secret.id,)) is None


def test_delete_allows_name_reuse(cp):
    cp.create_secret("reusable-name", "v1", {"capabilities": ["deploy"]}, "human")
    cp.delete_secret("reusable-name", actor="operator")
    again = cp.create_secret("reusable-name", "v2", {"capabilities": ["deploy"]}, "human")
    assert again.name == "reusable-name"
    assert again.enabled is True


def test_delete_nonexistent_raises(cp):
    with pytest.raises(NotFoundError):
        cp.delete_secret("ghost-secret")


# ---------------------------------------------------------------------------
# 9. ValidationError on missing required fields
# ---------------------------------------------------------------------------


def test_create_secret_requires_name(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("", "value", {"capabilities": ["deploy"]}, "human")


def test_create_secret_requires_value(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("name", "", {"capabilities": ["deploy"]}, "human")


def test_create_secret_requires_scopes(cp):
    with pytest.raises(ValidationError):
        cp.secrets.create_secret("name", "value", {}, "human")


# ---------------------------------------------------------------------------
# 10. Untrusted machine gating
# ---------------------------------------------------------------------------


def test_untrusted_machine_agent_is_denied(cp):
    agent = _make_agent(cp, "shady-agent", ["deploy"], trusted=False)
    secret = cp.create_secret("guarded-token", "val", {"capabilities": ["deploy"]}, "human")
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "steal")


# ---------------------------------------------------------------------------
# 11. Disabled secret gating
# ---------------------------------------------------------------------------


def test_disabled_secret_denies_request(cp):
    agent = _make_agent(cp, "disabled-agent", ["deploy"])
    secret = cp.create_secret("disabled-secret", "val", {"capabilities": ["deploy"]}, "human")
    cp.store.execute("UPDATE secrets SET enabled = 0 WHERE id = ?", (secret.id,))
    with pytest.raises(AuthorizationError):
        cp.request_secret(secret.id, agent.id, "try")


def test_resolve_secret_value_returns_none_for_disabled(cp):
    cp.create_secret("hub-disabled", "val", {"capabilities": ["router"]}, "router")
    cp.store.execute("UPDATE secrets SET enabled = 0 WHERE name = 'hub-disabled'")
    result = cp.secrets.resolve_secret_value("hub-disabled")
    assert result is None


# ---------------------------------------------------------------------------
# 12. resolve_secret_value — in-process hub path
# ---------------------------------------------------------------------------


def test_resolve_secret_value_returns_plaintext_for_existing_secret(cp):
    cp.create_secret("router-key", "upstream-api-key", {"capabilities": ["router"]}, "router")
    value = cp.secrets.resolve_secret_value("router-key")
    assert value == "upstream-api-key"


def test_resolve_secret_value_returns_none_for_missing_secret(cp):
    result = cp.secrets.resolve_secret_value("does-not-exist")
    assert result is None


def test_resolve_secret_value_writes_audit_row(cp):
    secret = cp.create_secret("audit-resolve", "val", {"capabilities": ["router"]}, "router")
    cp.secrets.resolve_secret_value("audit-resolve", purpose="model-router", accessor="router")
    audits = cp.list_secret_audits(secret.id)
    assert any(a.result == "granted" and a.purpose == "model-router" for a in audits)


# ---------------------------------------------------------------------------
# 13. Audit-result ordering
# ---------------------------------------------------------------------------


def test_audit_rows_ordered_by_created_at_ascending(cp):
    agent = _make_agent(cp, "ordering-agent", ["deploy"])
    secret = cp.create_secret("order-secret", "val", {"capabilities": ["deploy"]}, "human")
    cp.request_secret(secret.id, agent.id, "first")
    cp.request_secret(secret.id, agent.id, "second")
    audits = cp.list_secret_audits(secret.id)
    timestamps = [a.created_at for a in audits]
    assert timestamps == sorted(timestamps)


# ---------------------------------------------------------------------------
# 14. Capability intersection — agent with multiple caps
# ---------------------------------------------------------------------------


def test_agent_with_multiple_caps_matches_any_required_cap(cp):
    agent = _make_agent(cp, "multi-cap-agent", ["deploy", "review", "ml"])
    secret = cp.create_secret("ml-secret", "ml-key", {"capabilities": ["ml"]}, "human")
    handle = cp.request_secret(secret.id, agent.id, "ml task")
    assert handle.granted is True
    assert cp.reveal_secret(secret.id, handle.audit_id, agent.id) == "ml-key"
