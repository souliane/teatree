"""PostToolUse: record which repos this session has touched.

The concern is a self-contained one — classify the path a tool call named, resolve
it to a repo key, append it to the session's active-repo ledger.
"""

import os
import re
import subprocess  # noqa: S404 — stdlib subprocess for the trusted internal git call
import sys
from pathlib import Path
from typing import Final

from hooks.scripts.hook_context import FILE_PATH_TOOLS
from hooks.scripts.state_files import append_line, ensure_state_dir, read_lines, state_file

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("active_repo_tracking", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.active_repo_tracking", sys.modules[__name__])

_PATH_TOOLS: Final[frozenset[str]] = frozenset({"Grep", "Glob"})
_WORKTREE_PARTS: Final[int] = 2


def _extract_file_path(data: dict) -> str:
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})

    if tool_name in FILE_PATH_TOOLS:
        return tool_input.get("file_path", "")
    if tool_name in _PATH_TOOLS:
        return tool_input.get("path", "")
    if tool_name == "Bash":
        match = re.search(r"/(Users|home)/[^ \"]+", tool_input.get("command", ""))
        return match.group() if match else ""
    return ""


def _resolve_repo_key(file_path: str, workspace: str) -> str | None:
    if not file_path.startswith(f"{workspace}/"):
        return None

    relative = file_path[len(workspace) + 1 :]
    parts = relative.split("/")
    first = parts[0]
    main_repo_dir = Path(workspace) / first

    if (main_repo_dir / ".git").is_dir():
        return first

    if len(parts) < _WORKTREE_PARTS:
        return None
    repo_in_wt = parts[1]
    wt_dir = main_repo_dir / repo_in_wt
    if not (wt_dir / ".git").exists():
        return None
    try:
        branch = subprocess.check_output(  # noqa: S603 — trusted internal subprocess; fixed argv, no shell
            ["git", "-C", str(wt_dir), "--no-optional-locks", "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607 — trusted internal git invocation with a fixed argv
            text=True,
            timeout=3,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return None
    return f"{branch}/{repo_in_wt}" if branch else None


def handle_track_active_repo(data: dict) -> None:
    """Track which repos the agent has touched during this session."""
    session_id = data.get("session_id", "")
    if not session_id:
        return

    file_path = _extract_file_path(data)
    if not file_path:
        return

    workspace = os.environ.get("T3_WORKSPACE_DIR", str(Path.home() / "workspace"))
    repo_key = _resolve_repo_key(file_path, workspace)
    if repo_key is None:
        return

    ensure_state_dir()
    active = state_file(session_id, "active")
    if repo_key not in set(read_lines(active)):
        append_line(active, repo_key)

    # MR cache invalidation
    if data.get("tool_name") == "Bash":
        command = data.get("tool_input", {}).get("command", "")
        if "git push" in command or "glab mr" in command:
            mr_cache = state_file(session_id, "mr_refreshed")
            if mr_cache.is_file():
                mr_cache.unlink()
