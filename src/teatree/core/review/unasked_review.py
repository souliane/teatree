"""Whether the factory is still one of a merge request's reviewers, read from who the merge request names.

A merge request of a repository reviewed unasked gets one automatic review, and a new head only when we are named.
One the forge asked us to review is reviewed again only while the forge still names us. A review asked by hand or
handed over in a channel is named nowhere, so it stays ours until the merge request is merged or closed.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.config import get_effective_settings
from teatree.config.repos_row import RepoAction, allows
from teatree.core.modelkit.review_origin import DIRECT, ORIGIN_KEY
from teatree.core.models.review_assignment import ReviewAssignment
from teatree.core.review.pr_open_state import requested_by_hand
from teatree.core.self_forge_identities import self_identity_set
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models import Ticket


class ReviewersUnreadableError(Exception):
    """The forge did not say who reviews the merge request, so whether its review goes on is not known yet."""


@dataclass(frozen=True, slots=True)
class NamedReviewers:
    """The reviewers and assignees a merge request names, minus its author; ``None`` when the forge could not say."""

    logins: frozenset[str] | None
    ours: frozenset[str]

    @property
    def unreadable(self) -> bool:
        return self.logins is None

    @property
    def ours_named(self) -> bool:
        return bool(self.logins and self.logins & self.ours)


def named_reviewers(
    url: str, host: "CodeHostBackend", overlay_name: str, *, asked_on_the_forge: bool = False
) -> NamedReviewers | None:
    """Who a merge request names, when the forge asked for its review or its repository is reviewed unasked."""
    ref = pr_ref_from_url(url)
    if ref is None:
        return None
    if not asked_on_the_forge and not allows(ref.slug, RepoAction.REVIEW_UNASKED, forge=ref.host_kind):
        return None
    aliases = get_effective_settings(overlay_name or None).user_identity_aliases
    ours = frozenset(self_identity_set(url, host=host) | {_login(alias) for alias in aliases}) - {""}
    named = host.get_pr_review_request_logins(pr_url=url)
    if named is None:
        return NamedReviewers(None, ours)
    author = _login(host.get_pr_author(pr_url=url)) if named else ""
    return NamedReviewers(frozenset({_login(login) for login in named} - {author, ""}), ours)


def asked_in_person(ticket: "Ticket") -> bool:
    """Whether a person ordered this review or a channel handed it over."""
    return requested_by_hand(ticket) or ReviewAssignment.handed_over(ticket.issue_url)


def no_longer_reviewing(ticket: "Ticket", host: "CodeHostBackend") -> bool:
    """Whether the forge no longer names us to review a new head that nobody requested by hand.

    An unreadable reviewer list raises :class:`ReviewersUnreadableError`: an event reads again, a poll keeps watching.
    """
    asked = (ticket.extra or {}).get(ORIGIN_KEY) == DIRECT
    if not asked and ticket.state != ticket.State.REVIEW_DELIVERED:
        return False
    named = named_reviewers(ticket.issue_url, host, ticket.overlay, asked_on_the_forge=asked)
    if named is not None and named.unreadable:
        msg = f"the forge did not say who reviews {ticket.issue_url}"
        raise ReviewersUnreadableError(msg)
    return named is not None and not named.ours_named


def _login(login: str) -> str:
    return login.strip().casefold()
