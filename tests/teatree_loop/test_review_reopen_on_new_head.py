"""A reviewed colleague MR is re-reviewed when the author pushes a new head.

A discharged review leaves no live ticket, and a later push resets the approvals,
so a reviewed MR whose head moves is reviewed again.

Three structural gaps compose into "review once, never again". Each is
pinned here.

Gap 1 — the broadcast review path records NO head SHA.
``SlackBroadcastsScanner`` discovers colleague MRs from a Slack review
channel and emits ``slack.review_intent``. That payload carried no
``head_sha``, so ``persistence._handle_reviewer`` seeded nothing and the
reviewer ticket's ``extra`` stayed ``{}`` — verified live on tickets
129/130/131/138/141. ``mark_reviewed_externally`` only stamps
``reviewed_sha``/``last_review_state`` when ``extra`` ALREADY carries a SHA,
so the whole at-head dedup machinery (``review_discharged_at``,
``ReviewerPrsScanner``'s cache) had nothing to key on. The MR-state
classifier already fetches the full forge JSON, so the SHA costs no extra
I/O.

Gap 2 — nothing re-opens a discharged review. ``ReviewerPrsScanner`` owns
the only ``reviewed_sha`` cache, but it lists ``list_review_requested_prs``
— a forge reviewer-*assignment* filter — so a Slack-broadcast MR that never
got a forge assignment is permanently absent from it (its own module says
so). ``ReviewedPrHeadJudge`` closes that: it watches reviewer tickets that
HAVE a recorded ``reviewed_sha`` and emits the existing
``reviewer_pr.new_sha`` when the live head moved past it.

Gap 3 — the FSM cannot complete a SECOND review. ``mark_reviewed_externally``
had no terminal state in its ``source=[...]``, so a re-review task on a
REVIEW_DELIVERED ticket completes without firing the transition and
``last_review_state`` is never re-stamped. ``_handle_reviewer`` has already
dropped the stale value by then, so the ticket falls out of the watch set for
good: the FIRST re-push would be reviewed and every later one silently
ignored — the same defect one push further along. The transition now
self-loops on REVIEW_DELIVERED, mirroring the fix to its sibling
``mark_review_no_action`` in the same file.

These tests drive the real scanner, the real dispatcher, the real
persistence entry point, and the real FSM transition, per the teatree
integration-test doctrine.
"""

import json
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.backend_protocols import DraftState, PrOpenState, ReviewState
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE, LiveHeadRead
from teatree.core.modelkit.review_origin import AUTOMATIC, DIRECT, MANUAL, ORIGIN_KEY, OWN
from teatree.core.modelkit.review_state import ADMITTED_HEAD_KEY, review_discharged_at
from teatree.core.models import ConfigSetting, DeferredQuestion, ReviewVerdict, ScannedBroadcast, TaskAttempt
from teatree.core.models.review_assignment import ReviewAssignment, ReviewIntent
from teatree.core.models.review_target import REVIEW_RUN_HEAD_KEY
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_cancel_source import record_cancel
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_external_review import schedule_external_review
from teatree.core.models.ticket_review_admission import SKIP_HEAD_KEY, SKIP_REASON_KEY, SLOT_DAY_KEY
from teatree.core.review.pr_open_state import RENOVATE
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.dispatch import DispatchAction, dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.asked_review_heads import AskedReviewHeadScanner
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.reviewed_pr_head import HeadUnreadableError, ReviewedPrHeadJudge
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.loop.scanners.slack_broadcasts import MrState, SlackBroadcastsScanner
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.pickup_window import IDLE
from teatree.types import RawAPIDict
from teatree.utils.slack_links import slack_permalink
from tests._declared_repos import declare, entry
from tests._overlay_hooks import stub_overlay
from tests._owner_aliases import OwnerNamedCase, register_owner_aliases
from tests._pr_open_state_stub import pr_open_state
from tests._slack_reply_kit import FakeMessaging
from tests.teatree_core.conftest import record_review_context_for_test
from tests.teatree_core.models.test_review_daily_cap import Forge as AdmissionForge
from tests.teatree_core.models.test_review_daily_cap import freeze_time
from tests.teatree_loop._review_fixture import complete_review_task

OLD_SHA = "a" * 40


@pytest.fixture(autouse=True)
def _the_reviewed_repositories_are_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("project", "team/project"), entry("app", "org/app")])


def _slack_ts(when: str) -> str:
    return f"{datetime.fromisoformat(when).timestamp():.6f}"


NEW_SHA = "b" * 40
MR_URL = "https://gitlab.example.com/team/project/-/merge_requests/13"


@dataclass
class FakeCodeHost:
    """In-memory ``CodeHostBackend`` covering the surface these scanners touch."""

    user: str = "reviewer-bot"
    author: str = "colleague"
    live_head_by_url: dict[str, str] = field(default_factory=dict)
    pr_open_state_by_url: dict[str, PrOpenState] = field(default_factory=dict)
    pr_open_state_default: PrOpenState = PrOpenState.OPEN
    head_sha_calls: list[tuple[str, int]] = field(default_factory=list)
    listed: list[RawAPIDict] = field(default_factory=list)
    review_state: ReviewState = ReviewState.NONE
    ownership: RawAPIDict = field(default_factory=lambda: {"author": {"username": "colleague"}, "source_branch": "fix"})
    named: tuple[str, ...] | None = ()
    state_reads: list[str] = field(default_factory=list)

    def current_user(self) -> str:
        return self.user

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        _ = (slug, pr_id)
        return self.ownership

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        _ = pr_url, by_hand
        return self.named

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return self.author

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        self.head_sha_calls.append((slug, pr_id))
        for url, sha in self.live_head_by_url.items():
            if url.endswith(f"/{pr_id}") and slug.rsplit("/", maxsplit=1)[-1] in url:
                return sha
        return ""

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        self.state_reads.append(pr_url)
        return self.pr_open_state_by_url.get(pr_url, self.pr_open_state_default)

    def list_review_requested_prs(self, *, reviewer: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (reviewer, updated_after)
        return self.listed

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        _ = (pr_url, reviewer)
        return self.review_state


@dataclass
class FakeMessagingBackend:
    """Minimal ``MessagingBackend`` — the broadcast scanner only reads ``user_id`` here."""

    user_id: str = "U_SELF"
    reactions: list[tuple[str, str, str]] = field(default_factory=list)

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}

    def react_routed(self, *, channel: str, ts: str, emoji: str, **_kwargs: Any) -> RawAPIDict:
        return self.react(channel=channel, ts=ts, emoji=emoji)


