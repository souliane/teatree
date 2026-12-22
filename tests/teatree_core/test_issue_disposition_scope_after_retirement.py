"""With one overlay left, the issue-disposition scanner judges only the repo that holds core, never a product repo."""

from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.loop.scanner_factories import _issue_disposition_scanner_for

pytestmark = pytest.mark.django_db

OVERLAY = "t3-teatree"
FACTORY_SLUG = "example-group/tooling/example-factory"
PRODUCT_SLUGS = ("example-group/example-product", "example-group/example-client")


def _backend() -> OverlayBackends:
    overlay = MagicMock()
    overlay.merge_candidate_repo_slugs.return_value = (*PRODUCT_SLUGS, FACTORY_SLUG)
    overlay.get_followup_repos.return_value = list(PRODUCT_SLUGS)
    return OverlayBackends(
        name=OVERLAY,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
        overlay=overlay,
    )


def _built(checkout_slug: str) -> object:
    with (
        patch("teatree.loop.scanner_factories.core_owner_overlay", return_value=OVERLAY),
        patch("teatree.loop.scanner_factories._core_checkout_slug", return_value=checkout_slug),
    ):
        return _issue_disposition_scanner_for(_backend())


class TestIssueDispositionScopeAfterRetirement:
    def test_the_scanner_is_scoped_to_the_repo_that_holds_core(self) -> None:
        scanner = _built(FACTORY_SLUG)

        assert scanner is not None
        assert scanner.repo_slugs == (FACTORY_SLUG,)

    def test_no_product_repo_is_in_its_scope(self) -> None:
        scanner = _built(FACTORY_SLUG)

        assert not set(PRODUCT_SLUGS) & set(scanner.repo_slugs)

    def test_a_checkout_with_no_remote_gives_no_scanner_rather_than_the_overlays_whole_list(self) -> None:
        assert _built("") is None
