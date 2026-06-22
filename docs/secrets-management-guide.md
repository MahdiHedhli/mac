# Secrets Management Guide

This guide covers the full lifecycle of secrets in MAC: from creation through
scoped access, audit-trail interpretation, revelation, rotation, and deletion.
The domain is implemented in `src/mac/secrets_service.py` and exposed to callers
through the `ControlPlane` facade and the CLI.

---

## Table of Contents

1. [Core Concepts](#core-concepts)
2. [Lifecycle Overview](#lifecycle-overview)
3. [Setting a Secret](#setting-a-secret)
4. [Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns)
5. [Requesting and Revealing a Secret](#requesting-and-revealing-a-secret)
6. [Audit-Trail Interpretation](#audit-trail-interpretation)
7. [Token Rotation](#token-rotation)
8. [Deleting a Secret](#deleting-a-secret)
9. [In-Process Hub Resolution](#in-process-hub-resolution)
10. [Worked Examples](#worked-examples)
11. [Error Reference](#error-reference)

---

## Core Concepts

### Encryption boundary

Plaintext values cross the encryption boundary exactly twice per secret
lifecycle:

1. **At create / rotate** — the caller provides plaintext; the service
   encrypts it with a Fernet key derived from `MAC_SECRET_KEY` and stores
   only the ciphertext.
2. **At reveal** — the service decrypts the ciphertext and returns plaintext
   to the requesting agent, auditing the event.

The service never persists, logs, or returns plaintext outside these two
paths. Every list and show operation returns `***REDACTED***` in place of the
value field.

### Bearer-token scoping

Secrets are not globally readable. Each secret carries a `scopes` dict that
defines exactly which agents may access it:

| Scope key | Meaning |
|-----------|---------|
| `agents` | Explicit list of agent IDs that may access this secret |
| `capabilities` | Any agent that has at least one matching capability |
| `tenant_id` | Single-tenant private access (machine must allow that tenant) |
| `tenant_ids` | List of tenants whose machines may access |

Scopes may be combined. The intersection rules are described in
[Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns).

### Audit trail

Every access attempt — granted or denied — is recorded in
`secret_access_audit`. The `revealed_at` column is only populated when a
caller successfully redeems a handle. This is the forensic oracle: every
revelation is traceable to a specific agent, purpose, and timestamp.

---

## Lifecycle Overview

```
set (create_secret)
      |
      v
[encrypted at rest]
      |
      |--- request_secret(agent, purpose) ---> SecretHandle (granted/denied)
      |         |
      |         v
      |    [audit row: granted or denied]
      |         |
      |         v (if granted)
      |    reveal_secret(handle) ---> plaintext (single-use, TTL-limited)
      |         |
      |         v
      |    [audit row: revealed_at stamped]
      |
      |--- rotate_secret(new_value) ---> updated record
      |         |
      |         v
      |    [audit row: result=rotated]
      |
      |--- delete_secret() ---> row removed, name reusable
            |
            v
       [hard-scrub: ciphertext gone]
```

---

## Setting a Secret

```python
# Python — via ControlPlane
secret = cp.create_secret(
    name="slack-webhook",
    value="https://hooks.slack.com/T00...",
    scopes={"capabilities": ["messaging"]},
    created_by="operator",
)
print(secret.id)     # secret_abc123...
print(secret.name)   # slack-webhook
print(secret.enabled)  # True
```

```bash
# CLI
mac secret set slack-webhook --scope-caps messaging
```

Required fields:

- `name` — unique, reusable after deletion
- `value` — plaintext; immediately encrypted, never stored in clear
- `scopes` — at least one scope key/value pair (empty dict raises `ValidationError`)
- `created_by` — identity of the human or system creating the secret

---

## Scoped-Token Authorization Patterns

### Pattern 1: Capability-gated access

Grant to any agent that holds a specific capability (e.g., `deploy`):

```python
cp.create_secret(
    "github-deploy-key",
    "ghp_...",
    {"capabilities": ["deploy"]},
    "ops-team",
)
```

An agent is allowed if `set(secret.scopes["capabilities"]).intersection(set(agent.capabilities))` is non-empty.

### Pattern 2: Named-agent access

Grant to one or more specific agent IDs:

```python
cp.create_secret(
    "monitoring-api-key",
    "prom_...",
    {"agents": ["agent_alice", "agent_bob"]},
    "platform-team",
)
```

### Pattern 3: Single-tenant private access

Grant only to agents on machines that are locked to a specific tenant:

```python
cp.create_secret(
    "tenant-db-password",
    "pg_pass_...",
    {"tenant_id": tenant.id},
    "dba",
)
```

The requesting agent's machine must have `tenant_policy.mode == "private"` and
include the target `tenant_id` in its `tenant_ids` list. A shared machine
(no tenant policy) cannot access a tenant-private secret — this is the
multi-tenant isolation guarantee.

### Pattern 4: Multi-tenant shared secret

Grant to agents on machines that allow any of the listed tenants:

```python
cp.create_secret(
    "shared-infra-key",
    "infra_...",
    {"tenant_ids": [tenant_a.id, tenant_b.id]},
    "platform",
)
```

### Combining scopes

Scopes are OR-combined:

1. If `agents` is non-empty and the agent ID is in it → **granted**
2. If `capabilities` is non-empty and the intersection is non-empty → **granted**
3. If `tenant_id` / `tenant_ids` is set and the machine's policy allows it
   AND no other scope key is set → **granted** (tenant-only gate)

In all cases, the requesting agent's machine must be `trusted=True`.

---

## Requesting and Revealing a Secret

Access is a two-step dance to minimize the window where plaintext is in memory.

### Step 1: Request a handle

```python
handle = cp.request_secret(
    secret_id_or_name="github-deploy-key",
    accessor_agent_id=agent.id,
    purpose="publish release v2.4.0",
    ttl_seconds=300,  # default; handle expires after 5 minutes
)
# handle.handle == "secret://secret_abc123#audit_xyz789"
# handle.granted == True
```

If the agent lacks permission, `AuthorizationError` is raised immediately;
no handle is issued but a `denied` audit row is recorded.

### Step 2: Reveal (redeem the handle)

```python
plaintext = cp.reveal_secret(
    secret_id=handle.secret_id,
    audit_id=handle.audit_id,
    accessor_agent_id=agent.id,
)
# plaintext == "ghp_..."
```

Constraints enforced atomically:

- The `audit_id` must reference the same `secret_id`.
- The `accessor_agent_id` must match the agent that requested the handle.
- The handle's `expires_at` must be in the future.
- The handle must not have been previously revealed (`revealed_at IS NULL`).
- The secret must still exist and be enabled.

Violating any constraint raises `AuthorizationError`. The handle is consumed
(single-use) on success.

---

## Audit-Trail Interpretation

### Reading audits

```python
audits = cp.list_secret_audits(secret_id="secret_abc123")
for a in audits:
    print(a.result, a.accessor_agent_id, a.purpose, a.created_at, a.revealed_at)
```

Without a `secret_id`, all audit rows are returned across all secrets.

### Audit result values

| Result | When set |
|--------|----------|
| `granted` | `request_secret` succeeded; handle issued |
| `denied` | `request_secret` failed auth; no handle |
| `rotated` | `rotate_secret` called; actor is the `accessor_agent_id` |

`revealed_at` is only populated after a successful `reveal_secret` call.
A `granted` row with `revealed_at IS NULL` means the handle was issued but
never redeemed (expired or abandoned).

### Detecting suspicious activity

- Many `denied` rows from a single agent → possible enumeration attempt
- A `granted` row with `revealed_at IS NULL` and `expires_at` in the past →
  handle issued but never redeemed (benign or agent crash)
- Multiple `rotated` rows in quick succession → investigate key-rotation automation

---

## Token Rotation

```python
rotated = cp.rotate_secret("github-deploy-key", "ghp_new_token_...", "ci-pipeline")
# rotated.id == original.id   (same row, not a new secret)
# rotated.rotated_at is not None
```

Rotation:

- Updates the ciphertext in-place; all metadata (name, scopes, created_by) is preserved.
- Sets `rotated_at` to the current timestamp.
- Writes a `result=rotated` audit row with `accessor_agent_id=actor`.
- Does not invalidate existing unredeemed handles (they will decrypt the new value
  if redeemed after rotation; this is intentional — handles are time-limited anyway).

Rotation by name also works:

```bash
mac secret rotate github-deploy-key --value ghp_new_token_...
```

---

## Deleting a Secret

Hard-delete scrubs the ciphertext and removes the row. The name becomes
immediately reusable.

```python
result = cp.delete_secret("stale-router-key", actor="operator")
# result == {"id": "secret_...", "name": "stale-router-key", "deleted": True, "deleted_by": "operator"}
```

Deleting a non-existent secret raises `NotFoundError`.

Note: audit rows for the deleted secret are cascade-deleted (the audit table
has `ON DELETE CASCADE` for the `secret_id` foreign key). If you need to
preserve audit history before deletion, archive the audit rows externally first.

---

## In-Process Hub Resolution

The model router and other hub-co-located processes use `resolve_secret_value`
to obtain a plaintext value without the handle dance:

```python
value = cp.secrets.resolve_secret_value(
    name="openai-api-key",
    purpose="model-router",
    accessor="router",
)
# Returns plaintext str, or None if the secret is absent or disabled.
```

This path:

- Respects the `enabled` flag (returns `None` if disabled).
- Does **not** enforce the `scopes` restriction (the hub owns the secret storage).
- Writes a `granted` audit row so every upstream-key use is traceable.
- Returns `None` instead of raising, so the caller can fall back to environment
  variables or fail the provider cleanly.

Use this only for processes physically co-located with the control plane.
Remote agents must use the `request_secret` / `reveal_secret` path.

---

## Worked Examples

### Example 1: Slack webhook token

```python
# Operator stores the token
secret = cp.create_secret(
    "slack-deploy-webhook",
    "https://hooks.slack.com/services/T.../B.../xxx",
    {"capabilities": ["messaging"]},
    "ops-team",
)

# Messaging agent requests + redeems it
handle = cp.request_secret(secret.id, messaging_agent.id, "send deploy notification")
webhook_url = cp.reveal_secret(secret.id, handle.audit_id, messaging_agent.id)
# Use webhook_url to POST the notification ...
```

### Example 2: Deploy credential (scoped to deploy agents)

```python
secret = cp.create_secret(
    "aws-deploy-key",
    "AKIA...",
    {"capabilities": ["deploy"]},
    "infrastructure-team",
)

# Deploy agent picks it up
handle = cp.request_secret("aws-deploy-key", deploy_agent.id, "deploy to prod eu-west-1")
aws_key = cp.reveal_secret(secret.id, handle.audit_id, deploy_agent.id)
```

### Example 3: Agent API key (named-agent scope)

```python
secret = cp.create_secret(
    "analytics-api-key",
    "sk-analytics-...",
    {"agents": [analytics_agent.id]},
    "data-team",
)

handle = cp.request_secret(secret.id, analytics_agent.id, "query usage stats")
api_key = cp.reveal_secret(secret.id, handle.audit_id, analytics_agent.id)
```

### Example 4: Rotating a Slack token after an incident

```python
# 1. Immediately revoke the old token in Slack's UI.
# 2. Generate a new token.
# 3. Rotate in MAC:
cp.rotate_secret("slack-deploy-webhook", "https://hooks.slack.com/services/.../new", "incident-response")

# 4. Verify the audit trail shows the rotation:
audits = cp.list_secret_audits("slack-deploy-webhook")
rotations = [a for a in audits if a.result == "rotated"]
print(rotations[-1].created_at, rotations[-1].accessor_agent_id)
```

---

## Error Reference

| Exception | Raised when |
|-----------|-------------|
| `ValidationError` | Missing name, value, or scopes on create; empty value on rotate |
| `NotFoundError` | `get_secret` / `delete_secret` on a non-existent secret |
| `AuthorizationError` | Agent lacks scope, machine is untrusted, secret disabled, handle expired, handle already used, or wrong agent redeeming a handle |
| `MACError` | Fernet decryption failed (key mismatch or tampered ciphertext) |
