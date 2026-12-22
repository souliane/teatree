"""The merge request a started ticket owes when the forge holds its branch and records no request for it."""

from collections.abc import Callable
from dataclasses import dataclass

from django.db import transaction

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.asking.ladder import ask
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.management.commands._ensure_pr_remote import RemotePrText, _project_remote, ensure_remote_pr
from teatree.core.management.commands._ensure_pr_result import PR_UNKNOWN_DEFERRAL
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import CAPABILITY_MISSING_MARKER
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.forge_identity.merge_request_opening import MergeRequestOpening, merge_request_opening
from teatree.started_tickets import asks, delivery, push_job
from teatree.utils import git
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.pr_branch_index import indexed_pr_url

#: No ask kind, so the card holds no ticket: the request is tried again whether or not an admin answers.
_MARKER_END = ":owed-merge-request"
_QUESTION = "Open this merge request again, or first find out why it is refused?"
_REFUSED_BRANCHES = "refused_branches"
_REFUSED_REPOSITORY_BRANCHES = "refused_repository_branches"
_OPTIONS = (
    CardOption(asks.Answer.REWORK.shown_label, "open it again at the next check", recommended=True),
    CardOption(asks.Answer.INVESTIGATE.shown_label, "find out why it is refused"),
)


def _listed(pairs: tuple[tuple[str, str], ...]) -> str:
    return "; ".join(f"{branch}: {why}" for branch, why in pairs)


@dataclass(frozen=True, slots=True)
class Opened:
    """The requests on the ticket's record, and each ``(branch, why)`` refused, held, or waiting on access."""

    urls: tuple[str, ...] = ()
    refused: tuple[tuple[str, str], ...] = ()
    waiting: tuple[tuple[str, str], ...] = ()
    refused_repositories: tuple[tuple[str, str], ...] = ()
    held: tuple[tuple[str, str], ...] = ()

    def refusals(self) -> str:
        return _listed(self.refused)

    def words(self) -> str:
        parts = [f"opened {', '.join(self.urls)}" if self.urls else "opened no merge request"]
        if self.held:
            parts.append(f"held: {_listed(self.held)}")
        if self.waiting:
            parts.append(f"waiting for access: {_listed(self.waiting)}")
        if self.refused:
            parts.append(f"refused: {self.refusals()}")
        return "; ".join(parts)


def open_owed(ticket: Ticket, branches: tuple[tuple[str, str], ...], *, title: str) -> Opened:
    """Open the request of each branch the forge holds, or adopt the one already open there, on the ticket's record.

    A read the forge could not answer is no refusal: the branch is looked at again once the wait lapses. An
    access the factory lacks is a request already on its route, not a refusal: no card is asked over it.
    """
    overlay = get_overlay_for_ticket(ticket)
    urls: list[str] = []
    refused: list[tuple[str, str]] = []
    waiting: list[tuple[str, str]] = []
    refused_repositories: list[tuple[str, str]] = []
    held: list[tuple[str, str]] = []
    for project, branch in branches:
        if (opening := merge_request_opening(project)).by_push_only:
            url, hold = _opened_by_push(ticket, opening, project, branch)
            if url:
                record_pr_url(ticket, url, branch)
                urls.append(url)
            else:
                held.append((branch, hold))
            continue
        named = overlay.build_pr_title(branch=branch, subject=title, body="", issue_url=ticket.issue_url)
        result = ensure_remote_pr(project, branch, RemotePrText(title=named), overlay=overlay)
        if url := result.get("url"):
            record_pr_url(ticket, url, branch)
            urls.append(url)
        elif (skipped := result.get("skipped", "")).startswith(HELD_MERGE_REQUEST):
            held.append((branch, skipped))
        elif (error := result.get("error")) and error != PR_UNKNOWN_DEFERRAL:
            if error.startswith(CAPABILITY_MISSING_MARKER):
                waiting.append((branch, error))
            else:
                refused.append((branch, error))
                refused_repositories.append((_project_remote(project, overlay), branch))
    return Opened(tuple(urls), tuple(refused), tuple(waiting), tuple(refused_repositories), tuple(held))


