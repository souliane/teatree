"""An attended ``AskUserQuestion`` has a durable row, and its in-client answer settles that row.

An existing card is reused only when its exact nonempty session, run and harness ``tool_use_id`` identify one row.
Equal question text does not prove that identity. An unlinked call gets its own internal row (never delivered, so no
drain reposts it). A prelinked card already answered in Slack denies that same call with the answer. On the answer,
the identified row is answered locally; a prior Slack answer remains authoritative on the card and is reported to
the session. A hook cannot dismiss a question already on the owner's screen.

Crash-proof and best-effort, like every hook: an unavailable teatree, an unmatched id or an answered row do nothing.
"""

import contextlib
import sys

from hooks.scripts.additional_context import emit_additional_context
from hooks.scripts.deferred_question_record import capture_and_defer_question, harness_run_id
from hooks.scripts.django_bootstrap import bootstrap_teatree_django
from hooks.scripts.question_gates import _first_question

sys.modules.setdefault("attended_question_card", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.attended_question_card", sys.modules[__name__])

UNFAMILIAR_ANSWER = "answered in session"
_ANSWER_KEYS = ("answer", "choice", "label", "response", "text")


def _answered_in_slack_reason(answer: str) -> str:
    return (
        f"The owner already answered this question on Slack: {answer!r}. Proceed with that answer; asking it again "
        "repeats a decision they made."
    )


def _scope(data: dict) -> dict[str, str] | None:
    session = str(data.get("session_id", "")).strip()
    run = harness_run_id(data)
    return {"session_id": session, "run_id": run} if session and run else None


def _linked_reason(data: dict, tool_use_id: str) -> str | None:
    from django.db import transaction

    from teatree.core.models.deferred_question import DeferredQuestion

    scope = _scope(data)
    if scope is None:
        return ""
    with transaction.atomic():
        rows = DeferredQuestion.objects.select_for_update().filter(**scope)
        linked = list(rows.filter(tool_use_id=tool_use_id)[:2])
        if linked:
            return (
                _answered_in_slack_reason(linked[0].answer_text)
                if len(linked) == 1 and linked[0].answered_on_owner_channel
                else ""
            )
        return None


def link_attended_question(data: dict) -> str:
    """Find the proven call identity, or capture an internal row; deny only that call already answered in Slack."""
    tool_use_id = str(data.get("tool_use_id", "")).strip()
    question = str(_first_question(data).get("question", "")).strip()
    if not (tool_use_id and question and _scope(data) and bootstrap_teatree_django()):
        return ""
    reason: str | None = ""
    with contextlib.suppress(Exception):
        reason = _linked_reason(data, tool_use_id)
    if reason is not None:
        return reason
    capture_and_defer_question(data, dedupe=True, preserve_owner_cards=True)
    return ""


def _answer_text(tool_response: object) -> str:
    if isinstance(tool_response, str) and tool_response.strip():
        return tool_response.strip()
    if isinstance(tool_response, dict):
        answers = tool_response.get("answers")
        if isinstance(answers, dict) and (chosen := [str(a).strip() for a in answers.values() if str(a).strip()]):
            return "; ".join(chosen)
        for key in _ANSWER_KEYS:
            value = tool_response.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return UNFAMILIAR_ANSWER


def handle_settle_attended_question(data: dict) -> None:
    """PostToolUse: answer the row linked to this ``AskUserQuestion`` call with the owner's in-client choice.

    A row the owner answered on an owner channel first keeps that answer and the session is told it beside the choice.
    """
    tool_use_id = str(data.get("tool_use_id", "")).strip()
    scope = _scope(data)
    if data.get("tool_name") != "AskUserQuestion" or not tool_use_id or scope is None or not bootstrap_teatree_django():
        return
    with contextlib.suppress(Exception):
        from teatree.core.models.deferred_question import DeferredQuestion

        rows = list(DeferredQuestion.objects.filter(**scope, tool_use_id=tool_use_id)[:2])
        if len(rows) != 1:
            return
        [row] = rows
        # Historical duplicates still make the call identity ambiguous; status cannot select one of them.
        if row.dismissed_at is not None:
            return
        terminal_answer = _answer_text(data.get("tool_response"))
        if row.answered_at is None:
            row.apply_answer(terminal_answer, resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        elif row.answered_on_owner_channel:
            emit_additional_context(
                "PostToolUse",
                f"The owner had already answered this question's card in Slack: {row.answer_text!r}. The terminal "
                f"choice {terminal_answer!r} reached you later, so it is their current word; the Slack answer stands "
                "on the card.",
            )
