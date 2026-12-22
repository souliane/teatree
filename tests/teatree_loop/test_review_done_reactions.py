"""The review-DONE reaction goes on the request message of every reviewed merge request, whoever authored it.

Driven through ``emit_review_done_reactions`` and the scanner's approval sync with the ledger rows real and only the
Slack transport replaced.
"""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.models import (
    ModeOverride,
    OutboundClaim,
    ReviewRequestPost,
    ReviewVerdict,
    ScannedBroadcast,
    SendAudit,
    Session,
    Task,
    Ticket,
)
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError, register_forge_head_reader
from teatree.loop.colleague_selection import colleague_jobs_selected
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.review_done_reactions import emit_review_done_reactions
from teatree.loop.scanners.review_done_ack import ReviewDoneAckScanner
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.loop.scanners.slack_broadcast_connect import OutcomeReactor
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.types import APPROVAL_CHECK_EMOJI, RawAPIDict
from tests._forge_heads import forge_blockers, forge_shows
from tests._owner_aliases import register_owner_aliases
from tests._send_gate import allow_slack_channels
from tests._slack_reaction_wire import FakeSlackWire
from tests.teatree_core._on_behalf_gate_helpers import posture_permits_cm, seed_away_posture, seed_permitting_posture
from tests.teatree_loop._message_fakes import FetchesOneMessage

_SLUG = "team/project"
_PR_ID = 67
_MR = f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_CHANNEL = "C0REVIEW"
_TS = "1779990001.000001"
_RECEIPT = "teatree.core.on_behalf_egress.notify_user_on_behalf_post"


@dataclass
class _Messaging(FetchesOneMessage):
    user_id: str = "U0DEMOUSER1"
    routed: list[tuple[str, str, str]] = field(default_factory=list)
    answer: RawAPIDict = field(default_factory=lambda: {"ok": True})

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": "U0FACTORYBOT"}

    def react_routed(self, *, channel: str, ts: str, emoji: str, **_kwargs: Any) -> RawAPIDict:
        self.routed.append((channel, ts, emoji))
        return self.answer


class TestEveryRequestMessageGetsTheReaction(TestCase):
    def setUp(self) -> None:
        self.enterContext(posture_permits_cm())
        allow_slack_channels(_CHANNEL)
        register_owner_aliases(*["alice", "factory-bot"])
        ReviewRequestPost.objects.create(mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=_TS)
        forge_shows(_MR, reviewed_by_factory=True)
        self.messaging = _Messaging()

    def _emit(self, *, receipt: bool = True) -> list[str]:
        return emit_review_done_reactions(slug=_SLUG, pr_id=_PR_ID, messaging=self.messaging, receipt=receipt)

    def test_no_forge_lookup_stands_between_a_review_and_its_reaction(self) -> None:
        with patch("teatree.core.backend_factory.code_host_from_overlay", side_effect=RuntimeError("forge down")):
            assert self._emit() == ["eyes"]

        assert self.messaging.routed == [(_CHANNEL, _TS, "eyes")]
        assert OutboundClaim.objects.filter(kind=OutboundClaim.Kind.SLACK_REACTION).count() == 1

    def test_every_repository_gets_the_reaction(self) -> None:
        for number, slug in enumerate(
            ("org/factory/example-factory", "org/factory/billingapi", "org/example-product"), start=1
        ):
            with self.subTest(slug):
                ts = f"1780000000.00000{number}"
                mr_url = f"https://gitlab.example.com/{slug}/-/merge_requests/{number}"
                ReviewRequestPost.objects.create(mr_url=mr_url, slack_channel_id=_CHANNEL, slack_thread_ts=ts)
                forge_shows(mr_url, reviewed_by_factory=True)

                posted = emit_review_done_reactions(slug=slug, pr_id=number, messaging=self.messaging)

                assert posted == ["eyes"]
                assert (_CHANNEL, ts, "eyes") in self.messaging.routed

    def test_a_second_emission_adds_nothing(self) -> None:
        assert self._emit() == ["eyes"]

        with self.assertLogs("teatree.loop.review_done_reactions", level="INFO") as logs:
            assert self._emit() == []

        assert self.messaging.routed == [(_CHANNEL, _TS, "eyes")]
        assert any(":eyes: already" in line for line in logs.output)

    def test_a_colleagues_identical_emoji_does_not_stop_the_factorys_own(self) -> None:
        self.messaging.message = {"reactions": [{"name": "eyes", "users": ["U0COLLEAGUE"], "count": 1}]}

        assert self._emit() == ["eyes"]
        assert self._emit() == []

        assert self.messaging.routed == [(_CHANNEL, _TS, "eyes")]
        assert OutboundClaim.objects.filter(kind=OutboundClaim.Kind.SLACK_REACTION).count() == 1

    def test_a_request_posted_after_the_review_gets_the_reaction_on_the_next_tick(self) -> None:
        ReviewRequestPost.objects.all().delete()
        assert self._emit() == []

        ReviewRequestPost.objects.create(mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=_TS)

        assert self._emit() == ["eyes"]
        assert self.messaging.routed == [(_CHANNEL, _TS, "eyes")]

    def test_a_gitlab_only_request_logs_the_missing_message_once_per_merge_request(self) -> None:
        ReviewRequestPost.objects.all().delete()
        missing = "no review-request message is tracked"

        with self.assertLogs("teatree.loop.review_done_reactions", level="DEBUG") as logs:
            for _tick in range(3):
                assert self._emit() == []

        assert [record.levelname for record in logs.records if missing in record.getMessage()] == [
            "INFO",
            "DEBUG",
            "DEBUG",
        ]
        assert self.messaging.routed == []

    def test_a_passing_refusal_is_retried_and_warned_once_and_a_refusal_for_good_is_never_sent_again(self) -> None:
        self.messaging.answer = {"ok": False, "error": "ratelimited"}

        with self.assertLogs("teatree.loop.review_done_reactions", level="DEBUG") as logs:
            for _tick in range(2):
                assert self._emit() == []

            self.messaging.answer = {"ok": False, "error": "not_in_channel"}
            for _tick in range(3):
                assert self._emit() == []

        assert len(self.messaging.routed) == 3
        retried = [record.levelname for record in logs.records if "ratelimited" in record.getMessage()]
        assert retried == ["WARNING", "DEBUG"]
        assert [record.levelname for record in logs.records if "not_in_channel" in record.getMessage()] == ["WARNING"]

    def test_the_owner_gets_a_receipt_unless_the_caller_asks_for_none(self) -> None:
        with patch(_RECEIPT) as receipt:
            assert self._emit(receipt=False) == ["eyes"]
        assert receipt.call_count == 0

        ReviewRequestPost.objects.all().update(slack_thread_ts="1780000000.000009")
        with patch(_RECEIPT) as receipt:
            assert self._emit() == ["eyes"]
        assert receipt.call_count == 1


