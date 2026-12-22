"""R3 — a paused, now-ready review request resumes once, in its own thread.

Each case pins one half of the contract the scanner exists to hold: the reply
lands exactly once on the tracked thread, the ``resumed_at`` one-shot survives a
refusal so a later tick can retry, an unready or unreadable request stays held,
and the whole thing is inert until an overlay arms it.

The forge and Slack are the only fakes — the on-behalf gate, the draft gate, the
required-checks classifier and the pause reader all run for real, because each is
an axis that must fail CLOSED and a stub would assert nothing about that.
"""

import threading
from dataclasses import dataclass, field
from unittest import mock

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED, DraftState, PrOpenState
from teatree.core.models import ReviewRequestPost, ReviewVerdict, Ticket
from teatree.core.models.ticket_start_record import refuse_start_forever
from teatree.core.on_behalf_egress import NO_TOKEN_FOR_DESTINATION
from teatree.core.review.review_route import ReviewedByFactory
from teatree.core.review.self_review_note import MARKER_PREFIX
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.review_request_resume import (
    RESUME_REPLY_TEXT,
    ReviewRequestResumeScanner,
    _claim_and_reply,
    _claim_resume,
)
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict
from tests._review_group import REVIEW_REQUEST_MENTION, review_group_mention, review_request_mention
from tests._send_gate import allow_slack_channels
from tests.db_alias import run_racing_threads
from tests.factories import clean_review_at
from tests.teatree_core._on_behalf_gate_helpers import posture_forbids_cm, posture_permits_cm

_MR_URL = "https://gitlab.com/o/r/-/merge_requests/7"
_CHANNEL = "C_REVIEW"
_THREAD_TS = "1780473000.000100"
_PAUSE_EMOJI = "double_vertical_bar"
_HEAD_SHA = "a" * 40

_GREEN_ROLLUP: list[RawAPIDict] = [{"id": 1, "status": "success", "sha": _HEAD_SHA, "source": "merge_request_event"}]
_RED_ROLLUP: list[RawAPIDict] = [{"id": 1, "status": "failed", "sha": _HEAD_SHA, "source": "merge_request_event"}]


@dataclass
class _Slack:
    """Route-aware messaging fake — the pause read plus the routed thread reply."""

    reactions: tuple[str, ...] = (_PAUSE_EMOJI,)
    fetch_error: Exception | None = None
    post_error: Exception | None = None
    post_response: RawAPIDict | None = None
    thread_replies: list[RawAPIDict] = field(default_factory=list)
    active_user_ids: set[str] = field(default_factory=set)
    posted: list[tuple[str, str, str]] = field(default_factory=list)

    def route_token(self, channel: str) -> str:
        _ = channel
        return "xoxp-user"

    def _is_self_dm(self, channel: str) -> bool:
        _ = channel
        return False

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        if self.fetch_error is not None:
            raise self.fetch_error
        return {"ts": ts, "reactions": [{"name": name} for name in self.reactions]}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        if self.post_error is not None:
            raise self.post_error
        self.posted.append((channel, text, thread_ts))
        return {"ok": True} if self.post_response is None else self.post_response

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def resolve_usergroup_id(self, handle: str) -> str:
        return "S0REVIEWERS" if handle == "reviewers-team" else ""

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        return [self.fetch_message(channel=channel, ts=thread_ts), *self.thread_replies]

    def resolve_unique_active_user_id(self, handle: str) -> str:
        return handle if handle in self.active_user_ids else ""


@dataclass
class _Host:
    """Forge fake answering the two readiness axes off the injected code host."""

    draft: DraftState = DraftState.NOT_DRAFT
    rollup: list[RawAPIDict] = field(default_factory=lambda: list(_GREEN_ROLLUP))
    rollup_error: Exception | None = None
    current: str = "owner"
    author: str = "owner"
    author_error: Exception | None = None
    open_state: PrOpenState = PrOpenState.OPEN
    open_state_error: Exception | None = None
    approval_count: int = 0
    approvals_left: int = 1
    notes: list[RawAPIDict] = field(default_factory=list)

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        if self.open_state_error is not None:
            raise self.open_state_error
        return self.open_state

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return self.draft

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> dict[str, object]:
        _ = (repo, pr_iid)
        return {
            "approvals_left": self.approvals_left,
            "approved_by": [],
            "count": self.approval_count,
            "unresolved_resolvable": 0,
        }

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        _ = (slug, pr_id)
        if self.rollup_error is not None:
            raise self.rollup_error
        return list(self.rollup)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = (slug, pr_id)
        return _HEAD_SHA

    def current_user(self) -> str:
        return self.current

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        if self.author_error is not None:
            raise self.author_error
        return self.author

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return self.notes

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self.list_pr_comments(repo=repo, pr_iid=pr_iid)

    def get_pr_engaged_reviewers(self, *, repo: str, pr_iid: int) -> list[str]:
        _ = (repo, pr_iid)
        return []


