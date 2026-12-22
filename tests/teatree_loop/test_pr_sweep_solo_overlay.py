"""The pr_sweep scanner the loop builds for an overlay: the CLEAR-skipping bypass is for factory-reviewed repos only.

A direct ``gh pr merge`` that skips the per-diff CLEAR is allowed per repository, only on a factory-reviewed
one; anywhere else the merge keeps the CLEAR path, so a merge request merges only after an independent
verdict and the agent never self-approves its own.
"""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.review.review_route import ReviewedByFactory
from teatree.loop.scanner_factories import _pr_sweep_scanner_for


def _backend(
    *,
    name: str,
    repos: tuple[str, ...] = ("acme/repo",),
    identities: tuple[str, ...] = (),
) -> OverlayBackends:
    config = MagicMock(spec=OverlayConfig)
    config.get_github_token = lambda: ""
    metadata = MagicMock(spec=MetadataHooks)
    metadata.get_followup_repos = lambda: list(repos)
    overlay = MagicMock(spec=OverlayBase)
    overlay.config = config
    overlay.get_followup_repos = metadata.get_followup_repos
    return OverlayBackends(
        name=name,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        overlay=overlay,
        identities=identities,
    )


class TestPrSweepSoloOverlayGate(TestCase):
    def test_a_repo_the_factory_does_not_review_itself_keeps_the_clear_path(self) -> None:
        scanner = _pr_sweep_scanner_for(_backend(name="t3-teatree"), slack_user_id="")
        assert scanner is not None
        assert not scanner.is_solo("acme/repo")
        assert scanner.auto_review_dispatch is False
        assert scanner.review_dispatcher is None

    def test_only_factory_reviewed_repos_can_use_the_solo_path(self) -> None:
        with patch("teatree.loop.scanner_factories.review_route_for_slug", return_value=ReviewedByFactory.THE_FACTORY):
            scanner = _pr_sweep_scanner_for(_backend(name="t3-teatree"), slack_user_id="")
        assert scanner is not None
        assert scanner.is_solo("acme/repo")

    def test_each_repo_is_decided_alone_so_a_non_exempt_one_leaves_the_exempt_one_solo(self) -> None:
        backend = _backend(name="t3-teatree", repos=("acme/Exempt", "acme/product"))
        with patch(
            "teatree.loop.scanner_factories.review_route_for_slug",
            side_effect=lambda slug, **_: ReviewedByFactory.THE_FACTORY if slug.casefold() == "acme/exempt" else None,
        ):
            scanner = _pr_sweep_scanner_for(backend, slack_user_id="")
        assert scanner is not None
        assert scanner.is_solo("acme/Exempt")
        assert not scanner.is_solo("acme/product")

    def test_self_identities_threaded_from_backend(self) -> None:
        """The operator's identity set is wired so the review-arm is own-PR scoped.

        ``backend.identities`` (the multi-alias self set) must reach the
        scanner — without it ``pr_authored_by_self`` has no identity set to
        match against and (fail-closed) would arm nothing.
        """
        backend = _backend(name="t3-teatree", identities=("souliane", "souliane-alt"))
        scanner = _pr_sweep_scanner_for(backend, slack_user_id="")
        assert scanner is not None
        assert scanner.self_identities == ("souliane", "souliane-alt")
