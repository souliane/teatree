"""Read the forge text that identifies a ticket and seed its card after a source is linked."""

from itertools import pairwise
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.backend_registry import get_backend_provider
from teatree.core.forge_url import PlaceholderRow, is_forge_url
from teatree.core.intake.forge_payload import body_of
from teatree.core.modelkit.plain_sentence import first_sentence
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.pr_message import PrMessage
from teatree.types import RawAPIDict
from teatree.utils.markdown_tokens import markdown_tokens
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


class MergeRequestTitleUnreadableError(LookupError):
    """The forge answered no title for a ticket's pull/merge-request URL."""


def read_issue_title(issue: RawAPIDict) -> str:
    """The issue's title, or an empty string when absent."""
    title = issue.get("title")
    return title if isinstance(title, str) else ""


def _source(ticket: "Ticket") -> str:
    if PlaceholderRow.holds(ticket.issue_url):
        return ticket.card_source_url()
    return ticket.issue_url if is_forge_url(ticket.issue_url) else ""


def _read(ticket: "Ticket", url: str) -> PrMessage | None:
    if not url:
        return None
    host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), url)
    if host is None:
        return None
    if ref := pr_ref_from_url(url):
        message = host.fetch_pr_message(slug=ref.slug, pr_id=ref.pr_id)
        if message is None or not message.title.strip():
            raise MergeRequestTitleUnreadableError(url)
        return message
    issue = host.get_issue(url)
    return PrMessage(read_issue_title(issue), body_of(issue))


def fetch_issue_title(ticket: "Ticket") -> str:
    message = _read(ticket, _source(ticket))
    return message.title if message else ""


def _opening(body: str) -> str:
    for block, inline in pairwise(markdown_tokens(body)):
        if block.type == "paragraph_open" and inline.children:
            text = "".join(
                " " if token.type in {"softbreak", "hardbreak"} else token.content
                for token in inline.children
                if token.type in {"text", "code_inline", "softbreak", "hardbreak"}
            ).strip()
            if text:
                return first_sentence(text, keep_stop=True)
    return ""


def needs_ticket_description(ticket: "Ticket") -> bool:
    branch = PlaceholderRow.holds(ticket.issue_url)
    titled = isinstance(ticket.extra, dict) and bool(ticket.extra.get("issue_title"))
    return (branch or is_forge_url(ticket.issue_url)) and (not titled or (branch and not ticket.short_description))


def fill_ticket_description(ticket: "Ticket") -> list[str]:
    """Fill missing fields from one forge read, keeping edits and link changes made during that read."""
    if not needs_ticket_description(ticket):
        return []
    url = _source(ticket)
    message = _read(ticket, url)
    if not message or not message.title.strip():
        return []
    opening = _opening(message.body)
    with transaction.atomic():
        current = type(ticket).objects.select_for_update().filter(pk=ticket.pk).first()
        if current is None or _source(current) != url or not needs_ticket_description(current):
            return []
        written = []
        if seed := current.short_description_seed(opening):
            current.short_description = seed
            current.save(update_fields=["short_description"])
            written.append("short_description")
        return written + current.stamp_issue_title(message.title)
