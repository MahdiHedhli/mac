"""The mac-agent-terminal-timeout skill helps fleet agents avoid terminal:timeout
tool_errors on long MAC-repo operations and diagnoses the CARGO_HOME/Rust
toolchain provisioning gap. This test mirrors tests/test_fleet_skills.py: it
asserts the SKILL.md is present, has well-formed YAML front-matter
(name/description/version/platforms), and that the CARGO_HOME pitfall diagnostic
checklist keywords are all present."""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "mac-agent-terminal-timeout" / "SKILL.md"


def _front_matter(text: str) -> dict:
    return yaml.safe_load(text.split("---\n", 2)[1])


def test_terminal_timeout_skill_present_and_well_formed():
    assert SKILL.exists(), "skills/mac-agent-terminal-timeout/SKILL.md must exist"
    text = SKILL.read_text(encoding="utf-8")
    fm = _front_matter(text)
    assert fm["name"] == "mac-agent-terminal-timeout"
    assert isinstance(fm.get("description"), str) and fm["description"].strip()
    assert "timeout" in fm["description"].lower()
    # version must be a well-formed semver-ish string
    version = str(fm["version"])
    assert version.count(".") >= 1 and all(p.isdigit() for p in version.split("."))
    # platforms must be a non-empty list including the fleet targets
    platforms = fm["platforms"]
    assert isinstance(platforms, list) and platforms
    assert {"linux", "macos"}.issubset({str(p).lower() for p in platforms})


def test_terminal_timeout_skill_covers_long_operations():
    text = SKILL.read_text(encoding="utf-8")
    # the core reliability guidance: explicit timeouts for the slow MAC operations
    assert "scripts/run-contract-tests.sh" in text
    assert "bootstrap-project.py" in text
    assert "codegraph" in text
    assert "600" in text  # recommended contract-test timeout


def test_terminal_timeout_skill_has_cargo_home_pitfall_checklist():
    text = SKILL.read_text(encoding="utf-8")
    # required CARGO_HOME / Rust toolchain diagnostic keywords
    for keyword in ("CARGO_HOME", "cargo/bin", "rustup", "rust-toolchain", "MAC_TOOLCHAIN_BIN"):
        assert keyword in text, f"SKILL.md must document the {keyword!r} pitfall keyword"
    # the pitfall must be framed as a diagnostic/checklist section
    lowered = text.lower()
    assert "pitfall" in lowered
    assert "checklist" in lowered
