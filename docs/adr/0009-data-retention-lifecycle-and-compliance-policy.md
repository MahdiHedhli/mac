# ADR 0009 — Data Retention, Lifecycle Ownership, and Compliance Policy

- Status: **Proposed**
- Date: 2026-06-27
- Decision owner: `<user>` (fleet operator / data controller)
- Related: ADR 0002 (memory store at scale), task_d6797e168b664a82830daa32b13c6c88 (configurable deletion engine)
- Owner areas: architecture, security/compliance, observability/data lifecycle

---

## Context

A configurable deletion engine was introduced in `ObservabilityService.prune()`
and `MemoryService.decay_memory()` before the policy governing when, what, and
who may delete was established.  Engineers cannot determine what is safe to
delete, when deletion is permitted, which approval is required, or how to prove
compliance after the fact.  Any pruning default is guesswork; preserve-forever
also has unbounded cost (the 3.1 GB observability table documented in ADR 0001
is a live example).

This ADR names the decision owners, documents what is known, and explicitly
marks the decisions that remain open so they are visible rather than silently
encoded in a default value.

**Destructive pruning remains disabled by default until the open decisions in
this ADR are accepted and this document's status changes to Accepted.**

---

## Data Classes and Canonical Owners

| Class | Canonical store | Mutability | Current retention |
|---|---|---|---|
| Observability events (metrics, logs, agent lifecycle) | `observability_events` (SQLite/Postgres) | append-only; prune via `ObservabilityService.prune()` | unbounded — no policy set |
| Action events (OpenShell, command audit) | `action_events`, `command_audit` (SQLite/Postgres) | append-only | unbounded — no policy set |
| Memory records (per-agent, per-project, fleet-shared) | `memory_records` (SQLite/Postgres) | mutable; decay via `MemoryService.decay_memory()` | `ttl_days=90` is default, **dry_run=True** — nothing deleted |
| Evidence artifacts (task output blobs) | `evidence_artifacts` (SQLite/Postgres + optional object store) | immutable once written | unbounded — no policy set |
| Conversation threads | `conversation_threads` (SQLite/Postgres) | mutable (summary editable) | unbounded — no policy set |
| Rollout / deployment records | `rollouts`, `rollout_environments` (SQLite/Postgres) | append-only + state transitions | unbounded — no policy set |
| Agent lifecycle events | `agent_lifecycle_events` (SQLite/Postgres) | append-only | unbounded — no policy set |
| Task ledger (tasks, leases, reviews, evidence refs) | MAC hub ledger (SQLite/Postgres) | immutable once closed | unbounded — no policy set |

**Canonical owner for retention decisions:** fleet operator (`<user>`, the
data controller).  The MAC hub process and its worker agents are data
processors; they enforce policy but do not set it.

---

## Retention Ranges by Class

The table below records the *currently known* minimum and maximum bounds.
Cells marked **OPEN** require an explicit operator decision before any pruning
engine may act on them.

| Class | Minimum retention | Maximum retention | Rationale |
|---|---|---|---|
| Observability events | 7 days (operational replay) | **OPEN** | High write volume; 3.1 GB observed without any pruning |
| Action events / command audit | 30 days (debugging window) | **OPEN** | Security audit surface; may overlap with legal hold |
| Memory records (non-curated) | **OPEN** | **OPEN** | Decay at 90-day TTL is prototype behaviour, not accepted policy |
| Memory records (curated: `deployment_learning`, `dream`, `user`, `project`, `feedback`) | indefinite — protected from decay | **OPEN** | High-value learned knowledge; operator must explicitly demote |
| Evidence artifacts | duration of associated task + review period | **OPEN** | Evidence may be cited in a published ref; deletion requires reference audit |
| Conversation threads | **OPEN** | **OPEN** | May contain PII depending on platform adapter |
| Rollout / deployment records | duration of active rollout | **OPEN** | Required for rollback; deletion before rollout completes is prohibited |
| Agent lifecycle events | 30 days (operational) | **OPEN** | Used for agent health diagnostics |
| Task ledger (closed tasks) | **OPEN** | **OPEN** | Closed tasks are referenced by evidence, publications, and memories |

