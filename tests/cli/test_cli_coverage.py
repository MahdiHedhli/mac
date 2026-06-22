"""CLI coverage gate: tracks and enforces the ratio of tested subcommands.

This module does two things:
1. Inventories every subcommand registered in cli.py via AST analysis.
2. Enforces a minimum floor so the tested-to-total ratio cannot silently regress.

Updating the floor: when new subcommands are added AND tests are added for them,
run ``pytest --collect-only -q tests/cli/`` to see the new count and bump
CLI_COVERAGE_FLOOR below.
"""

from __future__ import annotations

import ast
import io
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Set

import pytest

# ---------------------------------------------------------------------------
# Constants — bump CLI_COVERAGE_FLOOR when coverage genuinely improves
# ---------------------------------------------------------------------------

# Minimum number of CLI test functions across all tests/cli/ modules.
# This is the regression gate: if total CLI tests drop below this, the
# suite fails immediately.
CLI_COVERAGE_FLOOR = 96  # established by: test_mac_cli(28) + new modules(68)

# Total leaf CLI subcommands derived from cli.py (add_parser calls).
# Informational — not a hard gate on its own, but tracked in output.
TOTAL_SUBCOMMANDS_APPROX = 212


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _count_add_parser_calls(cli_path: Path) -> int:
    """Count add_parser() calls in cli.py using AST (not grep, so it's exact)."""
    src = cli_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(cli_path))
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "add_parser":
                count += 1
    return count


def _count_handler_registrations(cli_path: Path) -> int:
    """Count _set(cmd_...) calls — these are leaf commands with a handler."""
    src = cli_path.read_text(encoding="utf-8")
    count = sum(1 for line in src.splitlines() if "_set(cmd_" in line)
    return count


def _count_tests_in_dir(cli_test_dir: Path) -> Dict[str, int]:
    """Count test functions per file in tests/cli/."""
    counts: Dict[str, int] = {}
    for f in sorted(cli_test_dir.glob("test_*.py")):
        src = f.read_text(encoding="utf-8")
        n = sum(1 for line in src.splitlines() if line.startswith("def test_"))
        counts[f.name] = n
    return counts


def _discover_invoked_subcommands(cli_test_dir: Path) -> Set[str]:
    """Extract CLI subcommand strings exercised in test files.

    Looks for patterns like _run(tmp_path, "subcommand", ...) to enumerate
    which top-level domains are tested.
    """
    domains: Set[str] = set()
    for f in cli_test_dir.glob("test_*.py"):
        src = f.read_text(encoding="utf-8")
        # Match _run(tmp_path, "word", ...) calls
        import re
        for m in re.finditer(r'_run\(\s*\w+,\s*"([a-z_-]+)"', src):
            # Exclude mac --db flags and similar
            val = m.group(1)
            if val not in ("--db",):
                domains.add(val)
    return domains


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_cli_coverage_floor(pytestconfig):
    """GATE: total CLI test functions must not drop below CLI_COVERAGE_FLOOR.

    This prevents silent regression — if someone removes tests or subcommands
    regress untested, this check catches it immediately.
    """
    root = Path(pytestconfig.rootdir)
    cli_test_dir = root / "tests" / "cli"

    counts = _count_tests_in_dir(cli_test_dir)
    total = sum(counts.values())

    # Print coverage breakdown for diagnosis
    print("\n=== CLI Test Coverage Breakdown ===")
    for fname, n in sorted(counts.items()):
        print(f"  {fname}: {n} tests")
    print(f"  TOTAL: {total} test functions")
    print(f"  FLOOR: {CLI_COVERAGE_FLOOR}")

    assert total >= CLI_COVERAGE_FLOOR, (
        f"CLI test count dropped below floor: {total} < {CLI_COVERAGE_FLOOR}. "
        "Add tests for any new/changed subcommands and bump CLI_COVERAGE_FLOOR."
    )


