"""The review channel's one entry point keeps the admin's rule.

Driven through ``review_channel.send`` and the real ``SlackBotBackend`` wire, with only Slack's HTTP and the forge
faked: a refused message never reaches the wire.
"""

import datetime as dt
from collections.abc import Sequence
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import PullRequest, ReviewRequestPost, Ticket
from teatree.core.publishing.forge_head import ForgeHead, HeadVote
from teatree.core.review import review_channel
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.review_channel import (
    Kind,
    ReviewChannelMessage,
    ReviewChannelRefusedError,
    engaged_slack_ids,
    reask_exhausted,
    reask_gap,
    send,
)
from tests._expedite_kit import due_today
from tests._forge_heads import forge_head
from tests._overlay_hooks import stub_overlay
from tests._owner_aliases import OwnerNamedCase
from tests._review_group import REVIEW_REQUEST_MENTION, review_request_mention
from tests._review_nag_members import active_member
from tests.teatree_core.owner_dm.test_admin_post_contract import _bot
from tests.teatree_loop.test_review_nag_scanner import FakeHost, FakeSlack

_CHANNEL = "CREVIEW"
_ROOT = "1795000000.000100"
_MR = "https://gitlab.example/x/-/merge_requests/1"
_NOW = dt.datetime(2026, 11, 26, 14, 8, tzinfo=dt.UTC)


def _ts(moment: dt.datetime) -> str:
    return f"{moment.timestamp():.6f}"


def _bot_message(moment: dt.datetime) -> dict[str, str]:
    return {"ts": _ts(moment), "bot_id": "B0FACTORY", "text": "could you please have another look?"}


def _reminder(text: str = "<!subteam^S0REVIEWERS> could you please have another look?") -> ReviewChannelMessage:
    return ReviewChannelMessage(kind=Kind.REMINDER, channel=_CHANNEL, text=text, mr_urls=(_MR,), thread_ts=_ROOT)


def _thread(*ours: dt.datetime) -> list[dict[str, str]]:
    """The request and the reminders, all posted as the factory app, oldest first."""
    return [_bot_message(moment) for moment in ours]


class TestCadenceIsFibonacciDays:
    def test_the_gaps_are_one_two_three_five_eight_days(self) -> None:
        assert [reask_gap(count).days for count in range(7)] == [1, 2, 3, 5, 8, 13, 21]

    def test_a_last_gap_of_three_days_makes_the_next_due_five_days_later(self) -> None:
        assert reask_gap(2) == dt.timedelta(days=3)
        assert reask_gap(3) == dt.timedelta(days=5)

    def test_an_engineering_reminder_continues_34_55_and_onward(self) -> None:
        assert [reask_gap(count).days for count in range(7, 10)] == [34, 55, 89]
        assert not any(reask_exhausted(count) for count in range(50))

    def test_a_slow_repo_keeps_its_slower_schedule_and_ends_in_an_owner_card(self) -> None:
        assert [reask_gap(count, patient=True).days for count in range(7)] == [7, 7, 14, 21, 30, 30, 30]
        assert not reask_exhausted(3, patient=True)
        assert reask_exhausted(4, patient=True)

    def test_the_slower_schedule_follows_the_declared_base(self) -> None:
        assert [reask_gap(count, patient=True, base_days=3).days for count in range(6)] == [3, 3, 6, 9, 15, 24]
        assert not reask_exhausted(5, patient=True, base_days=3)

    def test_a_devops_repo_waits_longer_than_an_engineering_one(self) -> None:
        assert all(reask_gap(count, patient=True) > reask_gap(count) for count in range(5))


