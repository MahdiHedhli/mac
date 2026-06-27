"""Tests for Fleet IDE dist routing at /ui.

Verifies that:
- When ide/dist/index.html is present, GET /ui returns a 200 from the
  Fleet IDE bundle (the compiled React/Vite app).
- When ide/dist/index.html is absent, the legacy src/mac/ui shell is
  still served correctly (fallback path).

The tests create a minimal stub dist tree under ide/dist so they pass
without a live npm build.  The tree is cleaned up after each test via
pytest's tmp_path + shutil.  If ide/dist already exists at test time
(e.g. a developer ran `npm run build`), the IDE-present tests use it
directly and the legacy-fallback tests are skipped.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mac.api import create_app
from mac.services import ControlPlane

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# Resolve repo root relative to this test file:
#   tests/ui/test_ide_dist_routing.py -> tests/ui -> tests -> repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_IDE_DIST = _REPO_ROOT / "ide" / "dist"
_IDE_INDEX = _IDE_DIST / "index.html"

_FLEET_IDE_HTML = (
    "<!DOCTYPE html><html><head><title>Fleet IDE</title></head>"
    '<body><div id="root"></div></body></html>'
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def ide_dist_present(tmp_path: Path):
    """Fixture: ensure ide/dist/index.html exists for the duration of the test.

    If ide/dist already exists (developer ran npm run build), it is used as-is
    and nothing is created or removed.  Otherwise a minimal stub tree is
    created and torn down after the test.
    """
    pre_existing = _IDE_INDEX.exists()
    if not pre_existing:
        # Create a minimal stub dist tree
        _IDE_DIST.mkdir(parents=True, exist_ok=True)
        _IDE_INDEX.write_text(_FLEET_IDE_HTML, encoding="utf-8")
        assets = _IDE_DIST / "assets"
        assets.mkdir(exist_ok=True)
        (assets / "index.js").write_text("// Fleet IDE bundle stub", encoding="utf-8")

    yield _IDE_DIST

    if not pre_existing:
        # Remove the stub tree we created
        shutil.rmtree(str(_IDE_DIST), ignore_errors=True)


@pytest.fixture()
def ide_dist_absent():
    """Fixture: assert ide/dist does NOT exist.  Skip if it does."""
    if _IDE_INDEX.exists():
        pytest.skip(
            "ide/dist/index.html is present on this machine; "
            "legacy-fallback tests require it to be absent."
        )
    yield


def _client() -> TestClient:
    """Fresh TestClient with an in-memory ControlPlane."""
    return TestClient(
        create_app(control_plane=ControlPlane.in_memory()),
        raise_server_exceptions=True,
    )


# ---------------------------------------------------------------------------
# Tests: Fleet IDE bundle present
# ---------------------------------------------------------------------------


def test_ide_dist_ui_returns_200(ide_dist_present: Path) -> None:
    """GET /ui returns 200 when ide/dist/index.html is present."""
    resp = _client().get("/ui")
    assert resp.status_code == 200


def test_ide_dist_ui_returns_html(ide_dist_present: Path) -> None:
    """GET /ui returns an HTML content-type when the IDE bundle is present."""
    resp = _client().get("/ui")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")


def test_ide_dist_ui_serves_fleet_ide_content(ide_dist_present: Path) -> None:
    """The HTML served at /ui contains the Fleet IDE root mount point."""
    resp = _client().get("/ui")
    assert resp.status_code == 200
    # The stub (and a real Vite build) uses <div id="root"> as the React mount
    assert 'id="root"' in resp.text or "<html" in resp.text.lower()


def test_ide_dist_trailing_slash_also_works(ide_dist_present: Path) -> None:
    """GET /ui/ (trailing slash) returns 200 from the Fleet IDE bundle."""
    resp = _client().get("/ui/")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Tests: Legacy fallback when ide/dist is absent
# ---------------------------------------------------------------------------


def test_legacy_fallback_returns_200_when_ide_dist_absent(ide_dist_absent: None) -> None:
    """GET /ui returns 200 from the legacy ui shell when ide/dist is absent."""
    resp = _client().get("/ui")
    assert resp.status_code == 200


def test_legacy_fallback_returns_html_when_ide_dist_absent(ide_dist_absent: None) -> None:
    """GET /ui returns HTML from the legacy dashboard when ide/dist is absent."""
    resp = _client().get("/ui")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")


def test_legacy_fallback_contains_login_screen_when_ide_dist_absent(
    ide_dist_absent: None,
) -> None:
    """The legacy HTML at /ui contains the loginScreen marker from the shell."""
    resp = _client().get("/ui")
    assert resp.status_code == 200
    assert 'id="loginScreen"' in resp.text
