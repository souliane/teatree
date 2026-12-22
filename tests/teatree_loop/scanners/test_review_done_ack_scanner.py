"""The colleague-visible review-DONE ack fires off the FSM, not off a CLI call.

What was already there: the whole two-step review-pickup design
(:mod:`teatree.loop.review_claim`) — no ``:eyes:`` at discovery,
then ``:eyes:`` + a verdict emoji on the MR's Slack broadcast once the review
lands, deduped against existing reactors and the ``OutboundClaim`` ledger,
routed through the on-behalf egress. The Slack coordinates resolve from the
``ReviewRequestPost`` ledger (the operator's own requests) or, for a colleague's
request, from the ``ScannedBroadcast`` row of the message that named the MR.

A reviewer can post its findings and complete its task without running ``review
record``, so the ack is bound to the ticket state rather than to that command.

``ReviewDoneAckScanner`` rebinds the ack to the durable fact: a reviewer-role
ticket at ``REVIEW_DELIVERED`` has had its review posted. These tests drive the real
scanner and the real ``emit_review_done_reactions`` chokepoint with a fake
messaging backend — no colleague surface is touched.
"""

import datetime as dt
from dataclasses import dataclass, field
from subprocess import TimeoutExpired
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.review_envelope_nits import publish_nits_without_refusing
from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import ReviewRequestPost, ReviewVerdict, ScannedBroadcast, TicketTransition
from teatree.core.models.finding_standard import Finding
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import nit_publication_status
from teatree.core.review.posted_threads import closed_refusal
from teatree.loop.review_done_reactions import _egress_react, _slack_message_for_pr, emit_review_done_reactions
from teatree.loop.scanners.review_done_ack import ReviewDoneAckScanner
from teatree.slack_reactors import reacted_by
from teatree.types import RawAPIDict
from tests._forge_heads import forge_shows
from tests._owner_aliases import register_owner_aliases
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import (
    posture_permits_cm,
    seed_forbidding_posture,
    seed_permitting_posture,
)
from tests.teatree_loop._message_fakes import FetchesOneMessage

if TYPE_CHECKING:
    from teatree.core.models.review_target import ReviewTarget

MR_URL = "https://gitlab.example.com/team/project/-/merge_requests/13"
SLUG = "team/project"
CHANNEL = "C_REVIEW"
TS = "1784551000.000100"
HEAD_SHA = "c" * 40
RECEIPT = "teatree.core.on_behalf_egress.notify_user_on_behalf_post"


@dataclass
class FakeMessaging(FetchesOneMessage):
    """Records reactions instead of posting them — no colleague surface is touched."""

    user_id: str = "U_SELF"
    reactions: list[tuple[str, str, str]] = field(default_factory=list)
    answer: RawAPIDict = field(default_factory=lambda: {"ok": True})

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        if reacted_by(self.message, emoji, (self.user_id,)):
            return {"ok": False, "error": "already_reacted"}
        if self.answer.get("ok"):
            self.reactions.append((channel, ts, emoji))
        return self.answer

    def react_routed(self, *, channel: str, ts: str, emoji: str, **_kwargs: Any) -> RawAPIDict:
        return self.react(channel=channel, ts=ts, emoji=emoji)

    @property
    def emojis(self) -> list[str]:
        return [emoji for _, _, emoji in self.reactions]


def _seed_reviewed_ticket(*, url: str = MR_URL, overlay: str = "team-overlay") -> Ticket:
    """A reviewer ticket whose reviewing task completed and which reached REVIEW_DELIVERED."""
    ticket = Ticket.objects.create(issue_url=url, overlay=overlay, role=Ticket.Role.REVIEWER)
    session = Session.objects.create(ticket=ticket, agent_id="external-review")
    Task.objects.create(
        ticket=ticket,
        session=session,
        phase="reviewing",
        status=Task.Status.COMPLETED,
    )
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
    ticket.refresh_from_db()
    forge_shows(url, reviewed_by_factory=True)
    return ticket


