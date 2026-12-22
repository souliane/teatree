"""The ``question_answer`` tool: a signed-in person answers their own owner card; an internal question any caller."""

from itertools import islice
from typing import Any, TypedDict

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.answering.card_authority import answerable_cards
from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.modelkit.owner_decision import OWNER_ANSWER_ROUTE
from teatree.core.models import DeferredQuestion
from teatree.core.models.operator_identity import current_identity
from teatree.core.models.question_actions import is_action_question
from teatree.mcp.access import asked_by_signed_in_person, current_caller
from teatree.mcp.search import _capped
from teatree.mcp.write_tool_run import WRITE, WriteTool, run_command
from teatree.types import AskerLevel

_NOT_CLOSABLE = "not an owner card a typed answer can close"


class QuestionInboxItem(TypedDict):
    id: int
    question: str
    options: str


def _pending_for_person(limit: int, offset: int) -> list[QuestionInboxItem]:
    caller = current_caller()
    # This surface offers no button, and an action card takes nothing else.
    visible = (
        row
        for row in answerable_cards(caller.key, admin=caller.role is AskerLevel.ADMIN)
        if not is_action_question(row)
    )
    start = max(0, offset)
    return [
        QuestionInboxItem(id=row.pk, question=row.question, options=row.options_json)
        for row in islice(visible, start, start + _capped(limit, 50))
    ]


async def question_inbox(*, limit: int = 50, offset: int = 0) -> list[QuestionInboxItem]:
    """List pending questions you can reply to, oldest first, with their IDs for question_answer."""
    if not asked_by_signed_in_person():
        message = "Sign in over HTTPS to see your pending questions."
        raise ToolError(message)
    return await sync_to_async(_pending_for_person, thread_sensitive=True)(limit, offset)


def _answer_owner_card(question_id: int, text: str, person: str) -> dict[str, Any]:
    from teatree.loop.owner_card_answer import answer_card_as_person
    from teatree.loop.question_binding_outcomes import TypedIn

    admin = current_caller().role is AskerLevel.ADMIN
    outcome = answer_card_as_person(question_id, text, person=person, admin=admin, typed_in=TypedIn.TOOL)
    if outcome.answered:
        return {"ok": True, "question_id": question_id}
    refused = "already answered" if outcome.already_answered else _NOT_CLOSABLE
    return {"ok": False, "question_id": question_id, "refused": refused}


async def question_answer(question_id: int, text: str) -> dict[str, Any]:
    """Answer a pending question: an owner card as the person signed in over the network, else an internal one.

    The access check has already settled that the caller may answer it (its recipient, the person who asked for its
    ticket, or an admin). An owner card closes in Slack and resumes its parked task; an admin's answer is recorded as
    the owner's own session's, any other person's as a person's, which no owner-channel gate reads as the owner's.
    Only a verified person answers a card, never a factory run, and an action card still needs its own tap. An internal
    question wraps ``t3 teatree questions answer``, which resumes no task and refuses an owner question; that refusal
    comes back as ``ok=false`` naming the Slack-thread route.
    """

    def _answer() -> dict[str, Any]:
        person = current_identity()
        owner_card = (
            bool(person)
            and DeferredQuestion.objects.filter(
                pk=question_id, audience=DeferredQuestion.Audience.ADMIN_QUESTION
            ).exists()
        )
        if owner_card:
            return _answer_owner_card(question_id, text, person)
        caller = current_caller()
        resolver = person or (caller.key if caller.tools_beyond_own else "mcp")
        try:
            run_command("questions", "answer", question_id, text, resolver_id=resolver, agent_surface=True)
        except ToolError as exc:
            if OWNER_ANSWER_ROUTE not in str(exc):
                raise
            return {"ok": False, "question_id": question_id, "refused": str(exc)}
        return {"ok": True, "question_id": question_id}

    return await sync_to_async(_answer, thread_sensitive=True)()


async def question_reopen(question_id: int, reason: str) -> dict[str, Any]:
    """Reopen an owner card a person dismissed by mistake, on an admin's word, recording who reopened it and why.

    Only the admin's coordinator run, or an admin, may call it, and ``reason`` is required. The card is pending again
    in its own thread, and its dismissal no longer settles a repeat. A card that was answered, or that the factory
    retired rather than a person dismissed, is left as it is and comes back as ``ok=false``.
    """
    if not reason.strip():
        msg = "question_reopen refused: say why the card is reopened, so the record carries it."
        raise ToolError(msg)
    by = current_identity() or current_caller().recorded_as
    reopen = DeferredQuestion.objects.reopen_dismissed
    reopened = await sync_to_async(reopen, thread_sensitive=True)(question_id, reason=reason.strip(), by=by)
    return {"ok": reopened is not None, "question_id": question_id}


async def question_dismiss(question_id: int, reason: str) -> dict[str, Any]:
    """Dismiss a question the evidence in ``reason`` settles, recorded under your name with that evidence.

    Only the admin's coordinator run may call it. An internal question, or an owner card whose subject has finished,
    is dismissed; a pending owner card stays theirs and comes back as ``ok=false`` with ``kept_for_owner``.
    """
    if not reason.strip():
        msg = "question_dismiss refused: say what settles the question, so the record carries it."
        raise ToolError(msg)
    by = current_identity() or current_caller().recorded_as
    outcome = await sync_to_async(dismiss_each, thread_sensitive=True)(
        [question_id], reason=reason.strip(), resolver_id=by, direct_owner=False, dispatched=True
    )
    return {"ok": bool(outcome.dismissed), "question_id": question_id, "kept_for_owner": bool(outcome.refused)}


QUESTION_TOOLS: tuple[WriteTool, ...] = (
    WriteTool("question_answer", question_answer, WRITE, "call_command('questions', 'answer', …)"),
    WriteTool(
        "question_reopen",
        question_reopen,
        WRITE,
        "DeferredQuestion.objects.reopen_dismissed — a person's dismissal only, audited with its reason",
    ),
    WriteTool(
        "question_dismiss",
        question_dismiss,
        WRITE,
        "questions dismiss's sweep as a dispatched agent — a pending owner card is kept for the owner",
    ),
)
