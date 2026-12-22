"""Stop: a claimed closure ("merged #12") that nothing in the turn checked earns an advisory, never a refusal.

It warns only, because a gate that reads a whole turn and refuses wrongly would stop the session. The detection is the
``teatree.hooks.closure_reverify_scanner`` leaf.
"""

import json
import sys

from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.question_gates import last_assistant_turn
from hooks.scripts.turn_inspect import current_turn_tool_commands


def handle_closure_reverify_stop(data: dict) -> bool | None:
    """WARN when the final turn claims a closure with no same-turn state check.

    Soft sibling of the structured-question and bare-reference Stop gates.
    Emits a top-level ``systemMessage`` advisory and returns ``True`` to break
    the chain (preserving the single-stdout JSON shape) ONLY when a
    high-confidence closure claim re-cites an id that no same-turn state-check
    tool_use touched. Never denies: over-firing here would risk a deadlock.

    Fail-safe-to-silent: any malformed input or missing transcript returns
    ``None`` so the Stop chain is never crashed.
    """
    try:
        with teatree_src_on_path():
            return _run_closure_reverify_stop(data)
    except Exception:  # noqa: BLE001 — Stop hook must be crash-proof
        return None


def _run_closure_reverify_stop(data: dict) -> bool | None:
    from teatree.hooks import closure_reverify_scanner

    turn = last_assistant_turn(data.get("transcript_path", ""))
    if turn is None:
        return None
    tool_commands = current_turn_tool_commands(data.get("transcript_path", ""))
    unverified = closure_reverify_scanner.find_unverified_closures(turn[0], tool_commands)
    if not unverified:
        return None
    json.dump({"systemMessage": closure_reverify_scanner.format_warn_message(unverified)}, sys.stdout)
    return True
