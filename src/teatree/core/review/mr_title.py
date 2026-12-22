"""A merge request's title, and whether its description keeps the keywords that close its issue on merge."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from teatree.core.overlay_loader import get_overlay
from teatree.utils.close_keywords import CLOSING_REFERENCE_RE

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.overlay import OverlayBase


class PrTitleInputs(NamedTuple):
    """What a title is produced from: the branch, the change's own subject and body, and a title the run pinned."""

    branch: str
    subject: str
    body: str
    title_override: str = ""


def sanitize_close_keywords(description: str, *, close_ticket: bool) -> str:
    """Replace ``Closes/Fixes/Resolves #N`` with ``Relates to`` when not closing."""
    if close_ticket:
        return description
    return CLOSING_REFERENCE_RE.sub(r"Relates to \g<ref>", description)


def should_close_ticket(extra: Mapping[str, object] | None, *, setting_enabled: bool) -> bool:
    """Keep ``Closes/Fixes #N`` only with the overlay's auto-close on and no ``extra['more_prs_coming']``."""
    if not setting_enabled:
        return False
    return not bool(extra and extra.get("more_prs_coming"))


def get_overlay_publish_gates(overlay_name: str = "") -> list[str]:
    """The namespaces the shipping ticket's overlay bans closing trailers on; a blank name is the ambient overlay."""
    return list(get_overlay(overlay_name or None).config.close_trailer_banned_namespaces)


def resolve_pr_title(
    overlay: "OverlayBase", ticket: "Ticket", extra: Mapping[str, object] | None, inputs: PrTitleInputs
) -> str:
    """The title a PR ships with: a pinned ``--title``, then ``extra['pr_title_override']``, then the overlay's.

    Not yet close-keyword-sanitized: the caller builds the description's first line from the same sanitized string.
    """
    pinned = inputs.title_override or str((extra or {}).get("pr_title_override") or "")
    if pinned:
        return pinned
    generated = overlay.build_pr_title(
        branch=inputs.branch, subject=inputs.subject, body=inputs.body or "", issue_url=ticket.issue_url or ""
    )
    return generated or f"Resolve {ticket.issue_url}"
