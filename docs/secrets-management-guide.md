# Secrets Management Guide

This guide covers the full lifecycle of a secret in MAC: creating it, scoping
it to the right agents or tenants, auditing every access, revealing it under a
single-use time-limited handle, and rotating or deleting it when it is no
longer needed.

---

## Table of Contents

1. [Concepts](#concepts)
2. [Secret Lifecycle Overview](#secret-lifecycle-overview)
3. [Step 1 — Set a Secret](#step-1--set-a-secret)
4. [Step 2 — Scope a Secret](#step-2--scope-a-secret)
5. [Step 3 — Request a Handle (remote agent)](#step-3--request-a-handle-remote-agent)
6. [Step 4 — Reveal the Secret](#step-4--reveal-the-secret)
7. [Step 5 — Read the Audit Trail](#step-5--read-the-audit-trail)
8. [Step 6 — Rotate a Secret](#step-6--rotate-a-secret)
9. [Step 7 — Delete a Secret](#step-7--delete-a-secret)
10. [Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns)
11. [Audit Trail Interpretation](#audit-trail-interpretation)
12. [Worked Examples](#worked-examples)
13. [Security Notes](#security-notes)

---

## Concepts

**Secret** — a named, encrypted value stored in the `secrets` table. The
plaintext crosses the encryption boundary exactly twice per lifecycle: once
when it is written (caller → ciphertext via Fernet) and once when it is
revealed (ciphertext → caller, under a single-use, time-limited handle).

**Scope** — a JSON object that restricts which agents may request the secret.
Supported scope fields:

| Field | Description |
|---|---|
| `capabilities` | List of capability strings. An agent with any matching capability is granted. |
| `agents` | List of specific agent IDs granted unconditionally (no capability check). |
| `tenant_id` | Single tenant UUID. Only agents whose machine is scoped to that tenant are eligible. |
| `tenant_ids` | List of tenant UUIDs (same semantics, multi-tenant). |

Scope fields combine with AND semantics: a `tenant_id` filter is evaluated
before the capability / agent-ID check. A secret with only a `tenant_id`
scope grants any agent on a matching tenant machine, regardless of
capabilities.

**Handle** — a one-time-use object (URI `secret://<secret_id>#<audit_id>`)
returned by `request_secret`. The handle is redeemable exactly once by the
same agent that requested it, within the TTL window (default 300 seconds).

**Audit row** — every access attempt (granted, denied, revealed, rotated) is
recorded in `secret_access_audit` with a timestamp, the requesting agent ID,
the purpose string, and the result.

---

## Secret Lifecycle Overview

```
operator                        hub                             agent
   |                             |                               |
   |-- create_secret ----------->|                               |
   |   name, value, scopes       |-- Fernet.encrypt(value) -->   |
   |                             |   store ciphertext            |
   |                             |                               |
   |                             |<-- request_secret ------------|
   |                             |   secret_id, agent_id, purpose|
   |                             |   scope check + trust check   |
   |                             |-- audit row (granted/denied)->|
   |                             |-- SecretHandle -------------->|
   |                             |   secret://id#audit_id        |
   |                             |                               |
   |                             |<-- reveal_secret -------------|
   |                             |   handle audit_id, agent_id   |
   |                             |   single-use check + TTL      |
   |                             |-- mark revealed_at in audit -->|
   |                             |-- plaintext ----------------->|
   |                             |                               |
```

---

## Step 1 — Set a Secret

```bash
mac secret set <name> --scopes '{"capabilities":["deploy"]}' --created-by operator [value]
```

Flags:
- `--from-stdin` — read the value from stdin (recommended for shell scripting to avoid
  the value appearing in shell history or `ps` output)
- `--from-file <path>` — read the value from a file
- `--scopes` — required JSON object (see [Scoped-Token Authorization Patterns](#scoped-token-authorization-patterns))
- `--created-by` — human or service account name for the audit trail

**Example — Slack notification token:**

```bash
echo "xoxb-411223344-..." | mac secret set slack-notify-token \
  --scopes '{"capabilities":["notify"]}' \
  --created-by operator \
  --from-stdin
```

**Example — deploy credential:**

```bash
mac secret set deploy-ssh-key \
  --scopes '{"capabilities":["deploy"],"tenant_id":"tenant_abc123"}' \
  --created-by ci-pipeline \
  --from-file ~/.ssh/deploy_ed25519
```

---

## Step 2 — Scope a Secret

Scopes are set at creation time and are stored alongside the ciphertext. They
cannot be updated after creation; to change scopes, rotate the secret with a
new name or delete and recreate it.

### Common scope patterns

**Capability-based (open fleet):**
```json
{"capabilities": ["deploy"]}
```
Any agent in the fleet whose capabilities list includes `"deploy"` may request
this secret.

**Agent-specific (named agent only):**
```json
{"agents": ["agent_abc123def456"]}
```
Only the agent with that exact ID may request this secret. Useful for
agent-specific API keys.

**Tenant-isolated with capability gate:**
```json
{"tenant_id": "tenant_xyz", "capabilities": ["deploy"]}
```
The agent must be on a machine scoped to `tenant_xyz` AND must have the
`"deploy"` capability. Both conditions must be satisfied.

**Tenant-only (any agent on that tenant's machine):**
```json
{"tenant_id": "tenant_xyz"}
```
Any trusted agent on a machine whose tenant policy includes `tenant_xyz` is
granted, regardless of capabilities.

---

## Step 3 — Request a Handle (remote agent)

An agent requests access by calling `request_secret`. The hub evaluates:

1. Is the secret `enabled`?
2. Is the agent's machine `trusted`?
3. Does the secret scope allow this agent (capability match, agent-ID match, or
   tenant match)?

If all three pass, a `SecretHandle` is returned and a `granted` audit row is
written. If any check fails, an `AuthorizationError` is raised and a `denied`
audit row is written.

```python
handle = cp.request_secret(secret_id_or_name, agent_id, purpose, ttl_seconds=300)
# handle.handle == "secret://<secret_id>#<audit_id>"
# handle.granted == True
```

From the CLI (via the API):
```bash
mac secret access <secret_id_or_name> <agent_id> --purpose "ci deploy"
```

---

## Step 4 — Reveal the Secret

The agent passes the handle back to redeem it:

```python
plaintext = cp.reveal_secret(secret_id, audit_id, agent_id)
```

The service performs three checks before returning the plaintext:

1. The audit row exists, names this agent, and has result `granted`.
2. The `expires_at` timestamp has not passed.
3. `revealed_at` is `NULL` — the handle has not already been used.

On success, `revealed_at` is set to the current timestamp (marking it used)
and the decrypted plaintext is returned. The plaintext is never stored; it is
returned directly from Fernet decryption.

---

## Step 5 — Read the Audit Trail

```bash
mac secret audits [--secret-id <id>]
```

Without `--secret-id`, all audit rows across all secrets are returned.

Each audit row contains:

| Field | Description |
|---|---|
| `id` | Audit row ID |
| `secret_id` | Which secret was accessed |
| `accessor_agent_id` | Who requested it |
| `purpose` | Free-text reason provided by the caller |
| `result` | `granted`, `denied`, or `rotated` |
| `expires_at` | When the handle expires (null for non-handle accesses) |
| `revealed_at` | When the plaintext was actually retrieved (null if not yet redeemed) |
| `created_at` | When the access attempt was recorded |

---

## Step 6 — Rotate a Secret

Rotation replaces the ciphertext in place while preserving the secret's `id`,
`name`, and `scopes`. Existing handles obtained before rotation are still
redeemable, but when redeemed they return the *new* ciphertext (because
`reveal_secret` re-fetches from the `secrets` table at reveal time).

```bash
mac secret rotate <name> [new-value] [--from-stdin] [--from-file <path>] [--actor operator]
```

```python
rotated = cp.rotate_secret(secret_id_or_name, new_value, actor="ci-pipeline")
```

A `rotated` audit row is written automatically. The `rotated_at` timestamp on
the `SecretRecord` is updated.

**Example — rotating a GitHub deploy token after a key compromise:**

```bash
echo "$NEW_GH_TOKEN" | mac secret rotate github-deploy-token \
  --from-stdin \
  --actor incident-response
```

---

## Step 7 — Delete a Secret

Hard-deletion removes the row from the `secrets` table and its audit rows
cascade-delete. Use this to decommission stale secrets whose values should not
be recoverable. The name becomes available for reuse immediately.

```bash
mac secret delete <secret_id_or_name> [--actor operator]
```

```python
result = cp.delete_secret(secret_id_or_name, actor="operator")
# result == {"id": "...", "name": "...", "deleted": True, "deleted_by": "operator"}
```

---

## Scoped-Token Authorization Patterns

### Pattern 1 — Capability gate (most common)

```json
{"capabilities": ["deploy"]}
```

Use for secrets shared across all agents that perform a given function. The
capability is the only gate; any agent with that capability may request the
secret regardless of which tenant it is running under.

### Pattern 2 — Agent-ID allow-list

```json
{"agents": ["agent_abc", "agent_def"]}
```

Use for per-agent API keys (e.g., an agent's Slack DM token). No capability
check is performed — being on the list is sufficient.

### Pattern 3 — Tenant-isolated capability gate

```json
{"tenant_id": "tenant_xyz", "capabilities": ["deploy"]}
```

Use when the same capability is used across tenants but each tenant has its
own credential. The machine's tenant policy must include `tenant_xyz`, and the
agent must have the `"deploy"` capability.

### Pattern 4 — Tenant-only (any trusted agent on that tenant)

```json
{"tenant_id": "tenant_xyz"}
```

Use for shared infrastructure secrets that any tenant agent may need (e.g., a
shared database password for a single-tenant deployment). Capability is
irrelevant; machine tenant policy is the sole gate.

### Pattern 5 — Multi-tenant + multi-capability

```json
{"tenant_ids": ["tenant_a", "tenant_b"], "capabilities": ["deploy", "release"]}
```

An agent must be on a machine that allows one of the listed tenants AND must
hold at least one of the listed capabilities. Useful when the same credential
serves multiple related tenants.

---

## Audit Trail Interpretation

The audit trail is the primary source of truth for secrets governance. Key
patterns to watch for:

**Unexpected `denied` rows** — an agent attempted to access a secret it was
not scoped to. This could be misconfiguration (wrong capability on the agent)
or an attempted lateral-movement probe.

**`granted` without `revealed_at`** — the handle was obtained but never
redeemed. This is normal if the agent crashed before redemption, but a pattern
of unredeemed handles could indicate handle harvesting.

**Multiple `granted` rows for the same secret and agent in a short window** —
each request produces a new single-use handle. If an agent is requesting
handles repeatedly, it may be retrying a failed workflow, or the handles may
be expiring before redemption. Check `ttl_seconds` in the request path.

**`rotated` rows** — records which actor performed the rotation and when. Use
these to verify that key rotation policy is being followed.

---

## Worked Examples

### Example 1 — Slack notification token

An operator sets a Slack token that any `notify`-capable agent can use:

```bash
# 1. Set
echo "xoxb-1234-..." | mac secret set slack-notifier \
  --scopes '{"capabilities":["notify"]}' \
  --created-by operator \
  --from-stdin

# 2. An agent requests a handle (via API or Python)
handle = cp.request_secret("slack-notifier", agent.id, "post CI result")

# 3. The agent redeems the handle to get the token
token = cp.reveal_secret(handle.secret_id, handle.audit_id, agent.id)
# token == "xoxb-1234-..."

# 4. 90 days later, rotate it
echo "xoxb-5678-..." | mac secret rotate slack-notifier \
  --from-stdin \
  --actor security-team
```

### Example 2 — Deploy credential scoped to a tenant

A CI pipeline sets a deploy SSH key scoped to `tenant_xyz` and the `deploy`
capability:

```bash
mac secret set tenant-xyz-deploy-key \
  --scopes '{"tenant_id":"tenant_xyz","capabilities":["deploy"]}' \
  --created-by ci-admin \
  --from-file /etc/mac/tenant-xyz-deploy.pem
```

Only agents running on machines whose tenant policy includes `tenant_xyz` AND
that hold the `deploy` capability can obtain a handle. Cross-tenant agents are
rejected with an `AuthorizationError`.

### Example 3 — Agent-specific API key

Register a key tied to one specific agent:

```bash
mac secret set agent-worker-1-openai-key \
  --scopes '{"agents":["agent_worker_1"]}' \
  --created-by operator \
  --from-stdin
```

No other agent — even one with matching capabilities — can request this secret.

### Example 4 — In-process resolution (model router)

The hub's model router resolves provider keys without the handle dance, because
the hub already owns the ciphertext:

```python
key = cp.secrets.resolve_secret_value(
    "openai-router-key",
    purpose="upstream-llm-call",
    accessor="router",
)
# Returns None if absent or disabled; does not raise
if key is None:
    raise RuntimeError("openai-router-key is missing or disabled")
```

Every call to `resolve_secret_value` writes a `granted` audit row, so upstream
provider key usage is fully traceable even in the in-process path.

---

## Security Notes

1. **Plaintext is never persisted.** The `secrets` table stores only Fernet
   ciphertext. The plaintext crosses the boundary at `create_secret` /
   `rotate_secret` (plaintext → ciphertext) and `reveal_secret` (ciphertext
   → plaintext). It is never logged, serialised to JSON, or stored in memory
   beyond the immediate call.

2. **Handles are single-use and agent-bound.** A `SecretHandle` can be redeemed
   exactly once, only by the agent that requested it, within the TTL window.
   Sharing a handle with another agent is ineffective — the second agent's
   reveal call will be rejected.

3. **Untrusted machines are blocked at the gate.** `request_secret` checks
   `machine.trusted` before any scope evaluation. Agents on machines with
   `trusted=False` are always denied, even if they hold the correct capability.

4. **`to_dict()` always redacts the value.** Any serialisation of a
   `SecretRecord` (CLI output, API response, log line) will show
   `"value": "***REDACTED***"` instead of the ciphertext. The ciphertext is
   also not exposed via this path.

5. **Audit rows are immutable.** Once written, audit rows are never updated
   (except setting `revealed_at` on redemption). They cannot be deleted via the
   secrets API — deletion of a secret cascades them away, but there is no
   selective audit-row deletion.

6. **The Fernet key is operator-controlled.** `MAC_SECRET_KEY` must be at least
   32 characters of high-entropy material. Losing this key means all ciphertexts
   become unrecoverable. Store it in a durable secret manager (e.g., Bitwarden
   Secrets Manager) and rotate it only during a planned maintenance window using
   a re-encryption migration.
