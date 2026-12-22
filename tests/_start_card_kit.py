"""A start card recorded the way an issue's skipped or answered start left it."""

import json

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import options_digest
from teatree.ticket_intake import intake_start_gate as gate
from teatree.types import RawAPIDict


def start_card(issue: RawAPIDict, *, requester: str) -> DeferredQuestion:
    url = str(issue["web_url"])
    proposal = gate.Proposal(
        url=url,
        title=str(issue.get("title", "")),
        requester=requester,
        summary=str(issue.get("description", "")).split(".")[0],
        prechecks=("Opened 1 day ago, last activity today, the issue is open.",),
        notes=(),
        stale=False,
        labels=tuple(str(label) for label in issue.get("labels", ())),  # type: ignore[union-attr]
    )
    return gate._record_card(proposal, generation=len(gate._rows_for(url)))


def with_recorded_refine(card: DeferredQuestion) -> DeferredQuestion:
    options = [
        *(option.as_dict() for option in CardOption.parse_all(card.options_json) if option.label != "on hold"),
        CardOption("refine", "The coordinator checks the ticket and drafts a new description first.").as_dict(),
    ]
    card.options_json = json.dumps(options)
    card.options_hash = options_digest(options)
    card.save(update_fields=["options_json", "options_hash"])
    return card