class TestOneMessagePerThreadPerDay(TestCase):
    def _send(self, slack: FakeSlack, message: ReviewChannelMessage, *, now: dt.datetime) -> list[str]:
        posted: list[str] = []
        send(message, messaging=slack, now=now, publish=lambda: posted.append("posted") or {"ok": True})
        return posted

    def test_a_second_post_fifteen_minutes_later_is_refused(self) -> None:
        first = _NOW - dt.timedelta(minutes=15)
        slack = FakeSlack(thread_replies=_thread(first - dt.timedelta(days=3), first))

        with pytest.raises(ReviewChannelRefusedError, match="less than 24 hours"):
            self._send(slack, _reminder(), now=_NOW)

    def test_expedited_ticket_allows_only_the_first_reminder_after_twelve_hours(self) -> None:
        PullRequest.objects.create(ticket=Ticket.objects.create(extra=due_today()), url=_MR, repo="x", iid="1")
        root = _NOW - dt.timedelta(hours=13)
        reminder = replace(_reminder(), thread_ts=_ts(root))
        slack = FakeSlack(thread_replies=_thread(root))
        with pytest.raises(ReviewChannelRefusedError):
            self._send(slack, reminder, now=root + dt.timedelta(hours=11))
        assert self._send(slack, reminder, now=_NOW) == ["posted"]
        ReviewRequestPost.objects.create(
            mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=reminder.thread_ts, nag_count=1, last_nag_at=_NOW
        )
        slack.thread_replies.extend(_thread(_NOW))
        with pytest.raises(ReviewChannelRefusedError):
            self._send(slack, reminder, now=_NOW + dt.timedelta(hours=25))

    def test_a_follow_up_the_same_day_is_refused_too(self) -> None:
        slack = FakeSlack(thread_replies=_thread(_NOW - dt.timedelta(hours=3)))
        follow_up = ReviewChannelMessage(
            kind=Kind.FOLLOW_UP, channel=_CHANNEL, text="Now ready for review.", mr_urls=(_MR,), thread_ts=_ROOT
        )

        with pytest.raises(ReviewChannelRefusedError):
            self._send(slack, follow_up, now=_NOW)

    def test_the_first_reminder_goes_out_a_day_after_the_request(self) -> None:
        slack = FakeSlack(thread_replies=_thread(_NOW - dt.timedelta(days=1, hours=1)))

        assert self._send(slack, _reminder(), now=_NOW) == ["posted"]

    def test_an_invalid_reply_time_does_not_change_the_reminder_schedule(self) -> None:
        replies = [*_thread(_NOW - dt.timedelta(days=1, hours=1)), {"ts": "inf", "bot_id": "B1"}]
        assert self._send(FakeSlack(thread_replies=replies), _reminder(), now=_NOW) == ["posted"]

    def test_follow_up_replies_observe_quiet_window_without_advancing_reminder_count(self) -> None:
        root = _NOW - dt.timedelta(days=3)
        follow_up = {"ts": _ts(_NOW - dt.timedelta(hours=25)), "bot_id": "B0FACTORY", "text": "Now ready."}
        reminder = replace(_reminder(), thread_ts=_ts(root))
        ReviewRequestPost.objects.create(mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=reminder.thread_ts)
        slack = FakeSlack(thread_replies=[*_thread(root), follow_up])

        assert self._send(slack, reminder, now=_NOW) == ["posted"]

    def test_devops_send_guard_observes_its_first_wait(self) -> None:
        root = _NOW - dt.timedelta(days=2)
        reminder = replace(_reminder(), thread_ts=_ts(root))
        ReviewRequestPost.objects.create(
            mr_url=_MR, overlay="review", slack_channel_id=_CHANNEL, slack_thread_ts=reminder.thread_ts
        )
        slack = FakeSlack(thread_replies=_thread(root))
        owner = stub_overlay(repo_owner_for_slug=lambda _slug: RepoOwner.DEVOPS)
        with patch.object(review_channel, "get_all_overlays", return_value={"review": owner}):
            with pytest.raises(ReviewChannelRefusedError, match="Fibonacci"):
                self._send(slack, reminder, now=_NOW)
            assert self._send(slack, reminder, now=root + dt.timedelta(days=7, seconds=1)) == ["posted"]

    def test_a_third_reminder_waits_three_days_after_the_second(self) -> None:
        second = _NOW - dt.timedelta(days=2)
        root = second - dt.timedelta(days=3)
        reminder = replace(_reminder(), thread_ts=_ts(root))
        ReviewRequestPost.objects.create(
            mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=reminder.thread_ts, nag_count=2, last_nag_at=second
        )
        slack = FakeSlack(thread_replies=_thread(root, second - dt.timedelta(days=2), second))

        with pytest.raises(ReviewChannelRefusedError, match="Fibonacci"):
            self._send(slack, reminder, now=_NOW)
        assert self._send(slack, reminder, now=second + dt.timedelta(days=3, hours=1)) == ["posted"]

    def test_an_unreadable_thread_refuses_the_post(self) -> None:
        slack = FakeSlack(raise_on_thread_read=RuntimeError("slack down"))

        with pytest.raises(ReviewChannelRefusedError, match="cannot be read"):
            self._send(slack, _reminder(), now=_NOW)


