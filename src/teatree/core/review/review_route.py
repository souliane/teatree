"""Where a merge request's review request goes: its repository's channel, the factory itself, or nowhere declared.

The overlay answers per repository through
:meth:`~teatree.core.overlays.review.ReviewHooks.review_route`; every reader asks here. A repository the
overlay never declared is ``None`` and is never read as reviewed by the factory: an undeclared repository
must reach the owner, while only a declared one is skipped.
"""

from enum import Enum
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

from teatree.core.overlay_loader import get_overlay
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


class ReviewChannel(NamedTuple):
    name: str
    channel_id: str


class ReviewedByFactory(Enum):
    THE_FACTORY = "the_factory"


type ReviewRoute = ReviewChannel | ReviewedByFactory | None


def review_route_for_slug(slug: str, *, overlay_name: str = "") -> ReviewRoute:
    if not slug.strip():
        return None
    try:
        overlay = get_overlay(overlay_name or None)
    except ImproperlyConfigured:
        return None
    return overlay.review_route(slug)


def review_route_for_mr(mr_url: str, *, overlay_name: str = "") -> ReviewRoute:
    return review_route_for_slug(slug_from_issue_or_pr_url(urlparse(mr_url).path), overlay_name=overlay_name)


def mr_url_is_reviewed_by_factory(mr_url: str, *, overlay_name: str = "") -> bool:
    return review_route_for_mr(mr_url, overlay_name=overlay_name) is ReviewedByFactory.THE_FACTORY


def review_channels_of(overlay: "OverlayBase") -> tuple[tuple[str, str], ...]:
    """The ``(name, id)`` of *overlay*'s request channels, then its broadcast channels, once each."""
    return tuple(dict.fromkeys((*overlay.review_request_channels(), *overlay.config.get_review_broadcast_channels())))
