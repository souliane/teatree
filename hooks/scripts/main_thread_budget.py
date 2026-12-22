"""PreToolUse and Stop: the soft yield nudge keeps the main thread of a session responsive.

Once a turn crosses a call-count, wall-clock or heavy-command threshold, one ``additionalContext`` line steers the main
agent to wrap up and yield. It never denies. It governs the main agent of a person's session only: a sub-agent's turn
is its whole job, and a run the factory dispatched has nobody to yield to, so its first ended turn is its result.
Pure-orchestration calls (talking to the user, dispatching, status posts) are free. The thresholds are constants, the
nudge re-arms when the turn ends or the owner prompts again, and every error fails open.
"""

import sys

from hooks.scripts.additional_context import emit_additional_context
from hooks.scripts.heavy_main_agent_bash import is_heavy_main_agent_bash, is_orchestration_action
from hooks.scripts.orchestration_boundary_signals import call_is_from_subagent
from hooks.scripts.owner_prompts import owner_prompted_since
from hooks.scripts.state_files import ensure_state_dir, state_file
from hooks.scripts.turn_clock import turn_elapsed_seconds

sys.modules.setdefault("main_thread_budget", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.main_thread_budget", sys.modules[__name__])

_TURN_TOOL_COUNT_SUFFIX = "turn-tool-count"
_TURN_NUDGED_SUFFIX = "turn-budget-nudged"
_TURN_START_SUFFIX = "turn-start-monotonic"
_TURN_CURSOR_SUFFIX = "turn-transcript-cursor"
ORCHESTRATOR_TURN_BUDGET = 25
ORCHESTRATOR_TURN_WALL_CLOCK_SECONDS = 180


def _rearm_on_a_new_prompt(data: dict, session_id: str) -> None:
    if owner_prompted_since(state_file(session_id, _TURN_CURSOR_SUFFIX), str(data.get("transcript_path", ""))):
        handle_reset_turn_tool_budget(data)


def handle_reset_turn_tool_budget(data: dict) -> None:
    """Stop: re-arm the nudge for the next turn. Advisory only."""
    if not isinstance(data, dict):
        return
    session_id = data.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        return
    for suffix in (_TURN_TOOL_COUNT_SUFFIX, _TURN_NUDGED_SUFFIX, _TURN_START_SUFFIX):
        try:
            state_file(session_id, suffix).unlink(missing_ok=True)
        except OSError:
            continue


_TURN_BUDGET_NUDGE_COUNT = (
    "[orchestrator-responsiveness] This turn has now made {count} tool calls (soft budget {budget})."
)
_TURN_BUDGET_NUDGE_WALL_CLOCK = (
    "[orchestrator-responsiveness] This turn has now run {elapsed}s of wall-clock (soft threshold {threshold}s)."
)
_TURN_BUDGET_NUDGE_HEAVY_COMMAND = "[orchestrator-responsiveness] This command looks long-running."
_TURN_BUDGET_NUDGE_TAIL = (
    " To keep the session responsive, wrap up the current step and YIELD to the "
    "user: dispatch any remaining heavy work to a background sub-agent (`Agent` "
    "with `run_in_background: true`), then end the turn so a new user message can "
    "be read. Orchestrate — don't keep grinding inline."
)


def _bump_turn_tool_count(session_id: str) -> int:
    """Increment and persist the per-turn tool-call counter; return the new count.

    Returns ``0`` (a no-op sentinel below the budget) if the state file can't be
    written — the nudge must never crash the hook.
    """
    count_file = state_file(session_id, _TURN_TOOL_COUNT_SUFFIX)
    try:
        count = int(count_file.read_text(encoding="utf-8").strip()) if count_file.is_file() else 0
    except (OSError, ValueError):
        count = 0
    count += 1
    try:
        count_file.write_text(str(count), encoding="utf-8")
    except OSError:
        return 0
    return count


def _emit_turn_budget_nudge_once(session_id: str, message: str) -> None:
    """Print the yield-to-user nudge at most once per turn (idempotent marker)."""
    nudged_marker = state_file(session_id, _TURN_NUDGED_SUFFIX)
    if nudged_marker.exists():
        return
    try:
        nudged_marker.write_text("1", encoding="utf-8")
    except OSError:
        return
    emit_additional_context("PreToolUse", message + _TURN_BUDGET_NUDGE_TAIL)


def handle_orchestrator_turn_budget_nudge(data: dict) -> None:
    """PreToolUse: once per turn, nudge the main agent to yield to the user.

    COUNT — non-orchestration main-agent tool calls per turn (a fresh process each call, so the count persists in a
    per-session state file); the nudge fires once it crosses the turn budget. WALL-CLOCK — seconds
    since the turn started; it fires once they cross the wall-clock threshold, however few
    calls the turn made. A heavy foreground ``Bash`` command is the third trigger.

    Any trigger nudges at most once per turn (one idempotent marker). Sub-agents are exempt; pure orchestration calls
    are free. Advisory only — never a deny, so it cannot lock the orchestrator out.
    """
    from hooks.scripts.owner_question_gate import _dispatched_agent

    if not isinstance(data, dict):
        return
    if call_is_from_subagent(data) or is_orchestration_action(data) or _dispatched_agent():
        return
    session_id = data.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        return
    ensure_state_dir()
    _rearm_on_a_new_prompt(data, session_id)
    elapsed = turn_elapsed_seconds(state_file(session_id, _TURN_START_SUFFIX))
    count = _bump_turn_tool_count(session_id)
    if count >= ORCHESTRATOR_TURN_BUDGET:
        _emit_turn_budget_nudge_once(
            session_id, _TURN_BUDGET_NUDGE_COUNT.format(count=count, budget=ORCHESTRATOR_TURN_BUDGET)
        )
        return
    if elapsed >= ORCHESTRATOR_TURN_WALL_CLOCK_SECONDS:
        _emit_turn_budget_nudge_once(
            session_id,
            _TURN_BUDGET_NUDGE_WALL_CLOCK.format(elapsed=elapsed, threshold=ORCHESTRATOR_TURN_WALL_CLOCK_SECONDS),
        )
        return
    if data.get("tool_name") == "Bash" and is_heavy_main_agent_bash(data):
        _emit_turn_budget_nudge_once(session_id, _TURN_BUDGET_NUDGE_HEAVY_COMMAND)
