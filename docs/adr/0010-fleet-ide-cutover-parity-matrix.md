# ADR 0010 — Fleet IDE cutover: operator-workflow parity matrix

- Status: **Proposed**
- Date: 2026-06-27
- Decision owner: `<user>`
- Parent task: Make the greenfield Fleet IDE the canonical browser and desktop UI

---

## Context

The Fleet IDE (`ide/`) is a React/TypeScript SPA developed as the canonical
replacement for the legacy dashboard (`src/mac/ui/`).  The legacy dashboard is
a single-file TypeScript app compiled to `app.js` served by the MAC hub; it
covers the full operator surface.  Before the Fleet IDE can become the default
and the legacy dashboard can be retired, feature parity must be established,
documented, and verified.

This ADR records that parity assessment as a traceable decision artifact.  Each
operator workflow is rated per UI, blockers are named, and rollback criteria are
stated so the cutover can be executed — or safely reverted — without relying on
tribal knowledge.

---

## Workflow parity matrix

Legend for **Status** column:

| Symbol | Meaning |
|--------|---------|
| ✅ Done | The workflow is fully functional in this UI |
| 🔶 Partial | The workflow exists but key sub-features are missing or incomplete |
| ❌ Missing | The workflow is not yet implemented in this UI |

---

### 1. Fleet / project / task navigation

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| List tasks grouped by project | ✅ Done — `Sidebar` groups tasks by `project` field | ✅ Done | — |
| Select a task and view detail | ✅ Done — `EditorArea` renders title, state, description, activity | ✅ Done | — |
| Filter tasks by state | ❌ Missing — no state filter control; all tasks loaded | ✅ Done — `taskFilter` select, per-state counts | Implement state filter dropdown in `Sidebar` |
| Sort tasks (by priority, age, title) | ❌ Missing | ✅ Done — multi-column sort | Add sort controls |
| Full-text task search | ❌ Missing | ✅ Done — `taskQuery` input with substring match | Add search input |
| Fleet list and detail | ❌ Missing — no fleet view | ✅ Done — `renderFleets()` with membership table | Implement fleet panel |
| Agent list and detail | 🔶 Partial — `AgentsPanel` shows name, status, current task | ✅ Done — paginated, filterable, per-agent detail with capabilities/resources | Add capability/resource detail; add pagination |
| Project list and detail | 🔶 Partial — tasks grouped by project name only | ✅ Done — project summaries, ready-count, frontier tasks | Add project summary view |
| Map / topology view | ❌ Missing | ✅ Done — `renderWork()` work-map and fleet-map | Implement map/topology panel |
| Deep-link / URL routing | ❌ Missing — no `?view=&selected=` routing | ✅ Done — full URL param persistence | Add URL state syncing |

---

### 2. Task dispatch

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| Create task from free-text | ✅ Done — `AgentsPanel` composer with title, description, project selector | ✅ Done | — |
| Set priority on dispatch | ❌ Missing — hardcoded `priority: 1` | ✅ Done — priority field exposed | Expose priority control in composer |
| Set required capabilities | ❌ Missing | ✅ Done — capability multi-select | Add capability tags input |
| Set task dependencies | ❌ Missing | ✅ Done — dependency list input | Add dependency input |
| Assign to specific agent | ❌ Missing | ✅ Done — direct assignment from agent card | Add agent assignment option |
| Project selector reflects real project list | 🔶 Partial — hardcoded option list (`nanolang`, `mac`, `Aviation`) | ✅ Done — populated from live project list | Drive from `api.listProjects()` |

---

### 3. Evidence / review / history

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| View task activity log | ✅ Done — `BottomPanel` Activity tab | ✅ Done | — |
| View evidence records | ✅ Done — `BottomPanel` Evidence tab (kind, created_by, summary) | ✅ Done | — |
| View state-transition history | ✅ Done — `BottomPanel` History tab (from/to state, timestamp, reason) | ✅ Done | — |
| View evidence URIs / artifacts | ❌ Missing — URI field not rendered | ✅ Done — URIs linked | Render `uri` field as a clickable link |
| Review decision actions (approve/reject) | ❌ Missing | ✅ Done — review form with decision buttons | Implement review action panel |
| Submit review request | ❌ Missing | ✅ Done | Add review request action |

---

### 4. Workflow planning

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| Plan a workflow from natural-language prompt | ❌ Missing | ✅ Done — `renderWorkflows()` with AI draft composer | Implement workflow planning panel |
| View proposed task graph | ❌ Missing | ✅ Done — DAG visualization | Implement graph view |
| Inspect workflow definitions | ❌ Missing | ✅ Done — per-workflow inspector with step table | Add workflow definition viewer |
| Monitor workflow run status | ❌ Missing | ✅ Done — running/pending/cancelled counts | Add workflow runs panel |
| Cancel / retry a workflow run | ❌ Missing | ✅ Done | Add run management actions |

---

### 5. Rollout / deployment

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| List runtime environments | ❌ Missing | ✅ Done — `renderRuntime()` environment table | Implement runtime panel |
| Initiate rollout | ❌ Missing | ✅ Done — rollout form with eval-gate selection | Implement rollout form |
| View active rollouts | ❌ Missing | ✅ Done — rollout status list with canary/pause state | Implement rollout status view |
| View runtime deltas (proposed/validated) | ❌ Missing | ✅ Done — delta list with approval action | Implement delta review panel |
| View runtime runs | ❌ Missing | ✅ Done — run list with status and output | Implement runtime runs view |

---