---

## Legal Hold, Investigation Pin, and Active-Work Semantics

The following objects MUST NOT be deleted regardless of age or policy, until
the hold is explicitly released by the decision owner:

1. **Legal hold.** Any record tagged with a legal-hold marker (mechanism TBD)
   is exempt from all automated pruning.  No automated engine may delete
   legal-hold records; a named human operator must release the hold in the
   audit log before deletion is permitted.

2. **Active rollout / deployment.** Rollout records and their associated
   evidence artifacts must not be pruned while `rollout.status` is not in a
   terminal state (`succeeded`, `failed`, `rolled_back`).

3. **Unresolved review.** Evidence artifacts referenced by a task in
   `needs_review` or `reviewing` state must not be pruned until the review
   reaches a terminal decision.

4. **Investigation pin.** An operator may pin any record via a future
   `mac data pin <id> --reason "..."` command (mechanism TBD).  Pinned records
   are exempt from automated pruning.

5. **Evidence reference.** An evidence artifact that is referenced by a
   published `evidence_artifact.uri` must not be deleted without auditing all
   inbound references first.

**Implementation note (current state):** None of the above guards are
implemented in the pruning engine today.  `ObservabilityService.prune()` deletes
by timestamp or row count with no reference check.  This is a known gap and is
the primary reason destructive pruning remains disabled by default.

---

## Archive / Export and Restoration

Before any record class reaches its maximum retention limit, an
archive/export path must be defined.  The following are **OPEN** decisions:

- **Archive destination:** object store (S3-compatible), cold filesystem path,
  or operator-managed external system.  Not yet decided.
- **Export format:** JSONL per table, SQL dump, or schema-versioned archive.
  Not yet decided.
- **Restoration expectations:** point-in-time restore SLA.  Not yet decided.
- **Responsibility:** fleet operator is responsible for configuring the archive
  destination; MAC is responsible for producing the export.

No record class may be permanently deleted before its archive/export path is
defined and operational.

---

## Byte, Row, and Age Limits and Precedence

The deletion engine currently exposes:

- `ObservabilityService.prune(older_than=<iso>, keep_last=<int>)` — deletes by
  timestamp or keeps the N most recent rows.
- `MemoryService.decay_memory(ttl_days=90, dry_run=True, limit=500)` — forgets
  stale non-curated memory records; dry-run by default.

Hard-coded limits already in force (not policy decisions — engineering
safeguards):

| Limit | Value | Source |
|---|---|---|
| Per-artifact capture ceiling | `MAC_EVIDENCE_ARTIFACT_MAX_BYTES` (default 5 MiB, max 50 MiB) | `worker.py:_evidence_artifact_max_bytes()` |
| Total artifact capture per task | `MAC_EVIDENCE_ARTIFACT_TOTAL_MAX_BYTES` (default 50 MiB, max 100 MiB) | `worker.py:_evidence_artifact_total_max_bytes()` |
| Memory decay scan batch | `limit=500` records per call | `MemoryService.decay_memory()` |

**Precedence rule (proposed, not yet accepted):**

1. Legal hold overrides everything.
2. Active-work locks (rollout, review) override age/row limits.
3. Operator-configured minimum retention overrides automated age limits.
4. Automated age or row limits apply only after all of the above are satisfied.

---

## Approval and Audit Requirements for Dry-Run and Delete

| Operation | Who may authorise | Audit record required |
|---|---|---|
| Dry-run pruning (reports what would be deleted, deletes nothing) | Any fleet agent or operator | No (read-only) |
| Destructive prune of observability events | Operator explicit invocation (`mac observability prune`) | Yes — record operator identity, timestamp, parameters, row count in command audit |
| Destructive memory decay | Operator explicit invocation with `dry_run=False` | Yes — record as above |
| Legal hold release | Named human operator (decision owner or delegate) | Yes — record in audit with reason |
| Archive/export before deletion | Automated (once archive path defined) | Yes — record archive destination and checksum |

