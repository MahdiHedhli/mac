---
name: mac-agent-terminal-timeout
description: >
  Use when a MAC fleet agent task is failing with terminal:timeout errors or
  rc=124 exit codes. Encodes correct approaches to avoid running out of the
  900-second agent-run budget: decompose heavy tasks, bound long shell
  commands, pre-bake slow toolchains, and use progress-preserving patterns
  so work is not silently discarded on timeout.
version: 1.0.0
author: MAC fleet dream-cycle repair (tool_error pattern terminal:timeout)
platforms: [linux, macos]
metadata:
  mac:
    pattern_kind: tool_error
    pattern_signature: terminal:timeout
    affected_area: mac.services
    confidence: high
  hermes:
    tags: [mac-fleet, terminal, timeout, task-executor, dream-cycle, decompose]
    related_skills: [setup-mac-fleet, systematic-debugging]
---

# MAC Agent Terminal Timeout — Correct Approach

## When to use this skill

Load this skill when a MAC fleet task is failing with any of these signals:

- Terminal tool returns rc=124 or output contains "timed out"
- Evidence blob contains "timed out", "rc=124", "returncode 124", or "code: 124"
- The task hits the `MAC_EXECUTOR_AGENT_TIMEOUT` wall (default 900 s)
- The dream-cycle reports `tool_error` / `terminal:timeout` (high confidence)
- `mac task show <task_id>` shows "Agent run timed out" in the diagnosis

## Root cause

MAC fleet agents run inside `task_executor.main()` with a hard agent-run
ceiling. The default is **900 seconds** (controlled by
`MAC_EXECUTOR_AGENT_TIMEOUT`). When the ceiling is hit the executor sends
SIGKILL to the agent process group (rc 124) and appends:

    [executor] agent run timed out after 900s

The agent may have done real work before the kill — the executor salvages a
pre-written `mac-evidence.json` if one exists — but any in-flight tool call
(including a `terminal` call) is silently cut mid-execution.

The `run_with_stall_watchdog` that guards the test command has additional
knobs: it kills the child if it emits no output for 300 s (stall) or exceeds
1800 s total (hard ceiling). These are separate from the agent-run budget.

## Approach A — Decompose before timing out (preferred)

If the task description covers multiple independent steps, submit child tasks
**before** starting heavy shell work. The executor prompt instructs the agent
to call `POST /tasks/{task_id}/children` and then exit. The parent blocks on
its children; each child gets its own fresh 900 s budget.

```
# Detect plan signals early
# If the task has numbered steps, bullet lists (5+), or >300-word description:
#   → do not start implementing; submit child tasks instead

POST <MAC_HUB_URL>/tasks/<task_id>/children
{
  "children": [
    {"title": "Step 1: ...", "description": "..."},
    {"title": "Step 2: ...", "description": "..."}
  ]
}

# Then write mac-evidence.json with evidence_type=operator_result
# and exit immediately.
```

Guidance:
- Keep each child task to < 1 day of work with a single clear verifier.
- The MAC_TOKEN / MAC_WORKER_TOKEN env vars carry the bearer token.
- The hub URL is in MAC_HUB_URL or MAC_URL.

## Approach B — Bound every terminal call

Do not run shell commands without an explicit, conservative timeout. Long-
running commands that produce no output for 300 s or exceed the agent budget
will be killed without notice.

### Good pattern — explicit timeout inside the command

```bash
# Cap install/build steps so a hung subprocess does not eat the whole budget
timeout 300 pip install -r requirements.txt
timeout 600 make build
timeout 120 npm install --prefer-offline
```

### Good pattern — check progress before committing to a long step

```bash
# Check whether the expensive output already exists before rebuilding
if [ ! -f .venv/bin/pytest ]; then
    timeout 600 python3 scripts/bootstrap-project.py
fi
```

### Avoid — unbounded installs or builds as a single terminal call

