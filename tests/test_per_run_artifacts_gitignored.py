"""Guard that per-run executor/worker/review artifacts stay out of git.

Every task run writes operational state into its own task workspace:
``mac-evidence.json`` plus a family of sibling executor/worker/review/
finalizer artifacts (see ``src/mac/worker.py``, ``executor_finalizer.py``,
``executor_prompt.py``, and ``executor_sandbox.py``). The hub ingests these
from the workspace, never from git. Committing any of them makes every task
branch modify the same repo-root file, so publication merges conflict on it
and fail the merge gate.

This test codifies the tracked-file audit: none of the per-run artifact names
may be tracked in git, and each must be covered by a root-anchored
``.gitignore`` entry so a stray write at the repo root can't re-track it.
The lone legitimate exception is the product template ``src/mac/
executor-policy.txt`` (read by ``executor_sandbox.py`` and rendered per-run as
``.mac-executor-policy.txt``); it is deliberately tracked and must stay so.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Root-anchored per-run artifact basenames. These are written into a task
# workspace at runtime and must never be checked in at the repo root.
PER_RUN_ARTIFACTS = (
    "mac-evidence.json",
    "review-independent-findings.json",
    "review-independent-findings.previous.json",
    "review-independent-draft-evidence.json",
    "review-protocol.json",
    "review-result.json",
    "executor-evidence.json",
    "executor-evidence-preserved.json",
    "executor-task.json",
    "executor-policy.txt",
    "finalizer-progress.json",
    "harness-recovery-log.json",
    "mac-sandbox-verification.json",
    "openshell-salvage.json",
    "preserved-executor-worktree.json",
    "worker-result.json",
    "environment-contract.json",
    "environment-delta.json",
    ".mac-executor-policy.txt",
    ".mac-agentbus-control.json",
    ".mac-withheld-executor-evidence.json",
    "audit-findings.txt",
)

# Deliberately tracked product content whose basename collides with a per-run
# artifact name. The per-run copy lives at the repo root (or a task workspace);
# these product files live under a package path and must stay tracked.
TRACKED_PRODUCT_EXCEPTIONS = frozenset({"src/mac/executor-policy.txt"})


def _git_ls_files(*paths: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--", *paths],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in out.stdout.splitlines() if line.strip()]


def test_per_run_artifacts_are_not_tracked_at_repo_root():
    """No per-run artifact is tracked at the repo root."""
    tracked_root = {
        name for name in PER_RUN_ARTIFACTS if _git_ls_files(name)
    }
    assert not tracked_root, (
        "per-run operational artifacts are tracked at the repo root: %s — "
        "these are per-run task-workspace state (hub ingests them from the "
        "workspace, never from git) and must be gitignored, not committed"
        % sorted(tracked_root)
    )


def test_tracked_artifact_named_files_are_only_the_known_product_template():
    """The only tracked file sharing a per-run artifact basename is the
    intentional product template ``src/mac/executor-policy.txt``."""
    basenames = {name.lstrip("/.") or name for name in PER_RUN_ARTIFACTS}
    all_tracked = _git_ls_files()
    offenders = {
        path
        for path in all_tracked
        if Path(path).name in basenames
        and path not in TRACKED_PRODUCT_EXCEPTIONS
    }
    assert not offenders, (
        "files sharing a per-run artifact basename are tracked: %s — only %s "
        "may be tracked (it is the product policy template, not per-run state)"
        % (sorted(offenders), sorted(TRACKED_PRODUCT_EXCEPTIONS))
    )


def test_per_run_artifacts_are_covered_by_gitignore():
    """git check-ignore reports each per-run artifact (at the repo root) as
    ignored, so a stray root write can't silently re-track it."""
    not_ignored = []
    for name in PER_RUN_ARTIFACTS:
        result = subprocess.run(
            ["git", "check-ignore", "-q", name],
            cwd=ROOT,
            check=False,
        )
        if result.returncode != 0:
            not_ignored.append(name)
    assert not not_ignored, (
        "per-run artifacts are NOT covered by .gitignore at the repo root: %s "
        "— add a root-anchored pattern so per-run state can't be committed"
        % sorted(not_ignored)
    )


def test_product_policy_template_stays_tracked():
    """The product policy template must remain tracked (regression guard so
    an over-broad ignore rule can't drop real product content)."""
    for path in TRACKED_PRODUCT_EXCEPTIONS:
        assert _git_ls_files(path) == [path], (
            "expected product file %s to be tracked; audit must not remove "
            "legitimate product content while ignoring per-run artifacts" % path
        )
