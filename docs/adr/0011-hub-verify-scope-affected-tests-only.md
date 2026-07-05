# ADR 0011 — Hub-Verify Scope: Run Only Affected Tests

**Status:** Accepted
**Date:** 2026-07-05

---

## Context

### How Option A works (sandbox pre-push gate)

Every task executor (worker) runs inside an OpenShell sandbox. Before the
worker can push a branch and emit evidence, `worker.py`
`_run_repository_contract_test` checks for a pre-written result file at
`<task_dir>/mac-sandbox-verification.json`. That file is produced by the
sandbox host: it executes the full repository contract test command
(e.g. `scripts/run-contract-tests.sh`) inside the sandbox and serialises the
returncode, stdout, and stderr. The worker reads it via
`_sandbox_repository_verification_item` and uses it as the test evidence item.
If the result is absent or non-zero, `_repository_finalizer_prepush_problems`
blocks the push. The signed worker evidence therefore always carries a complete
test run for the changeset — Option A guarantees no un-tested branch reaches
GitHub.

### How Option C works (hub-side branch verification during review)

When `MAC_REVIEW_HUB_VERIFY=1` is set, the hub control-plane skips the
reviewer-agent nudge path and instead calls
`ControlPlane._run_hub_review_verification` during the review-sweep tick in
`services.py`. That method:

1. Extracts the canonical remote URL, pushed branch name, and head SHA from
   the executor evidence (`_hub_verify_repo_info`).
2. Performs a shallow single-branch clone of that branch from GitHub into a
   temporary directory (`_hub_verify_run_contract_test`).
3. Packages the clone as a tar archive and uploads it into a fresh OpenShell
   sandbox (`openshell sandbox create --upload`).
4. Executes the full contract test command (`scripts/run-contract-tests.sh` or
   the task-declared override) inside the sandbox.
5. Records the returncode as `approved` or `rejected`, signs a
   `review_verdict` manifest on behalf of the hub-reviewer agent, and writes
   it as evidence — collapsing the fragile N-node reviewer-agent infrastructure
   to one controlled, deterministic environment.

Both paths run `scripts/run-contract-tests.sh` unconditionally, which in turn
runs the entire pytest suite.

### The scalability problem

As of mid-2026 the `mac` repository collects 4,150+ tests (growing; already
at 4,669 by the time of this ADR). A full run takes 6+ minutes in the
per-task sandbox. Option A therefore adds 6+ minutes to **every single task**
before a branch is pushed. Option C adds another full run on top of that for
every review. With a fleet of many concurrent tasks the test wall becomes the
primary throughput bottleneck: the sandbox queue backs up, lease timers expire,
and the hub-sweep re-launches duplicate verifications (the inflight guard in
`_run_hub_review_verification` is the last line of defence against runaway
verify spawns, but it only helps if the process finishes within the review-
sweep interval).

---

## Decision

**Hub-verify (Option C) must run only the tests that are affected by the
files changed in the submitted branch, not the full suite.**

The executor sandbox (Option A) already runs the full suite as a pre-push
quality gate and records the result as signed evidence. Option C is a
*second-eyes verification* step whose purpose is to confirm that the pushed
commit is not broken — not to repeat a full regression suite that was just
executed. Running 4,150+ tests again in Option C adds no correctness
information and multiplies fleet wall time for each reviewed task.

The correct scope for Option C is:

1. Use `codegraph affected <files_changed>` to identify test files that
   exercise the changed modules.
2. Pass only those test file paths to pytest (e.g. `pytest <affected_files>`).
3. If `codegraph affected` returns empty (non-code or documentation change),
   skip the test run and record `status=skipped, reason=non_code_change`.
4. If `codegraph` is unavailable, fall back to running the full suite to
   preserve correctness (conservative degraded mode).

The `files_changed` set is already present in the executor evidence under
`verification.repo.files_changed` and is mirrored into the hub-verify verdict
manifest (`_run_hub_review_verification_locked`, line that copies
`files_changed` from the executor evidence). It is therefore available to the
hub at verify time without any additional API call.

This decision does **not** change Option A: the pre-push sandbox continues to
run the full contract test suite. The change applies only to the hub-verify
(Option C) path in `services.py::_run_hub_review_verification_locked`.

---

## Consequences

**Positive:**

- Hub-verify wall time drops from 6+ minutes to a few seconds for typical
  code tasks (only the tests directly exercising changed modules run).
- Sandbox queue pressure is dramatically reduced.
- Lease-expiry races caused by long hub-verify runs become rare.
- The inflight guard (`_hub_verify_inflight`) is less load-bearing.

**Negative / risks:**

- Affected-test scope depends on CodeGraph accuracy. A misconfigured or stale
  CodeGraph index could miss a broken dependency and allow a defect through.
  Mitigation: fall back to the full suite when CodeGraph is unavailable or
  returns empty on a code change.
- Documentation-only tasks that genuinely affect no test files will produce
  `status=skipped` verdicts. The workflow must treat `skipped` as `approved`
  for coverage purposes, which the hub already does for non-code evidence
  types.
- The first implementation iteration may require a tuning pass to confirm the
  CodeGraph affected-test selection does not miss cross-module regressions.
  Monitoring: track verdict accuracy (hub verdict vs. eventual CI outcome)
  as a fleet-learning signal.

**No code changes in this commit.** The decision is recorded here as a
durable design artefact. Implementation will follow in a separate task once
the design is accepted.