class TestOnlyReviewersAreNamed(TestCase):
    """Names come only from ``engaged_slack_ids`` (``ReviewChannelMessage.engaged``)."""

    def _send(self, text: str, *, kind: Kind = Kind.FOLLOW_UP, engaged: frozenset[str] = frozenset()) -> list[str]:
        posted: list[str] = []
        message = ReviewChannelMessage(
            kind=kind, channel=_CHANNEL, text=text, mr_urls=(_MR,), thread_ts=_ROOT, engaged=engaged
        )
        send(message, messaging=FakeSlack(), now=_NOW, publish=lambda: posted.append(text) or {"ok": True})
        return posted

    def test_no_mention_before_the_person_started_reviewing(self) -> None:
        with pytest.raises(ReviewChannelRefusedError, match="did not react, reply or review"):
            self._send("<@UPEER001> Comments addressed in abc12345.")

    def test_an_engaged_colleague_is_named(self) -> None:
        assert self._send("<@UPEER001> Comments addressed in abc12345.", engaged=frozenset({"UPEER001"}))

    def test_only_the_reviewer_is_named_not_a_second_person(self) -> None:
        with pytest.raises(ReviewChannelRefusedError, match="UOTHER01"):
            self._send("<@UPEER001> <@UOTHER01> Comments addressed.", engaged=frozenset({"UPEER001"}))

    def test_a_reminder_names_the_engaged_colleague(self) -> None:
        text = "<@UPEER001> could you please have another look?"

        assert self._send(text, kind=Kind.REMINDER, engaged=frozenset({"UPEER001"}))

    def test_a_reminder_cannot_name_the_configured_request_recipient_even_after_engagement(self) -> None:
        reminder = replace(
            _reminder(),
            text=f"{REVIEW_REQUEST_MENTION} could you please have another look?",
            engaged=frozenset({REVIEW_REQUEST_MENTION[2:-1]}),
            overlay="t3-teatree",
        )
        with (
            review_request_mention("t3-teatree"),
            pytest.raises(ReviewChannelRefusedError, match="configured request recipient"),
        ):
            send(reminder, messaging=FakeSlack(), now=_NOW, publish=lambda: {"ok": True})

    def test_a_review_request_names_nobody(self) -> None:
        posted: list[str] = []
        message = ReviewChannelMessage(
            kind=Kind.REQUEST,
            channel=_CHANNEL,
            text="<@UPEER001> please review",
            mr_urls=(_MR,),
            engaged=frozenset({"UPEER001"}),
        )

        with pytest.raises(ReviewChannelRefusedError, match="names nobody"):
            send(message, messaging=FakeSlack(), now=_NOW, publish=lambda: posted.append("x") or {"ok": True})

    def test_configured_request_recipient_is_only_allowed_as_the_first_mention(self) -> None:
        with (
            review_request_mention("t3-teatree"),
            pytest.raises(ReviewChannelRefusedError, match="names nobody"),
        ):
            send(
                ReviewChannelMessage(
                    kind=Kind.REQUEST,
                    channel=_CHANNEL,
                    text=f"Please review {REVIEW_REQUEST_MENTION}",
                    mr_urls=(_MR,),
                    overlay="t3-teatree",
                ),
                messaging=FakeSlack(),
                now=_NOW,
                publish=lambda: {"ok": True},
            )

    def test_the_review_group_is_mentioned_while_nobody_reviewed(self) -> None:
        assert self._send("<!subteam^S0REVIEWERS> could you please have another look?", kind=Kind.REMINDER)

    def test_a_broadcast_is_refused(self) -> None:
        with pytest.raises(ReviewChannelRefusedError, match="broadcast"):
            self._send("<!here> could you please have a look?", kind=Kind.REMINDER)


