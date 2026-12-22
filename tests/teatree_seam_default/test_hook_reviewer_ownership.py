from unittest.mock import create_autospec, patch

from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._declared_repos import declaring, reviewed

_OWNED = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_UNOWNED = "https://gitlab.com/example-group/shared/example-library/-/merge_requests/1"


class TestReviewerOwnership(TestCase):
    def test_every_colleague_merge_request_asked_of_the_reviewer_is_reviewed_whoever_wrote_it(self) -> None:
        host = create_autospec(CodeHostBackend, instance=True)
        host.list_review_requested_prs.return_value = [
            {
                "web_url": url,
                "author": {"username": "a-colleague"},
                "sha": "abc123",
                "state": "opened",
                "source_branch": "fix",
            }
            for url in (_OWNED, _UNOWNED)
        ]
        scanner = ReviewerPrsScanner(
            host=host,
            identities=("owner",),
            overlay_name=FACTORY_OVERLAY,
        )

        with (
            declaring([reviewed("example-library", "example-group/shared/example-library")]),
            patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
            patch(
                "teatree.core.overlay_loader.get_all_overlays",
                return_value={FACTORY_OVERLAY: get_overlay(FACTORY_OVERLAY)},
            ),
        ):
            signals = scanner.scan()

        assert [signal.kind for signal in signals] == ["reviewer_pr.unreviewed", "reviewer_pr.unreviewed"]
        assert [signal.payload["url"] for signal in signals] == [_OWNED, _UNOWNED]
