"""An admin's answer to a start question that needs a person opens a coordinator conversation in the card's thread."""

import json
from dataclasses import asdict
from typing import TYPE_CHECKING

from teatree.agents.data_fence import data_rule, fenced
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.models import SessionCommand
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.owner_card_recording import CardContext
from teatree.core.models.thread_binding import slack_command_id
from teatree.loop.owner_identity import asker_level
from teatree.loop.slack_answer.coordinator_route import hand_or_start_coordinator
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.seam_default.credentials import FACTORY_OVERLAY

if TYPE_CHECKING:
    from teatree.core.models import Task
    from teatree.ticket_intake.start_proposal import Proposal

PROPOSAL_LABEL = "START PROPOSAL"


def open_refine_conversation(row: DeferredQuestion, proposal: "Proposal") -> "Task | None":
    return open_card_conversation(
        row,
        overlay=CardContext.overlay(row) or FACTORY_OVERLAY,
        key="intake-refine",
        summary=f"Refine the start proposal {proposal.url} (question #{row.pk})",
        brief=_brief(row, proposal),
    )


def open_card_conversation(row: DeferredQuestion, *, overlay: str, key: str, summary: str, brief: str) -> "Task | None":
    """The live coordinator, or a coordinator task, on the admin's answer to *row*; None with no Slack thread.

    Called outside any transaction, like every hand-over to the live coordinator.
    """
    if not row.slack_channel or not row.slack_ts:
        return None
    event = f"{key}-{row.pk}"
    command = (
        SessionCommand.objects.filter(
            SessionCommand.confirmed_delivery(),
            command_id=slack_command_id(overlay, row.slack_channel, event),
        )
        .select_related("task")
        .first()
    )
    if command is not None:
        return command.task
    answerer = _slack_answerer(row)
    origin = WorkOrigin(
        overlay=overlay,
        channel=row.slack_channel,
        # Not the card's ts: a conversation anchored on a DM root would also take their next top-level DM.
        slack_ts=event,
        coalesced_ts=(),
        text=row.answer_text,
        thread_root=row.slack_ts,
        sender_id=answerer,
        level=asker_level(answerer, messaging_from_overlay(overlay)),
    )
    return hand_or_start_coordinator(origin, summary=summary, brief=brief)


def _slack_answerer(row: DeferredQuestion) -> str:
    """The Slack id that answered *row*, as the answer's audit recorded it; empty when it was not a Slack reply."""
    resolver = (
        DeferredQuestionAudit.objects.filter(question=row, action="answered")
        .order_by("-pk")
        .values_list("resolver_id", flat=True)
        .first()
    )
    via, _, user_id = (resolver or "").partition(":")
    return user_id if via == DeferredQuestion.ResolvedVia.SLACK else ""


def _brief(row: DeferredQuestion, proposal: "Proposal") -> str:
    return "\n".join(
        (
            (
                f"The owner answered the start question #{row.pk} for {proposal.url} with the message above "
                "instead of start or skip. Intake keeps the issue waiting, with no new card, until this is settled."
            ),
            fenced(PROPOSAL_LABEL, json.dumps(asdict(proposal), indent=2, ensure_ascii=False)),
            data_rule(PROPOSAL_LABEL),
            (
                "1. Read the issue, its linked merge requests, its parent and the newest comments. Assess whether it "
                "is stale, superseded (name the issue or merge request), a duplicate (name it) or ready to start."
            ),
            (
                "2. Draft a full rewrite of the issue description: one current-state text that replaces the old one, "
                "never an amendment or an added section."
            ),
            (
                f"3. Post the assessment and the draft in this Slack thread (channel {row.slack_channel}, thread "
                f"{row.slack_ts}) and ask 'apply this description?'. Edit nothing on the issue before the admin's yes."
            ),
            "4. After the description is applied, ask in the same thread whether to start the work now.",
            "Replies in this thread come back to this conversation.",
        )
    )