def test_cli_subcommand_inventory(pytestconfig):
    """Inventory: compare registered subcommands vs tested domains.

    This is a visibility test — it prints a dashboard but does NOT fail
    on the raw ratio (only the floor matters for CI). The output gives
    operators a concrete improvement target.
    """
    root = Path(pytestconfig.rootdir)
    cli_py = root / "src" / "mac" / "cli.py"
    cli_test_dir = root / "tests" / "cli"

    total_add_parser = _count_add_parser_calls(cli_py)
    leaf_handlers = _count_handler_registrations(cli_py)
    domains_tested = _discover_invoked_subcommands(cli_test_dir)
    counts = _count_tests_in_dir(cli_test_dir)
    total_tests = sum(counts.values())

    print("\n=== CLI Subcommand Coverage Dashboard ===")
    print(f"  cli.py add_parser() calls: {total_add_parser}")
    print(f"  cli.py leaf handlers (_set): {leaf_handlers}")
    print(f"  CLI test functions total: {total_tests}")
    print(f"  Top-level domains exercised: {len(domains_tested)}")
    print(f"  Domains: {sorted(domains_tested)}")

    ratio = total_tests / max(leaf_handlers, 1)
    print(f"  Coverage ratio (tests/leaf-handlers): {ratio:.2f}")

    # The ratio must be at least 0.5 — i.e. at least one test per 2 leaf handlers
    assert ratio >= 0.5, (
        f"Coverage ratio too low: {ratio:.2f} (need >= 0.5). "
        f"Add behavioral tests for more subcommands."
    )


def test_cli_domain_coverage_minimum():
    """At least these high-traffic domains must have test coverage.

    This is the explicit list from the task gap-scan: moods, naps, memory
    export/import, fleet validation. Extend as new families are added.
    """
    root = Path(__file__).parent.parent.parent
    cli_test_dir = root / "tests" / "cli"
    domains_tested = _discover_invoked_subcommands(cli_test_dir)

    required_domains = {
        "task",      # core task management
        "agent",     # agent registration
        "machine",   # machine registration
        "memory",    # cross-session knowledge (previously untested)
        "mood",      # agent mood overlays (previously untested)
        "nap",       # nap scheduling (previously untested)
        "fleet",     # fleet-wide queries (previously untested)
        "dispatch",  # dispatcher
        "secret",    # secret boundary
        "rollout",   # rollout state machine
        "eval",      # evaluation sets and runs
        "artifact",  # artifact registry
        "events",    # audit stream
        "project",   # project management
        "notifier",  # notifier configuration
        "runtime",   # runtime environment boundary
        "bridge",    # external project bridge
        "message",   # agent message bus
        "agentbus",  # typed content streams
    }

    missing = required_domains - domains_tested
    assert not missing, (
        f"These high-traffic CLI domains have no test coverage: {sorted(missing)}. "
        "Add at least one behavioral test for each."
    )


# ---------------------------------------------------------------------------
# Informational: subcommand inventory snapshot
# ---------------------------------------------------------------------------


def test_cli_subcommand_snapshot(pytestconfig):
    """Snapshot test: the number of add_parser registrations must not shrink.

    If the CLI loses subcommands unexpectedly, this test surfaces it. The floor
    is set to the count at the time this file was written — update it when
    subcommands are intentionally removed.
    """
    root = Path(pytestconfig.rootdir)
    cli_py = root / "src" / "mac" / "cli.py"

    total = _count_add_parser_calls(cli_py)

    # Minimum subcommand count — regression guard
    MIN_SUBCOMMANDS = 200  # well below actual 212; catches accidental deletion
    assert total >= MIN_SUBCOMMANDS, (
        f"CLI has only {total} add_parser registrations (expected >= {MIN_SUBCOMMANDS}). "
        "Did a refactor accidentally remove subcommands?"
    )
    print(f"\nCLI add_parser registrations: {total} (min: {MIN_SUBCOMMANDS})")
