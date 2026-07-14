"""Regression tests for the hardened repo-root ``.gitignore``.

Per-run investigation/executor artifacts are written into each task workspace
and ingested by the hub from there (never from git). Committing them makes
every task branch touch the same repo-root files, so publication merges
conflict on them and the merge gate fails. The repo-root ``.gitignore`` was
hardened to ignore each of these artifacts with root-anchored (leading ``/``)
patterns so that legitimate same-named product files nested elsewhere stay
tracked.

These tests read the *real* committed ``.gitignore`` at the repository root
(located relative to this test file) and prove, via ``git check-ignore -v``
run inside a temp git repo seeded with that exact ``.gitignore``, that:

* every documented per-run artifact path is ignored; and
* a same-named product file nested under ``src/`` or ``tests/`` is NOT ignored,
  confirming the leading-slash root-anchoring intent is preserved.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

# Repo root is two levels up from this file (tests/<this file>).
_REPO_ROOT = Path(__file__).resolve().parents[1]
_GITIGNORE = _REPO_ROOT / ".gitignore"

# Root-anchored per-run artifacts that MUST be ignored. Kept in sync with the
# documented patterns in the repo-root .gitignore.
_PER_RUN_ARTIFACTS = (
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

# Same-named product files nested under src/ or tests/ that MUST stay tracked,
# proving the leading-slash root-anchoring is preserved.
# NOTE: ``mac-evidence.json`` is intentionally NOT root-anchored in
# .gitignore (it must never be product content at any depth), so it is
# deliberately excluded from this list. Every entry below corresponds to a
# leading-slash (root-anchored) pattern, so nesting them under src/ or tests/
# must leave them tracked.
_NESTED_PRODUCT_FILES = (
    "src/mac/worker-result.json",
    "tests/fixtures/executor-evidence.json",
    "src/mac/review-result.json",
    "tests/fixtures/audit-findings.txt",
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def seeded_repo(tmp_path_factory) -> Path:
    """A temp git repo seeded with the real repo-root ``.gitignore``.

    Using an isolated repo (rather than the live worktree) keeps the check
    deterministic and independent of any uncommitted local state, while still
    exercising the exact committed ignore rules.
    """
    assert _GITIGNORE.is_file(), f"expected real .gitignore at {_GITIGNORE}"
    ignore_contents = _GITIGNORE.read_text(encoding="utf-8")

    repo = tmp_path_factory.mktemp("gitignore-regression")
    init = _git(repo, "init")
    assert init.returncode == 0, init.stderr
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")

    (repo / ".gitignore").write_text(ignore_contents, encoding="utf-8")
    return repo


def _check_ignore(repo: Path, rel_path: str) -> subprocess.CompletedProcess:
    """Run ``git check-ignore -v`` for ``rel_path`` inside ``repo``.

    ``git check-ignore`` exits 0 when the path is ignored, 1 when it is not,
    and >=128 on error. ``--no-index`` lets us query paths that do not exist.
    """
    return _git(repo, "check-ignore", "--no-index", "-v", rel_path)


def test_gitignore_exists_and_is_committed():
    """The .gitignore we read must be the real, tracked repo-root file."""
    assert _GITIGNORE.is_file()
    tracked = _git(_REPO_ROOT, "ls-files", "--error-unmatch", ".gitignore")
    assert tracked.returncode == 0, (
        "repo-root .gitignore is not tracked by git: " + tracked.stderr
    )


@pytest.mark.parametrize("artifact", _PER_RUN_ARTIFACTS)
def test_per_run_artifact_is_ignored(seeded_repo: Path, artifact: str):
    result = _check_ignore(seeded_repo, artifact)
    assert result.returncode == 0, (
        f"expected per-run artifact {artifact!r} to be ignored by the "
        f"repo-root .gitignore, but git check-ignore did not match it "
        f"(rc={result.returncode}, stdout={result.stdout!r}, "
        f"stderr={result.stderr!r})"
    )
    # -v prints the source .gitignore and line number for the matching rule.
    assert ".gitignore" in result.stdout


@pytest.mark.parametrize("nested", _NESTED_PRODUCT_FILES)
def test_nested_product_file_is_not_ignored(seeded_repo: Path, nested: str):
    result = _check_ignore(seeded_repo, nested)
    assert result.returncode == 1, (
        f"expected nested product file {nested!r} to stay tracked (NOT "
        f"ignored), proving leading-slash root-anchoring, but git "
        f"check-ignore matched it (rc={result.returncode}, "
        f"stdout={result.stdout!r}, stderr={result.stderr!r})"
    )


def test_all_documented_root_anchored_patterns_are_covered():
    """Guard: every root-anchored artifact pattern in .gitignore is asserted.

    If a new per-run artifact pattern is added to .gitignore, this test fails
    until it is also covered above, keeping the regression suite honest.
    """
    covered = set(_PER_RUN_ARTIFACTS)
    missing = []
    for raw in _GITIGNORE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Only consider root-anchored file patterns (leading slash, no dir).
        if not line.startswith("/") or line.endswith("/"):
            continue
        name = line[1:]
        if name and name not in covered:
            missing.append(name)
    assert not missing, (
        "root-anchored per-run artifact patterns present in .gitignore but "
        f"not covered by this regression test: {sorted(missing)}"
    )
