"""An issue description changed after its ticket was admitted, by somebody who may not write to the repository.

The ticket goes on with the text it was admitted with. One card asks an admin; a yes takes the changed text in, unless
the description changed once more meanwhile, which a card of its own asks about.
"""

import logging

import httpx

from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.intake.untrusted_fence import fenced
from teatree.core.issue_description import description_digest
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.ticket_card_title import safe_ticket_card_title
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.ticket import Ticket
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

MAX_ADMITTED_CHARS = 4000


def editor_may_change_the_work(ticket: Ticket, *, forge: str, editor: str) -> bool:
    """Whether *editor* is an admin or may push to the issue's repository; nobody named and an unread answer may not."""
    if not editor:
        return False
    if OperatorIdentity.objects.names_an_admin(forge, editor):
        return True
    try:
        host = code_host_for_url(ticket.issue_url, ticket.overlay)
        repo = host.repo_for_issue_url(ticket.issue_url) if host is not None else ""
        return host is not None and bool(repo) and host.may_write_repository(repo=repo, login=editor)
    except (BackendResolutionError, CommandFailedError, httpx.HTTPError) as exc:
        logger.warning("Whether %s may write to the repository of %s is unread: %s", editor, ticket.issue_url, exc)
        return False


def _words_for_the_run(ticket: Ticket, previous: str | None) -> str:
    known = ticket.extra.get("issue_description_sha")
    admitted = previous if previous is not None and known in {None, description_digest(previous)} else None
    notice = (
        f"The description of {ticket.issue_url} was changed by somebody who may not write to its repository. The work "
        "goes on with the text it was admitted with; leave the change out unless an admin accepts it."
    )
    if admitted is None or len(admitted) > MAX_ADMITTED_CHARS:
        return notice
    return f"{notice} The admitted text:\n{fenced('admitted issue description', admitted)}"


def hold_description(ticket: Ticket, *, digest: str, previous: str | None) -> str:
    """Remember the changed text as held, ask an admin once, and answer what the ticket's run is told."""
    words = _words_for_the_run(ticket, previous)
    ticket.merge_extra(set_keys={"issue_description_held_sha": digest})
    action = ActionRequest(kind=OwnerActionKind.ISSUE_EDIT, target=str(ticket.pk), binding=digest)
    title = safe_ticket_card_title(ticket.card_description, ticket.extra, "this ticket")
    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=(
            "The work was admitted with the earlier text and goes on with it.",
            "The change was made by somebody who may not write to the repository.",
        ),
        blocker="Only an admin can change what was admitted.",
        why="The issue's description changed after the work was admitted.",
        options=(
            CardOption("Take the change in", "The ticket's next run works from the changed text.", recommended=True),
            CardOption("Keep the admitted text", "The work goes on as admitted."),
        ),
        action=action,
        about=ticket_subject(ticket),
    )
    question = f"Should the changed description of {title} count for the work?"
    DeferredQuestion.record(question, dedupe_marker=action_marker(action), card=card)
    return words
