"""A merge request on a repository with no row in the table has no review route."""

import pytest

from teatree.core.review.review_route import ReviewRoute, review_route_for_mr

pytestmark = [pytest.mark.usefixtures("factory_scene"), pytest.mark.real_review_routes]

_OVERLAY = "t3-teatree"


def _mr(project_path: str) -> str:
    return f"https://gitlab.com/{project_path}/-/merge_requests/7"


def _route(project_path: str) -> ReviewRoute:
    return review_route_for_mr(_mr(project_path), overlay_name=_OVERLAY)


@pytest.mark.parametrize(
    "project_path",
    ["example-group/never-heard-of-it", "other-group/example-product", "example-group/tooling/skills"],
)
def test_a_repository_with_no_row_is_undeclared_and_never_factory_reviewed(project_path: str) -> None:
    assert _route(project_path) is None


def test_an_unparsable_url_is_undeclared() -> None:
    assert review_route_for_mr("not a merge request url", overlay_name=_OVERLAY) is None