def _broadcast_message(text: str, ts: str = "1784551000.000100") -> RawAPIDict:
    return {"ts": ts, "text": text, "user": "U_COLLEAGUE"}


def _build_broadcast_scanner(*, head_sha: str) -> SlackBroadcastsScanner:
    """A broadcast scanner whose classifier reports one open colleague MR at *head_sha*."""
    return SlackBroadcastsScanner(
        backend=FakeMessagingBackend(),
        channels=["C_REVIEW"],
        fetch_channel_history=lambda *, channel: ([_broadcast_message(f"please review {MR_URL}")]),
        classify_mrs=lambda urls: [
            MrState(url=url, merged=False, approved=False, author_username="colleague", head_sha=head_sha)
            for url in urls
        ],
        overlay="team-overlay",
    )


def _seed_reviewed_ticket(
    *,
    state: str = Ticket.State.REVIEW_DELIVERED,
    reviewed_sha: str = OLD_SHA,
    last_review_state: str = ReviewState.APPROVED.value,
    url: str = MR_URL,
) -> Ticket:
    """A reviewer-role ticket whose review is discharged at *reviewed_sha*."""
    extra: dict[str, str] = {}
    if reviewed_sha:
        extra["reviewed_sha"] = reviewed_sha
    if last_review_state:
        extra["last_review_state"] = last_review_state
    ticket = Ticket.objects.create(issue_url=url, overlay="team-overlay", role=Ticket.Role.REVIEWER, extra=extra)
    record_review_context_for_test(ticket)
    Ticket.objects.filter(pk=ticket.pk).update(state=state)
    ticket.refresh_from_db()
    return ticket


def _sweep(judge: ReviewedPrHeadJudge) -> list[ScanSignal]:
    """What the event reaction does for the merge request at ``MR_URL``: the tickets watched there, each judged."""
    judged = (judge.judge(ticket) for ticket in judge.watched(MR_URL))
    return [signal for signal in judged if signal is not None]


def _seed_open_reviewing_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="external-review")
    return Task.objects.create(
        ticket=ticket,
        session=session,
        phase="reviewing",
        status=Task.Status.PENDING,
    )


def _seed_done_reviewing_task(ticket: Ticket) -> Task:
    task = _seed_open_reviewing_task(ticket)
    Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
    return task


OTHER_URL = "https://gitlab.example.com/team/project/-/merge_requests/14"


def _poll(host: FakeCodeHost) -> list[ScanSignal]:
    return AskedReviewHeadScanner(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")).scan()


def _list(host: FakeCodeHost, url: str = MR_URL) -> list[ScanSignal]:
    host.listed = [{"web_url": url, "sha": NEW_SHA, "author": {"username": host.author}}]
    return ReviewerPrsScanner(host=host, overlay_name="team-overlay").scan()


class TestGap1BroadcastCarriesHeadSha(TestCase):
    """The Slack-broadcast review path records the head SHA it dispatched at."""

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def test_review_intent_signal_carries_the_head_sha(self) -> None:
        """RED before the fix: the ``slack.review_intent`` payload has no ``head_sha``.

        Without it every downstream at-head check is inert, so a reviewed MR
        can never be told apart from a re-pushed one.
        """
        signals = _build_broadcast_scanner(head_sha=OLD_SHA).scan()

        intents = [signal for signal in signals if signal.kind == "slack.review_intent"]
        assert len(intents) == 1
        assert intents[0].payload.get("head_sha") == OLD_SHA

    def test_reviewer_ticket_is_seeded_with_the_reviewed_sha(self) -> None:
        """RED before the fix: the persisted reviewer ticket's ``extra`` stays ``{}``."""
        signals = _build_broadcast_scanner(head_sha=OLD_SHA).scan()
        persist_agent_actions(dispatch(signals))

        ticket = Ticket.objects.get(issue_url=MR_URL)
        assert (ticket.extra or {}).get("reviewed_sha") == OLD_SHA


class TestGap2ReviewedPrHeadJudge(OwnerNamedCase):
    """A discharged review re-opens on a genuinely new head SHA — and only then."""

    def test_emits_new_sha_when_the_author_pushed(self) -> None:
        _seed_reviewed_ticket()
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        signals = _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay"))

        assert [signal.kind for signal in signals] == ["reviewer_pr.new_sha"]
        assert signals[0].payload["head_sha"] == NEW_SHA
        assert signals[0].payload["previous_sha"] == OLD_SHA

    def test_same_head_sha_emits_nothing(self) -> None:
        """Failure mode (b): re-reviewing the same tree on every tick."""
        _seed_reviewed_ticket()
        host = FakeCodeHost(live_head_by_url={MR_URL: OLD_SHA})

        assert _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")) == []

    def test_open_reviewing_task_suppresses_the_signal(self) -> None:
        """Failure mode (a): a review already in flight must not be re-queued."""
        ticket = _seed_reviewed_ticket()
        _seed_open_reviewing_task(ticket)
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        assert _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")) == []

    def test_never_reviewed_ticket_is_not_watched(self) -> None:
        """No recorded ``reviewed_sha`` means no discharged review to re-open."""
        _seed_reviewed_ticket(reviewed_sha="", last_review_state="")
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        scanner = ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")

        assert _sweep(scanner) == []
        assert host.head_sha_calls == []

    def test_merged_pr_is_not_re_reviewed(self) -> None:
        _seed_reviewed_ticket()
        host = FakeCodeHost(
            live_head_by_url={MR_URL: NEW_SHA},
            pr_open_state_by_url={MR_URL: PrOpenState.MERGED},
        )

        assert _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")) == []

    def test_unreadable_live_head_never_re_reviews(self) -> None:
        """An empty live head is "cannot confirm", never "the head moved"."""
        _seed_reviewed_ticket()

        with pytest.raises(HeadUnreadableError):
            _sweep(ReviewedPrHeadJudge(host=FakeCodeHost(), overlay_name="team-overlay"))

    def test_the_unreadable_head_sentinel_never_re_reviews(self) -> None:
        """The sentinel is a TRUTHY string — read raw it sails past the falsy guard.

        A backend that says "I could not read this" would otherwise dispatch a cold
        re-review against a head the forge never named, which is the same wasted
        review this whole change exists to stop, arriving through the other door.
        """
        _seed_reviewed_ticket()
        host = FakeCodeHost(live_head_by_url={MR_URL: HEAD_SHA_UNREADABLE})

        with pytest.raises(HeadUnreadableError):
            _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay"))

    def test_a_review_that_was_never_discharged_is_watched_as_well(self) -> None:
        _seed_reviewed_ticket(last_review_state="")
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        signals = _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay"))

        assert [(s.payload["head_sha"], s.payload["previous_sha"]) for s in signals] == [(NEW_SHA, OLD_SHA)]

    def test_an_ignored_review_is_not_watched(self) -> None:
        ticket = _seed_reviewed_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.IGNORED)
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        assert _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")) == []
        assert host.head_sha_calls == []

    def test_other_overlays_tickets_are_left_alone(self) -> None:
        ticket = _seed_reviewed_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(overlay="other-overlay")
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        assert _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")) == []


