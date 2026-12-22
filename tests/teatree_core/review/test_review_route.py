from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.review.review_route import (
    ReviewChannel,
    ReviewedByFactory,
    ReviewRoute,
    mr_url_is_reviewed_by_factory,
    review_channels_of,
    review_route_for_mr,
    review_route_for_slug,
)
from tests._overlay_hooks import StubOverlay

pytestmark = pytest.mark.real_review_routes

_CREW = ReviewChannel("crew", "C_CREW")
_OPS = ReviewChannel("ops", "C_OPS")
_TABLE: dict[str, ReviewRoute] = {
    "group/team/app": _CREW,
    "group/ops-config": _OPS,
    "group/factory": ReviewedByFactory.THE_FACTORY,
}


class _TableOverlay(StubOverlay):
    def review_route(self, slug: str) -> ReviewRoute:
        return _TABLE.get(slug)

    def review_request_channels(self) -> tuple[ReviewChannel, ...]:
        return (_CREW, _OPS)


def _mr(project: str) -> str:
    return f"https://gitlab.com/{project}/-/merge_requests/9"


@pytest.fixture(autouse=True)
def _table_overlay():
    with patch("teatree.core.review.review_route.get_overlay", return_value=_TableOverlay()):
        yield


@pytest.mark.parametrize(
    ("project", "route"),
    [
        ("group/team/app", _CREW),
        ("group/ops-config", _OPS),
        ("group/factory", ReviewedByFactory.THE_FACTORY),
        ("group/unlisted", None),
        ("other/factory", None),
    ],
)
def test_a_merge_request_routes_by_its_full_project_path(project: str, route: ReviewRoute) -> None:
    assert review_route_for_mr(_mr(project)) == route


def test_an_unparsable_url_is_undeclared_never_factory_reviewed() -> None:
    assert review_route_for_mr("not a url") is None
    assert not mr_url_is_reviewed_by_factory("not a url")


def test_only_the_factory_route_reads_as_factory_reviewed() -> None:
    assert mr_url_is_reviewed_by_factory(_mr("group/factory"))
    assert not mr_url_is_reviewed_by_factory(_mr("group/team/app"))
    assert not mr_url_is_reviewed_by_factory(_mr("group/unlisted"))


def test_an_overlay_that_does_not_resolve_leaves_the_repository_undeclared() -> None:
    with patch("teatree.core.review.review_route.get_overlay", side_effect=ImproperlyConfigured("none")):
        assert review_route_for_slug("group/factory") is None


def test_an_overlay_declaring_nothing_leaves_every_repository_undeclared() -> None:
    with patch("teatree.core.review.review_route.get_overlay", return_value=StubOverlay()):
        assert review_route_for_slug("group/team/app") is None


def test_the_channels_of_an_overlay_are_its_request_channels_then_its_broadcast_channels_once_each() -> None:
    overlay = _TableOverlay()
    overlay.config.get_review_broadcast_channels = lambda repo="": [("crew", "C_CREW"), ("watch", "C_WATCH")]

    assert review_channels_of(overlay) == (_CREW, _OPS, ReviewChannel("watch", "C_WATCH"))