def _deliver(ticket: Ticket, *, hours_ago: float) -> None:
    """The moment the ticket reached REVIEW_DELIVERED, as the FSM's own transition log records it."""
    row = TicketTransition.objects.create(
        ticket=ticket, from_state=Ticket.State.NOT_STARTED, to_state=Ticket.State.REVIEW_DELIVERED
    )
    TicketTransition.objects.filter(pk=row.pk).update(created_at=timezone.now() - dt.timedelta(hours=hours_ago))


def _seed_broadcast_post(url: str = MR_URL) -> ReviewRequestPost:
    allow_slack_channels(CHANNEL)
    return ReviewRequestPost.objects.create(mr_url=url, slack_channel_id=CHANNEL, slack_thread_ts=TS)


def _seed_scanned_broadcast(
    url: str = MR_URL, *additional_urls: str, ts: str = TS, observed_at: dt.datetime | None = None
) -> ScannedBroadcast:
    """A colleague's review request: the broadcast scanner records it here and writes no ``ReviewRequestPost``."""
    allow_slack_channels(CHANNEL)
    return ScannedBroadcast.objects.create(
        channel=CHANNEL,
        slack_ts=ts,
        mr_urls=[url, *additional_urls],
        classification=ScannedBroadcast.Classification.PENDING,
        observed_at=observed_at or timezone.now(),
    )


class TestReviewDoneAckScanner(TestCase):
    def test_acks_a_completed_review_with_no_recorded_verdict(self) -> None:
        """Findings posted on the MR, no ``ReviewVerdict`` recorded.

        Before this scanner the ONLY producer of the ack was ``review record``,
        so this case emitted nothing and
        colleagues had no way to see the MR had been picked up.
        """
        _seed_reviewed_ticket()
        _seed_broadcast_post()
        messaging = FakeMessaging()

        with posture_permits_cm():
            signals = ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan()

        assert messaging.emojis == ["eyes"]
        assert [signal.kind for signal in signals] == ["review_done_ack.reacted"]
        assert signals[0].payload["mr_url"] == MR_URL

    def test_uses_the_recorded_verdicts_emoji_set_when_one_exists(self) -> None:
        ticket = _seed_reviewed_ticket()
        _seed_broadcast_post()
        recorded = ReviewVerdict.record(
            pr_id=13,
            slug=SLUG,
            reviewed_sha=HEAD_SHA,
            verdict="merge_safe",
            reviewer_identity="reviewer-bot",
            findings=[],
            blast_class="logic",
            gh_verify_result="green",
            ticket=ticket,
        )
        messaging = FakeMessaging()

        with posture_permits_cm():
            ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan()

        assert recorded.is_merge_safe()
        assert messaging.emojis == ["eyes"]

    def test_is_idempotent_across_ticks(self) -> None:
        """The ``OutboundClaim`` ledger makes a second tick a no-op."""
        _seed_reviewed_ticket()
        _seed_broadcast_post()
        messaging = FakeMessaging()
        scanner = ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay")

        with posture_permits_cm():
            scanner.scan()
            second = scanner.scan()

        assert messaging.emojis == ["eyes"]
        assert second == []

    def test_the_operators_own_request_thread_gets_the_reaction_too(self) -> None:
        register_owner_aliases(*["alice"])
        _seed_reviewed_ticket()
        _seed_broadcast_post()
        messaging = FakeMessaging()

        with posture_permits_cm():
            signals = ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan()

        assert [signal.kind for signal in signals] == ["review_done_ack.reacted"]
        assert messaging.emojis == ["eyes"]

    def test_never_broadcast_mr_posts_nothing(self) -> None:
        """No tracked Slack message means there is nothing to react on."""
        _seed_reviewed_ticket()
        messaging = FakeMessaging()

        assert ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan() == []
        assert messaging.reactions == []

    def test_review_still_in_flight_is_not_acked(self) -> None:
        """The ack is a review-DONE signal — a ticket short of REVIEW_DELIVERED has not finished."""
        ticket = _seed_reviewed_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.NOT_STARTED)
        _seed_broadcast_post()
        messaging = FakeMessaging()

        assert ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan() == []
        assert messaging.reactions == []

    def test_stale_review_outside_the_window_is_not_backfilled(self) -> None:
        """Enabling the scanner must not re-react across the whole review history."""
        _seed_reviewed_ticket()
        _seed_broadcast_post()
        messaging = FakeMessaging()

        scanner = ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay", max_age_hours=0)

        assert scanner.scan() == []
        assert messaging.reactions == []

    def test_other_overlays_reviews_are_left_alone(self) -> None:
        _seed_reviewed_ticket(overlay="other-overlay")
        _seed_broadcast_post()
        messaging = FakeMessaging()

        assert ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan() == []
        assert messaging.reactions == []


