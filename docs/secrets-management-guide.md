# Secrets Management Guide

This guide covers the full lifecycle of secrets in MAC: how to store a secret,
scope it to specific agents or tenants, audit who accessed it, reveal it inside
an agent job, rotate it, and interpret the audit trail. Worked examples cover a
Slack bot token, a deploy credential, and an agent API key.

---

## Table of Contents

1. [Core Concepts](#core-concepts)
2. [Secret Lifecycle](#secret-lifecycle)
3. [Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns)
4. [Audit-Trail Interpretation](#audit-trail-interpretation)
5. [Worked Examples](#worked-examples)
6. [Token Rotation](#token-rotation)
7. [Security Properties and Guarantees](#security-properties-and-guarantees)

---

## Core Concepts

### The Encryption Boundary

Plaintext values cross the encryption boundary exactly twice per lifecycle:

- **At creation / rotation** — the caller passes the plaintext; it is
  immediately encrypted with a Fernet key derived from `MAC_SECRET_KEY` before
  being written to the `secrets` table. The plaintext never touches the database.
- **At reveal** — an agent with a valid single-use handle decrypts the
  ciphertext on the fly and receives the plaintext in memory. The value is
  never stored or logged in decrypted form.

### SecretsService vs. the ControlPlane Facade

`SecretsService` (`src/mac/secrets_service.py`) owns the `secrets` and
`secret_access_audit` tables. `ControlPlane` exposes thin facade methods
(`cp.create_secret`, `cp.request_secret`, `cp.reveal_secret`, etc.) that
delegate directly to `cp.secrets.<method>`. New code should prefer
`cp.secrets.<method>` directly; the facade exists for backward compatibility.

### Scopes

Every secret has a `scopes` dict that controls which agents may request it:

| Scope key | Meaning |
|---|---|
| `capabilities` | Any agent whose capability list overlaps the set is granted. |
| `agents` | Explicit list of agent IDs; any listed agent is granted. |
| `tenant_id` | Short form for a single tenant. Machine must allow that tenant. |
| `tenant_ids` | List form; machine must allow at least one listed tenant. |

Scope keys are combined with OR logic: an agent is granted if **any** scope
key matches. However, the machine must always be `trusted=True` regardless of
scope.

---

## Secret Lifecycle

```
set ──► scope ──► request ──► reveal ──► [rotate] ──► [delete]
  │                                          │
  └──── audit trail (every step logged) ─────┘
```

### Step 1 — Set (create_secret)

```python
# Python API
secret = cp.create_secret(
    name="slack-bot-token",       # unique name, used as the stable lookup key
    value="xoxb-...",             # plaintext — encrypted immediately
    scopes={"capabilities": ["messaging"]},
    created_by="operator",        # actor label recorded in the row
)
# secret.id  →  "secret_<ulid>"
# secret.name →  "slack-bot-token"
# secret.enabled → True
```

Via the CLI (hub-side):

```bash
mac secret set slack-bot-token --value "xoxb-..." --capabilities messaging
```

### Step 2 — Scope

Scoping is set at creation time (passed as the `scopes` dict). The scope is
immutable during the secret's lifetime; to change scope, rotate the secret or
delete and re-create it.

See [Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns)
for scope design guidance.

### Step 3 — Request (request_secret)

An agent requests access. The service checks trusted-machine, enabled, and
scope, then writes a `secret_access_audit` row with `result=granted` or
`result=denied`, and returns a time-limited `SecretHandle`.

```python
# Inside an agent job
handle = cp.request_secret(
    secret_id_or_name="slack-bot-token",
    accessor_agent_id=agent.id,
    purpose="send notification",      # audit trail label
    ttl_seconds=300,                  # optional; default 300 s
)
# handle.granted      → True
# handle.handle       → "secret://<secret_id>#<audit_id>"
# handle.audit_id     → used in the reveal call
```

If the agent's machine is untrusted, the secret is disabled, or the scopes do
not match, `AuthorizationError` is raised and the denial is recorded in the
audit trail.

### Step 4 — Reveal (reveal_secret)

Within the TTL window, the agent redeems the handle. The audit row is atomically
marked `revealed_at = now` so no second redemption is possible.

```python
plaintext = cp.reveal_secret(
    secret_id=handle.secret_id,
    audit_id=handle.audit_id,
    accessor_agent_id=agent.id,
)
# plaintext → "xoxb-..."
```

Errors raised if:
- `revealed_at` is already set (single-use violation)
- `expires_at` has passed (TTL expired)
- `accessor_agent_id` does not match the agent named in the grant (agent-bound)
- The secret is disabled or not found

### Step 5 — Rotate (rotate_secret)

The ciphertext is replaced in-place; the secret's `id`, `name`, and `scopes`
are preserved. A `result=rotated` audit row is written.

```python
rotated = cp.rotate_secret(
    secret_id_or_name="slack-bot-token",
    value="xoxb-new-...",
    actor="operator",
)
```

### Step 6 — Delete (delete_secret)

Hard-deletes the row (and cascades audit rows). The name becomes reusable.

```python
result = cp.delete_secret("slack-bot-token", actor="operator")
# result["deleted"] → True
```

---

## Scoped-Token Authorization Patterns

### Pattern 1 — Capability scope (most common)

Grant access to every agent in a role:

```python
cp.create_secret(
    "deploy-token",
    value,
    {"capabilities": ["deploy"]},
    "operator",
)
```

All agents that have the `deploy` capability can request this secret.
Capability lists are set at agent registration time and represent the agent's
functional role.

### Pattern 2 — Agent-ID scope (narrow, high-trust)

Grant access to exactly one agent:

```python
cp.create_secret(
    "agent-api-key",
    value,
    {"agents": ["agent_<ulid>"]},
    "operator",
)
```

Use this for machine-specific credentials or when a single agent must be
accountable for every access.

### Pattern 3 — Tenant scope (multi-tenant isolation)

Grant access only to agents running on machines that are associated with a
specific tenant:

```python
tenant = cp.register_tenant("acme-corp")
cp.create_secret(
    "acme-slack-token",
    value,
    {"tenant_id": tenant.id, "capabilities": ["messaging"]},
    "operator",
)
```

An agent on a machine whose `tenant_policy` does not include `acme-corp`'s
tenant ID will be denied, even if the agent has the `messaging` capability.

### Pattern 4 — Combined scope (agent-id OR capability)

```python
cp.create_secret(
    "privileged-key",
    value,
    {"agents": ["agent_specific"], "capabilities": ["admin"]},
    "operator",
)
```

The named agent is granted regardless of its capabilities; any `admin` agent
is also granted. OR semantics apply.

### Scope Design Checklist

1. Prefer **capability scope** for role-based access (deploy, messaging, ops).
2. Add **tenant_id** when a secret is customer-data-adjacent and must not leak
   across tenants.
3. Use **agent-ID scope** sparingly — it couples a secret to a single agent
   identity; if the agent is decommissioned, the secret becomes inaccessible.
4. Always set a meaningful `purpose` string in `request_secret`; it appears
   verbatim in the audit trail.

---

## Audit-Trail Interpretation

Every significant event writes a `secret_access_audit` row:

| `result` value | Trigger |
|---|---|
| `granted` | `request_secret` succeeded; agent may call `reveal_secret`. |
| `denied` | `request_secret` failed (machine untrusted / disabled / scope mismatch). |
| `rotated` | `rotate_secret` was called; `accessor_agent_id` = the rotating actor. |

The audit row has these fields:

```
id                  ulid — unique audit event id
secret_id           the secret this event belongs to
accessor_agent_id   agent (or actor label) that triggered the event
purpose             free-text reason passed by the caller
result              granted | denied | rotated
expires_at          ISO timestamp when the handle expires (NULL for denied/rotated)
revealed_at         ISO timestamp when the handle was redeemed (NULL until reveal)
created_at          ISO timestamp of the event
```

### Reading the audit trail

```python
# All events for a specific secret
audits = cp.list_secret_audits(secret.id)
for a in audits:
    print(a.result, a.accessor_agent_id, a.purpose, a.revealed_at)

# All events system-wide (no filter)
all_audits = cp.list_secret_audits()
```

### Interpreting common patterns

**Legitimate access:**
```
granted  agent_deploy_01  "publish release"  revealed_at=2024-03-01T10:00:00
```

**Denied attempt (scope mismatch or untrusted machine):**
```
denied   agent_docs_02    "read docs"        revealed_at=None, expires_at=None
```
This is expected behavior when an unauthorized agent probes a secret. High
volumes of denied rows for the same agent warrant investigation.

**Rotation event:**
```
rotated  human-operator   "rotate"           revealed_at=None, expires_at=None
```

**Unredeemed handle (TTL expired):**
```
granted  agent_worker_03  "job-step-2"       revealed_at=None, expires_at=<past>
```
The agent requested access but never called `reveal_secret` before the TTL
expired. The ciphertext was never decrypted.

---

## Worked Examples

### Example 1 — Slack Bot Token

```python
# Operator: create the secret once
slack_secret = cp.create_secret(
    "slack-bot-token",
    "xoxb-12345-abcdef",
    {"capabilities": ["messaging"]},
    "operator",
)

# Agent: request + reveal during a job
handle = cp.request_secret(
    "slack-bot-token",
    accessor_agent_id=agent.id,
    purpose="send deployment notification",
)
token = cp.reveal_secret(slack_secret.id, handle.audit_id, agent.id)
# Use `token` to call the Slack API — never log or persist it.
```

### Example 2 — Deploy Credential (CI/CD)

```python
# Create scoped to the deploy capability
deploy_cred = cp.create_secret(
    "deploy-credential",
    "ghp_...",
    {"capabilities": ["deploy"]},
    "operator",
)

# Deploy agent requests during a release job
handle = cp.request_secret(
    "deploy-credential",
    accessor_agent_id=deploy_agent.id,
    purpose="push release to production",
    ttl_seconds=120,  # short TTL for high-value credentials
)
cred = cp.reveal_secret(deploy_cred.id, handle.audit_id, deploy_agent.id)
```

### Example 3 — Agent API Key (narrow scope)

```python
# Create scoped to a single agent ID
api_key = cp.create_secret(
    "openai-api-key-coding-agent",
    "sk-...",
    {"agents": [coding_agent.id]},
    "operator",
)

# The coding agent reveals at job start
handle = cp.request_secret(
    api_key.id,
    accessor_agent_id=coding_agent.id,
    purpose="llm inference for coding task",
)
key = cp.reveal_secret(api_key.id, handle.audit_id, coding_agent.id)
```

### Example 4 — In-Process Hub Resolution (model router)

The model router runs co-located with the control plane and uses
`resolve_secret_value` — a lighter path that skips the handle dance but still
audits every access:

```python
# Inside the router — no agent ID or handle required
api_key = cp.secrets.resolve_secret_value(
    "openai-api-key",
    purpose="router",
    accessor="router",
)
if api_key is None:
    # Secret absent or disabled — fall back to env or fail the provider
    ...
```

---

## Token Rotation

Rotate a secret when:
- A credential is potentially compromised.
- Scheduled rotation policy requires it (e.g., every 90 days).
- An agent that held the credential is decommissioned.

```python
rotated = cp.rotate_secret(
    "deploy-credential",
    value="ghp_NEW_...",
    actor="operator",
)
# rotated.rotated_at is now set
# rotated.id and rotated.scopes are unchanged
```

After rotation:
- The old ciphertext is replaced immediately (atomic transaction).
- Outstanding handles (granted but not yet revealed) resolve to the **new**
  value — the handle is a reference to the secret row, not a snapshot of the
  value at request time.
- A `result=rotated` audit row names the actor and timestamp.

### Rotation Checklist

1. Provision the new credential in the external system first.
2. Call `rotate_secret` with the new value.
3. Verify one successful `reveal_secret` after rotation.
4. Revoke the old credential in the external system.
5. Check `list_secret_audits` to confirm the `rotated` row is present.

---

## Security Properties and Guarantees

| Property | Implementation |
|---|---|
| Plaintext never at rest | Fernet encryption at create/rotate; ciphertext stored, plaintext never logged. |
| Single-use handles | `revealed_at` set atomically; a second reveal on the same audit ID fails. |
| Time-limited handles | `expires_at` enforced in the same atomic UPDATE; expired handles are rejected. |
| Agent-bound handles | `accessor_agent_id` must match between request and reveal. |
| Machine trust gate | `machine.trusted=False` blocks all secret requests regardless of scope. |
| Multi-tenant isolation | `tenant_policy` on the machine enforced by `_scope_allows`; cross-tenant agents are denied. |
| Redaction in list/show | `SecretRecord.to_dict()` always returns `value="***REDACTED***"`. |
| Full audit trail | Every grant, denial, rotation, and hub-resolution is recorded in `secret_access_audit`. |
| `enabled` kill-switch | `enabled=False` blocks both `request_secret` and `resolve_secret_value` without deleting the row. |
