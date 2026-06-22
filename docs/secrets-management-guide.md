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
   |                             |-- mark revealed_at ----------->|
   |                             |-- plaintext ----------------->|
```

---

## Step 1 — Set a Secret

Use the control plane API or the MAC CLI to create a secret. The value is
encrypted immediately; the plaintext is never stored.

```python
# Python / ControlPlane API
secret = cp.create_secret(
    name="slack-bot-token",
    value="xoxb-...real-token...",
    scopes={"capabilities": ["messaging"]},
    created_by="operator",
)
print(secret.id)      # secret_<uid>
print(secret.enabled) # True
```

```bash
# MAC CLI (if wired)
mac secret set slack-bot-token --scope capability:messaging
```

Validation rules:
- `name` and `value` must be non-empty strings.
- `scopes` must be a non-empty dict (at least one scope field).

---

## Step 2 — Scope a Secret

Scopes control which agents can request the secret. Choose the narrowest
scope that meets your operational need.

### By capability

```python
scopes = {"capabilities": ["deploy"]}
```

Any agent that holds the `deploy` capability on a trusted machine is
granted. Use this for fleet-wide credentials (e.g., a container registry
token used by all deploy agents).

### By agent ID

```python
scopes = {"agents": ["agent_abc123"]}
```

Only the named agent is granted. Use this for credentials that belong to a
single well-known service account.

### By tenant

```python
scopes = {"tenant_id": "tenant_prod_eu", "capabilities": ["deploy"]}
```

Only agents on a machine scoped to `tenant_prod_eu` AND holding the
`deploy` capability are granted. Useful for multi-tenant deployments where
you need per-tenant credentials.

### Tenant-only (no capability gate)

```python
scopes = {"tenant_id": "tenant_prod_eu"}
```

Any agent on a machine scoped to that tenant is granted, regardless of
capabilities. Useful when tenant isolation is the complete access model.

---

## Step 3 — Request a Handle (remote agent)

A remote agent requests a single-use handle. The hub validates scope,
machine trust, and enabled status, then returns a `SecretHandle` or raises
`AuthorizationError`.

```python
handle = cp.request_secret(
    secret_id_or_name="slack-bot-token",
    accessor_agent_id=agent.id,
    purpose="post release announcement",
    ttl_seconds=300,   # optional; default 300 s
)
# handle.handle == "secret://secret_abc#audit_def"
# handle.granted == True
```

The handle URI is safe to log — it contains no plaintext.

---

## Step 4 — Reveal the Secret

The agent redeems the handle for the plaintext. Each handle is single-use
and bound to the requesting agent; reuse or cross-agent redemption raises
`AuthorizationError`.

```python
plaintext = cp.reveal_secret(
    secret_id=handle.secret_id,
    audit_id=handle.audit_id,
    accessor_agent_id=agent.id,
)
# use plaintext for the API call, then discard
```

After `reveal_secret` returns, the audit row is stamped with `revealed_at`.
A second call with the same `audit_id` raises `AuthorizationError`
("already used").

---

## Step 5 — Read the Audit Trail

Every access is recorded. The audit trail is the primary compliance oracle.

```python
# Audits for one secret
audits = cp.list_secret_audits(secret_id=secret.id)
for a in audits:
    print(a.result, a.accessor_agent_id, a.purpose, a.created_at)

# All audits across all secrets
all_audits = cp.list_secret_audits()
```

Audit `result` values:

| Result | Meaning |
|---|---|
| `granted` | Access request approved; handle issued. |
| `denied` | Access request rejected (scope mismatch, untrusted machine, disabled). |
| `rotated` | Secret value was rotated. |

The `revealed_at` field is `None` until the handle is redeemed. A `granted`
row with a non-null `revealed_at` means the plaintext was actually consumed.
A `granted` row with `revealed_at IS NULL` means the handle expired unused.

---

## Step 6 — Rotate a Secret

Rotation replaces the stored ciphertext in place. The secret ID, name, and
scopes are preserved. A `rotated` audit row is added automatically.

```python
updated = cp.rotate_secret(
    secret_id_or_name="slack-bot-token",
    value="xoxb-...new-token...",
    actor="operator",
)
assert updated.rotated_at is not None
```

After rotation:
- Any in-flight handles issued before rotation remain valid until they expire
  or are revealed. They will decrypt the **new** ciphertext (Fernet uses the
  same key, and the row ciphertext was overwritten).
- The old plaintext is no longer recoverable from the database.

---

## Step 7 — Delete a Secret

Hard-delete removes the secret row entirely. The name can be reused
immediately. Audit rows cascade away with the row.

```python
result = cp.delete_secret("old-deploy-key", actor="operator")
assert result["deleted"] is True
```

Use deletion for credentials that are fully decommissioned and whose audit
history need not be preserved. For rotation (same credential, new value) use
`rotate_secret` instead.

---

## Scoped-Token Authorization Patterns

### Pattern 1 — Fleet-wide deploy credential

A container registry token used by all deploy agents across the fleet:

```python
cp.create_secret(
    "registry-token",
    "ghcr.io-token",
    {"capabilities": ["deploy"]},
    "operator",
)
```

Any agent with `deploy` on a trusted machine can request and reveal it.

### Pattern 2 — Single-agent API key

An API key that belongs to a specific integration agent:

```python
cp.create_secret(
    "stripe-webhook-key",
    "whsec_...",
    {"agents": ["agent_payments_gw"]},
    "operator",
)
```

Only `agent_payments_gw` can request it; no capability gate is needed.

### Pattern 3 — Tenant-scoped deploy credential

EU tenant has its own cloud credentials:

```python
cp.create_secret(
    "aws-eu-deploy-key",
    "AKIA...",
    {"tenant_id": "tenant_eu_prod", "capabilities": ["deploy"]},
    "operator",
)
```

Only deploy agents on EU tenant machines are granted.

### Pattern 4 — Hub in-process resolution (model router)

For services co-located with the hub (e.g., the provider router fetching an
upstream LLM API key), use `resolve_secret_value` — no handle dance, still
audited:

```python
api_key = cp.secrets.resolve_secret_value(
    "openai-api-key",
    purpose="provider-router",
    accessor="router",
)
if api_key is None:
    # secret missing or disabled — fall back to env or reject the provider
    ...
