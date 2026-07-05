# ADR 0011 — Hub-Side Branch Verification: Affected Tests Only

**Status:** Accepted
**Date:** 2026-07-05
**Task:** task_d2ddfd69c71340c0885d6adc57bfef3f
**Parent task:** task_87b19601e50347099b7d08b0b588a842 (Hub-side branch verification for code tasks — Option C)

---

## Context

### How Option A works (per-task sandbox runs the full suite)

Every repository code task runs inside an OpenShell sandbox managed by
`src/mac/task_executor.py`.  The lifecycle is:

1. The MAC worker uploads the task workspace (including the git worktree) into
   a fresh OpenShell sandbox as a tar archive so the `.git` directory survives
   transit.
2. Inside the sandbox, a Python driver (the inline `PY` heredoc at
   `task_executor.py:3648`) runs the repository's bootstrap command
   (`python3 scripts/bootstrap-project.py`) when declared outputs are missing,
   then runs the full contract test command
   (`scripts/run-contract-tests.sh`) via a bounded bash subprocess.
3. The result — returncode, stdout/stderr clips, duration — is written to
   `mac-sandbox-verification.json` inside the sandbox workspace.
4. The worker downloads the file.  `worker.py:_sandbox_repository_verification_item`
   reads it and constructs the `test_item` that feeds
   `_repository_finalizer_prepush_problems`: a non-zero returncode blocks the
   push entirely.
5. The sandbox runs the **full contract test suite** every time, for every
   task, regardless of which files the agent changed.

### How Option C works (hub clones the pushed branch, runs tests during review)

Controlled by the feature flag `MAC_REVIEW_HUB_VERIFY=1`
(`services.py:_hub_review_verify_enabled`).  When enabled:

1. After an executor submits evidence and a reviewer is assigned, the review
   workflow tick (`services.py:~10730`) detects that no review verdict exists
   yet and calls `_run_hub_review_verification`.
2. The hub extracts the pushed-branch coordinates from the executor's evidence
   (`_hub_verify_repo_info`): canonical remote URL (from the task contract, not
   the potentially-redacted evidence URL), branch name, and `head_sha`.
3. `_hub_verify_run_contract_test` does:
   - a shallow single-branch clone of the pushed branch (`git clone --depth 1
     --single-branch`) into a temporary directory on the hub host,
   - tars the clone into a single archive (so `.git` survives the
     OpenShell upload; a bare directory upload was losing `.git` and breaking
     every git-touching contract test),
   - creates a named OpenShell sandbox (`mac-hubverify-<uuid16>`), uploads the
     tar, and runs the full contract test command
     (`scripts/run-contract-tests.sh` or whatever `test.command` declares).