```bash
# BAD: no timeout; will silently die at agent budget boundary
pip install torch torchvision torchaudio   # can take 20+ minutes
npm ci                                     # can exceed budget on cold caches
```

## Approach C — Pre-bake slow toolchains into the sandbox image

For tasks that require heavy installs (CUDA, large ML wheels, etc.):

1. Add the install steps to `Dockerfile.codex-runner` or the relevant
   `deploy/` image so the toolchain is already present in the agent image.
2. Verify with `MAC_REPO_BOOTSTRAP_SETUP_RAN=1` that the bootstrap phase is
   skipped (outputs exist) rather than re-run inside the task budget.

Ref: `src/mac/task_executor.py` — `_repository_bootstrap_timeout()`,
`missing_bootstrap_outputs()`, `bootstrap_creates`.

## Approach D — Raise MAC_EXECUTOR_AGENT_TIMEOUT for known-heavy work

When a task legitimately needs more than 900 s (e.g. a full test suite that
cannot be pre-baked), raise the ceiling via the deploy environment:

```bash
# In ~/.mac/.env or the fleet env file
MAC_EXECUTOR_AGENT_TIMEOUT=3600   # 1 hour; 0 = disabled (not recommended)
```

Only raise for task types where you have measured evidence of the genuine
duration. Disable entirely (`=0`) only for operator-supervised interactive
sessions; autonomous loop tasks should always have a ceiling.

## Approach E — Use the stall watchdog for test commands

The `run_with_stall_watchdog` is already used for `scripts/run-contract-tests.sh`.
For custom long-running verification commands, use it directly:

```python
from mac.task_executor import run_with_stall_watchdog
result = run_with_stall_watchdog(
    ["bash", "-lc", "your_command"],
    Path(worktree),
    stall_timeout=300.0,   # kill if no output for 5 min
    hard_timeout=1800.0,   # kill unconditionally after 30 min
)
if result.returncode == 124:
    # timed out — salvage any partial output, report clearly
```

## Pitfalls

- **Silent mid-call kill**: the agent's terminal tool call is interrupted
  without a Python exception. The in-flight call returns rc=124 with a
  partial stdout. Always treat rc=124 as a hard failure, not a soft one.
- **Bootstrap consuming the budget**: if `python3 scripts/bootstrap-project.py`
  runs a large `uv sync` or `pip install` without a timeout, it can
  consume the entire 900 s before the agent even starts its task work.
  Check that bootstrap outputs already exist (`ls .venv/bin/python`) before
  re-running bootstrap.
- **Stale venv on a cold worker**: agents on freshly provisioned workers may
  need a full bootstrap. Pre-bake this into the agent image instead.
- **Using `&` or `nohup` inside terminal**: background processes started
  this way are killed when the agent's SIGKILL fires. For fire-and-forget
  side effects, use `mac task create` to file a follow-up task instead.

## Verification

After applying one of the approaches above, confirm via:

```bash
# Check the mac-evidence.json status field is "complete" and not "timeout"
cat $MAC_TASK_WORKSPACE/mac-evidence.json | python3 -c "import json,sys; e=json.load(sys.stdin); print(e['status'])"

# Check that no rc=124 appears in the contract-test output
scripts/run-contract-tests.sh 2>&1 | grep -c 'rc=124\|timed out' || echo "OK — no timeouts"

# Inspect the task executor log for the timed-out marker
grep 'timed out\|rc=124' $MAC_TASK_WORKSPACE/*.log 2>/dev/null || echo "No timeout markers"
```

## Dream-cycle context

This skill was created from the Bullwinkle dream-cycle classifier output
(pattern_kind=tool_error, signature=terminal:timeout, observed=3,
confidence=high, score=0.90, affected_area=mac.services). The pattern
indicates fleet workers have repeatedly hit the 900 s agent-run ceiling while
executing terminal commands, causing task failures that the fleet then retries
without addressing the root cause.

The correct long-term fix is decomposition-first: agents should detect plan-
sized tasks early and file child tasks rather than attempting everything in a
single 900 s window.
