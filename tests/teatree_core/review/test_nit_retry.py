"""A nit publication left pending or failed at a head is published again; one that landed or never started is not."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX
from teatree.core.models import ReviewVerdict, Ticket
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import nit_publication_status, publish_nits_with_marker
from teatree.core.review.nit_retry import retry_owed_nits, review_nit_points
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

_MR = "https://gitlab.com/org/repo/-/merge_requests/7"
_HEAD = "d" * 40
_NIT = {"severity": "low", "kind": "nit", "summary": "Rename the helper.", "file": "a.py", "line": 3}
_POINT = NitPoint("a.py", 3, "Rename the helper.")
_REWORDED = NitPoint("a.py", 3, "Name the helper after its result.")


class TestRetryOwedNits(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.REVIEWER, issue_url=_MR)
        self.track = self.enterContext(
            patch("teatree.core.review.nit_publish.track_nits", return_value=NitReceipt(("thread-1",), _HEAD))
        )
        self.enterContext(patch("teatree.core.review.nit_publish.get_backend_provider"))
        self.enterContext(patch("teatree.core.review.nit_publish.get_overlay_for_ticket"))
        seed_permitting_posture()

    def _mark(self, status: str) -> None:
        self.ticket.merge_extra(merge_into_dicts={"nit_publication": {_HEAD: {"status": status}}})

    def _verdict(self, *, sha: str = _HEAD, reviewer: str = "cold-reviewer") -> None:
        ReviewVerdict.objects.create(
            ticket=self.ticket,
            slug="org/repo",
            pr_id=7,
            reviewed_sha=sha,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity=reviewer,
            reviewer_identity_normalized=reviewer,
            findings=[_NIT],
            blast_class="logic",
            gh_verify_result="green",
        )

    def test_a_pending_or_failed_publication_is_published_again(self) -> None:
        for status in ("pending", "failed"):
            with self.subTest(status=status):
                self._mark(status)

                assert retry_owed_nits(self.ticket, _HEAD, (_POINT,), pr_url=_MR)
                assert nit_publication_status(self.ticket, _HEAD) == "published"

    def test_a_landed_or_never_started_publication_is_left_alone(self) -> None:
        for status in ("", "published"):
            with self.subTest(status=status):
                if status:
                    self._mark(status)

                assert not retry_owed_nits(self.ticket, _HEAD, (_POINT,), pr_url=_MR)
        self.track.assert_not_called()

    def test_the_nits_of_the_reviews_at_the_head_are_each_retried_once(self) -> None:
        self._verdict()
        self._verdict(reviewer="second-reviewer")
        self._verdict(sha="e" * 40)

        assert review_nit_points(self.ticket, _HEAD) == (_POINT,)

    def test_a_colleague_review_nit_post_the_gate_still_holds_is_not_attempted(self) -> None:
        seed_forbidding_posture()
        self._mark("pending")

        with pytest.raises(NitLaneError):
            retry_owed_nits(self.ticket, _HEAD, (_POINT,), pr_url=_MR)

        self.track.assert_not_called()
        assert nit_publication_status(self.ticket, _HEAD) == "pending"

    def test_a_failed_publication_is_attempted_again_whatever_the_gate_says(self) -> None:
        seed_forbidding_posture()
        self._mark("failed")

        assert retry_owed_nits(self.ticket, _HEAD, (_POINT,), pr_url=_MR)

        self.track.assert_called_once()
        assert nit_publication_status(self.ticket, _HEAD) == "published"

    def test_a_publication_refused_for_its_wording_is_attempted_again_only_once_its_text_changes(self) -> None:
        self.track.side_effect = NitLaneError(f"{COMMENT_CHECK_PREFIX}the nit names no line of the diff")
        with pytest.raises(NitLaneError):
            publish_nits_with_marker(self.ticket, _HEAD, (_POINT,), pr_url=_MR)
        self.track.reset_mock(side_effect=True)

        assert not retry_owed_nits(self.ticket, _HEAD, (_POINT,), pr_url=_MR)
        self.track.assert_not_called()

        assert retry_owed_nits(self.ticket, _HEAD, (_REWORDED,), pr_url=_MR)
        self.track.assert_called_once()
        assert nit_publication_status(self.ticket, _HEAD) == "published"
