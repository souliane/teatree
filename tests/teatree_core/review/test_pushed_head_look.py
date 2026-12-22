"""A new head on an open own MR gets one review on that MR, whether a push or the next tick sees it first."""

import datetime as dt
import os
from unittest.mock import patch

from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import MRReviewLock, ReviewVerdict, Task, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.review.pushed_head_look import look_at_pushed_head
from teatree.deployment_mode import AUTO_TICKETS_SETTING
from teatree.loop.phases import act_phase
from teatree.loop.tick import TickReport
from tests.factories import PullRequestFactory, waive_rubric
from tests.teatree_agents.test_review_envelope_recorder import _envelope
from tests.teatree_core._self_review_helpers import completed_self_review
from tests.teatree_core.conftest import seed_merge_safe_verdict
from tests.teatree_loop.test_own_mr_fix_rounds import (
    _BOT,
    _HEAD_ONE,
    _HEAD_TWO,
    _MR_URL,
    _SLUG,
    _Forge,
    _merge_request,
    _OwnMergeRequestCase,
    _ship_scanner,
)

_SECOND_SLUG = "acme/gadgets"
_SECOND_URL = f"https://gitlab.com/{_SECOND_SLUG}/-/merge_requests/8"
_SECOND_HEAD = "e" * 40


def _dispatches(slug: str = _SLUG, pr_id: int = 7) -> list[AutoReviewDispatch]:
    return list(AutoReviewDispatch.objects.filter(slug=slug, pr_id=pr_id).order_by("pk"))


class TestAHeadNoHookAnnounced(_OwnMergeRequestCase):
    """A hand push runs no hook: the ship loop's own-MR scan is what sees the new head."""

    def setUp(self) -> None:
        super().setUp()
        self.verdict = "green"

    def test_the_next_tick_arms_one_review_of_the_new_head_on_its_merge_request_and_the_tick_after_none(self) -> None:
        self.tick(sha=_HEAD_TWO)
        self.tick(sha=_HEAD_TWO)

        [dispatch] = _dispatches()
        assert (dispatch.head_sha, dispatch.task.status) == (_HEAD_TWO, Task.Status.PENDING)

    def test_a_head_already_reviewed_gets_no_review_from_the_tick(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=_HEAD_TWO)

        self.tick(sha=_HEAD_TWO)

        assert _dispatches() == []

    def test_a_push_then_the_tick_on_the_same_head_arm_one_review(self) -> None:
        look_at_pushed_head(self.ticket, _MR_URL, _HEAD_TWO)
        self.tick(sha=_HEAD_TWO)

        assert len(_dispatches()) == 1

    def test_a_review_that_ended_without_a_verdict_is_not_armed_again_while_its_claim_stands(self) -> None:
        self.tick(sha=_HEAD_TWO)
        [dispatch] = _dispatches()
        Task.objects.filter(pk=dispatch.task_id).update(status=Task.Status.FAILED)

        self.tick(sha=_HEAD_TWO)
        self.tick(sha=_HEAD_TWO)

        [dispatch] = _dispatches()
        assert dispatch.attempts == 1
        assert not Task.objects.filter(phase="reviewing", status=Task.Status.PENDING).exists()

    def test_a_ticket_owned_merge_request_is_reviewed_where_the_instance_opens_no_ticket_for_own_reviews(self) -> None:
        self.enterContext(patch.dict(os.environ, {AUTO_TICKETS_SETTING: "intake"}))

        self.tick(sha=_HEAD_TWO)

        assert [dispatch.head_sha for dispatch in _dispatches()] == [_HEAD_TWO]

    def test_a_merge_request_past_its_review_round_cap_gets_no_review_of_a_new_head(self) -> None:
        for spent in ("1", "2", "3"):
            seed_merge_safe_verdict(slug=_SLUG, pr_id=7, sha=spent * 40)

        with patch("teatree.core.review.review_arming.notify_user") as told:
            self.tick(sha=_HEAD_TWO)

        assert [dispatch for dispatch in _dispatches() if dispatch.head_sha == _HEAD_TWO] == []
        told.assert_called_once()

    def test_a_ticket_whose_retro_is_recorded_gets_no_review_of_a_new_head(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.RETRO_RECORDED)

        self.tick(sha=_HEAD_TWO)

        assert _dispatches() == []


class TestTheHeadOfTheTicketsOtherRepository(_OwnMergeRequestCase):
    """Each merge request's review runs on that merge request, so a second repository's head never waits."""

    def setUp(self) -> None:
        super().setUp()
        self.verdict = "green"
        waive_rubric(self.ticket)
        PullRequestFactory(ticket=self.ticket, url=_SECOND_URL, repo=_SECOND_SLUG, iid="8", overlay="t3-teatree")
        gone = AutoReviewDispatch.enqueue(
            slug=_SECOND_SLUG, pr_id=8, head_sha=_SECOND_HEAD, pr_url=_SECOND_URL, overlay="t3-teatree"
        )
        assert gone is not None
        expired = timezone.now() - dt.timedelta(hours=1)
        Task.objects.filter(pk=gone.task_id).update(status=Task.Status.FAILED)
        AutoReviewDispatch.objects.filter(pk=gone.pk).update(deadline=expired)
        MRReviewLock.objects.filter(slug=_SECOND_SLUG, pr_id=8).update(deadline=expired)
        AutoReviewDispatch.enqueue(slug=_SLUG, pr_id=7, head_sha=_HEAD_ONE, pr_url=_MR_URL, overlay="t3-teatree")

    def tick_both(self) -> None:
        second = _merge_request(author=_BOT, sha=_SECOND_HEAD, merge_fields={"iid": 8, "web_url": _SECOND_URL})
        forge = _Forge([_merge_request(author=_BOT, sha=_HEAD_ONE), second])
        report = TickReport(started_at=timezone.now())
        report.signals.extend(_ship_scanner(forge, verdict=lambda _url: self.verdict, facts=self.facts).scan())
        act_phase(report)

    def test_its_head_whose_reviewer_is_gone_is_reviewed_once_and_the_verdict_resolves_its_claim(self) -> None:
        self.tick_both()
        [second] = _dispatches(_SECOND_SLUG, 8)
        assert (second.attempts, second.task.status) == (2, Task.Status.PENDING)

        second.task.claim(claimed_by="headless-reviewer")
        attempt = record_result_envelope(second.task, _envelope(reviewed_sha=_SECOND_HEAD), phase="reviewing")
        self.tick_both()

        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(slug=_SECOND_SLUG, pr_id=8, reviewed_sha=_SECOND_HEAD).exists()
        second.refresh_from_db()
        assert (second.state, second.attempts) == (AutoReviewDispatch.State.RESOLVED, 2)
        assert [len(_dispatches()), len(_dispatches(_SECOND_SLUG, 8))] == [1, 1]
