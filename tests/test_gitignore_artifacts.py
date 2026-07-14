from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
GITIGNORE = ROOT / ".gitignore"

# Per-run investigation/executor/worker/review artifacts that the hardened
# repo-root .gitignore must ignore. These are operational state written into
# each task workspace (ingested by the hub, never from git), so committing
# them makes every task branch modify the same repo-root files and fails the
# publication merge gate. Grounded in the patterns currently present in
# .gitignore.
ROOT_ANCHORED_ARTIFACTS = (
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

# mac-evidence.json is ignored everywhere (pattern is not root-anchored), so
# it is treated separately from the root-anchored artifacts above.
UNANCHORED_ARTIFACTS = ("mac-evidence.json",)

ALL_ARTIFACTS = ROOT_ANCHORED_ARTIFACTS + UNANCHORED_ARTIFACTS


def _seed_repo(tmp_path: Path) -> Path:
    """Create a hermetic git repo seeded with the real repo .gitignore."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q"],
        cwd=repo,
        check=True,
    )
    (repo / ".gitignore").write_text(
        GITIGNORE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return repo


def _is_ignored(repo: Path, relpath: str) -> bool:
    """Return True when git check-ignore reports relpath as ignored."""
    result = subprocess.run(
        ["git", "check-ignore", "-q", "--", relpath],
        cwd=repo,
    )
    # git check-ignore exits 0 when the path is ignored, 1 when it is not.
    assert result.returncode in (0, 1), (
        f"unexpected git check-ignore exit {result.returncode} for {relpath}"
    )
    return result.returncode == 0


def test_gitignore_exists_and_documents_per_run_artifacts():
    text = GITIGNORE.read_text(encoding="utf-8")
    assert "per-run operational state" in text
    assert "mac-evidence.json" in text


@pytest.mark.parametrize("artifact", ALL_ARTIFACTS)
def test_repo_gitignore_ignores_artifact_at_root(artifact):
    """Every per-run artifact is ignored at the repo root by the real repo."""
    assert _is_ignored(ROOT, artifact), (
        f"{artifact} should be ignored at the repo root by .gitignore"
    )


@pytest.mark.parametrize("artifact", ALL_ARTIFACTS)
def test_seeded_repo_ignores_artifact_at_root(tmp_path, artifact):
    """Hermetic repo seeded with the repo .gitignore ignores each artifact."""
    repo = _seed_repo(tmp_path)
    assert _is_ignored(repo, artifact), (
        f"{artifact} should be ignored at the repo root by the seeded .gitignore"
    )


@pytest.mark.parametrize("artifact", ROOT_ANCHORED_ARTIFACTS)
def test_root_anchored_artifacts_are_not_masked_under_subdirs(tmp_path, artifact):
    """Root-anchored patterns must NOT mask legitimate product files that
    share a basename but live under src/ or tests/."""
    repo = _seed_repo(tmp_path)
    for subdir in ("src", "tests"):
        relpath = f"{subdir}/{artifact}"
        assert not _is_ignored(repo, relpath), (
            f"{relpath} is a legitimate product path and must NOT be ignored; "
            "the root-anchored pattern is over-broad"
        )


def test_mac_evidence_is_ignored_everywhere(tmp_path):
    """mac-evidence.json is intentionally ignored anywhere in the tree."""
    repo = _seed_repo(tmp_path)
    assert _is_ignored(repo, "mac-evidence.json")
    assert _is_ignored(repo, "src/mac-evidence.json")
    assert _is_ignored(repo, "tests/fixtures/mac-evidence.json")


def test_gitignore_not_weakened_contains_all_expected_patterns():
    """Guard that none of the expected patterns were removed from .gitignore."""
    lines = {
        line.strip()
        for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "mac-evidence.json" in lines
    for artifact in ROOT_ANCHORED_ARTIFACTS:
        assert f"/{artifact}" in lines, f"/{artifact} missing from .gitignore"
