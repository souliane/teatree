"""The self-PR review scanner builder.

Self-authored open PRs are ALWAYS admitted to the review board. The builder returns the Claude scanner
(``reviewing`` -> ``t3:reviewer``) whenever the overlay has a Python class and followup repos; no stored setting
value can produce "no reviewer" or another reviewer.
"""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.review.review_route import ReviewedByFactory
from teatree.loop.scanner_factories import _self_pr_review_scanner_for
from teatree.loop.scanners.self_pr_gitlab import ForgeSelfPrApi, GitLabSelfPrApi
from teatree.loop.scanners.self_pr_review import ClaudeSelfPrReviewScanner
from tests._overlay_hooks import bind_hooks


def _backend(*, name: str = "t3-teatree", repos: tuple[str, ...] = ("souliane/teatree",)) -> OverlayBackends:
    config = MagicMock(spec=OverlayConfig)
    config.get_github_token = lambda: ""
    metadata = MagicMock(spec=MetadataHooks)
    metadata.get_followup_repos = lambda: list(repos)
    overlay = MagicMock(spec=OverlayBase)
    overlay.config = config
    bind_hooks(overlay, metadata)
    return OverlayBackends(
        name=name,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        overlay=overlay,
        identities=(),
    )


class TestSelfPrReviewScannerBuilder(TestCase):
    def test_a_factory_reviewed_repository_is_still_self_reviewed(self) -> None:
        with patch(
            "teatree.core.review.review_route.review_route_for_slug", return_value=ReviewedByFactory.THE_FACTORY
        ):
            scanner = _self_pr_review_scanner_for(_backend(repos=("acme/factory", "acme/reviewed")))
        assert isinstance(scanner, ClaudeSelfPrReviewScanner)
        assert scanner.repos == ("acme/factory", "acme/reviewed")

    def test_the_builder_returns_the_claude_scanner_over_the_forge_apis(self) -> None:
        scanner = _self_pr_review_scanner_for(_backend())
        assert isinstance(scanner, ClaudeSelfPrReviewScanner)
        assert scanner.repos == ("souliane/teatree",)
        assert scanner.overlay == "t3-teatree"
        assert isinstance(scanner.api, ForgeSelfPrApi)
        assert isinstance(scanner.api.gitlab, GitLabSelfPrApi)

    def test_overlay_without_python_class_returns_none(self) -> None:
        backend = OverlayBackends(
            name="t3-teatree",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=None,
            ready_labels=(),
            overlay=None,
        )
        assert _self_pr_review_scanner_for(backend) is None

    def test_overlay_with_no_followup_repos_returns_none(self) -> None:
        assert _self_pr_review_scanner_for(_backend(repos=())) is None