def _seed(
    *,
    mr_url: str = _MR_URL,
    overlay: str | None = "overlay-a",
) -> ReviewRequestPost:
    return ReviewRequestPost.objects.create(
        mr_url=mr_url,
        overlay=overlay,
        slack_channel_id=_CHANNEL,
        slack_thread_ts=_THREAD_TS,
        created_at=timezone.now(),
    )


def _kinds(signals: list[ScanSignal]) -> list[str]:
    return [signal.kind for signal in signals]


class TestReviewRequestResumeScanner(TestCase):
    """One armed scanner over one paused row — the full readiness / refusal matrix."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(posture_permits_cm())
        allow_slack_channels(_CHANNEL)
        self.post = _seed()
        self.enterContext(review_group_mention("S0REVIEWERS"))
        clean_review_at(_MR_URL, _HEAD_SHA)

    def _scan(self, slack: _Slack, host: _Host) -> list[ScanSignal]:
        with mock.patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            return ReviewRequestResumeScanner(
                messaging=slack,
                host=host,
                overlay="overlay-a",
                identities=("owner",),
                requester_slack_id="UOWNER",
            ).scan()

    def test_other_overlay_and_unattributed_rows_are_skipped(self) -> None:
        _seed(mr_url="https://gitlab.com/o/r/-/merge_requests/8", overlay=None)
        slack = _Slack()

        signals = ReviewRequestResumeScanner(
            messaging=slack,
            host=_Host(),
            overlay="overlay-b",
        ).scan()

        assert signals == []
        assert slack.posted == []

    def test_paused_and_ready_replies_once_in_the_tracked_thread(self) -> None:
        slack = _Slack()

        signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resumed"]
        assert slack.posted == [(_CHANNEL, f"<!subteam^S0REVIEWERS> {RESUME_REPLY_TEXT}", _THREAD_TS)]
        self.post.refresh_from_db()
        assert self.post.resumed_at is not None

    def test_the_configured_mention_precedes_the_review_group(self) -> None:
        slack = _Slack()
        with review_request_mention("overlay-a"):
            signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resumed"]
        assert slack.posted == [
            (_CHANNEL, f"{REVIEW_REQUEST_MENTION} <!subteam^S0REVIEWERS> {RESUME_REPLY_TEXT}", _THREAD_TS)
        ]

    def test_the_configured_recipient_can_receive_a_resume_without_a_group(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        slack = _Slack(thread_replies=[{"user": recipient}], active_user_ids={recipient})
        with review_group_mention(""), review_request_mention("overlay-a"):
            signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resumed"]
        assert slack.posted == [(_CHANNEL, f"{REVIEW_REQUEST_MENTION} {RESUME_REPLY_TEXT}", _THREAD_TS)]

    def test_a_head_without_the_factorys_clean_review_is_not_resumed_and_its_review_is_armed(self) -> None:
        ReviewVerdict.objects.all().delete()
        slack = _Slack()
        armed: list[str] = []

        def arm(_dispatcher: AutoReviewTaskDispatcher, **where: object) -> bool:
            armed.append(str(where["head_sha"]))
            return True

        with mock.patch.object(AutoReviewTaskDispatcher, "enqueue", autospec=True, side_effect=arm):
            signals = self._scan(slack, _Host())

        assert (signals, slack.posted, armed) == ([], [], [_HEAD_SHA])
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_hold_note_left_standing_is_taken_over_by_the_clean_review_before_the_resume(self) -> None:
        host = _Host(
            notes=[{"id": 11, "body": f"{MARKER_PREFIX} sha={'b' * 40} verdict=hold findings=ab12 -->\nHeld."}]
        )
        slack = _Slack()

        def take_over(head: str, *, mr_url: str) -> None:
            _ = (head, mr_url)
            host.notes.clear()

        with mock.patch("teatree.loop.scanners.review_ask_gate.take_over_hold_notes", side_effect=take_over) as taking:
            signals = self._scan(slack, host)

        assert _kinds(signals) == ["review_request.resumed"]
        taking.assert_called_once_with(_HEAD_SHA, mr_url=_MR_URL)

    def test_a_push_between_the_gate_and_the_reply_posts_nothing_and_keeps_the_resume_owed(self) -> None:
        slack = _Slack()

        with mock.patch("teatree.loop.scanners.review_ask_gate.bound_head", return_value="f" * 40):
            signals = self._scan(slack, _Host())

        assert (_kinds(signals), slack.posted) == (["review_request.resume_gated"], [])
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_colleague_who_replied_in_the_thread_is_named_instead_of_the_group(self) -> None:
        self.enterContext(review_group_mention("S0REVIEWERS"))
        slack = _Slack(thread_replies=[{"ts": "1780473409.000001", "user": "UPEER001"}], active_user_ids={"UPEER001"})

        signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resumed"]
        assert slack.posted == [(_CHANNEL, f"<@UPEER001> {RESUME_REPLY_TEXT}", _THREAD_TS)]

    def test_no_safe_mention_holds_resume_without_consuming_the_claim(self) -> None:
        self.enterContext(review_group_mention(""))
        slack = _Slack()

        signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resume_mention_held"]
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_unexpected_mention_error_surfaces_without_claiming_resume(self) -> None:
        slack = _Slack()
        with mock.patch(
            "teatree.loop.scanners.review_request_resume.reask_group_mention",
            side_effect=RuntimeError("lookup failed"),
        ):
            signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resume_failed"]
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_colleague_authored_request_refuses_before_resume_claim(self) -> None:
        slack = _Slack()
        with mock.patch("teatree.loop.scanners.review_request_resume._claim_resume") as claim:
            signals = self._scan(slack, _Host(author="colleague"))

        claim.assert_not_called()
        self.post.refresh_from_db()
        assert self.post.resumed_at is None
        assert slack.posted == []
        assert _kinds(signals) == ["review_request.foreign_author"]

    def test_unknown_authorship_refuses_before_resume_claim(self) -> None:
        cases = (
            (_Host(author=""), ("owner",)),
            (_Host(author_error=RuntimeError("down")), ("owner",)),
            (None, ("owner",)),
        )
        for index, (host, identities) in enumerate(cases):
            slack = _Slack()
            with (
                self.subTest(index=index),
                mock.patch("teatree.loop.scanners.review_request_resume._claim_resume") as claim,
            ):
                signals = ReviewRequestResumeScanner(
                    messaging=slack,
                    host=host,
                    overlay="overlay-a",
                    identities=identities,
                ).scan()
                claim.assert_not_called()
                assert slack.posted == []
                assert _kinds(signals) == ["review_request.authorship_unreadable"]

    def test_a_second_tick_posts_nothing_more(self) -> None:
        slack = _Slack()

        self._scan(slack, _Host())
        second = self._scan(slack, _Host())

        assert second == []
        assert len(slack.posted) == 1

    def test_a_gated_post_releases_the_claim(self) -> None:
        slack = _Slack()

        with posture_forbids_cm():
            signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resume_gated"]
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_failed_transport_releases_the_claim(self) -> None:
        slack = _Slack(post_error=RuntimeError("slack 503"))

        signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.resume_failed"]
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_publish_slack_refused_releases_the_claim_and_retries(self) -> None:
        # The egress hands an unlanded publish back WITHOUT raising, so discarding the
        # body burns the single-use one-shot on a reply nobody ever saw.
        refused = _Slack(post_response={"ok": False, "error": "not_in_channel"})

        signals = self._scan(refused, _Host())

        assert _kinds(signals) == ["review_request.resume_failed"]
        assert signals[0].payload["error"] == "not_in_channel"
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

        recovered = _Slack()
        assert _kinds(self._scan(recovered, _Host())) == ["review_request.resumed"]
        assert recovered.posted == [(_CHANNEL, f"<!subteam^S0REVIEWERS> {RESUME_REPLY_TEXT}", _THREAD_TS)]

    def test_an_empty_publish_body_releases_the_claim(self) -> None:
        signals = self._scan(_Slack(post_response={}), _Host())

        assert _kinds(signals) == ["review_request.resume_failed"]
        assert signals[0].payload["error"] == NO_TOKEN_FOR_DESTINATION["error"]
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_row_retired_between_the_read_and_the_claim_is_never_posted(self) -> None:
        # The queryset filters on done_at, but the claim did not — so a merge-react
        # retiring the row in that window still got "Now ready for review." posted.
        slack = _Slack()
        real_claim = _claim_resume

        def retire_then_claim(post: ReviewRequestPost, claimed_at: object) -> bool:
            ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
            return real_claim(post, claimed_at)

        with mock.patch("teatree.loop.scanners.review_request_resume._claim_resume", side_effect=retire_then_claim):
            signals = self._scan(slack, _Host())

        assert signals == []
        assert slack.posted == []

    def test_an_open_gitlab_merge_request_with_no_required_votes_resumes(self) -> None:
        # GitLab upper-cases its own `opened` to OPENED, so comparing merge state to OPEN held every one.
        slack = _Slack()

        assert _kinds(self._scan(slack, _Host(open_state=PrOpenState.OPEN, approvals_left=0))) == [
            "review_request.resumed"
        ]

    def test_a_merged_closed_or_unreadable_mr_is_never_told_it_is_ready(self) -> None:
        for state in (PrOpenState.MERGED, PrOpenState.CLOSED, PrOpenState.UNKNOWN):
            with self.subTest(state=state.value):
                slack = _Slack()
                assert self._scan(slack, _Host(open_state=state)) == []
                assert slack.posted == []
                self.post.refresh_from_db()
                assert self.post.resumed_at is None

    def test_an_approved_mr_is_never_told_it_is_ready(self) -> None:
        slack = _Slack()

        assert self._scan(slack, _Host(approvals_left=0, approval_count=1)) == []
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_an_unreadable_open_state_holds_the_resume(self) -> None:
        slack = _Slack()

        assert self._scan(slack, _Host(open_state_error=RuntimeError("forge down"))) == []
        assert slack.posted == []

    def test_a_released_claim_lets_a_later_tick_retry(self) -> None:
        failing = _Slack(post_error=RuntimeError("slack 503"))
        self._scan(failing, _Host())

        recovered = _Slack()
        signals = self._scan(recovered, _Host())

        assert _kinds(signals) == ["review_request.resumed"]
        assert recovered.posted == [(_CHANNEL, f"<!subteam^S0REVIEWERS> {RESUME_REPLY_TEXT}", _THREAD_TS)]

    def test_a_held_merge_request_is_not_resumed(self) -> None:
        refuse_start_forever(Ticket.objects.create(issue_url=_MR_URL, overlay="overlay-a"), by="owner")
        slack = _Slack()

        assert self._scan(slack, _Host()) == []
        assert slack.posted == []

    def test_a_factory_reviewed_repo_is_never_resumed(self) -> None:
        """The reply IS a review request on a colleague's thread — the factory's own review governs it.

        Its sibling above is the control: same fixture, same armed scanner, the
        route the only difference.
        """
        slack = _Slack()

        with mock.patch(
            "teatree.core.review.review_route.review_route_for_slug", return_value=ReviewedByFactory.THE_FACTORY
        ):
            signals = self._scan(slack, _Host())

        assert signals == []
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_draft_merge_request_is_not_resumed(self) -> None:
        slack = _Slack()

        signals = self._scan(slack, _Host(draft=DraftState.DRAFT))

        assert signals == []
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_red_required_checks_are_not_resumed(self) -> None:
        slack = _Slack()

        signals = self._scan(slack, _Host(rollup=list(_RED_ROLLUP)))

        assert signals == []
        assert slack.posted == []

    def test_an_unreadable_rollup_holds_the_resume(self) -> None:
        slack = _Slack()

        signals = self._scan(slack, _Host(rollup_error=RuntimeError("502")))

        assert signals == []
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_a_sentinel_rollup_classified_unreadable_holds_the_resume(self) -> None:
        """The read SUCCEEDS and reports "could not be read" — the new verdict, held.

        Distinct from the sibling above, which raises: here the classifier really
        returns ``"unreadable"``, and the resume gate holds because it tests for
        GREEN rather than listing the reds it knows about.
        """
        slack = _Slack()

        signals = self._scan(slack, _Host(rollup=[ROLLUP_QUERY_FAILED]))

        assert signals == []
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_an_unreadable_pause_is_surfaced_and_posts_nothing(self) -> None:
        slack = _Slack(fetch_error=RuntimeError("slack 500"))

        signals = self._scan(slack, _Host())

        assert _kinds(signals) == ["review_request.pause_unreadable"]
        assert slack.posted == []
        self.post.refresh_from_db()
        assert self.post.resumed_at is None

    def test_an_unpaused_request_is_left_alone(self) -> None:
        slack = _Slack(reactions=("eyes",))

        signals = self._scan(slack, _Host())

        assert signals == []
        assert slack.posted == []

    def test_a_scanner_without_a_code_host_reports_unreadable_authorship(self) -> None:
        slack = _Slack()

        signals = ReviewRequestResumeScanner(messaging=slack, host=None, overlay="overlay-a").scan()

        assert [signal.kind for signal in signals] == ["review_request.authorship_unreadable"]
        assert slack.posted == []


class TestLosingTickPostsNothing(TestCase):
    """The tick that loses the claim stands down — no second message on the thread.

    Both instances are loaded while the row is still unclaimed, which is exactly
    what two ticks hold when they overlap: the claim, not either instance's stale
    ``resumed_at``, decides who posts.

    Anti-vacuity: replace the conditional claim in ``_claim_resume`` with a
    read-modify-write over the instance (``if post.resumed_at is None: post.resumed_at
    = claimed_at; post.save()``) and this goes RED — the loser reads its own stale
    ``None`` and posts a duplicate reply.
    """

    def test_the_second_tick_neither_claims_nor_posts(self) -> None:
        self.enterContext(posture_permits_cm())
        allow_slack_channels(_CHANNEL)
        _seed()
        first, second = ReviewRequestPost.objects.all()[0], ReviewRequestPost.objects.all()[0]
        slack = _Slack()

        context = OnBehalfContext(own_mr=True, target=_MR_URL)
        winner = _claim_and_reply(first, slack, mention="<!subteam^S0REVIEWERS>", engaged=frozenset(), context=context)
        loser = _claim_and_reply(second, slack, mention="<!subteam^S0REVIEWERS>", engaged=frozenset(), context=context)

        assert winner is not None
        assert winner.kind == "review_request.resumed"
        assert loser is None
        assert len(slack.posted) == 1, f"expected exactly one thread reply, got {slack.posted!r}"


def _race_the_claim(post_pk: int) -> list[bool]:
    """Two real threads, two connections, one conditional UPDATE each.

    The read is deliberately BEFORE the barrier: both ticks hold a row snapshot
    taken while ``resumed_at`` was still null, which is the stale state the
    conditional UPDATE has to arbitrate.
    """
    barrier = threading.Barrier(2)

    def tick(_index: int) -> bool:
        post = ReviewRequestPost.objects.get(pk=post_pk)
        barrier.wait(timeout=10)
        return _claim_resume(post, timezone.now())

    return run_racing_threads(tick, 2)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestConcurrentResumeClaim:
    """Two concurrent ticks over one row hand the resume to exactly ONE of them.

    Real threads on real connections, mirroring
    ``tests/teatree_core/test_on_behalf_approval_concurrent.py``: the lost update
    this pins does not exist within a single connection.

    Anti-vacuity: swap ``_claim_resume``'s conditional UPDATE for a bare-autocommit
    read-modify-write over the loaded instance (``if post.resumed_at is None:
    post.resumed_at = claimed_at; post.save()``) and both threads claim — two
    replies on one thread. No ``atomic()`` around it, because the lost update this
    pins lives in exactly that unlocked shape.
    """

    def test_exactly_one_tick_wins_the_claim(self) -> None:
        post = ReviewRequestPost.objects.create(
            mr_url=_MR_URL,
            slack_channel_id=_CHANNEL,
            slack_thread_ts=_THREAD_TS,
            created_at=timezone.now(),
        )

        outcomes = _race_the_claim(post.pk)

        post.refresh_from_db()
        assert outcomes.count(True) == 1, f"expected exactly one winner, got {outcomes!r}"
        assert outcomes.count(False) == 1, f"expected exactly one tick to stand down, got {outcomes!r}"
        assert post.resumed_at is not None
