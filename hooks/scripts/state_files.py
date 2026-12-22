"""The per-session state files every hook process shares: where they are, how they are read, written and swept.

A handler writes small newline-delimited files under ``STATE_DIR`` (``<session>.reads``, ``<session>.skills``, …).
"""

import os
import time
from pathlib import Path


def hook_state_dir() -> Path:
    """The per-session state dir every teatree hook process shares, as the environment names it now."""
    return Path(
        os.environ.get(
            "FACTORY_CLAUDE_STATUSLINE_STATE_DIR",
            os.environ.get("T3_HOOK_STATE_DIR", "/tmp/claude-statusline"),  # noqa: S108 — fixed agent-controlled path, not user input
        )
    )


def read_lines(path: Path) -> list[str]:
    """Non-empty stripped lines of *path*, or ``[]`` when it does not exist."""
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").strip().splitlines() if line]


def append_line(path: Path, line: str) -> None:
    """Append ``line`` (plus a newline) to *path*."""
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{line}\n")


STATE_DIR = hook_state_dir()

_STATE_FILE_MAX_AGE_SECONDS = 2 * 24 * 60 * 60
#: A sweep walks the folder at most this often, however many files are written.
_SWEEP_THROTTLE_SECONDS = 60 * 60
_SWEEP_SENTINEL = ".last-sweep"

#: Suffixes a sweep never deletes by age, because their age says nothing about the session. ``.crons`` and
#: ``.teatree-active`` are written once and read for as long as the session lives; without them its statusline goes
#: blank. ``.agents`` and ``.agents-stopped`` are read as a set difference (``resume_admission.live_restored_agents``),
#: so one without the other would bring back every agent the session ever dispatched.
_SWEEP_PROTECTED_SUFFIXES = frozenset({"crons", "teatree-active", "agents", "agents-stopped"})


def state_file(session_id: str, suffix: str) -> Path:
    return STATE_DIR / f"{session_id}.{suffix}"


def ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _sweep_stale_state_files()


def _sweep_stale_state_files() -> None:
    """Remove state files older than the retention window; nothing else removes them when a session ends.

    An OS error ends the sweep quietly, so it can never break the state write it rides on.
    """
    sentinel = STATE_DIR / _SWEEP_SENTINEL
    now = time.time()
    try:
        if sentinel.is_file() and now - sentinel.stat().st_mtime < _SWEEP_THROTTLE_SECONDS:
            return
        sentinel.write_text("", encoding="utf-8")
        cutoff = now - _STATE_FILE_MAX_AGE_SECONDS
        for entry in STATE_DIR.iterdir():
            if entry.name == _SWEEP_SENTINEL or not entry.is_file():
                continue
            if entry.name.rsplit(".", 1)[-1] in _SWEEP_PROTECTED_SUFFIXES:
                continue
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
    except OSError:
        return