4. The hub signs a `review_verdict` evidence row on behalf of the assigned
   reviewer agent (using that agent's HMAC attestation key).  A zero returncode
   produces `verdict=approved`; non-zero produces `verdict=rejected` with the
   tail of the test output as feedback.
5. An in-flight guard (`_hub_verify_inflight`) prevents a second concurrent
   sandbox for the same review when the review sweep re-ticks every ~30 seconds
   during a long-running verify.
6. Hub verify is **skipped** for tasks carrying a `mac.review_experiment.v1`
   assignment so that semantic reviewer experiments measure an actual model pass
   rather than attributing the hub's deterministic test result to a reviewer agent.

### The scalability problem

The contract test suite currently contains **~3,679 test functions across 248
files** (as counted in the worktree at the time this ADR was written).  Running
the full suite via `coverage run -m pytest` takes **6+ minutes** in an
OpenShell sandbox, even with a warm venv image.

This cost is paid **twice** per task under the combined Option A + Option C
regime:

- Once in the per-task executor sandbox (Option A, mandatory for every task).
- Once in the hub review sandbox (Option C, on every review tick until a
  verdict is recorded).

At fleet scale — dozens of concurrent tasks — this means dozens of concurrent
OpenShell sandboxes each running the full 6+ minute suite.  The cost compounds
because:

- Option A must wait for the full suite before it can push (blocking the
  executor for 6+ minutes of overhead per task regardless of how small the
  change is).
- Option C doubles that cost for every task that reaches the review stage.
- Both runs are unconditional: a task that changes a single documentation file
  or a tiny helper function runs exactly the same 4 000+ test suite as one that
  rewrites the control plane.
- The in-flight guard in Option C prevents redundant concurrent sandboxes for
  the same review, but it does not prevent the redundancy between Option A and
  Option C, nor does it scope the suite to what actually changed.

---

## Decision

**Hub verify (Option C) MUST run only the tests that are affected by the files
in the changeset, not the full suite.**

The executor's sandbox (Option A) already records `repo.files_changed` in the
evidence manifest — the exact set of files the agent modified.  The hub verify
step reads that list from the executor evidence (`services.py:13465-13467`) to
mirror it in the review verdict.  That same list MUST be used to select which
tests to run.

### Scope definition

"Affected tests" are determined by CodeGraph impact analysis
(`codegraph affected <changed-files>`) which is already integrated into the
worker's evidence workflow (`worker.py:3452`, `codegraph_audit.py`).  The
hub verify step MUST:

1. Pass the `files_changed` list from the executor evidence to
   `_hub_verify_run_contract_test`.
2. Inside the sandbox command, run `codegraph affected` against those files to
   resolve the impacted test files.
3. Invoke `pytest <affected-test-files>` (without `coverage run`, which is the
   main overhead multiplier) instead of the full
   `scripts/run-contract-tests.sh`.
4. Fall back to the full suite if CodeGraph is unavailable, returns an error,
   or returns an empty affected set (i.e., when the changeset touches
   infrastructure that everything depends on).

### What Option A (per-task sandbox) does NOT change

Option A continues to run the **full suite** before pushing.  The pre-push
gate must remain comprehensive because:

- The executor may have introduced regressions outside the directly changed
  files.
- The full suite is the contract enforcement gate; narrowing it in the
  executor's own sandbox would weaken the integrity guarantee.
- Option A runs once per task; Option C runs once per review. The primary
  scalability bottleneck is Option C (hub-side), which now proliferates as
  the default verification path.

### Rationale for "affected only" in Option C

| Factor | Full suite | Affected only |
|--------|-----------|---------------|
| Duplicate coverage | Reruns everything Option A already passed | Focuses on the review-specific delta |
| Duration | 6+ min per review | Seconds to low minutes for typical PRs |
| Sandbox concurrency | One 6+ min sandbox per active review | Many short sandboxes |
| False-negative risk | None (exhaustive) | Low: CodeGraph traces all callers; full-suite fallback applies when graph is uncertain |
| Complexity | None | Requires CodeGraph availability in the hub verify sandbox |

The executor's Option A run already constitutes a full-suite gate.  Option C's
role is independent confirmation that **the specific changes** do not break
their direct callers — a second-eyes contract-level check, not a redundant
duplicate of the full run.  Affected-only scope aligns Option C's cost with its
actual purpose.

---

## Consequences

1. `_hub_verify_run_contract_test` must accept the `files_changed` list and
   pass it through to the sandbox command as an environment variable or
   serialized argument.
2. The hub verify sandbox image (`MAC_HUB_VERIFY_IMAGE`) must carry a working
   `codegraph` binary.  The existing `MAC_SANDBOX_BASE_PATH` mechanism already
   exposes the toolchain; CodeGraph availability should be verified in the
   hub verify smoke test.
3. When `files_changed` is empty or CodeGraph returns no affected tests, the
   hub verify MUST fall back to the full suite and record `scope=full_suite`
   in the verdict's `tests` metadata so the deviation is observable.
4. The `review_verdict` manifest's `tests` entry SHOULD record
   `scope=affected_only` (or `scope=full_suite` for the fallback) so the
   fleet observability layer can measure how often the shortcut fires vs. the
   fallback.
5. Option A (per-task executor sandbox) is unchanged.  The full-suite gate
   before push remains mandatory.
6. Hub verify for `review_experiment` tasks remains skipped (existing behavior
   unchanged).