class TestGap3ReReviewCompletesOnADeliveredTicket(OwnerNamedCase):
    """The second review of the same MR must be able to finish — else it loops forever."""

    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def test_re_review_re_arms_the_at_head_dedup(self) -> None:
        """RED before the fix: ``last_review_state`` is never re-stamped.

        ``Task.complete()`` guards the FSM advance on the transition's DERIVED
        source states. With REVIEW_DELIVERED absent the second review completes but
        the transition is skipped, so the reviewed-at record is left
        half-written and the ticket is never watched again — one more push and
        the factory is silent exactly as before.
        """
        ticket = _seed_reviewed_ticket()
        scanner = ReviewedPrHeadJudge(
            host=FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}),
            overlay_name="team-overlay",
        )
        actions = dispatch(_sweep(scanner))
        assert actions, "the scanner must produce a reviewer dispatch"
        assert actions[0].payload["url"] == MR_URL

        created = persist_agent_actions(actions)
        assert len(created) == 1, "a new head must schedule exactly one review task"

        complete_review_task(created[0])
        ticket.refresh_from_db()

        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert (ticket.extra or {}).get("discharged_sha") == NEW_SHA
        assert review_discharged_at(ticket.extra, NEW_SHA) is True

    def test_no_second_task_while_the_head_is_unchanged(self) -> None:
        """The full loop is idempotent: a re-run at the same head schedules nothing."""
        _seed_reviewed_ticket()
        scanner = ReviewedPrHeadJudge(
            host=FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}),
            overlay_name="team-overlay",
        )
        first = persist_agent_actions(dispatch(_sweep(scanner)))
        assert len(first) == 1
        complete_review_task(first[0])

        stable = ReviewedPrHeadJudge(
            host=FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}),
            overlay_name="team-overlay",
        )

        assert _sweep(stable) == []
        assert persist_agent_actions(dispatch(_sweep(stable))) == []


class TestOnePushSeenByTheListingAndThePollIsReviewedOnce(OwnerNamedCase):
    def setUp(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))

    def test_both_decide_through_the_judge_and_one_review_is_minted(self) -> None:
        _seed_reviewed_ticket()
        listed = {"web_url": MR_URL, "sha": NEW_SHA, "author": {"username": "colleague"}}
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, listed=[listed])

        signals = [
            *ReviewerPrsScanner(host=host, overlay_name="team-overlay").scan(),
            *_sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")),
        ]

        assert [(s.kind, s.payload["head_sha"], s.payload["trigger"]) for s in signals] == [
            ("reviewer_pr.new_sha", NEW_SHA, "reviewed_head_moved")
        ] * 2
        assert len(persist_agent_actions(dispatch(signals))) == 1
        assert Task.objects.filter(phase="reviewing").count() == 1


class TestOurOwnMergeRequestIsLeftToItsOwnReviewLane(TestCase):
    def _reviewed_through_its_own_lane(self) -> Ticket:
        own_review = DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail="self-PR review",
            payload={
                "slug": "team/project",
                "pr_id": 13,
                "head_sha": OLD_SHA,
                "url": MR_URL,
                "overlay": "team-overlay",
                "self_pr": True,
            },
        )
        [task] = persist_agent_actions([own_review])
        record_review_context_for_test(task.ticket)
        complete_review_task(task)
        task.ticket.refresh_from_db()
        assert task.ticket.extra["reviewed_sha"] == OLD_SHA
        return task.ticket

    def test_a_push_to_it_mints_no_colleague_review_through_the_poll_the_listing_or_the_event(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        ticket = self._reviewed_through_its_own_lane()
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, review_state=ReviewState.PENDING)
        judge = ReviewedPrHeadJudge(host=host, overlay_name="team-overlay")

        signals = [*_poll(host), *_list(host), *_sweep(judge)]

        assert signals == []
        assert persist_agent_actions(dispatch(signals)) == []
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()


def _event(host: FakeCodeHost) -> list[ScanSignal]:
    return _sweep(ReviewedPrHeadJudge(host=host, overlay_name="team-overlay"))


_TRIGGERS: dict[str, Callable[[FakeCodeHost], list[ScanSignal]]] = {"poll": _poll, "event": _event}


