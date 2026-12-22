"""PreToolUse: a question of a loop-driven turn becomes an internal row; an attended one renders in the client."""

from hooks.scripts.attended_question_card import link_attended_question
from hooks.scripts.deferred_question_record import capture_and_defer_question
from hooks.scripts.owner_prompts import owner_opened_turn
from hooks.scripts.owner_question_gate import attended_turn
from hooks.scripts.pretooluse_deny import emit_pretooluse_deny


def handle_mirror_question_to_slack(data: dict) -> bool:
    """Record a loop-driven ``AskUserQuestion`` as an internal row and deny it; let an attended one render.

    Runs LAST in the PreToolUse chain. Two arms — live user turn / attended non-owner turn / a turn the
    owner opened (their words or an in-client answer are the newest prompt, however long ago): nothing
    leaves the box, the question renders in-client and any older pending row for this
    (session, run) is superseded so the owner is not nagged for a decision they just made; loop-driven /
    autonomous turn: capture a generation-stamped ``DeferredQuestion``, deduped against a harness
    retry of the SAME denied call, kick its delivery, then deny so the agent
    decides it and proceeds — the row is internal, never DM'd.

    A question is never asked twice: an attended session's question
    exists only in the terminal the owner is already looking at.
    """
    if data.get("tool_name") != "AskUserQuestion":
        return False
    if attended_turn(data) or owner_opened_turn(str(data.get("transcript_path", ""))):
        reason = link_attended_question(data)
        return bool(reason) and emit_pretooluse_deny(reason, gate_id="deferred_question")
    queue_id = capture_and_defer_question(data, dedupe=True)
    if queue_id is None:
        # Teatree unavailable, or nothing to record — fail open so the in-client modal renders.
        return False
    from teatree.core.modelkit.owner_decision import OWNER_QUESTION_ROUTE

    reason = (
        f"Your question was recorded as internal DeferredQuestion #{queue_id}; it is NOT sent to the user. "
        f"A loop-driven AskUserQuestion cannot block here: decide it yourself and proceed. {OWNER_QUESTION_ROUTE}"
    )
    return emit_pretooluse_deny(reason, gate_id="deferred_question")
