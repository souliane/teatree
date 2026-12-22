"""Stop: an edit of personal agent config asks whether teatree should ship it for everybody.

The paths decide, conservatively. Promote (``P``) is agent config an installation could wire itself, keep (``K``) a
personal preference, and any other path says nothing. A reference to an issue in the turn's text settles it.
"""

import json
import re
import sys

from hooks.scripts.turn_inspect import current_turn_assistant_text, current_turn_edits

_TEATREE_ISSUE_REF = re.compile(
    r"#(\d{2,})\b",
    flags=re.IGNORECASE,
)
_PROMOTE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Agent-harness config files that ship behaviour.
    re.compile(r"/\.(claude|cursor|copilot)/settings(\.local)?\.json$"),
    re.compile(r"/\.(claude|cursor|copilot)/hooks\.json$"),
    # Personal behavioural instructions (CLAUDE.md / AGENTS.md at the
    # harness root, not inside a project repo).
    re.compile(r"/\.(claude|cursor|copilot)/(CLAUDE|AGENTS)\.md$"),
)
_KEEP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Memory entries and todos are session state, not framework behaviour.
    re.compile(r"/\.(claude|cursor|copilot)/projects/.*/memory/"),
    re.compile(r"/\.(claude|cursor|copilot)/todos/"),
    re.compile(r"/\.(claude|cursor|copilot)/statsig/"),
    re.compile(r"/\.(claude|cursor|copilot)/.*\.log$"),
    # Shell, terminal, vcs user prefs.
    re.compile(r"/\.(zshrc|bashrc|profile|zprofile|zshenv|bash_profile)$"),
    re.compile(r"/\.(gitconfig|tmux\.conf|inputrc|vimrc)$"),
)


def classify_session_edit(file_path: str) -> str | None:
    """Classify an edited path as ``"P"`` (promote), ``"K"`` (keep), or ``None``.

    Conservative path-based heuristic — see the consideration-gate
    block above for the (P)/(K)/None contract. ``None`` is the silent
    default: the framework only nags on paths it has explicit signal
    for.
    """
    if not file_path:
        return None
    # Keep patterns win over promote when both could match the path —
    # an edit to the agent's own ``memory/MEMORY.md`` is keep, not promote.
    for pattern in _KEEP_PATTERNS:
        if pattern.search(file_path):
            return "K"
    for pattern in _PROMOTE_PATTERNS:
        if pattern.search(file_path):
            return "P"
    return None


def handle_consideration_gate(data: dict) -> bool | None:
    """Emit a CONSIDERATION GATE reminder when promotable edits land.

    The gate scans the current turn's ``Edit`` / ``Write`` /
    ``NotebookEdit`` tool uses, classifies each, and emits an
    ``additionalContext`` block when one or more land in class (P) AND
    the assistant's text in the same turn does not already reference a
    teatree issue.

    Soft block only: never emits ``decision: block``. The next turn
    sees the nag in system context and is expected to either open a
    teatree issue or justify the divergence in plain text (which the
    next gate fire will pick up as a reference).
    """
    try:
        return _consideration_gate(data)
    except Exception as exc:  # noqa: BLE001 — Stop hook must be crash-proof
        print(  # noqa: T201 — hook stderr is the module's logging channel
            f"[hook_router] consideration-gate skipped (unexpected error: {exc})",
            file=sys.stderr,
        )
        return None


def _consideration_gate(data: dict) -> bool | None:
    if data.get("stop_hook_active"):
        return None
    transcript_path = data.get("transcript_path") or ""
    if not transcript_path:
        return None
    edits = current_turn_edits(transcript_path)
    if not edits:
        return None
    # Dedupe while preserving order.
    seen: set[str] = set()
    promotable: list[str] = []
    for path in edits:
        if path in seen:
            continue
        seen.add(path)
        if classify_session_edit(path) == "P":
            promotable.append(path)
    if not promotable:
        return None
    # An issue reference in the assistant's turn text is the spec's
    # "open a teatree issue" half — gate clears.
    if _TEATREE_ISSUE_REF.search(current_turn_assistant_text(transcript_path)):
        return None
    bullets = "\n".join(f"  - {path}" for path in promotable)
    body = (
        f"CONSIDERATION GATE — {len(promotable)} edit(s) this turn landed on personal "
        "agent config that teatree should arguably ship for every install. "
        "Before declaring done, decide one of:\n"
        "  1. Promote — open an issue on this repository (link it as `#NNNN`) "
        "so this behaviour ships in the framework.\n"
        "  2. Justify keep-personal — say in plain text why this edit is genuinely "
        "user-specific (theme, voice, paths) and not a missing framework feature.\n"
        "Promotable paths:\n" + bullets
    )
    # Stop schema rejects ``hookSpecificOutput.additionalContext`` —
    # ``additionalContext`` is reserved for ``UserPromptSubmit`` /
    # ``PostToolUse`` / ``PostToolBatch``. Soft-block via top-level
    # ``systemMessage`` (schema-valid; non-decision; visible to the agent).
    json.dump({"systemMessage": body}, sys.stdout)
    # Return True to break the Stop chain so no later handler writes a second JSON object.
    return True