@pytest.mark.django_db
class TestAReviewOfOurOwnMergeRequestWithNoMarkerIsLeftToItsOwnLane:
    """A reviewer ticket on our merge request from before the own marker existed, or started by an order, has none."""

    @pytest.fixture(autouse=True)
    def _open(self) -> Iterator[None]:
        with pr_open_state(PrOpenState.OPEN):
            yield

    @pytest.mark.parametrize("origin", ["", MANUAL], ids=["no marker", "asked by hand"])
    @pytest.mark.parametrize("trigger", sorted(_TRIGGERS))
    def test_a_push_is_classed_ours_and_mints_no_colleague_review(self, trigger: str, origin: str) -> None:
        ticket = _seed_reviewed_ticket()
        if origin:
            ticket.merge_extra(set_keys={ORIGIN_KEY: origin})
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, author="Reviewer-Bot")

        signals = _TRIGGERS[trigger](host)

        assert signals == []
        ticket.refresh_from_db()
        assert ticket.extra[ORIGIN_KEY] == OWN
        assert not ticket.tasks.exists()

    def test_a_push_whose_author_cannot_be_read_is_read_again_on_every_poll(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = _seed_reviewed_ticket()
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, author="")

        with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.asked_review_heads"):
            assert _poll(host) == []
            assert _poll(host) == []
        with pytest.raises(HeadUnreadableError):
            ReviewedPrHeadJudge(host=host, overlay_name="team-overlay").judge(ticket)

        assert len([r for r in caplog.records if r.name == "teatree.loop.scanners.asked_review_heads"]) == 2
        ticket.refresh_from_db()
        assert ORIGIN_KEY not in ticket.extra
        assert SKIP_HEAD_KEY not in ticket.extra
        assert not ticket.tasks.exists()

    def test_a_readable_author_is_not_proven_a_colleague_until_the_current_login_is_read(self) -> None:
        ticket = _seed_reviewed_ticket()
        host = FakeCodeHost(user="", author="the-current-account", live_head_by_url={MR_URL: NEW_SHA})

        assert _poll(host) == []
        with pytest.raises(HeadUnreadableError):
            ReviewedPrHeadJudge(host=host, overlay_name="team-overlay").judge(ticket)

        host.user = host.author
        assert _poll(host) == []
        ticket.refresh_from_db()
        assert ticket.extra[ORIGIN_KEY] == OWN


class TestTheHeadPollWatchesEveryReviewTheFactoryTookOn(OwnerNamedCase):
    def test_a_review_whose_last_run_is_older_than_the_pickup_window_is_still_watched(self) -> None:
        task = _seed_done_reviewing_task(_seed_reviewed_ticket())
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=30))

        signals = _poll(FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}))

        assert [(s.payload["head_sha"], s.payload["previous_sha"]) for s in signals] == [(NEW_SHA, OLD_SHA)]

    def test_a_personal_instance_stops_watching_a_review_whose_last_run_is_older_than_the_pickup_window(self) -> None:
        task = _seed_done_reviewing_task(_seed_reviewed_ticket())
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=15))
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            signals = _poll(host)

        assert (signals, host.state_reads, host.head_sha_calls) == ([], [], [])

    def test_an_unknown_state_is_retried_and_the_next_url_is_still_reviewed(self) -> None:
        for url in (MR_URL, OTHER_URL):
            _seed_done_reviewing_task(_seed_reviewed_ticket(url=url))
        host = FakeCodeHost(
            live_head_by_url={MR_URL: NEW_SHA, OTHER_URL: NEW_SHA}, pr_open_state_by_url={MR_URL: PrOpenState.UNKNOWN}
        )
        assert [signal.payload["url"] for signal in _poll(host)] == [OTHER_URL]
        with pytest.raises(HeadUnreadableError):
            _event(host)
        host.pr_open_state_by_url.clear()
        assert [signal.payload["url"] for signal in _event(host)] == [MR_URL]

    def test_a_poll_reads_the_state_of_a_pushed_merge_request_once(self) -> None:
        _seed_done_reviewing_task(_seed_reviewed_ticket())
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA})

        signals = _poll(host)

        assert [s.payload["head_sha"] for s in signals] == [NEW_SHA]
        assert host.state_reads == [MR_URL]

    def test_a_merge_request_found_merged_is_recorded_settled_and_read_no_more(self) -> None:
        ticket = _seed_reviewed_ticket()
        host = FakeCodeHost(live_head_by_url={MR_URL: OLD_SHA}, pr_open_state_by_url={MR_URL: PrOpenState.MERGED})

        assert _poll(host) == []
        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == "merged"

        assert _poll(host) == []
        assert (host.state_reads, host.head_sha_calls) == ([MR_URL], [])

    def test_a_merge_request_known_merged_or_closed_is_not_read_again(self) -> None:
        for url, state in ((MR_URL, "merged"), (OTHER_URL, "closed")):
            ticket = _seed_reviewed_ticket(url=url)
            ticket.merge_extra(set_keys={SKIP_REASON_KEY: state})
            _seed_done_reviewing_task(ticket)
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA, OTHER_URL: NEW_SHA})

        assert _poll(host) == []
        assert host.head_sha_calls == []

    def test_one_merge_request_that_fails_is_logged_and_the_others_are_still_judged(self) -> None:
        for url in (MR_URL, OTHER_URL):
            _seed_done_reviewing_task(_seed_reviewed_ticket(url=url))

        class _OneBroken(FakeCodeHost):
            def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
                if pr_id == 13:
                    msg = "forge exploded"
                    raise RuntimeError(msg)
                return super().fetch_live_head_sha(slug=slug, pr_id=pr_id)

        with self.assertLogs("teatree.loop.scanners.asked_review_heads", "ERROR") as logged:
            signals = _poll(_OneBroken(live_head_by_url={OTHER_URL: NEW_SHA}))

        assert [s.payload["url"] for s in signals] == [OTHER_URL]
        assert MR_URL in logged.output[0]

    def test_an_unreadable_reviewer_list_is_logged_and_the_review_still_watched(self) -> None:
        ticket = _seed_reviewed_ticket()
        ticket.merge_extra(set_keys={ORIGIN_KEY: DIRECT})
        _seed_done_reviewing_task(ticket)
        judge = ReviewedPrHeadJudge(host=FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, named=None))

        with self.assertLogs("teatree.loop.scanners.asked_review_heads", "WARNING") as logged:
            assert AskedReviewHeadScanner(judge).scan() == []

        assert "who reviews" in logged.output[0]
        assert judge.watched(MR_URL) == [ticket]

    def test_a_merge_request_whose_branch_cannot_be_read_is_read_again_on_the_next_poll_not_held(self) -> None:
        ticket = _seed_reviewed_ticket()
        overlays = {"team-overlay": stub_overlay(review_exclusion=lambda _facts: "")}
        self.enterContext(patch("teatree.loop.scanners.reviewed_pr_head.get_all_overlays", return_value=overlays))
        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, ownership={"author": {"username": "colleague"}})

        with self.assertLogs("teatree.loop.scanners.asked_review_heads", "WARNING") as logged:
            assert _poll(host) == []

        ticket.refresh_from_db()
        assert SKIP_HEAD_KEY not in ticket.extra
        assert "source branch" in logged.output[0]
        host.ownership = {"author": {"username": "colleague"}, "source_branch": "fix"}
        assert [s.payload["head_sha"] for s in _poll(host)] == [NEW_SHA]

    def test_a_renovate_merge_request_is_left_to_its_own_lane_on_a_push_the_poll_sees(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        ticket = _seed_reviewed_ticket()
        _seed_done_reviewing_task(ticket)
        renovate = {"author": {"username": "group_1_bot_abc", "bot": True}, "source_branch": "renovate/base-images"}

        host = FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}, ownership=renovate)

        assert _poll(host) == []
        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == RENOVATE
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()

        reads = len(host.head_sha_calls)
        assert _poll(host) == []
        assert len(host.head_sha_calls) == reads + 1