def _opened_by_push(ticket: Ticket, opening: MergeRequestOpening, project: str, branch: str) -> tuple[str, str]:
    """``(url, "")`` for the open request of a branch only its ship push may open, else ``("", hold)``."""
    wanted = canonical_project_path(project)
    path = next(
        (
            row.checkout_path
            for row in ticket.worktrees.all()
            if wanted
            and row.checkout_path
            and git.current_branch(repo=row.checkout_path) == branch
            and canonical_project_path(git.remote_slug(repo=row.checkout_path)) == wanted
        ),
        "",
    )
    if not path:
        return "", f"{HELD_MERGE_REQUEST}a checkout of the ticket on {branch}: only its ship push opens it"
    pushed = opening.opening_push(path, branch, project)
    if pushed.open_url or pushed.withheld:
        return pushed.open_url, pushed.withheld
    if (job := push_job.push_in_flight(ticket.pk)) is not None:
        return "", f"{HELD_MERGE_REQUEST}the ship push of {branch} (job {job.id[:8]}, in flight)"
    tip = local_tip(repo=path, ref=BranchRef(branch).qualified)
    if (last := push_job.PushJob.latest(ticket.pk)) is not None and (refused := last.checks_refusal(branch, tip)):
        return "", f"{HELD_MERGE_REQUEST}a repair of {branch}: the checks refused its ship push at {tip[:8]}: {refused}"
    request = push_job.Request(path=path, branch=branch, sha=tip)
    return "", f"{HELD_MERGE_REQUEST}the ship push of {branch} (job {push_job.queue(ticket.pk, [request])[:8]})"


def _marker(ticket_pk: int) -> str:
    return f"{asks.ASK_PREFIX}{ticket_pk}{_MARKER_END}"


def refusal_card(ticket: Ticket) -> DeferredQuestion | None:
    return asks.prior_ask(_marker(ticket.pk))


@transaction.atomic
def ask_over_refusal(ticket: Ticket, opened: Opened) -> DeferredQuestion:
    """The ticket's one card about a refused request, asked once."""
    if (asked := refusal_card(ticket)) is not None:
        return asked
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The forge holds a branch of this ticket and no merge request is recorded for it.",),
        blocker="Opening the merge request this branch owes was refused.",
        why="Without a merge request the work cannot be reviewed or merged.",
        options=_OPTIONS,
        about=ticket_subject(ticket),
        if_unanswered="The factory tries again at each check; other tickets carry on.",
    )
    row = ask(_QUESTION, card=card.with_quote(_QUESTION, opened.refusals()), marker=_marker(ticket.pk)).row
    # Fenced, so the refusal's own words are never read as a cause operational recovery owns and withholds.
    row.evidence |= {
        "failure": fence("why the merge request was refused", opened.refusals()),
        _REFUSED_BRANCHES: [branch for branch, _why in opened.refused],
    }
    if opened.refused_repositories:
        row.evidence[_REFUSED_REPOSITORY_BRANCHES] = [list(ref) for ref in opened.refused_repositories]
    row.save(update_fields=["evidence"])
    return row


def close_overtaken(still_started: Callable[[Ticket], bool]) -> None:
    """Close each pending refusal card whose ticket finished, or now records a request for every refused branch."""
    markers = DeferredQuestion.pending().filter(
        dedupe_marker__startswith=asks.ASK_PREFIX, dedupe_marker__endswith=_MARKER_END
    )
    for card in markers:
        pk = int(card.dedupe_marker.removeprefix(asks.ASK_PREFIX).removesuffix(_MARKER_END))
        if (ticket := Ticket.objects.filter(pk=pk).first()) is None:
            continue
        if not still_started(ticket):
            why = f"the ticket is now {ticket.state.replace('_', ' ')}"
        elif _refusals_recorded(card, ticket):
            why = "a merge request is now recorded for the branch"
        else:
            continue
        delivery.close_card(card, why, line=f"Closed by the factory: {why}.")


def _refusals_recorded(card: DeferredQuestion, ticket: Ticket) -> bool:
    index = (ticket.extra or {}).get("pr_url_by_branch") or {}
    if _REFUSED_REPOSITORY_BRANCHES in card.evidence:
        return all(
            indexed_pr_url(index, branch, repository_url=repository)
            for repository, branch in card.evidence[_REFUSED_REPOSITORY_BRANCHES]
        )
    return set(card.evidence[_REFUSED_BRANCHES]) <= set(index)
