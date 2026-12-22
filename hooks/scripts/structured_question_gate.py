"""Stop: a decision question goes through the question tool, not into prose nobody reads.

In a loop-driven turn an inline question reads like a log line, and the work waits for an answer that never comes. The
detector (``question_gates.is_user_directed_question``) wants a decision cue beside the question mark, because a missed
question costs less than a refused status report. There is no per-call escape; ``stop_hook_active`` ends the repeat.
"""

import json
import sys

from hooks.scripts.owner_question_gate import attended_turn, sanctioned_prose
from hooks.scripts.question_gates import STRUCTURED_QUESTION_BLOCK, is_user_directed_question, last_assistant_turn


def handle_enforce_structured_question(data: dict) -> bool | None:
    """Block a Stop whose final turn poses an inline user-directed question.

    Returns ``True`` (emitting a ``block`` decision) only when the last
    assistant turn contains a user-directed decision question (heuristic
    above) and no ``AskUserQuestion`` tool call occurred in that turn.
    Otherwise returns ``None`` so the session may end normally. The
    ``stop_hook_active`` re-fire flag short-circuits to avoid a hot loop.

    Exception — classifier-relax Step-2 turns: the sanctioned Classifier
    Denial Protocol requires the agent to explain the denial in prose (Step 2)
    BEFORE calling AskUserQuestion (Step 3).  That prose trips this gate
    because it contains decision cues but no tool call.  We detect it by
    ``sanctioned_prose`` and let it through, avoiding the
    infinite block → explain → block loop.

    Context-aware: an inline question is invisible in an autonomous/loop run (it
    reads as a log line, so the decision is lost), but in an attended session a
    human IS reading the prose, so the gate is pointless nagging. Two attended
    signals skip it (mirroring ``handle_mirror_question_to_slack``): a LIVE USER
    TURN — the user typed a prompt seconds ago in THIS session
    (``_is_live_user_turn``), responding in real time, even when this session is
    the SessionStart-designated tick-owner (``session_drives_loop`` true); and a
    NON-OWNER turn — a *different* live session owns the loop. It thus enforces
    only on a genuine autonomous turn: a driver verdict AND no live user turn.
    FAIL SAFE: unknown ownership or an ``_is_live_user_turn`` error keep it firing.
    """
    if data.get("stop_hook_active"):
        return None
    if attended_turn(data):
        return None
    turn = last_assistant_turn(data.get("transcript_path", ""))
    if turn is None:
        return None
    text, used_question_tool = turn
    if used_question_tool or not is_user_directed_question(text):
        return None
    if sanctioned_prose(data, text):
        return None
    json.dump({"decision": "block", "reason": STRUCTURED_QUESTION_BLOCK}, sys.stdout)
    return True