class TestTheListingJudgesThePushAsThePollDoes(OwnerNamedCase):
    def test_an_unreadable_listed_head_is_replaced_only_by_a_readable_live_head(self) -> None:
        _seed_reviewed_ticket()
        for listed_head in ("   ", HEAD_SHA_UNREADABLE, "unknown"):
            with self.subTest(listed_head=listed_head):
                host = FakeCodeHost(
                    listed=[
                        {
                            "web_url": MR_URL,
                            "sha": listed_head,
                            "source_branch": "fix",
                            "author": {"username": "colleague"},
                        }
                    ],
                    live_head_by_url={MR_URL: listed_head},
                )
                scanner = ReviewerPrsScanner(host=host, overlay_name="team-overlay")
                assert scanner.scan() == []
                assert host.head_sha_calls == [("team/project", 13)]
                host.live_head_by_url[MR_URL] = NEW_SHA
                assert [signal.payload["head_sha"] for signal in scanner.scan()] == [NEW_SHA]

    def test_a_listing_recovers_a_push_after_the_personal_poll_window_and_an_earlier_approval(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        task = _seed_done_reviewing_task(_seed_reviewed_ticket())
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=15))
        host = FakeCodeHost(
            listed=[
                {
                    "web_url": MR_URL,
                    "sha": NEW_SHA,
                    "source_branch": "fix",
                    "author": {"username": "colleague"},
                    "approvers": ["reviewer-bot"],
                }
            ]
        )
        assert _poll(host) == []
        signals = ReviewerPrsScanner(host=host, overlay_name="team-overlay").scan()
        assert [(signal.kind, signal.payload["head_sha"]) for signal in signals] == [("reviewer_pr.new_sha", NEW_SHA)]

    def test_a_review_recorded_under_another_spelling_of_the_url_is_judged_moved_not_unreviewed(self) -> None:
        self.enterContext(pr_open_state(PrOpenState.OPEN))
        recorded = _seed_reviewed_ticket(url=MR_URL.replace("/team/", "/Team/"))

        signals = _list(FakeCodeHost(live_head_by_url={MR_URL: NEW_SHA}))

        assert [(s.kind, s.payload["url"]) for s in signals] == [("reviewer_pr.new_sha", recorded.issue_url)]