**Current state:** The command-audit table (`command_audit`) exists and records
shell-level agent work.  A dedicated data-deletion audit record type
(`mac.data_deletion_audit.v1`) does not yet exist.  This is an open
implementation gap.

---

## PostgreSQL / SQLite Parity and Transaction Guarantees

Both PostgreSQL and SQLite backends are supported.  Any pruning operation must:

- Run inside a transaction and roll back on error (both backends support this).
- Use `DELETE ... WHERE` rather than `TRUNCATE` so row counts are accurate and
  the operation is transactional on SQLite (SQLite does not support transactional
  `TRUNCATE`).
- Return the number of rows actually removed (not estimated) so the audit record
  is accurate.

`ObservabilityService.prune()` already uses a transaction context and returns a
row count.  `MemoryService.decay_memory()` deletes row-by-row in a loop (not
transactional as a batch) — this should be fixed to use a single
`DELETE ... WHERE id IN (...)` inside a transaction before destructive use.

---

## Rollout, Observability, Alerting, and Rollback

- Pruning runs should emit an observability event (`kind=metric`, `name=prune_rows_removed`,
  `layer=data_lifecycle`) so the fleet can alert on unexpected spikes.
- A pruning run that removes more than **OPEN** rows in a single call should
  trigger a human-visible alert before the rows are committed.
- Rollback: once rows are deleted, they cannot be recovered without an archive.
  The archive/export path (above, OPEN) is the only rollback mechanism.
- Any change to pruning configuration (TTL, keep_last, batch size) must be
  deployed through the normal rollout gate and recorded in `rollouts`.

---

## Open Decisions

The following decisions are unresolved.  Each must be accepted by its named
owner before the pruning engine may act on the corresponding class.

| ID | Decision | Owner | Due trigger |
|---|---|---|---|
| RET-01 | Maximum retention for observability events | `<user>` | Before any scheduled prune job is enabled |
| RET-02 | Maximum retention for action events / command audit | `<user>` + legal/compliance review | Before any scheduled prune job is enabled |
| RET-03 | Maximum retention for non-curated memory records (replace 90-day prototype default) | `<user>` | Before `dry_run=False` is the default |
| RET-04 | Maximum retention for evidence artifacts | `<user>` + review of evidence reference semantics | Before any evidence artifact is deleted |
| RET-05 | Maximum retention for conversation threads (PII implications) | `<user>` + privacy review | Before any conversation thread is deleted |
| RET-06 | Maximum retention for closed task ledger entries | `<user>` | Before any task record is deleted |
| RET-07 | Archive/export destination and format | `<user>` (infra) | Before any class reaches its max retention |
| RET-08 | Acceptable row-count alert threshold for a single prune call | `<user>` | Before scheduling automated prune runs |
| RET-09 | Legal hold marker mechanism and tooling | `<user>` (engineering) | Before ADR status changes to Accepted |
| RET-10 | Data deletion audit record type (`mac.data_deletion_audit.v1`) implementation | `<user>` (engineering) | Before any destructive operation runs without dry_run |

---

## Consequences

- Destructive pruning is explicitly **disabled by default** until the open
  decisions above are accepted.  The only pruning that may run is dry-run
  reporting.
- Every future retention configuration field added to `mac` must reference an
  accepted decision ID from this ADR (e.g. `# RET-01`).
- Open decisions are tracked here and in the MAC task ledger; they are not
  silently encoded in code defaults.
- When each open decision is accepted, this document is updated to reflect the
  accepted value, and the ADR status changes from Proposed to Accepted when all
  decisions are resolved.
- Engineers adding new data classes must extend this ADR (or file a child ADR)
  before writing any deletion or archival code for the new class.

## Non-Goals

- This ADR does not set specific retention values (those are OPEN decisions).
- This ADR does not implement the archive/export path.
- This ADR does not define the legal hold UI (that is RET-09).
- This ADR does not specify alerting thresholds (that is RET-08).
