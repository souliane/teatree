import logging
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from django.test import SimpleTestCase, TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.gates.critic_gate import CriticRecorder
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE
from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX
from teatree.core.models import Ticket
from teatree.core.review.nit_lane import NIT_HEAD_MOVED, NitLaneError, NitPoint, _target
from teatree.core.review.nit_publish import nit_publication_status, publish_review_nits_with_recovery

HEAD = "a" * 40
PR_URL = "https://github.com/example/project/pull/9"
POINTS = (NitPoint("app.py", 1, "Rename helper"),)


def _unreadable_head_error() -> NitLaneError:
    error = NitLaneError("NIT review head could not be read from the forge")
    error.head_unreadable = True
    return error


def _host_reading(live_head: str) -> MagicMock:
    host = create_autospec(CodeHostBackend, instance=True)
    host.fetch_live_head_sha.return_value = live_head
    return host


class TestAnUnreadableNitHeadIsDistinctFromAMovedHead(SimpleTestCase):
    def test_an_unreadable_head_raises_the_lane_error_marked_unreadable(self) -> None:
        with pytest.raises(NitLaneError) as raised:
            _target(_host_reading(HEAD_SHA_UNREADABLE), PR_URL, HEAD, POINTS)

        assert raised.value.head_unreadable is True
        assert str(raised.value) == "NIT review head could not be read from the forge"

    def test_a_head_that_moved_raises_the_lane_error_unmarked(self) -> None:
        with pytest.raises(NitLaneError) as raised:
            _target(_host_reading("b" * 40), PR_URL, HEAD, POINTS)

        assert str(raised.value) == NIT_HEAD_MOVED
        assert not getattr(raised.value, "head_unreadable", False)


class TestACriticDefersNitsWhenTheHeadCannotBeRead(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/issues/7")

    def publish(self, error: NitLaneError) -> None:
        recorder = CriticRecorder(ticket=self.ticket, transition="merge", head_sha=HEAD)
        with (
            patch("teatree.core.review.nit_publish.critic_nits", return_value=POINTS),
            patch("teatree.core.review.nit_publish.pr_url_for_nits", return_value=PR_URL),
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=error),
        ):
            recorder._publish_nits(self.ticket, MagicMock())

    def status(self) -> str:
        return nit_publication_status(Ticket.objects.get(pk=self.ticket.pk), HEAD)

    def test_the_unreadable_error_is_logged_as_deferred_and_swallowed(self) -> None:
        with self.assertLogs("teatree.core.gates.critic_gate", level=logging.WARNING) as logged:
            self.publish(_unreadable_head_error())

        assert logged.output == [
            (
                f"WARNING:teatree.core.gates.critic_gate:NIT publication for ticket {self.ticket.pk} at {HEAD}"
                " deferred; the merge gate retries it: NIT review head could not be read from the forge"
            )
        ]
        assert self.status() == "failed"

    def test_a_moved_head_is_logged_and_left_to_the_merge_gate_retry(self) -> None:
        with self.assertLogs("teatree.core.gates.critic_gate", level=logging.WARNING) as logged:
            self.publish(NitLaneError(NIT_HEAD_MOVED))

        assert NIT_HEAD_MOVED in logged.output[0]
        assert self.status() == "failed"

    def test_a_comment_check_refusal_still_refuses_the_verdict_so_the_critic_can_revise_the_nit(self) -> None:
        refusal = f"{COMMENT_CHECK_PREFIX}project chatter; revise the NIT and retry this head"

        with pytest.raises(NitLaneError, match="revise the NIT"):
            self.publish(NitLaneError(refusal))

        assert self.status() == "failed"


class TestAReviewDefersNitsWhenTheHeadCannotBeRead(SimpleTestCase):
    def publish(self, error: NitLaneError) -> str:
        ticket = MagicMock(pk=7)
        target = MagicMock(head_sha=HEAD)
        with (
            patch("teatree.core.review.nit_publish.review_nits", return_value=POINTS),
            patch("teatree.core.review.nit_publish._attributable_pr_url", return_value=PR_URL),
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=error),
        ):
            return publish_review_nits_with_recovery(ticket, target.head_sha, [])

    def test_the_unreadable_error_is_logged_as_deferred_and_reports_no_refusal(self) -> None:
        with self.assertLogs("teatree.core.review.nit_publish", level=logging.WARNING) as logged:
            assert self.publish(_unreadable_head_error()) == ""

        assert "deferred; the merge gate retries it" in logged.output[0]

    def test_any_other_lane_error_is_still_reported_as_a_refusal(self) -> None:
        assert self.publish(NitLaneError(NIT_HEAD_MOVED)) == f"review NIT publication refused: {NIT_HEAD_MOVED}"