class TestTheWireRefusesEveryOtherPoster(TestCase):
    def setUp(self) -> None:
        super().setUp()
        channels = patch.object(review_channel, "review_channels", return_value=frozenset({_CHANNEL}))
        channels.start()
        self.addCleanup(channels.stop)

    def test_a_hand_post_to_the_review_channel_never_reaches_slack(self) -> None:
        backend, wire = _bot()

        for post in (backend.post_message, backend.post_routed):
            with pytest.raises(ReviewChannelRefusedError, match="never posted by hand"):
                post(channel=_CHANNEL, text="<@UPEER001> <@UOTHER> for today's tag", thread_ts=_ROOT)

        assert wire.texts() == []

    def test_a_post_to_another_channel_still_goes_out(self) -> None:
        backend, wire = _bot()

        backend.post_message(channel="CELSEWHERE", text="build finished", thread_ts="")

        assert wire.texts() == ["build finished"]

    def test_a_message_sent_through_the_module_goes_out(self) -> None:
        backend, wire = _bot()
        slack = FakeSlack(thread_replies=_thread(timezone.now() - dt.timedelta(days=2)))
        text = "<!subteam^S0REVIEWERS> could you please have another look?"

        send(
            _reminder(text),
            messaging=slack,
            publish=lambda: backend.post_message(channel=_CHANNEL, text=text, thread_ts=_ROOT),
        )

        assert wire.texts() == [text]

    def test_an_edit_that_adds_a_mention_is_refused(self) -> None:
        backend, wire = _bot()

        with pytest.raises(ReviewChannelRefusedError, match="edit"):
            backend.update_message(
                channel=_CHANNEL,
                ts=_ROOT,
                text="<@UPEER001> please look",
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "<@UPEER001> please look"}}],
            )

        assert wire.texts() == []


class TestWhoIsEngaged(OwnerNamedCase):
    """A reaction or a reply in the thread, or a review on the forge, engages a person."""

    _MEMBERS = (
        active_member("UPEER001", "peer"),
        active_member("UREACT01", "reactor"),
        active_member("UREPLY01", "replier"),
        active_member("UAUTH001", "author"),
        active_member("UOWNER01", "owner"),
        {**active_member("UBOT0001", "factory"), "is_bot": True},
    )

    def _engaged(
        self,
        replies: list[dict[str, object]],
        *,
        review_activity: Sequence[dict[str, object]] = (),
        approved_by: tuple[str, ...] = (),
    ) -> frozenset[str]:
        slack = FakeSlack(thread_replies=replies, members=list(self._MEMBERS))
        forge_head(
            _MR,
            ForgeHead("a" * 40, bool(approved_by), votes=tuple(HeadVote(name, current=True) for name in approved_by)),
        )
        host = FakeHost(author="author", review_activity=list(review_activity), approved_by=list(approved_by))
        post = ReviewRequestPost(mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=_ROOT)
        with patch.object(review_channel, "resolve_user_id", return_value="UOWNER01"):
            return engaged_slack_ids(messaging=slack, host=host, post=post)

    def test_a_colleague_who_only_reacted_is_engaged(self) -> None:
        root = {"ts": _ROOT, "user": "UOWNER01", "reactions": [{"name": "eyes", "users": ["UREACT01"], "count": 1}]}

        assert self._engaged([root]) == {"UREACT01"}

    def test_a_colleague_who_replied_is_engaged(self) -> None:
        assert self._engaged([{"ts": _ROOT, "user": "UOWNER01"}, {"ts": "1795000001.0", "user": "UREPLY01"}]) == {
            "UREPLY01"
        }

    def test_a_forge_reviewer_is_engaged(self) -> None:
        activity = [{"author": {"username": "peer"}, "body": "one question"}]

        assert self._engaged([{"ts": _ROOT, "user": "UOWNER01"}], review_activity=activity) == {"UPEER001"}

    def test_nobody_engaged_names_nobody(self) -> None:
        assert self._engaged([{"ts": _ROOT, "user": "UOWNER01"}]) == frozenset()

    def test_a_colleague_whose_approval_stands_is_never_named(self) -> None:
        root = {"ts": _ROOT, "user": "UOWNER01", "reactions": [{"name": "eyes", "users": ["UPEER001"], "count": 1}]}
        assert self._engaged([root], approved_by=("peer",)) == frozenset()

    def test_the_factory_the_owner_the_author_and_slackbot_never_count(self) -> None:
        reactions = [{"name": "eyes", "users": ["UBOT0001", "UOWNER01", "UAUTH001", "USLACKBOT"], "count": 4}]
        replies = [
            {"ts": _ROOT, "user": "UOWNER01", "reactions": reactions},
            {"ts": "1795000001.0", "user": "UBOT0001", "bot_id": "B1"},
            {"ts": "1795000002.0", "user": "UAUTH001"},
            {"ts": "1795000003.0", "user": "USLACKBOT"},
        ]
        activity = [{"author": {"username": "author"}, "body": "self note"}]

        assert self._engaged(replies, review_activity=activity) == frozenset()
