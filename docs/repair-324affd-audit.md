# Repair Audit: task_324affd71889456d9e7b7fe6e5f3ce13

**Audit Date**: 2026-07-13
**Audited by**: fleet worker (audit child task_46807cae31dc49d78f09e964e265615f)

## (a) Assessment Document Status

`docs/assessment-task-f6a813.md` is present and committed (commit `326c362` in
the current worktree baseline — "MAC OpenShell sandbox baseline"). The file
covers task_f6a813fede7841d28b154af3a544864a and records all five acceptance
criteria as satisfied (two PRs merged, three issues closed). The document
passes `test_docs_carry_no_operator_identity` — no forbidden operational-
identity tokens are present.

## (b) Hub-Mode CLI Gaps

### Method coverage

| Surface | Count |
|---------|-------|
| `ControlPlane` public methods (`services.py`) | 360 |
| `RemoteDispatch` public methods (`dispatch.py`) | 212 |
| Gap (CP − RD) | 159 |
| Gap methods called by `cli.py` via `_plane()` | **4** |

The four CLI-exercised gap methods are:

| Method | CLI command area | Notes |
|--------|-----------------|-------|
| `delete_secret` | `mac secret delete` | `RemoteDispatch` has no `delete_secret`; `_plane(args).delete_secret(...)` called at cli.py line 3429 |
| `decay_memory` | `mac memory decay` | `RemoteDispatch` has no `decay_memory`; `_plane(args).decay_memory(...)` called in memory decay command |
| `detect_ticketing` | `mac migrate detect` | Internal/admin command |
| `convert_ticketing_source` | `mac migrate` path | Internal/admin command |

**Primary substantive gap for a fleet operator**: `delete_secret` is callable
on the local `ControlPlane` but silently falls through to `RemoteDispatch.__getattr__`
(which raises `AttributeError` or delegates to the hub's generic HTTP path) when
the CLI runs in hub mode.

### RemoteDispatch-only methods (hub-specific, not on CP)

`agentbus_request`, `backlog_groom_run/status`, `github_ingest_run/status`,
`model_selection_promote/refresh/status`, `ready_task_explanations`,
`reconcile_repository_refs`, `repository_ref_reconciler_status` — these 11
methods are hub-only administrative helpers with no local equivalent; they are
intentionally absent from `ControlPlane`.

## (c) Git / Remote State

- **Branch**: `master` (worktree sandbox baseline; no task branch pre-created)
- **Commits**: one (`326c362 MAC OpenShell sandbox baseline`)
- **Remote**: none configured in the worktree
- **Required push target**: `mac/agent_<worker>/task_46807cae31dc49d78f09e964e265615f-lease_aee810609a77489b9c`
  on `https://github.com/jordanhubbard/mac.git`
- **Repository is 83 commits behind** the canonical `main` branch

## (d) Recommended Action for the Repair Child

1. **`delete_secret` gap**: add `delete_secret` to `RemoteDispatch` in
   `src/mac/dispatch.py` (mirroring the existing `create_secret` / `rotate_secret`
   pattern). This is the one hub-mode CLI gap that affects an operator-facing
   subcommand (`mac secret delete`).

2. **`decay_memory` / ticketing migrate gaps**: lower priority; these are
   internal/maintenance paths not commonly invoked by fleet operators in hub
   mode. Record for a follow-up issue.

3. **Assessment doc**: already committed and correct; no action needed.

4. **Branch/remote**: the finalizer will push the task branch. No pre-existing
   branch conflict was found.