class TestAReviewRequestIsAckedFromItsBroadcast(TestCase):
    def setUp(self) -> None:
        self.enterContext(posture_permits_cm())
        self.receipts = self.enterContext(patch(RECEIPT))
        self.messaging = FakeMessaging()

    def _scan(self) -> list[Any]:
        return ReviewDoneAckScanner(messaging=self.messaging, overlay_name="team-overlay").scan()

    def test_eyes_land_on_the_broadcast_after_a_comments_only_review(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()

        signals = self._scan()

        assert self.messaging.reactions == [(CHANNEL, TS, "eyes")]
        assert [signal.kind for signal in signals] == ["review_done_ack.reacted"]
        assert not ReviewRequestPost.objects.exists()

    def test_a_multi_link_broadcast_waits_for_each_review_and_reacts_once(self) -> None:
        second = "https://gitlab.example.com/team/project/-/merge_requests/14"
        separate = "https://gitlab.example.com/team/project/-/merge_requests/15"
        separate_ts = "1784551001.000100"
        _seed_scanned_broadcast(MR_URL, second)
        _seed_scanned_broadcast(separate, ts=separate_ts)
        _seed_reviewed_ticket()
        forge_shows(second)
        _seed_reviewed_ticket(url=separate)

        assert [signal.payload["mr_url"] for signal in self._scan()] == [separate]
        assert self.messaging.reactions == [(CHANNEL, separate_ts, "eyes")]

        _seed_reviewed_ticket(url=second)

        assert len(self._scan()) == 1
        assert self._scan() == []
        assert self.messaging.reactions == [(CHANNEL, separate_ts, "eyes"), (CHANNEL, TS, "eyes")]

    def test_an_approving_verdict_without_a_forge_approval_posts_eyes_only(self) -> None:
        ticket = _seed_reviewed_ticket()
        ReviewVerdict.record(
            pr_id=13,
            slug=SLUG,
            reviewed_sha=HEAD_SHA,
            verdict="merge_safe",
            reviewer_identity="reviewer-bot",
            findings=[],
            blast_class="logic",
            gh_verify_result="green",
            ticket=ticket,
        )
        _seed_scanned_broadcast()

        self._scan()

        assert self.messaging.emojis == ["eyes"]

    def test_a_second_tick_adds_nothing(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()

        self._scan()
        second = self._scan()

        assert self.messaging.emojis == ["eyes"]
        assert second == []

    def test_a_colleagues_reaction_does_not_stop_the_factorys_own(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()
        self.messaging.message = {"reactions": [{"name": "eyes", "users": ["U_COLLEAGUE"], "count": 1}]}

        signals = self._scan()

        assert self.messaging.reactions == [(CHANNEL, TS, "eyes")]
        assert [signal.kind for signal in signals] == ["review_done_ack.reacted"]

    def test_the_factorys_own_reaction_is_not_repeated(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()
        self.messaging.message = {"reactions": [{"name": "eyes", "users": ["U_COLLEAGUE", self.messaging.user_id]}]}

        self._scan()
        self._scan()

        assert self.messaging.reactions == []

    def test_the_newest_broadcast_naming_the_merge_request_is_the_one_reacted_on(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast(ts="1784000000.000001", observed_at=timezone.now() - dt.timedelta(days=2))
        _seed_scanned_broadcast(ts=TS)
        _seed_scanned_broadcast("https://gitlab.example.com/team/project/-/merge_requests/1", ts="1784999999.000001")

        self._scan()

        assert self.messaging.reactions == [(CHANNEL, TS, "eyes")]

    def test_a_broadcast_naming_other_merge_requests_is_not_reacted_on(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast("https://gitlab.example.com/team/project/-/merge_requests/1")

        with self.assertLogs("teatree.loop.review_done_reactions", level="INFO") as logs:
            assert self._scan() == []

        assert self.messaging.reactions == []
        assert any("no review-request message is tracked" in line for line in logs.output)

    def test_a_colleagues_the_owners_and_the_bots_request_thread_all_get_the_reaction(self) -> None:
        register_owner_aliases(*["alice", "factory-bot"])
        for number, author in enumerate(("mallory", "alice", "factory-bot"), start=1):
            with self.subTest(author):
                url = f"https://gitlab.example.com/team/project/-/merge_requests/{number}"
                ts = f"1786000000.00000{number}"
                _seed_reviewed_ticket(url=url)
                _seed_scanned_broadcast(url, ts=ts)

                self._scan()

                assert (CHANNEL, ts, "eyes") in self.messaging.reactions

    def test_a_review_delivered_just_now_sends_the_owner_one_receipt(self) -> None:
        _deliver(_seed_reviewed_ticket(), hours_ago=0.1)
        _seed_scanned_broadcast()

        self._scan()

        assert self.messaging.emojis == ["eyes"]
        assert self.receipts.call_count == 1

    def test_a_backlog_of_earlier_reviews_reacts_without_a_single_receipt(self) -> None:
        for number, hours_ago in enumerate((3, 9, 20), start=1):
            url = f"https://gitlab.example.com/team/project/-/merge_requests/{number}"
            _deliver(_seed_reviewed_ticket(url=url), hours_ago=hours_ago)
            _seed_scanned_broadcast(url, ts=f"1786000000.00000{number}")

        with self.assertLogs("teatree.loop.scanners.review_done_ack", level="INFO") as logs:
            signals = self._scan()

        assert len(self.messaging.reactions) == 3
        assert len(signals) == 3
        assert self.receipts.call_count == 0
        assert sum("without an owner receipt" in line for line in logs.output) == 3

    def test_a_review_with_no_delivery_record_reacts_silently(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()

        self._scan()

        assert self.messaging.emojis == ["eyes"]
        assert self.receipts.call_count == 0

    def test_every_repository_gets_the_reaction(self) -> None:
        broadcasts = {
            "https://gitlab.example.com/org/factory/example-factory/-/merge_requests/13": "1785000000.000001",
            "https://gitlab.example.com/org/factory/billingapi/-/merge_requests/13": "1785000000.000002",
        }
        for url, ts in broadcasts.items():
            with self.subTest(url):
                self.messaging.reactions.clear()
                _seed_reviewed_ticket(url=url)
                _seed_scanned_broadcast(url, ts=ts)

                self._scan()

                assert self.messaging.reactions == [(CHANNEL, ts, "eyes")]

    def test_a_slack_refusal_is_logged_with_its_error_code(self) -> None:
        _seed_reviewed_ticket()
        _seed_scanned_broadcast()
        self.messaging.answer = {"ok": False, "error": "not_in_channel"}

        with self.assertLogs("teatree.loop.review_done_reactions", level="WARNING") as logs:
            assert self._scan() == []

        assert any("not_in_channel" in line for line in logs.output)


class TestReviewDoneReactionBranches(TestCase):
    def test_emit_returns_empty_without_a_messaging_backend(self) -> None:
        assert emit_review_done_reactions(slug=SLUG, pr_id=13, messaging=None) == []

    def test_egress_react_answers_nothing_when_the_response_is_not_a_dict(self) -> None:
        egress = MagicMock()
        egress.react.return_value = "not-a-dict"
        assert _egress_react(egress, (CHANNEL, TS, MR_URL), "eyes", receipt=True) == {}

    def test_slack_message_lookup_is_none_when_the_ledger_read_raises(self) -> None:
        _seed_broadcast_post()
        with patch("teatree.loop.review_request_tracker.pr_ref_from_url", side_effect=RuntimeError("bad url")):
            assert _slack_message_for_pr(SLUG, 13) is None


_NIT = {"severity": "low", "kind": "nit", "summary": "Rename the helper.", "file": "app.py", "line": 4}


class _NitForge:
    """Takes a review's nits once the merge request reads open, as the nit lane's open-state rule does."""

    def __init__(self) -> None:
        self.state = PrOpenState.UNKNOWN
        self.posted: list[tuple[NitPoint, ...]] = []

    def track(self, *, host: object, pr_url: str, head_sha: str, points: tuple[NitPoint, ...]) -> NitReceipt:
        _ = host
        if refusal := closed_refusal(self.state, pr_url):
            raise NitLaneError(refusal)
        self.posted.append(points)
        return NitReceipt(tuple(f"thread-{number}" for number, _ in enumerate(points)), head_sha)


class TestAColleagueReviewsOwedNitsArePostedOnceTheMergeRequestReadsOpen(TestCase):
    def setUp(self) -> None:
        self.ticket = _seed_reviewed_ticket()
        ReviewVerdict.objects.filter(slug=SLUG, pr_id=13).update(ticket=self.ticket, findings=[_NIT])
        self.forge = _NitForge()
        self.enterContext(patch("teatree.core.review.nit_publish.track_nits", side_effect=self.forge.track))
        self.enterContext(patch("teatree.core.review.nit_publish.get_backend_provider"))
        self.enterContext(patch("teatree.core.review.nit_publish.get_overlay_for_ticket"))
        self.enterContext(patch("teatree.core.notify.notify_user"))
        seed_permitting_posture()
        target = cast("ReviewTarget", SimpleNamespace(pr_url=MR_URL, head_sha=HEAD_SHA))
        self.recorded = publish_nits_without_refusing(self.ticket, target, [Finding.from_dict(_NIT)])
        self.scanner = ReviewDoneAckScanner(messaging=FakeMessaging(), overlay_name="team-overlay")

    def test_nits_left_owed_by_an_unreadable_state_are_posted_once_it_reads_open(self) -> None:
        self.scanner.scan()
        assert self.forge.posted == []

        self.forge.state = PrOpenState.OPEN
        self.scanner.scan()
        self.scanner.scan()

        assert self.recorded["state"] == "not_posted"
        assert self.forge.posted == [(NitPoint("app.py", 4, "Rename the helper."),)]
        assert nit_publication_status(Ticket.objects.get(pk=self.ticket.pk), HEAD_SHA) == "published"

    def test_nothing_is_posted_again_on_a_merged_merge_request(self) -> None:
        forge_shows(MR_URL, merged=True)
        self.forge.state = PrOpenState.OPEN

        self.scanner.scan()

        assert self.forge.posted == []

    def test_a_nit_post_the_gate_still_holds_is_not_attempted_again(self) -> None:
        self.ticket.merge_extra(merge_into_dicts={"nit_publication": {HEAD_SHA: {"status": "pending"}}})
        seed_forbidding_posture()
        self.forge.state = PrOpenState.OPEN

        self.scanner.scan()

        assert self.forge.posted == []
        assert nit_publication_status(Ticket.objects.get(pk=self.ticket.pk), HEAD_SHA) == "pending"

    def test_a_stalled_forge_read_on_the_nits_never_holds_back_the_review_done_reaction(self) -> None:
        _seed_broadcast_post()
        messaging = FakeMessaging()
        stalled = TimeoutExpired(["gh", "pr", "view", "13"], 60.0)

        with patch("teatree.core.review.nit_publish.track_nits", side_effect=stalled), posture_permits_cm():
            ReviewDoneAckScanner(messaging=messaging, overlay_name="team-overlay").scan()

        assert messaging.emojis == ["eyes"]


class TestReviewDoneAckResilience(TestCase):
    def test_ack_is_none_for_a_non_pr_ticket_url(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:branch", overlay="team-overlay", role=Ticket.Role.REVIEWER)
        scanner = ReviewDoneAckScanner(messaging=FakeMessaging(), overlay_name="team-overlay")
        assert scanner._ack(ticket) is None

    def test_ack_swallows_an_emit_failure(self) -> None:
        ticket = _seed_reviewed_ticket()
        scanner = ReviewDoneAckScanner(messaging=FakeMessaging(), overlay_name="team-overlay")
        with patch(
            "teatree.loop.scanners.review_done_ack.emit_review_done_reactions",
            side_effect=RuntimeError("slack down"),
        ):
            assert scanner._ack(ticket) is None