class TestReviewedPrHeadJudgeBranches(TestCase):
    """Direct coverage of the scanner's resilience + URL-claim branches."""

    def _scanner(self, host: object, **kwargs: object) -> ReviewedPrHeadJudge:
        return ReviewedPrHeadJudge(host=host, overlay_name="team-overlay", **kwargs)

    def test_a_forge_failure_reaches_the_event_so_it_retries(self) -> None:
        _seed_reviewed_ticket()

        class _BoomHost(FakeCodeHost):
            def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
                msg = "forge exploded"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="forge exploded"):
            _sweep(self._scanner(_BoomHost()))

    def test_a_ticket_keyed_on_no_merge_request_is_never_judged_moved(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:some-branch", overlay="team-overlay", role=Ticket.Role.REVIEWER)
        assert self._scanner(FakeCodeHost()).judge(ticket) is None

    def test_the_event_retries_when_the_state_read_raises(self) -> None:
        class _BoomStateHost(FakeCodeHost):
            def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
                msg = "state read failed"
                raise RuntimeError(msg)

        _seed_reviewed_ticket()
        with pytest.raises(HeadUnreadableError):
            _event(_BoomStateHost(live_head_by_url={MR_URL: NEW_SHA}))

    def test_url_allowed_enforces_the_prefix_claim(self) -> None:
        scanner = self._scanner(FakeCodeHost(), allowed_url_prefixes=("https://gitlab.example.com/team/",))
        assert scanner._url_allowed(MR_URL) is True
        assert scanner._url_allowed("https://gitlab.example.com/other/project/-/merge_requests/1") is False


FIRST_REVIEWED = "7" * 40
ARMED = "9" * 40
PUSHED = "d" * 40
OVERLAY = "t3-teatree"
COLLEAGUE_MR = "https://gitlab.example/org/app/-/merge_requests/133"
OTHER_MR = "https://gitlab.example/org/app/-/merge_requests/9300"


class _ColleagueForge(AdmissionForge):
    """The admission forge, answering the ownership read a personal instance makes for a request nobody assigned."""

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        _ = (slug, pr_id)
        return {"author": {"username": self.author}, "source_branch": "feature"}


class TestEveryPushAfterAFactoryReviewIsReviewedAgain(TestCase):
    """The live shape of a missed push: the run at the armed head failed, so no discharge was ever written.

    The review was taken on at a first head, re-armed at a second head whose run failed its comment check before
    any verdict was recorded, and the author then pushed a third head. A colleague has commented since, and
    another merge request took one of today's two automatic slots.
    """

    def setUp(self) -> None:
        self.forge = _ColleagueForge()
        self.enterContext(freeze_time("2026-11-07 12:00:00+00:00"))
        self.enterContext(patch("teatree.core.review.pr_open_state.get_backend_provider", return_value=self.forge))
        self.exclusion = ""
        self.enterContext(
            patch(
                "teatree.core.review.pr_open_state.get_overlay_for_ticket",
                return_value=SimpleNamespace(review_exclusion=lambda _payload: self.exclusion),
            )
        )
        register_owner_aliases("owner")
        ConfigSetting.objects.set_value("review_auto_daily_cap", 2)

    def _ticket_reviewed_then_failed_at_the_armed_head(self, *, verdict: bool = False) -> Ticket:
        other = Ticket.objects.create(overlay=OVERLAY, issue_url=OTHER_MR, role=Ticket.Role.REVIEWER)
        assert isinstance(schedule_external_review(other), Task)
        ticket = Ticket.objects.create(
            overlay=OVERLAY,
            issue_url=COLLEAGUE_MR,
            role=Ticket.Role.REVIEWER,
            extra={
                "reviewed_sha": ARMED,
                ADMITTED_HEAD_KEY: ARMED,
                ORIGIN_KEY: AUTOMATIC,
                SLOT_DAY_KEY: "2026-11-06",
            },
        )
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
        if verdict:
            ReviewVerdict.objects.create(
                ticket=ticket,
                slug="org/app",
                pr_id=133,
                reviewed_sha=FIRST_REVIEWED,
                verdict=ReviewVerdict.Verdict.UNVERIFIED,
                reviewer_identity="cold-reviewer",
                blast_class="logic",
                gh_verify_result="pending",
            )
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        failed = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.FAILED)
        TaskAttempt.objects.create(task=failed, ended_at=timezone.now(), error="comment check — a finding names it")
        ticket.merge_extra(merge_into_dicts={REVIEW_RUN_HEAD_KEY: {str(failed.pk): ARMED}})
        ScannedBroadcast.objects.create(
            overlay=OVERLAY, channel="C_REVIEW", slack_ts="1.1", mr_urls=[COLLEAGUE_MR], classification="pending"
        )
        self.forge.head = PUSHED
        self.forge.notes = [{"author": {"username": "colleague"}, "body": "Looking"}]
        ticket.refresh_from_db()
        assert "discharged_sha" not in ticket.extra
        assert "last_review_state" not in ticket.extra
        return ticket

    def _poll_and_persist(self, ticket: Ticket) -> None:
        signals = AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY)).scan()

        assert [(s.kind, s.payload["head_sha"], s.payload["previous_sha"]) for s in signals] == [
            ("reviewer_pr.new_sha", PUSHED, ARMED)
        ]
        persist_agent_actions(dispatch(signals))
        ticket.refresh_from_db()
        assert ticket.extra["reviewed_sha"] == PUSHED
        assert ticket.tasks.filter(phase="reviewing", status__in=Task.Status.active()).count() == 1

    def test_a_company_instance_reviews_the_push_again(self) -> None:
        self._poll_and_persist(self._ticket_reviewed_then_failed_at_the_armed_head())

    def test_a_personal_instance_reviews_the_push_again(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))

        self._poll_and_persist(self._ticket_reviewed_then_failed_at_the_armed_head())

    def test_a_push_waits_inside_the_daily_cap_and_is_reviewed_once_a_slot_opens(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        ticket = self._ticket_reviewed_then_failed_at_the_armed_head()

        persist_agent_actions(dispatch(AskedReviewHeadScanner(ReviewedPrHeadJudge(self.forge, OVERLAY)).scan()))

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == "daily cap 1 reached"
        assert SKIP_HEAD_KEY not in ticket.extra
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()

        ConfigSetting.objects.set_value("review_auto_daily_cap", 2)
        self._poll_and_persist(ticket)
        assert ticket.extra[SLOT_DAY_KEY] == "2026-11-07"

    def test_a_personal_instance_leaves_a_push_alone_past_fourteen_days_without_one(self) -> None:
        self._assert_left_alone_past_the_pickup_window()

    def test_a_personal_instance_leaves_a_push_alone_past_fourteen_days_even_when_it_names_the_owner(self) -> None:
        self.forge.logins[COLLEAGUE_MR] = ("owner",)

        self._assert_left_alone_past_the_pickup_window()

    def _assert_left_alone_past_the_pickup_window(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        ticket = self._ticket_reviewed_then_failed_at_the_armed_head()
        self.forge.last_push = timezone.now() - timedelta(days=15)

        persist_agent_actions(dispatch(AskedReviewHeadScanner(ReviewedPrHeadJudge(self.forge, OVERLAY)).scan()))

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == IDLE
        assert ticket.extra[SKIP_HEAD_KEY] == PUSHED
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()

    def test_a_personal_instance_still_leaves_alone_what_the_overlay_excludes(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        ticket = self._ticket_reviewed_then_failed_at_the_armed_head()
        self.exclusion = "this merge request is excluded"

        persist_agent_actions(dispatch(AskedReviewHeadScanner(ReviewedPrHeadJudge(self.forge, OVERLAY)).scan()))

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == "this merge request is excluded"
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()

    def _stopped_by_the_owner_and_held_at_the_push(self, *, direct: bool = False) -> Ticket:
        ticket = self._ticket_reviewed_then_failed_at_the_armed_head()
        if direct:
            ticket.merge_extra(set_keys={ORIGIN_KEY: DIRECT})
            self.forge.logins[COLLEAGUE_MR] = ("owner",)
        ReviewAssignment.objects.create(
            overlay=OVERLAY,
            mr_url=COLLEAGUE_MR,
            user_id="U_OWNER",
            channel="C_REVIEW",
            slack_ts=_slack_ts("2026-11-07 11:00:00+00:00"),
            trigger=ReviewAssignment.Trigger.MENTION,
            observed_at=datetime.fromisoformat("2026-11-07 11:00:00+00:00"),
        )
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        run = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.PENDING)
        record_cancel(run, "the owner said stop", source="owner")
        poll = AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY))
        persist_agent_actions(dispatch(poll.scan()))
        ticket.refresh_from_db()
        assert ticket.extra[SKIP_HEAD_KEY] == PUSHED
        assert poll.scan() == []
        assert not ticket.tasks.filter(status__in=Task.Status.active()).exists()
        return ticket

    def _reviewing(self, ticket: Ticket) -> int:
        return ticket.tasks.filter(phase="reviewing", status__in=Task.Status.active()).count()

    def _scan_queued_owner_message(
        self, ticket: Ticket, message: str, backend: FakeMessaging | SlackBotBackend, *, head: str = PUSHED
    ) -> str:
        queue = Path(self.enterContext(TemporaryDirectory())) / "slack-events.jsonl"
        ts = _slack_ts("2026-11-07 12:20:00+00:00")
        event = {"type": "app_mention", "channel": "C_DM", "user": "U_OWNER", "ts": ts, "text": message}
        queue.write_text(json.dumps({"overlay": OVERLAY, "event": event}) + "\n")
        self.enterContext(patch("teatree.backends.slack.receiver.default_queue_path", return_value=queue))
        live = SimpleNamespace(live_head_read=lambda: LiveHeadRead.of(head))
        self.enterContext(patch("teatree.loop.persistence_reviewer.CodeHostQuery.for_ref", return_value=live))
        self.enterContext(freeze_time("2026-11-07 12:30:00+00:00"))
        persist_agent_actions(dispatch(SlackMentionsScanner(backend=backend, overlay=ticket.overlay).scan()))
        return ts

    def test_his_refusal_in_the_slack_queue_does_not_resume_a_stopped_review(self) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        self._scan_queued_owner_message(ticket, f"do not review this {COLLEAGUE_MR}", FakeMessaging())
        assert self._reviewing(ticket) == 0
        assert ReviewAssignment.objects.get(mr_url=COLLEAGUE_MR).slack_ts == _slack_ts("2026-11-07 11:00:00+00:00")

    def test_only_the_merge_request_in_the_affirmative_clause_is_requested(self) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        ts = self._scan_queued_owner_message(
            ticket, f"Do not review <{COLLEAGUE_MR}>, review <{OTHER_MR}>", FakeMessaging()
        )
        assert self._reviewing(ticket) == 0
        assert ReviewAssignment.objects.filter(mr_url=OTHER_MR, slack_ts=ts).exists()

    def test_a_legacy_mention_under_the_owner_id_does_not_resume_a_stopped_review(self) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        ts = _slack_ts("2026-11-07 12:20:00+00:00")
        self.forge.messages = [{"ts": ts, "user": "U_OTHER_ADMIN", "text": f"<@U_BOT> review {COLLEAGUE_MR}"}]
        ReviewAssignment.objects.filter(mr_url=COLLEAGUE_MR).update(slack_ts=ts)
        persist_agent_actions(
            dispatch(AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY)).scan())
        )
        assert self._reviewing(ticket) == 0

    def test_a_queued_ask_retries_the_same_head_after_an_unreadable_forge_read(self) -> None:
        self._assert_queued_ask_retries_after(HEAD_SHA_UNREADABLE)

    def test_a_queued_ask_retries_after_a_live_head_that_names_no_commit(self) -> None:
        self._assert_queued_ask_retries_after("unknown")

    def _assert_queued_ask_retries_after(self, unreadable_head: str) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        self.forge.head = ARMED
        backend = FakeMessaging()
        self._scan_queued_owner_message(ticket, f"review {COLLEAGUE_MR}", backend, head=unreadable_head)
        assert self._reviewing(ticket) == 0
        readable = SimpleNamespace(live_head_read=lambda: LiveHeadRead.of(ARMED))
        with patch("teatree.loop.persistence_reviewer.CodeHostQuery.for_ref", return_value=readable):
            scanner = SlackMentionsScanner(backend=backend, overlay=OVERLAY)
            persist_agent_actions(dispatch(scanner.scan()))
            assert self._reviewing(ticket) == 1
            assert not any(signal.payload.get("mr_url") == COLLEAGUE_MR for signal in scanner.scan())

    def test_a_linked_ask_retries_after_a_slack_refusal(self) -> None:
        self._assert_real_slack_link(response={"ok": False, "error": "missing_scope"})

    def test_a_linked_ask_retries_after_a_malformed_slack_page(self) -> None:
        self._assert_real_slack_link(response={"ok": True, "messages": {"unexpected": True}})

    def test_a_permalink_only_ask_reads_the_exact_reply_in_its_thread(self) -> None:
        self._assert_real_slack_link(thread_ts="1700000000.000000")

    def _assert_real_slack_link(self, *, response: RawAPIDict | None = None, thread_ts: str = "") -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        backend = SlackBotBackend(user_id="U_OWNER")
        target_ts = "1700000000.000001"
        channel = "C00000009"

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            if method == "conversations.history":
                return (
                    response
                    if response is not None
                    else {
                        "ok": True,
                        "messages": [] if thread_ts else [{"ts": target_ts, "user": "U_AUTHOR", "text": COLLEAGUE_MR}],
                    }
                )
            assert method == "conversations.replies"
            assert params["ts"] == thread_ts
            return {
                "ok": True,
                "messages": [
                    {"ts": thread_ts, "user": "U_AUTHOR", "text": OTHER_MR},
                    {"ts": target_ts, "user": "U_AUTHOR", "text": COLLEAGUE_MR},
                ],
            }

        link = (
            slack_permalink(channel, target_ts, thread_ts)
            if thread_ts
            else ("https://example.slack.com/archives/C00000009/p1700000000000001")
        )
        with (
            patch.object(backend, "auth_test", return_value={"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}),
            patch.object(backend, "get", side_effect=get),
        ):
            ts = self._scan_queued_owner_message(ticket, f"please review <{link}|message>", backend)
            if response is not None:
                assert self._reviewing(ticket) == 0
                response = None
                persist_agent_actions(dispatch(SlackMentionsScanner(backend=backend, overlay=OVERLAY).scan()))
        assert ReviewAssignment.objects.filter(mr_url=COLLEAGUE_MR, slack_ts=ts).exists()
        assert self._reviewing(ticket) == 1

    def test_an_ask_linking_a_deleted_thread_reply_ends_after_one_read(self) -> None:
        assert self._linked_reads_per_scan(error="thread_not_found", thread_ts="1700000000.000000") == [1, 1, 1, 1]

    def test_an_ask_linking_a_channel_the_bot_is_not_in_ends_after_one_read(self) -> None:
        assert self._linked_reads_per_scan(error="not_in_channel") == [1, 1, 1, 1]

    def test_an_ask_linking_a_channel_slack_does_not_show_ends_after_one_read(self) -> None:
        assert self._linked_reads_per_scan(error="channel_not_found") == [1, 1, 1, 1]

    def test_an_ask_whose_linked_read_keeps_failing_is_tried_three_times(self) -> None:
        assert self._linked_reads_per_scan(error="ratelimited") == [1, 2, 3, 3]

    def _linked_reads_per_scan(self, *, error: str, thread_ts: str = "") -> list[int]:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        backend = SlackBotBackend(user_id="U_OWNER")
        channel = "C00000009"
        reads: list[str] = []

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            reads.append(method)
            return {"ok": False, "error": error}

        link = slack_permalink(channel, "1700000000.000001", thread_ts)
        per_scan: list[int] = []
        with (
            patch.object(backend, "auth_test", return_value={"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}),
            patch.object(backend, "get", side_effect=get),
        ):
            self._scan_queued_owner_message(ticket, f"please review <{link}|message>", backend)
            per_scan.append(len(reads))
            for _ in range(3):
                persist_agent_actions(dispatch(SlackMentionsScanner(backend=backend, overlay=OVERLAY).scan()))
                per_scan.append(len(reads))
        assert self._reviewing(ticket) == 0
        return per_scan

    def test_a_colleagues_ask_on_a_review_the_owner_stopped_is_not_offered_again(self) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        ask = ReviewAssignment.objects.create(
            overlay=OVERLAY,
            mr_url=COLLEAGUE_MR,
            user_id="U_COLLEAGUE",
            channel="C_REVIEW",
            slack_ts=_slack_ts("2026-11-07 12:10:00+00:00"),
            trigger=ReviewAssignment.Trigger.MENTION,
            mention_dispatch=ReviewAssignment.MentionDispatch.PENDING,
        )
        backend = FakeMessaging()

        self._scan_queued_owner_message(ticket, "thanks", backend)

        ask.refresh_from_db()
        assert self._reviewing(ticket) == 0
        assert ask.mention_dispatch == ReviewAssignment.MentionDispatch.COVERED
        offered = SlackMentionsScanner(backend=backend, overlay=OVERLAY).scan()
        assert not any(signal.payload.get("mr_url") == COLLEAGUE_MR for signal in offered)

    def test_his_own_ask_after_the_stop_starts_the_review_of_the_held_push_at_once(self) -> None:
        self._assert_linked_ask_starts_review(read_fails=False)

    def test_his_linked_ask_retries_after_a_failed_slack_read(self) -> None:
        self._assert_linked_ask_starts_review(read_fails=True)

    def _assert_linked_ask_starts_review(self, *, read_fails: bool) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()

        class LinkedMessaging(FakeMessaging):
            def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
                if read_fails:
                    msg = "Slack is unavailable"
                    raise httpx.ConnectError(msg)
                return {"ts": ts, "user": "U_AUTHOR", "text": COLLEAGUE_MR}

        backend = LinkedMessaging()
        ts = self._scan_queued_owner_message(
            ticket, "please review https://example.slack.com/archives/C_LINK/p1700000000000001", backend
        )
        if read_fails:
            assert self._reviewing(ticket) == 0
            read_fails = False
            persist_agent_actions(dispatch(SlackMentionsScanner(backend=backend, overlay=OVERLAY).scan()))
        assert ReviewAssignment.objects.get(mr_url=COLLEAGUE_MR).slack_ts == ts
        assert self._reviewing(ticket) == 1

    def test_an_answered_card_after_the_stop_lets_the_next_poll_review_the_held_push(self) -> None:
        self._assert_card_answer_controls_review("Yes", expected=1)

    def test_a_negative_card_answer_leaves_the_review_stopped(self) -> None:
        self._assert_card_answer_controls_review("No", expected=0)

    def test_a_yes_to_an_unrelated_card_leaves_the_review_stopped(self) -> None:
        self._assert_card_answer_controls_review("Yes", expected=0, question="Close this merge request?")

    def test_an_answer_ordering_another_merge_request_leaves_this_review_stopped(self) -> None:
        self._assert_card_answer_controls_review(f"Review <{OTHER_MR}>", expected=0)

    def test_a_review_answer_naming_the_same_number_in_another_repo_leaves_this_review_stopped(self) -> None:
        self._assert_card_answer_controls_review("Review other/project!133", expected=0)

    def test_a_yes_to_reviewing_a_different_merge_request_leaves_this_review_stopped(self) -> None:
        self._assert_card_answer_controls_review("Yes", expected=0, question=f"Review <{OTHER_MR}>?")

    def test_an_owner_resume_card_keeps_the_review_after_the_forge_unassigns_him(self) -> None:
        self._assert_card_answer_controls_review("Yes", expected=1, direct=True)

    def _assert_card_answer_controls_review(
        self, answer: str, *, expected: int, direct: bool = False, question: str = "Review it again?"
    ) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push(direct=direct)
        self.forge.logins.clear()

        with freeze_time("2026-11-07 12:30:00+00:00"):
            card = DeferredQuestion.objects.create(
                question=question,
                task_session=Session.objects.create(ticket=ticket, agent_id="question"),
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                answer_text=answer,
            )
            card.audits.create(action="answered", resolver_id="slack:U_OWNER")
            persist_agent_actions(
                dispatch(AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY)).scan())
            )

        assert self._reviewing(ticket) == expected

    def test_a_later_hand_over_leaves_the_held_push_alone(self) -> None:
        ticket = self._stopped_by_the_owner_and_held_at_the_push()
        handed_over = ReviewIntent(
            COLLEAGUE_MR,
            "U_OWNER",
            "C_REVIEW",
            _slack_ts("2026-11-07 12:20:00+00:00"),
            ReviewAssignment.Trigger.ASSIGNED,
            overlay=OVERLAY,
        )

        with freeze_time("2026-11-07 12:30:00+00:00"):
            assert ReviewAssignment.record(handed_over) is None
            signals = AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY)).scan()

        assert signals == []
        assert self._reviewing(ticket) == 0

    def test_a_push_held_as_a_draft_costs_two_reads_a_poll_until_it_is_marked_ready(self) -> None:
        ticket = self._ticket_reviewed_then_failed_at_the_armed_head(verdict=True)
        self.forge.draft = DraftState.DRAFT
        poll = AskedReviewHeadScanner(ReviewedPrHeadJudge(host=self.forge, overlay_name=OVERLAY))
        persist_agent_actions(dispatch(poll.scan()))
        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == "draft"
        reads = len(self.forge.depths)

        assert poll.scan() == []
        assert len(self.forge.depths) == reads + 2

        self.forge.draft = DraftState.NOT_DRAFT
        persist_agent_actions(dispatch(poll.scan()))
        assert ticket.tasks.filter(phase="reviewing", status__in=Task.Status.active()).count() == 1
