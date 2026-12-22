"""An attended final reply puts no owner decision in prose; each goes through the question tool.

NEVER-LOCKOUT: the audited per-action escape and the ``stop_hook_active`` re-fire.
"""

import json
import re
import sys

from hooks.scripts.gate_escape import escape_allows
from hooks.scripts.loop_registry_liveness import session_drives_loop
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.owner_prompts import is_live_user_turn
from hooks.scripts.question_gates import (
    FENCED_CODE_RE,
    find_decision_prose,
    preceding_user_rejected_question_and_asked_clarify,
    read_transcript_entries,
)
from hooks.scripts.turn_inspect import current_turn_final_text

sys.modules.setdefault("owner_question_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.owner_question_gate", sys.modules[__name__])

_ATTENDED_CACHE: tuple[dict, bool] | None = None


def _dispatched_agent() -> bool:
    with teatree_src_on_path():
        from teatree.utils.agent_spawn_marker import is_dispatched_agent_process

        return is_dispatched_agent_process()


def _is_live_user_turn(data: dict) -> bool:
    """The owner typed or answered in this transcript moments ago; unreadable is not live."""
    return is_live_user_turn(str(data.get("transcript_path", "")))


def attended_turn(data: dict) -> bool:
    global _ATTENDED_CACHE  # noqa: PLW0603 — one hook invocation shares this read across handlers.
    if _ATTENDED_CACHE is not None and _ATTENDED_CACHE[0] is data:
        return _ATTENDED_CACHE[1]
    result = _is_live_user_turn(data) or not session_drives_loop(str(data.get("session_id", "")))
    _ATTENDED_CACHE = (data, result)
    return result


def _owner_reads_this_turn(data: dict) -> bool:
    return attended_turn(data)


_CLASSIFIER_RELAX_MARKERS = re.compile(
    # Protocol-specific vocabulary only.  Each alternative is a phrase the
    # sanctioned protocol actually produces and that does NOT appear in
    # ordinary Stop-gate prose:
    #   - "relax classifier" / "Allow it (relax classifier)": the shorthand
    #     label and verbatim option text.
    #   - "permissions.allow" ONLY when adjacent to a relax/classifier token
    #     (review NB1): a bare "permissions.allow" is unrelated allow-list
    #     prose and must still trip the question gate, so it is NOT a marker on
    #     its own — it must co-occur with "relax"/"classifier" within a short
    #     window.
    #   - "denied by the classifier/harness/auto mode": the denial-source
    #     phrasing.  A bare "was denied" is deliberately NOT a marker
    #     (review Finding 6) — "access was denied" / "the MR was denied" are
    #     ordinary prose and must still trip the gate.
    r"relax classifier"
    r"|Allow it \(relax classifier\)"
    r"|(?:relax|classifier)[^.]{0,80}?permissions\.allow"
    r"|permissions\.allow[^.]{0,80}?(?:relax|classifier)"
    r"|denied by (?:the )?(?:classifier|harness|auto[- ]?mode)",
    re.IGNORECASE,
)


def _is_classifier_relax_explanation(text: str) -> bool:
    """True when ``text`` looks like a Step-2 classifier-denial explanation.

    The sanctioned Classifier Denial Protocol (skills/rules/SKILL.md §
    "Classifier Denial Protocol") requires the agent at Step 2 to explain the
    denial in prose BEFORE calling AskUserQuestion at Step 3.  That prose
    contains classifier-specific markers that do not appear in ordinary
    decision questions, so we can distinguish them from questions that must
    still go through AskUserQuestion.

    Markers (any one is sufficient): "relax classifier" (the shorthand
    label), "Allow it (relax classifier)" (the exact option text),
    "permissions.allow" ONLY when it co-occurs with a relax/classifier
    token within a short window (review NB1 — a bare "permissions.allow" is
    unrelated allow-list prose and must still trip the gate), or "denied by
    the classifier/harness/auto mode" (the denial-source phrasing).  A bare
    "was denied" is intentionally NOT a marker (review Finding 6) so
    unrelated denials ("access was denied") still trip the question gate.

    This exemption is INTENTIONALLY NARROW.  It must not subsume arbitrary
    prose — it only applies to the narrow vocabulary of the denial protocol.
    """
    return bool(_CLASSIFIER_RELAX_MARKERS.search(FENCED_CODE_RE.sub(" ", text)))


def sanctioned_prose(data: dict, text: str) -> bool:
    """Prose no question gate refuses: a classifier denial explained, or a re-ask the owner asked for."""
    return _is_classifier_relax_explanation(text) or preceding_user_rejected_question_and_asked_clarify(
        read_transcript_entries(str(data.get("transcript_path", "")))
    )


def handle_block_decision_prose(data: dict) -> bool | None:
    if data.get("stop_hook_active") or _dispatched_agent():
        return None
    if not _owner_reads_this_turn(data):
        return None
    final = data.get("last_assistant_message")
    text = (
        final
        if isinstance(final, str) and final.strip()
        else current_turn_final_text(str(data.get("transcript_path", "")))
    )
    decision = find_decision_prose(text)
    if decision is None:
        return None
    if sanctioned_prose(data, text) or escape_allows(data, "owner-question-decision", turn_text=text):
        return None
    reason = (
        f"TEATREE OWNER DECISION GATE: {decision[:80]!r} puts an owner decision in the final reply. "
        "Raise each decision through the question tool, one decision per call, in plain words. "
        "Then end with a reply that carries no decision list. A false positive: end the reply with "
        "[gate-escape:owner-question-decision: <reason>]."
    )
    json.dump({"decision": "block", "reason": reason}, sys.stdout)
    return True