```

---

## Audit Trail Interpretation

Use the audit trail to answer:

**"Who revealed this secret and when?"**
```python
audits = cp.list_secret_audits(secret.id)
reveals = [a for a in audits if a.revealed_at is not None]
for r in reveals:
    print(r.accessor_agent_id, r.revealed_at, r.purpose)
```

**"Were there any denied access attempts?"**
```python
denied = [a for a in cp.list_secret_audits(secret.id)
          if a.result == "denied"]
if denied:
    print("ALERT: %d denied access attempt(s)" % len(denied))
```

**"Was this secret rotated?"**
```python
rotations = [a for a in cp.list_secret_audits(secret.id)
             if a.result == "rotated"]
print("Last rotation:", rotations[-1].created_at if rotations else "never")
```

**"Which handles were issued but never redeemed (expired unused)?"**
```python
audits = cp.list_secret_audits(secret.id)
unused = [a for a in audits
          if a.result == "granted" and a.revealed_at is None]
# These handles have expired — their TTL window has passed.
```

---

## Worked Examples

### Slack Bot Token

```python
# 1. Operator stores the token
bot_token = cp.create_secret(
    "slack-bot-token",
    "xoxb-111-222-abc",
    {"capabilities": ["messaging"]},
    "operator",
)

# 2. Messaging agent requests a handle
handle = cp.request_secret(
    "slack-bot-token",
    messaging_agent.id,
    "post standup digest",
)

# 3. Agent redeems the handle
token = cp.reveal_secret(bot_token.id, handle.audit_id, messaging_agent.id)
# use token to call Slack API, then discard the variable

# 4. Monthly rotation
cp.rotate_secret("slack-bot-token", "xoxb-111-222-xyz", "operator")
```

### Deploy Credential

```python
# 1. Store registry credential scoped to deploy agents
cp.create_secret(
    "ghcr-deploy-token",
    "ghp_xxxx",
    {"capabilities": ["deploy"]},
    "ci-operator",
)

# 2. Deploy agent requests + reveals during a deployment task
handle = cp.request_secret("ghcr-deploy-token", deploy_agent.id, "release v1.2.3")
token = cp.reveal_secret(handle.secret_id, handle.audit_id, deploy_agent.id)
# docker login ghcr.io -u machine --password-stdin <<< token
```

### Agent API Key

```python
# 1. Store key scoped to a single agent
cp.create_secret(
    "firecrawl-api-key",
    "fc-xxxx",
    {"agents": ["agent_firecrawl_gateway"]},
    "operator",
)

# 2. That agent fetches it on startup
handle = cp.request_secret(
    "firecrawl-api-key",
    firecrawl_agent.id,
    "startup self-configuration",
)
key = cp.reveal_secret(handle.secret_id, handle.audit_id, firecrawl_agent.id)
```

---

## Security Notes

- **Encryption key**: Derived from `MAC_SECRET_KEY` via PBKDF2-HMAC-SHA256
  with a fixed salt. The plaintext is never stored. Set `MAC_SECRET_KEY` to
  at least 32 characters of entropy.
- **Fernet semantics**: Each `encrypt()` call produces a unique ciphertext
  even for the same plaintext (randomized IV). Two rows with the same value
  will have different ciphertexts.
- **Single-use handles**: `reveal_secret` marks `revealed_at` inside a
  transaction. A concurrent second call targeting the same `audit_id` will
  find `revealed_at IS NOT NULL` and raise `AuthorizationError`. There is no
  TOCTOU window.
- **Machine trust**: An agent on an untrusted machine (`trusted=False`) is
  always denied, regardless of scope or capabilities. Trust is set at machine
  registration time by an operator.
- **Redaction**: `SecretRecord.to_dict()` always sets `value = "***REDACTED***"`.
  Never serialize the internal `ciphertext` column to API responses.
- **Audit immutability**: Audit rows are insert-only. There is no update or
  delete path for audit rows in the service API.
