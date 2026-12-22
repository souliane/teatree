"""The subject an owner card names, read from the ticket or merge request it is about."""

import re

from teatree.config.resolution import resolved_overlay_name
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.review_origin import classed_as_own_request
from teatree.core.modelkit.ticket_card_title import UNTITLED, shown_ticket_title
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_review_admission import reviewer_tickets
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

_BARE_TICKET = re.compile(r"\btickets?[: ](\d+)\b(?!\s*\()", re.IGNORECASE)


def _colleagues(ref: PrRef, url: str) -> bool:
    """A colleague's request: a review of it not classed as ours, and no author ticket in any overlay delivering it."""
    reviewers = reviewer_tickets(slug=ref.slug, pr_id=ref.pr_id, pr_url=url)
    return any(not classed_as_own_request(reviewer.extra) for reviewer in reviewers) and not (
        PullRequest.objects.delivery_tracked(slug=ref.slug, pr_id=ref.pr_id, pr_url=url)
    )


def _titling_ticket(ref: PrRef, url: str, *, overlay: str) -> Ticket | None:
    owner = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url, overlay=overlay)
    reviewers = reviewer_tickets(slug=ref.slug, pr_id=ref.pr_id, pr_url=url)
    return owner or next((reviewer for reviewer in reviewers if reviewer.overlay == overlay), None)


def ticket_title(ticket: Ticket, *, url: str = "") -> str:
    """The ticket's title as the home shows it, for the request at *url*."""
    return shown_ticket_title(ticket.card_description, ticket.extra, url=url)


def ticket_subject(ticket: Ticket) -> CardSubject:
    """The merge request a reviewer ticket reviews; else the ticket's one open merge request or its issue.

    A ticket with neither links the latest merge request recorded for it, and only one with none is named by title.
    """
    if ticket.role == Ticket.Role.REVIEWER and pr_ref_from_url(ticket.issue_url) is not None:
        return merge_request_subject(ticket.issue_url, overlay=ticket.overlay)
    url = ticket.card_source_url()
    title = ticket_title(ticket, url=url) or _box_ticket_title(ticket)
    if url:
        if url != ticket.issue_url or pr_ref_from_url(url) is not None:
            return CardSubject.merge_request(url, title)
        return CardSubject.issue(url, title)
    return CardSubject(SubjectKind.TICKET, _box_ticket_title(ticket))


def ticket_named(ticket: Ticket) -> str:
    """The ticket as a sentence names it: its subject as a link, else its title and repositories, never its number."""
    subject = ticket_subject(ticket)
    if subject.url:
        return subject.link()
    named = ticket_title(ticket) or UNTITLED
    repos = ", ".join(repo.rpartition("/")[2] for repo in _repositories(ticket))
    return f"{named} in {repos}" if repos else named


def _box_ticket_title(ticket: Ticket) -> str:
    """A ticket with no forge link on a card, named so no other can be taken for it: its id, title and repos."""
    title = ticket_title(ticket)
    named = _numbered_ticket(ticket.pk, title) if title else f"(ticket {ticket.pk})"
    repos = ", ".join(_repositories(ticket))
    return f"{named} in {repos}" if repos else named


def _repositories(ticket: Ticket) -> list[str]:
    return [str(repo) for repo in ticket.repos or () if repo]


def _numbered_ticket(number: int, title: str) -> str:
    return f"ticket {number} ({title})"


class TicketReferences:
    @staticmethod
    def bare(text: str) -> tuple[re.Match[str], ...]:
        return tuple(_BARE_TICKET.finditer(text))

    @classmethod
    def with_titles(cls, text: str, *, overlay: str) -> str | None:
        matches = cls.bare(text)
        if not matches:
            return text
        if not overlay:
            return None
        numbers = {int(match[1]) for match in matches}
        titles = {
            ticket.pk: title
            for ticket in Ticket.objects.filter(overlay=overlay, pk__in=numbers)
            if (title := ticket_title(ticket))
        }
        if numbers - titles.keys():
            return None
        parts: list[str] = []
        cursor = 0
        for match in matches:
            number = int(match[1])
            title = titles[number]
            before = text[cursor : match.start()]
            cursor = match.end()
            legacy_prefix = f"{title} ("
            if before.endswith(legacy_prefix) and text.startswith(")", cursor):
                before = before.removesuffix(legacy_prefix)
                cursor += 1
            parts.extend((before, _numbered_ticket(number, title)))
        return "".join((*parts, text[cursor:]))


def merge_request_subject(url: str, title: str = "", *, head: str = "", overlay: str | None = None) -> CardSubject:
    """Name the request from its explicit title or a ticket in the given overlay, else in the active one."""
    ref = pr_ref_from_url(url)
    named_by = (
        None if title.strip() or ref is None else _titling_ticket(ref, url, overlay=resolved_overlay_name(overlay))
    )
    named = title.strip() or (ticket_title(named_by) if named_by is not None else "")
    colleague = ref is not None and _colleagues(ref, url)
    return CardSubject.merge_request(url.strip(), named, head=head, colleague=colleague)


def merge_request_link(url_or_ref: str) -> str:
    """The web link of a merge request given by url or as ``<repo>!<number>``; ``""`` when nothing records it."""
    if pr_ref_from_url(url_or_ref) is not None:
        return url_or_ref.strip()
    slug, _, number = url_or_ref.strip().rpartition("!")
    if not (slug and number.isdigit()):
        return ""
    recorded = PullRequest.objects.for_pr(slug=slug, pr_id=int(number)).values_list("url", flat=True).first()
    return recorded or next((ticket.issue_url for ticket in reviewer_tickets(slug=slug, pr_id=int(number))), "")


def issue_subject(url: str, title: str = "") -> CardSubject:
    return CardSubject.issue(url.strip(), title.strip())
