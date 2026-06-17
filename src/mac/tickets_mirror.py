"""Maintain the repo-managed ``.tickets/<id>.md`` task lifecycle.

parity-tickets-autoemit-01: `bd` kept its git-distributed mirror in sync with
every change; `mac task create/close` historically only wrote `.tickets/` during
`migrate-beads`, so the git-trackable mirror drifted from the ledger. This module
renders a wedow-compatible ticket from a mac task dict — reusing the migrator's
renderer so the format never drifts — and writes it into the repo's existing
`.tickets/` directory.

Emits only when a `.tickets/` dir already exists (git repo root, else cwd); it
never creates one. Non-terminal tasks are written and staged with ``git add``.
Terminal tasks are removed and staged with ``git rm`` / ``git add -u``. Opt out
per-call (`--no-ticket`) or globally via `MAC_NO_TICKET_MIRROR`.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from mac.beads_migrator import _render_ticket


_TERMINAL_STATES = {"completed", "cancelled", "failed"}


def render_ticket(task: Dict[str, Any], *, close_reason: Optional[str] = None) -> str:
    """Render the `.tickets/<id>.md` content for a mac task dict."""
    metadata = task.get("metadata") or {}
    issue: Dict[str, Any] = {
        "id": task.get("id"),
        "status": task.get("state") or "open",
        # mac task deps are a flat id list; the renderer wants typed dep dicts.
        "dependencies": [
            {"type": "blocks", "depends_on_id": dep}
            for dep in (task.get("dependencies") or [])
        ],
        "created_at": task.get("created_at") or "",
        "issue_type": metadata.get("type") or "task",
        "priority": task.get("priority"),
        "title": task.get("title") or task.get("id"),
        "description": task.get("description") or "",
    }
    if close_reason:
        issue["close_reason"] = close_reason
    return _render_ticket(issue, str(task.get("id")))


def _git_root() -> Optional[Path]:
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip())
    return None


def tickets_dir() -> Optional[Path]:
    """The `.tickets/` directory to mirror into — the git repo root's, else the
    cwd's. Returns None when no `.tickets/` exists (we never create one)."""
    candidates = []
    root = _git_root()
    if root is not None:
        candidates.append(root / ".tickets")
    try:
        candidates.append(Path(os.getcwd()) / ".tickets")
    except OSError:
        pass
    for directory in candidates:
        if directory.is_dir():
            return directory
    return None


def _git_context(path: Path) -> Optional[Tuple[Path, str]]:
    root = _git_root()
    if root is None:
        return None
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None
    return root, rel


def _git_stage(path: Path) -> None:
    ctx = _git_context(path)
    if ctx is None:
        return
    root, rel = ctx
    subprocess.run(
        ["git", "-C", str(root), "add", "--", rel],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )


def _git_stage_removal(path: Path) -> bool:
    ctx = _git_context(path)
    if ctx is None:
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
    root, rel = ctx
    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    if tracked.returncode == 0:
        command = ["rm", "-f"] if path.exists() else ["add", "-u"]
        subprocess.run(
            ["git", "-C", str(root), *command, "--", rel],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return True

    if not path.exists():
        return False
    path.unlink()
    subprocess.run(
        ["git", "-C", str(root), "add", "-u", "--", rel],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    return True


def emit(task: Dict[str, Any], *, close_reason: Optional[str] = None) -> Optional[Path]:
    """Write/stage or remove/stage `.tickets/<id>.md` for a mac task.

    Returns None when disabled via ``MAC_NO_TICKET_MIRROR``, when there is no
    `.tickets/` directory, or when the non-terminal file content is already up
    to date after ensuring it is staged.
    """
    if os.environ.get("MAC_NO_TICKET_MIRROR"):
        return None
    task_id = task.get("id")
    if not task_id:
        return None
    directory = tickets_dir()
    if directory is None:
        return None
    path = directory / ("%s.md" % task_id)
    state = str(task.get("state") or "").strip().lower()
    if state in _TERMINAL_STATES:
        return path if _git_stage_removal(path) else None
    content = render_ticket(task, close_reason=close_reason)
    if path.exists() and path.read_text(encoding="utf-8") == content:
        _git_stage(path)
        return None
    path.write_text(content, encoding="utf-8")
    _git_stage(path)
    return path
