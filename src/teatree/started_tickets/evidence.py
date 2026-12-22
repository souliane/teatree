"""What the forge says about a started ticket's branches: a change no merged request carried, nothing, or unknown."""

import logging
from dataclasses import dataclass
from enum import StrEnum

import httpx

from teatree.backends.loader import get_code_host_for_url
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.intake.ticket_repos import TicketRepos
from teatree.core.models import Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.loop.shipping_hold_evidence import ticket_unshipped_branches
from teatree.started_tickets.issue_ref import IssueRef

logger = logging.getLogger(__name__)

GITLAB_HOST = "gitlab.com"
FORGE = "forge"


class Answer(StrEnum):
    SHIPPABLE = "shippable"
    NOTHING = "nothing"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Finding:
    source: str
    answer: Answer
    detail: str = ""
    #: The ``(project, branch)`` of each branch the forge holds with a change no merged request carried.
    unshipped: tuple[tuple[str, str], ...] = ()


def _without_a_project(ticket: Ticket, ref: IssueRef | None, repos: TicketRepos) -> Finding:
    """No forge project is recorded to ask: the forge reads as nothing only where nothing could be on it."""
    if ref is None:
        nothing_could_exist = not (repos.names or repos.provisioned or repos.branches)
    else:
        nothing_could_exist = ticket.state in Ticket.EARLY_STATES
    answer = Answer.NOTHING if nothing_could_exist else Answer.UNKNOWN
    return Finding(FORGE, answer, "no repository is recorded for the ticket")


def forge_finding(ticket: Ticket) -> Finding:
    """Branches the ticket's repositories hold for it that no merged request carried; a failed read is unknown.

    A ticket with no issue has no number to match a branch by, so only the branches it records are looked for.
    """
    ref = IssueRef.of(ticket)
    if ref is not None and ref.host != GITLAB_HOST:
        return Finding(FORGE, Answer.UNKNOWN, f"{ref.host} is not GitLab")
    repos = TicketRepos.of(ticket)
    if not repos.projects:
        return _without_a_project(ticket, ref, repos)
    host_name, number = (ref.host, ref.number) if ref is not None else (GITLAB_HOST, "")
    recorded = (str((ticket.extra or {}).get("branch", "")),) if ref is not None else tuple(sorted(repos.branches))
    try:
        overlay = get_overlay(ticket.overlay)
        unshipped: list[tuple[str, str]] = []
        for project in repos.projects:
            host = get_code_host_for_url(overlay, f"https://{host_name}/{project}")
            if host is None:
                return Finding(FORGE, Answer.UNKNOWN, "no readable forge")
            found = ticket_unshipped_branches(host, slug=project, number=number, named=recorded)
            unshipped += [(project, branch) for branch in found]
    except (BackendResolutionError, httpx.HTTPError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        logger.warning("The forge read for ticket %s failed (%s)", ticket.pk, type(exc).__name__)
        return Finding(FORGE, Answer.UNKNOWN, f"the forge read failed: {type(exc).__name__}")
    if unshipped:
        names = ", ".join(branch for _project, branch in unshipped)
        return Finding(FORGE, Answer.SHIPPABLE, f"unmerged branch {names}", tuple(unshipped))
    return Finding(FORGE, Answer.NOTHING)