### 6. Observability

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| Command audit log | ❌ Missing | ✅ Done — `renderObservability()` command audit table | Implement audit log panel |
| Observability event stream | ❌ Missing | ✅ Done — filtered event view | Implement event stream panel |
| Notification log | ❌ Missing | ✅ Done — pending/delivered notification list | Implement notification view |
| OpenShell policy / assignment view | ❌ Missing | ✅ Done — policy table with version and assignment detail | Implement OpenShell policy panel |
| Integration findings (open/closed) | ❌ Missing | ✅ Done — finding list with status | Implement integration findings view |
| Action event audit | ❌ Missing | ✅ Done — action events filtered by type | Implement action event view |
| Metrics (latest_metrics) | ❌ Missing | ✅ Done — metric table | Implement metrics view |

---

### 7. Secrets redaction

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| List secrets (redacted) | ❌ Missing | ✅ Done — `renderSecrets()` with enabled/disabled counts | Implement secrets panel |
| Create secret | ❌ Missing | ✅ Done — create form with scope fields | Implement create form |
| Enable / disable secret | ❌ Missing | ✅ Done — toggle action | Implement enable/disable action |
| View audit events for secrets | ❌ Missing | ✅ Done — audit table with granted/denied | Implement secret audit view |
| Scoped access model visible | ❌ Missing | ✅ Done — accessor/scope columns | Add scope display |

---

### 8. Service links

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| List registered service UIs | ❌ Missing | ✅ Done — `serviceLinksTable()` in `renderIntegrations()` | Implement service links panel |
| Open service link in new tab | ❌ Missing | ✅ Done — linked URLs | Add link rendering |
| Credential pass-through indicator | ❌ Missing | ✅ Done — `auth.credential_pass_through` badge | Show pass-through flag |
| View bridge-imported project items | ❌ Missing | ✅ Done — import table with source | Implement bridge items view |
| View eval runs and failures | ❌ Missing | ✅ Done — eval run list with pass/fail | Implement eval runs view |
| View registered artifacts | ❌ Missing | ✅ Done — artifact list | Implement artifacts view |

---

### 9. Auth

| Sub-workflow | Fleet IDE | Legacy dashboard | Blocker |
|---|---|---|---|
| Bearer token input on first use | ✅ Done — `needToken` gate renders token input, stored in `localStorage` | ✅ Done — token stored in `sessionStorage`; topbar token field | Storage scope difference (`localStorage` vs. `sessionStorage`) — decide canonical scope |
| Multi-target hub connection | ❌ Missing — single hub only | ✅ Done — target dropdown with per-target token sources | Implement hub selector |
| Named token sources (per-target) | ❌ Missing | ✅ Done — `tokenSources` per `DashboardTarget`, source selector | Implement token source system |
| Token from URL param (`?t=`) | ❌ Missing | ✅ Done — `?t=` bootstrap on load | Add URL param token bootstrap |
| Persistent connection / auto-reconnect | 🔶 Partial — 5 s polling with error display | ✅ Done — reconnect with exponential back-off | Harden reconnect logic |
| Auth error surfacing | 🔶 Partial — error shown in title bar | ✅ Done — per-view inline error with retry button | Improve error UX |

---

## Summary counts

| Status | Workflows |
|--------|-----------|
| ✅ Done in Fleet IDE | 10 |
| 🔶 Partial in Fleet IDE | 6 |
| ❌ Missing in Fleet IDE | 41 |
| **Total sub-workflows assessed** | **57** |

The Fleet IDE currently covers roughly **28 %** of the operator surface (10 done
+ half credit for 6 partial = ~13/57).  The legacy dashboard covers close to
**100 %**.  Cutover is not yet safe without a dedicated parity sprint.

---

## Minimum viable cutover criteria

The legacy dashboard may be retired when **all** of the following are met:

1. All 57 sub-workflows above are rated ✅ Done in the Fleet IDE.
2. `scripts/run-contract-tests.sh` passes on the Fleet IDE build without
   patching out any existing tests.
3. A 14-day canary run with at least one hub, two workers, and one
   gpu-worker shows no operator-reported regressions.
4. Auth storage scope is resolved: `localStorage` vs. `sessionStorage` is
   decided and documented in a follow-up ADR or PR description.
5. URL deep-link parity is verified: every legacy `?view=&selected=` URL
   pattern has an equivalent Fleet IDE route.

---

## Rollback criteria

The cutover must be **reverted** (legacy dashboard re-enabled as default) if
any of the following conditions are observed within 30 days of cutover:

| Condition | Threshold |
|---|---|
| Operator cannot complete a task dispatch or review in Fleet IDE | First occurrence |
| Evidence records or history not visible for any task | First occurrence |
| Auth token lost on page refresh (regression vs. legacy behavior) | First occurrence |
| Contract test suite fails on main after cutover merge | First failure |
| Secrets panel exposes unredacted values | First occurrence |
| Fleet IDE returns HTTP 5xx on hub API calls with no error message to the operator | Two or more events in one hour |
| Rollout / runtime-delta workflow blocked by missing Fleet IDE panel | First occurrence blocking a production rollout |

To revert: set the hub's `UI_DEFAULT=legacy` env var (or equivalent config
key), redeploy the hub container, and open a follow-up task to fix the
blocking gap before re-attempting cutover.

---

## Decision

**Not yet approved for cutover.**  This matrix is published now so the Fleet IDE
parity sprint can be planned against it.  The ADR status will change to
**Accepted** when minimum viable cutover criteria above are fully met and
verified by a review task.

## Consequences

- The Fleet IDE parity sprint should be scoped to the 41 missing + 6 partial
  sub-workflows above.
- The legacy dashboard (`src/mac/ui/`) remains the production default until
  this ADR is accepted.
- A follow-up ADR (0011 or numbered sequentially) will record the final
  cutover decision and the canary result.