_HEAD, _NEW_HEAD = "a" * 40, "b" * 40
_BOT, _OWNER = "U0FACTORYBOT", "U0ADMIN"


def _reviewer_ticket_delivered(url: str) -> None:
    ticket, _ = Ticket.objects.update_or_create(
        issue_url=url, defaults={"overlay": "team-overlay", "role": Ticket.Role.REVIEWER}
    )
    session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
    Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)


class TestAReviewDoneReactionThePresetHolds(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        seed_away_posture(COLLEAGUE_PR_REVIEW)
        allow_slack_channels(_CHANNEL)
        register_owner_aliases(*["alice", "factory-bot"])
        ReviewRequestPost.objects.create(mr_url=_MR, slack_channel_id=_CHANNEL, slack_thread_ts=_TS)
        forge_shows(_MR, reviewed_by_factory=True)
        self.enterContext(patch(_RECEIPT))
        self.messaging = _Messaging()

    def _emit(self) -> list[str]:
        return emit_review_done_reactions(slug=_SLUG, pr_id=_PR_ID, messaging=self.messaging)

    def test_is_refused_once_and_goes_out_once_the_preset_lets_it(self) -> None:
        for _tick in range(3):
            assert self._emit() == []

        [refusal] = OutboundClaim.objects.filter(kind=OutboundClaim.Kind.SLACK_REACTION)
        assert (refusal.drift_detected, SendAudit.objects.count(), self.messaging.routed) == (True, 1, [])

        seed_permitting_posture()

        assert self._emit() == ["eyes"]
        assert self.messaging.routed == [(_CHANNEL, _TS, "eyes")]


class TestTheReviewDoneReactionsComeOffOnceTheReviewIsSettled(TestCase):
    """The bot's eyes and question are true or come off: ``docs/blueprint/review-flow.md``."""

    preset = "present"

    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override(self.preset, reason="the preset this test exercises")
        allow_slack_channels(_CHANNEL)
        self.enterContext(patch(_RECEIPT))
        ScannedBroadcast.objects.create(channel=_CHANNEL, slack_ts=_TS, mr_urls=[_MR])
        forge_shows(_MR, reviewed_by_factory=True, head=_HEAD, verdict=ReviewVerdict.Verdict.HOLD)
        forge_blockers(_MR)
        self.wire = FakeSlackWire(_TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.backend = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0SELF"
        )

    def emit(self) -> list[str]:
        return emit_review_done_reactions(slug=_SLUG, pr_id=_PR_ID, messaging=self.backend)

    def sync(self, approvals: list[bool | None]) -> None:
        OutcomeReactor(self.backend).sync_approval_check(
            _CHANNEL, _TS, approvals, linked=1, message=self.wire.scanned(), target=_MR
        )

    def review_done_reactors(self) -> list[str]:
        return [*self.wire.reactors("eyes"), *self.wire.reactors("question")]

    def test_the_bot_places_them(self) -> None:
        assert self.emit() == ["eyes", "question"]

        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_a_hold_with_no_blocker_posted_on_the_merge_request_gets_no_reaction(self) -> None:
        forge_shows(_MR, head=_HEAD)

        assert self.emit() == []

        assert self.review_done_reactors() == []

    def test_a_hold_whose_only_posted_comment_is_a_nit_gets_no_reaction(self) -> None:
        forge_blockers(_MR, posted=0)

        assert self.emit() == []

        assert self.review_done_reactors() == []

    def test_both_come_off_once_the_blockers_are_no_longer_on_the_merge_request(self) -> None:
        self.emit()
        forge_shows(_MR, head=_HEAD)

        self.sync([False])

        assert self.review_done_reactors() == []

    def test_they_stay_when_the_author_resolves_the_blocker_thread_without_a_push(self) -> None:
        self.emit()
        forge_blockers(_MR, still_open=False)

        self.sync([False])

        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_a_question_stays_while_the_notes_cannot_all_be_read(self) -> None:
        self.emit()
        forge_blockers(_MR, posted=None)

        self.sync([False])

        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_a_forge_that_answers_once_then_fails_decides_nothing_and_never_raises(self) -> None:
        self.emit()
        answers = iter([ForgeHead(_HEAD, approved_at_head=False, threads=())])

        def answers_once(url: str) -> ForgeHead:
            if (head := next(answers, None)) is None:
                raise ForgeHeadUnreadableError(url)
            return head

        register_forge_head_reader(answers_once)

        self.sync([False])

        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_they_stay_while_the_review_stands_at_the_head(self) -> None:
        self.emit()

        self.sync([False])

        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_an_approval_takes_them_off(self) -> None:
        self.emit()
        forge_shows(_MR, approved=True, head=_HEAD)
        forge_blockers(_MR)

        self.sync([True])

        assert self.review_done_reactors() == []
        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == ([_BOT] if self.preset == "present" else [])
        assert not OutboundClaim.objects.filter(idempotency_key__endswith=":eyes", undone_at__isnull=True).exists()

    def test_a_merge_takes_them_off(self) -> None:
        self.emit()
        forge_shows(_MR, merged=True, head=_HEAD)
        forge_blockers(_MR)

        self.sync([None])

        assert self.review_done_reactors() == []

    def test_a_new_head_takes_them_off(self) -> None:
        self.emit()
        forge_shows(_MR, head=_NEW_HEAD)

        self.sync([False])

        assert self.review_done_reactors() == []

    def test_a_hold_recorded_at_a_new_head_before_the_sync_still_retires_the_old_reviews_reactions(self) -> None:
        self.emit()
        forge_shows(_MR, reviewed_by_factory=True, head=_NEW_HEAD, verdict=ReviewVerdict.Verdict.HOLD)
        forge_blockers(_MR)

        self.sync([False])
        assert self.review_done_reactors() == []

        _reviewer_ticket_delivered(_MR)
        ReviewDoneAckScanner(messaging=self.backend).scan()
        self.sync([False])
        assert self.review_done_reactors() == [_BOT, _BOT]

    def test_a_pass_recorded_at_a_new_head_leaves_only_its_own_eyes(self) -> None:
        self.emit()
        forge_shows(_MR, reviewed_by_factory=True, head=_NEW_HEAD)

        self.sync([False])
        assert self.review_done_reactors() == []

        assert self.emit() == ["eyes"]
        assert self.wire.reactors("eyes") == [_BOT]
        assert self.wire.reactors("question") == []

    def test_once_settled_a_later_review_ack_does_not_put_them_back(self) -> None:
        self.emit()
        forge_shows(_MR, approved=True, head=_HEAD)
        forge_blockers(_MR)
        self.sync([True])

        assert self.emit() == []

        assert self.review_done_reactors() == []

    def test_somebody_elses_eyes_are_left_alone(self) -> None:
        self.wire.message["reactions"] = [{"name": "eyes", "users": ["U0ADMIN"]}]
        forge_shows(_MR, approved=True, head=_HEAD)

        self.sync([True])

        assert self.wire.reactors("eyes") == ["U0ADMIN"]
        assert ("reactions.remove", _BOT) not in self.wire.calls


class TestTheReviewDoneReactionsOfABotThatSpeaksOnlyToItsOwner(TestCase):
    """The bot sits in no colleague channel, so the owner's own token places and takes back the factory's ticks."""

    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("present", reason="the preset this test exercises")
        allow_slack_channels(_CHANNEL)
        self.enterContext(patch(_RECEIPT))
        ScannedBroadcast.objects.create(channel=_CHANNEL, slack_ts=_TS, mr_urls=[_MR])
        forge_shows(_MR, reviewed_by_factory=True, head=_HEAD)
        self.wire = FakeSlackWire(_TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.backend = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-user", user_id=_OWNER, dm_channel_id="D0SELF", owner_dm_only=True
        )

    def approve_and_sync(self) -> None:
        forge_shows(_MR, approved=True, head=_HEAD)
        OutcomeReactor(self.backend).sync_approval_check(
            _CHANNEL, _TS, [True], linked=1, message=self.wire.scanned(), target=_MR
        )

    def test_its_eyes_go_on_and_come_off_as_the_owner(self) -> None:
        assert emit_review_done_reactions(slug=_SLUG, pr_id=_PR_ID, messaging=self.backend) == ["eyes"]

        self.approve_and_sync()

        assert self.wire.reactors("eyes") == []
        assert ("reactions.remove", _OWNER) in self.wire.calls
        assert {caller for _method, caller in self.wire.calls} == {_OWNER}

    def test_eyes_the_owner_put_there_himself_are_never_taken_back(self) -> None:
        self.wire.message["reactions"] = [{"name": "eyes", "users": [_OWNER]}]
        emit_review_done_reactions(slug=_SLUG, pr_id=_PR_ID, messaging=self.backend)

        self.approve_and_sync()

        assert self.wire.reactors("eyes") == [_OWNER]
        assert ("reactions.remove", _OWNER) not in self.wire.calls


class TestTheCheckMarkGoesOnOnlyWhereNoneOfItsKindIs(TestCase):
    """A colleague's approval earns the check on a request it reviewed, unless one of that kind is already there."""

    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("present", reason="the preset this test exercises")
        allow_slack_channels(_CHANNEL)
        self.enterContext(patch(_RECEIPT))
        ScannedBroadcast.objects.create(channel=_CHANNEL, slack_ts=_TS, mr_urls=[_MR])
        forge_shows(_MR, approved=True, head=_HEAD, reviewed_by_factory=True)
        self.wire = FakeSlackWire(_TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.backend = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0SELF"
        )

    def sync(self) -> None:
        OutcomeReactor(self.backend).sync_approval_check(
            _CHANNEL, _TS, [True], linked=1, message=self.wire.scanned(), target=_MR
        )

    def test_a_colleagues_approval_with_no_check_there_gets_the_factorys(self) -> None:
        self.sync()

        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == [_BOT]

    def test_a_check_mark_of_that_kind_already_there_gets_none_from_the_factory(self) -> None:
        for emoji in (APPROVAL_CHECK_EMOJI, "heavy_check_mark", "+1", "approved"):
            with self.subTest(emoji=emoji):
                self.wire.calls.clear()
                OutboundClaim.objects.all().delete()
                self.wire.message["reactions"] = [{"name": emoji, "users": ["U0COLLEAGUE"]}]

                self.sync()

                assert ("reactions.add", _BOT) not in self.wire.calls

    def test_the_factorys_own_earlier_check_is_never_doubled(self) -> None:
        self.sync()
        OutboundClaim.objects.all().delete()

        self.sync()

        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == [_BOT]
        assert self.wire.calls.count(("reactions.add", _BOT)) == 1


class TestTheReviewDoneReactionsWhileAway(TestTheReviewDoneReactionsComeOffOnceTheReviewIsSettled):
    preset = "afk"

    def test_away_the_review_done_ack_runs_and_the_colleague_review_stays_held(self) -> None:
        ack = _ScannerJob(scanner=ReviewDoneAckScanner(messaging=self.backend), overlay="team-overlay")

        assert colleague_jobs_selected([ack]) == [ack]
        assert not colleague_action_allowed(ReviewerPrsScanner.colleague_action)
