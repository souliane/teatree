"""Tests for the ReviewNagScanner — the widening review re-ask."""

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache as django_cache
from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack.web_reads import resolve_unique_active_user_id
from teatree.backends.slack.web_reads import resolve_user_id as resolve_slack_user_id
from teatree.backends.slack.web_reads import resolve_usergroup_id as resolve_slack_usergroup_id
from teatree.config import TeaTreeConfig, UserSettings, cold_reader
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import PullRequest, ReviewRequestPost, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.publishing.forge_head import ForgeHead, HeadVote
from teatree.core.review import mr_state_question
from teatree.core.review.mr_state_question import mr_state_marker
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.nag_owed import review_ask_decision
from teatree.core.review.review_channel import reask_gap
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory, ReviewRoute
from teatree.loop.domain_jobs import _followup_jobs_for_overlay
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.loop.scanners.review_request_resume import ReviewRequestResumeScanner
from teatree.types import RawAPIDict
from tests._expedite_kit import due_today
from tests._forge_heads import forge_head
from tests._owner_aliases import register_owner_aliases
from tests._review_group import REVIEW_REQUEST_MENTION, review_group_mention, review_request_mention
from tests._review_nag_members import active_member
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

_CHANNEL = "C0DEMOCHAN1"
_REVIEWERS_GROUP: RawAPIDict = {"id": "S0REVIEWERS", "handle": "reviewers-team", "name": "Reviewers"}


@pytest.fixture(autouse=True)
def _guard_confirms_absence() -> Iterator[None]:
    django_cache.clear()
    target = GuardTarget(channel_id=_CHANNEL, channel_name="review", token="xoxb-test")
    with (
        patch("teatree.core.gates.review_request_guard.resolve_guard_target", return_value=target),
        patch(
            "teatree.core.gates.review_request_guard.reconcile_out_of_band",
            return_value=ReconcileResult(ReconcileStatus.ABSENT),
        ),
    ):
        yield


def _recent_ts(hours: float) -> str:
    return f"{(timezone.now() - dt.timedelta(hours=hours)).timestamp():.6f}"


class _PermittingPostureMixin:
    """Stage a posture that lets the re-ask out, per test — the nag itself is unconditional."""

    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(_CHANNEL)
        enabled = TeaTreeConfig(user=UserSettings())
        patcher = patch("teatree.config.load_config", return_value=enabled)
        patcher.start()
        self.addCleanup(patcher.stop)
        seed_permitting_posture()
        self.enterContext(review_group_mention("S0REVIEWERS"))
        identity_patcher = patch.object(
            cold_reader,
            "mapping_setting",
            return_value={"gitlab.example": ["owner"]},
        )
        identity_patcher.start()
        self.addCleanup(identity_patcher.stop)


@dataclass
class FakeSlack:
    """In-memory ``MessagingBackend`` recording posts; ``thread_replies`` drives activity."""

    thread_replies: list[RawAPIDict] = field(default_factory=list)
    posts: list[dict[str, Any]] = field(default_factory=list)
    reactions: list[dict[str, Any]] = field(default_factory=list)
    raise_on_post: Exception | None = None
    raise_on_resolve: Exception | None = None
    raise_on_thread_read: Exception | None = None
    raise_on_message_read: Exception | None = None
    root_reactions: list[RawAPIDict] = field(default_factory=list)
    root_message_missing: bool = False
    usergroups: list[RawAPIDict] = field(default_factory=list)
    members: list[RawAPIDict] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)
    post_response: RawAPIDict = field(default_factory=lambda: {"ok": True})

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        if self.raise_on_message_read is not None:
            raise self.raise_on_message_read
        if self.root_message_missing:
            return {}
        return {"ts": ts, "reactions": list(self.root_reactions)}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        if self.raise_on_thread_read is not None:
            raise self.raise_on_thread_read
        return list(self.thread_replies)

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        if self.raise_on_post is not None:
            raise self.raise_on_post
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        response = dict(self.post_response)
        if response.get("ok") and "ts" not in response:
            response["ts"] = f"reply.{len(self.posts)}"
        return response

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        return self.post_message(channel=channel, text=text, thread_ts=ts)

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return "D-USER"

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example/archives/{channel}/p{ts}"

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        _ = (channel, ts, emoji)
        return {}

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.reactions.append({"channel": channel, "ts": ts, "emoji": emoji})
        return {"ok": True}

    def _slack_api(self, method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        _ = (params, token)
        self.lookups.append(method)
        if self.raise_on_resolve is not None:
            raise self.raise_on_resolve
        if method == "usergroups.list":
            return {"ok": True, "usergroups": list(self.usergroups)}
        return {"ok": True, "members": list(self.members)}

    def resolve_usergroup_id(self, handle: str) -> str:
        return resolve_slack_usergroup_id(get=self._slack_api, handle=handle)

    def resolve_user_id(self, handle: str) -> str:
        return resolve_slack_user_id(get=self._slack_api, handle=handle)

    def resolve_unique_active_user_id(self, handle: str) -> str:
        return resolve_unique_active_user_id(get=self._slack_api, handle=handle)


@dataclass
class FakeHost:
    """In-memory ``CodeHostBackend`` returning a fixed open-state / draft / approval."""

    open_state: Any = PrOpenState.OPEN
    draft_state: DraftState = DraftState.NOT_DRAFT
    approved_by: list[str] = field(default_factory=list)
    approvals_left: int | None = None
    approval_count: int | None = 0
    raise_on_lookup: Exception | None = None
    raise_on_approvals: Exception | None = None
    user: str = "owner"
    author: str = "owner"
    raise_on_current_user: Exception | None = None
    raise_on_author: Exception | None = None
    comments: list[RawAPIDict] = field(default_factory=list)
    comments_by_iid: dict[int, list[RawAPIDict]] = field(default_factory=dict)
    requested_reviewers: list[RawAPIDict] = field(default_factory=list)
    review_activity: list[RawAPIDict] = field(default_factory=list)
    raise_on_review_activity: Exception | None = None

    def get_pr_open_state(self, *, pr_url: str) -> Any:
        _ = pr_url
        if self.raise_on_lookup is not None:
            raise self.raise_on_lookup
        return self.open_state

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return self.draft_state

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> dict[str, Any]:
        _ = (repo, pr_iid)
        if self.raise_on_approvals is not None:
            raise self.raise_on_approvals
        left = (0 if self.approved_by else 1) if self.approvals_left is None else self.approvals_left
        snapshot = {
            "approvals_left": left,
            "approved_by": self.approved_by,
            "unresolved_resolvable": 0,
        }
        if self.approval_count is not None:
            snapshot["count"] = len(self.approved_by) or self.approval_count
        return snapshot

    def current_user(self) -> str:
        if self.raise_on_current_user is not None:
            raise self.raise_on_current_user
        return self.user

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        if self.raise_on_author is not None:
            raise self.raise_on_author
        return self.author

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = repo
        return self.comments_by_iid.get(pr_iid, self.comments)

    def get_pr_engaged_reviewers(self, *, repo: str, pr_iid: int) -> list[str]:
        _ = (repo, pr_iid)
        requested = [str(pr["username"]) for pr in self.requested_reviewers if isinstance(pr.get("username"), str)]
        return sorted(set(requested + self.approved_by))

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime:
        return dt.datetime(2026, 11, 1, tzinfo=dt.UTC)

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        if self.raise_on_review_activity is not None:
            raise self.raise_on_review_activity
        activity = list(self.review_activity)
        for login in self.approved_by:
            author = {"username": login}
            activity.extend(
                (
                    {
                        "author": author,
                        "body": "approved this merge request",
                        "system": True,
                        "created_at": "2026-11-02T00:00:00Z",
                    },
                    {"author": author, "state": "APPROVED"},
                )
            )
        return activity


def _seed(
    *,
    url: str = "https://gitlab.example/x/-/merge_requests/1",
    thread_ts: str = "ts.1",
    days_old: float = 3.0,
    last_nag_at: dt.datetime | None = None,
    nag_count: int = 0,
) -> ReviewRequestPost:
    return ReviewRequestPost.objects.create(
        mr_url=url,
        overlay="",
        slack_channel_id=_CHANNEL,
        slack_thread_ts=thread_ts,
        created_at=timezone.now() - dt.timedelta(days=days_old),
        last_nag_at=last_nag_at,
        nag_count=nag_count,
    )


def _attribute(post: ReviewRequestPost, overlay: str | None) -> ReviewRequestPost:
    post.overlay = overlay
    post.save(update_fields=["overlay"])
    return post


class TestActivityGate(_PermittingPostureMixin, TestCase):
    def test_requester_only_reaction_does_not_suppress_the_ping(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(
            thread_replies=[
                {"ts": "ts.1", "reactions": [{"name": "white_check_mark", "users": ["UOWNER"], "count": 1}]},
            ],
        )

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        assert [post["thread_ts"] for post in slack.posts] == ["ts.1"]

    def test_a_colleague_reaction_no_longer_holds_the_reminder_and_names_them(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(
            thread_replies=[
                {"ts": "ts.1", "reactions": [{"name": "eyes", "users": ["UOWNER", "UPEER001"], "count": 2}]}
            ],
            members=[active_member("UPEER001", "peer")],
        )

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        assert slack.posts[0]["text"] == "<@UPEER001> could you please have another look?"

    def test_a_partial_approval_with_unreadable_timing_holds_the_reactors_reminder(self) -> None:
        register_owner_aliases("request-owner")
        post = _seed()
        host = FakeHost(
            user="request-owner",
            approvals_left=1,
            approval_count=1,
            review_activity=[{"author": {"username": "peer"}, "state": "APPROVED"}],
        )
        forge_head(post.mr_url, ForgeHead("a" * 40, approved_at_head=False, votes=(HeadVote("peer", None),)))
        slack = FakeSlack(
            thread_replies=[{"ts": post.slack_thread_ts, "reactions": [{"name": "eyes", "users": ["UPEER001"]}]}],
            members=[active_member("UPEER001", "peer")],
        )
        signals = ReviewNagScanner(messaging=slack, host=host).scan()
        post.refresh_from_db()
        assert not slack.posts
        assert signals
        assert "unreadable" in signals[0].summary.lower()
        assert (post.nag_count, post.last_nag_at) == (0, None)

        forge_head(post.mr_url, ForgeHead("a" * 40, approved_at_head=False, votes=(HeadVote("peer", current=False),)))
        assert [signal.kind for signal in ReviewNagScanner(messaging=slack, host=host).scan()] == ["review_nag.ping"]
        assert slack.posts[0]["text"] == "<@UPEER001> could you please have another look?"

    def test_a_failed_approver_lookup_holds_even_when_their_slack_id_is_readable(self) -> None:
        register_owner_aliases("request-owner")
        post = _seed()
        host = FakeHost(
            user="request-owner",
            approvals_left=1,
            approval_count=1,
            review_activity=[{"author": {"username": "peer"}, "state": "APPROVED"}],
        )
        forge_head(post.mr_url, ForgeHead("a" * 40, approved_at_head=False, votes=(HeadVote("peer", current=True),)))
        slack = FakeSlack(
            thread_replies=[{"ts": post.slack_thread_ts, "reactions": [{"name": "eyes", "users": ["UPEER001"]}]}],
            members=[active_member("UPEER001", "peer")],
        )
        resolve = slack.resolve_unique_active_user_id

        def lookup(handle: str) -> str:
            if handle == "peer":
                msg = "directory read failed"
                raise RuntimeError(msg)
            return resolve(handle)

        assert resolve("UPEER001") == "UPEER001"
        with patch.object(slack, "resolve_unique_active_user_id", side_effect=lookup) as directory:
            signals = ReviewNagScanner(messaging=slack, host=host).scan()
        directory.assert_any_call("peer")
        assert [signal.kind for signal in signals] == ["review_channel.held"]
        assert not slack.posts
        post.refresh_from_db()
        assert (post.nag_count, post.last_nag_at) == (0, None)

    def test_expedited_work_shortens_only_the_first_reminder(self) -> None:
        root = _recent_ts(13)
        post = _seed(thread_ts=root, days_old=13 / 24)
        PullRequest.objects.create(ticket=Ticket.objects.create(extra=due_today()), url=post.mr_url, repo="x", iid="1")
        slack = FakeSlack(thread_replies=[{"ts": root, "bot_id": "BFACTORY"}])
        scanner = ReviewNagScanner(messaging=slack, host=FakeHost())
        assert [signal.kind for signal in scanner.scan()] == ["review_nag.ping"]
        scanner.now = timezone.now() + dt.timedelta(hours=25)
        assert scanner.scan() == []
        scanner.now += dt.timedelta(days=1)
        assert [signal.kind for signal in scanner.scan()] == ["review_nag.ping"]

    def test_a_follow_up_does_not_restart_the_fibonacci_clock(self) -> None:
        now = timezone.now()
        _seed(days_old=12, nag_count=2, last_nag_at=now - dt.timedelta(days=4))
        slack = FakeSlack(thread_replies=[{"ts": _recent_ts(25), "bot_id": "BFACTORY", "text": "Now ready."}])

        assert [signal.kind for signal in ReviewNagScanner(messaging=slack, host=FakeHost(), now=now).scan()] == [
            "review_nag.ping"
        ]

    def test_the_nag_builder_resolves_the_requester_at_its_overlay(self) -> None:
        backend = OverlayBackends(name="t3-test", hosts=(FakeHost(),), messaging=FakeSlack())
        with (
            patch("teatree.loop.colleague_selection.colleague_action_allowed", return_value=True),
            patch("teatree.loop.domain_jobs._user_slack_id_for_overlay", return_value="UOWNER") as resolve,
        ):
            jobs = _followup_jobs_for_overlay(backend)

        nags = [job.scanner for job in jobs if isinstance(job.scanner, ReviewNagScanner)]
        resumes = [job.scanner for job in jobs if isinstance(job.scanner, ReviewRequestResumeScanner)]
        assert len(nags) == 1
        assert nags[0].requester_slack_id == "UOWNER"
        assert len(resumes) == 1
        assert resumes[0].requester_slack_id == "UOWNER"
        resolve.assert_called_once_with("t3-test")

    def test_unreadable_requester_id_builds_a_safe_nag(self) -> None:
        backend = OverlayBackends(name="t3-test", hosts=(FakeHost(),), messaging=FakeSlack())
        with (
            patch("teatree.loop.colleague_selection.colleague_action_allowed", return_value=True),
            patch("teatree.loop.domain_jobs._user_slack_id_for_overlay", side_effect=RuntimeError("unreadable")),
        ):
            jobs = _followup_jobs_for_overlay(backend)

        nags = [job.scanner for job in jobs if isinstance(job.scanner, ReviewNagScanner)]
        resumes = [job.scanner for job in jobs if isinstance(job.scanner, ReviewRequestResumeScanner)]
        assert len(nags) == 1
        assert nags[0].requester_slack_id == ""
        assert len(resumes) == 1
        assert resumes[0].requester_slack_id == ""

    def test_idle_over_two_days_re_asks_on_thread(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert len(slack.posts) == 1
        sent = slack.posts[0]
        assert sent["channel"] == _CHANNEL
        assert sent["thread_ts"] == "ts.1"
        assert sent["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"
        post.refresh_from_db()
        assert post.last_nag_at is not None
        assert [s.kind for s in signals] == ["review_nag.ping"]
        assert post.last_nag_reply_ts == "reply.1"

    def test_reply_timestamp_field_exists(self) -> None:
        assert "last_nag_reply_ts" in {field.name for field in ReviewRequestPost._meta.fields}


class TestOwnerAuthorshipGuard(_PermittingPostureMixin, TestCase):
    def test_colleague_row_skips_before_claim_and_preserves_nag_state(self) -> None:
        prior = timezone.now() - dt.timedelta(days=9)
        post = _seed(days_old=30.0, last_nag_at=prior, nag_count=2)
        slack = FakeSlack()

        with patch("teatree.loop.scanners.review_nag.ReviewNagClaim.take") as take:
            signals = ReviewNagScanner(
                messaging=slack,
                host=FakeHost(author="colleague"),
                identities=("owner",),
            ).scan()

        take.assert_not_called()
        post.refresh_from_db()
        assert post.last_nag_at == prior
        assert post.nag_count == 2
        assert post.done_at is None
        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.foreign_author"]

    def test_unknown_authorship_cases_refuse_before_claim(self) -> None:
        cases = (
            (FakeHost(author=""), ("owner",)),
            (FakeHost(raise_on_author=RuntimeError("down")), ("owner",)),
            (None, ("owner",)),
        )
        for index, (host, identities) in enumerate(cases, start=1):
            _seed(url=f"https://gitlab.example/x/-/merge_requests/{100 + index}", days_old=30.0)
            slack = FakeSlack()
            with self.subTest(index=index), patch("teatree.loop.scanners.review_nag.ReviewNagClaim.take") as take:
                signals = ReviewNagScanner(messaging=slack, host=host, identities=identities).scan()
                take.assert_not_called()
                assert slack.posts == []
                assert signals[-1].kind == "review_nag.authorship_unreadable"

    def test_configured_identity_does_not_depend_on_current_credential(self) -> None:
        hosts = (
            FakeHost(user="", author="owner"),
            FakeHost(raise_on_current_user=RuntimeError("down"), author="owner"),
        )
        for index, host in enumerate(hosts, start=1):
            _seed(
                url=f"https://gitlab.example/x/-/merge_requests/{300 + index}",
                thread_ts=f"ts.{index}",
                days_old=30.0,
            )
            slack = FakeSlack()

            with self.subTest(index=index):
                signals = ReviewNagScanner(messaging=slack, host=host, identities=()).scan()

                assert len(slack.posts) == 1
                assert [signal.kind for signal in signals] == ["review_nag.ping"]

    def test_owner_authorship_is_positive_and_only_posts_once(self) -> None:
        post = _seed(days_old=30.0)
        slack = FakeSlack()
        scanner = ReviewNagScanner(messaging=slack, host=FakeHost(), identities=("owner",))

        scanner.scan()
        scanner.scan()

        assert len(slack.posts) == 1
        post.refresh_from_db()
        assert post.last_nag_reply_ts == "reply.1"

    def test_colleague_is_refused_directly_and_by_every_scheduled_posture(self) -> None:
        for index, posture in enumerate(("afk", "present", "maintenance"), start=1):
            url = f"https://gitlab.example/x/-/merge_requests/{200 + index}"
            post = _seed(url=url, days_old=30.0)
            slack = FakeSlack()
            host = FakeHost(author="colleague")
            direct = ReviewNagScanner(messaging=slack, host=host, identities=("owner",)).scan()
            assert direct[-1].kind == "review_nag.foreign_author"
            assert slack.posts == []
            _attribute(post, "t3-test")

            backend = OverlayBackends(name="t3-test", hosts=(host,), messaging=slack)
            with (
                self.subTest(posture=posture),
                patch(
                    "teatree.loop.colleague_selection.colleague_action_allowed",
                    side_effect=lambda action, *_a, _posture=posture, **_k: (
                        _posture != "afk" or action != "review_nag_post"
                    ),
                ),
                patch("teatree.loop.domain_jobs._user_identity_aliases_for_overlay", return_value=("owner",)),
            ):
                jobs = _followup_jobs_for_overlay(backend)
                scheduled = [job.scanner for job in jobs if isinstance(job.scanner, ReviewNagScanner)]
                if posture == "afk":
                    assert scheduled == []
                else:
                    resumes = [job.scanner for job in jobs if isinstance(job.scanner, ReviewRequestResumeScanner)]
                    assert scheduled[0].identities == ("owner",)
                    assert resumes[0].identities == ("owner",)
                    signals = scheduled[0].scan()
                    assert signals[-1].kind == "review_nag.foreign_author"
            assert slack.posts == []

    def test_fresh_post_within_one_day_does_not_ping(self) -> None:
        _seed(days_old=0.5)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert slack.posts == []
        assert signals == []

    def test_a_colleague_reply_an_hour_ago_does_not_push_the_reminder_back(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(thread_replies=[{"ts": _recent_ts(1), "user": "UNOBODY1"}])
        ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert len(slack.posts) == 1

    def test_our_own_reminder_an_hour_ago_holds_the_next_one(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(thread_replies=[{"ts": _recent_ts(1), "bot_id": "B1"}])
        ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert slack.posts == []

    def test_thread_read_failure_skips_this_tick(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(raise_on_thread_read=RuntimeError("slack down"))
        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert slack.posts == []
        assert signals == []

    def test_other_overlay_and_unattributed_rows_are_skipped(self) -> None:
        _attribute(_seed(), "overlay-a")
        _attribute(_seed(url="https://gitlab.example/x/-/merge_requests/2"), None)
        slack = FakeSlack()

        signals = ReviewNagScanner(
            messaging=slack,
            host=FakeHost(),
            overlay_name="overlay-b",
        ).scan()

        assert signals == []
        assert slack.posts == []


class TestNoDoublePing(_PermittingPostureMixin, TestCase):
    def test_ping_signal_marks_a_batch_attempted_for_this_scan(self) -> None:
        _seed(days_old=5.0)
        _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=5.0)
        scanner = ReviewNagScanner(messaging=FakeSlack(), host=FakeHost())
        ping = ScanSignal(kind="review_nag.ping", summary="sent", payload={})

        with patch.object(ReviewNagScanner, "_process_one", return_value=ping) as process:
            assert scanner.scan() == [ping]

        process.assert_called_once()

    def test_misaligned_siblings_wait_for_the_slowest_backoff_then_share_the_step(self) -> None:
        first = _seed(days_old=30.0, last_nag_at=timezone.now() - dt.timedelta(days=10), nag_count=2)
        second = _seed(
            url="https://gitlab.example/x/-/merge_requests/2",
            days_old=30.0,
            last_nag_at=timezone.now() - dt.timedelta(days=1),
            nag_count=1,
        )
        slack = FakeSlack()
        now = timezone.now()

        assert ReviewNagScanner(messaging=slack, host=FakeHost(), now=now).scan() == []
        assert slack.posts == []

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), now=now + dt.timedelta(days=2, hours=1)).scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        assert len(slack.posts) == 1
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.nag_count == second.nag_count == 3
        assert first.last_nag_at == second.last_nag_at

    def test_batch_thread_gets_one_ping_and_one_shared_backoff(self) -> None:
        self.enterContext(review_group_mention("S0REVIEWERS"))
        first = _seed(days_old=5.0)
        second = _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=5.0)
        other = _seed(url="https://gitlab.example/x/-/merge_requests/3", thread_ts="ts.other", days_old=0.5)
        closed = _seed(url="https://gitlab.example/x/-/merge_requests/4", days_old=5.0)
        closed.done_at = timezone.now()
        closed.save(update_fields=["done_at"])
        slack = FakeSlack(
            usergroups=[_REVIEWERS_GROUP],
            thread_replies=[{"ts": "ts.1", "reactions": [{"name": "eyes", "users": ["UOWNER"], "count": 1}]}],
        )

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        assert slack.posts == [
            {
                "channel": _CHANNEL,
                "text": "<!subteam^S0REVIEWERS> could you please have another look?",
                "thread_ts": "ts.1",
            }
        ]
        first.refresh_from_db()
        second.refresh_from_db()
        other.refresh_from_db()
        closed.refresh_from_db()
        assert first.last_nag_at == second.last_nag_at
        assert first.last_nag_at is not None
        assert first.nag_count == second.nag_count == 1
        assert first.last_nag_reply_ts == second.last_nag_reply_ts == "reply.1"
        assert other.last_nag_at is None
        assert closed.last_nag_at is None

    def test_closed_siblings_recent_nag_cannot_hold_open_thread(self) -> None:
        open_post = _seed(days_old=5.0)
        closed = _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=5.0)
        closed.done_at = timezone.now()
        closed.last_nag_at = timezone.now()
        closed.save(update_fields=["done_at", "last_nag_at"])
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        assert len(slack.posts) == 1
        open_post.refresh_from_db()
        assert open_post.nag_count == 1

    def test_recent_last_nag_at_blocks_re_ping(self) -> None:
        _seed(days_old=10.0, last_nag_at=timezone.now() - dt.timedelta(hours=6))
        slack = FakeSlack()
        assert ReviewNagScanner(messaging=slack, host=FakeHost()).scan() == []
        assert slack.posts == []

    def test_re_pings_again_after_two_more_idle_days(self) -> None:
        post = _seed(days_old=10.0, last_nag_at=timezone.now() - dt.timedelta(days=2, hours=1))
        slack = FakeSlack()
        ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert len(slack.posts) == 1
        post.refresh_from_db()
        assert timezone.now() - post.last_nag_at < dt.timedelta(minutes=1)

    def test_double_scan_in_same_window_pings_once(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        scanner = ReviewNagScanner(messaging=slack, host=FakeHost())
        scanner.scan()
        scanner.scan()
        assert len(slack.posts) == 1

    def test_one_hundred_follow_up_rows_for_one_thread_run_one_after_another_post_exactly_once(self) -> None:
        rows = [_seed(url=f"https://gitlab.example/x/-/merge_requests/{number}", days_old=5.0) for number in range(100)]
        slack = FakeSlack()

        runs = [[signal.kind for signal in ReviewNagScanner(messaging=slack, host=FakeHost()).scan()] for _ in range(3)]

        assert runs == [["review_nag.ping"], [], []]
        assert len(slack.posts) == 1
        nag_counts = ReviewRequestPost.objects.filter(pk__in=[row.pk for row in rows]).values_list(
            "nag_count", flat=True
        )
        assert set(nag_counts) == {1}

    def test_the_same_thread_after_its_next_scheduled_step_day_posts_once_more(self) -> None:
        post = _seed(days_old=30.0)
        slack = FakeSlack()
        first = timezone.now()
        step = reask_gap(1)
        wider_step = reask_gap(2)

        def scan_at(moment: dt.datetime) -> list[str]:
            return [signal.kind for signal in ReviewNagScanner(messaging=slack, host=FakeHost(), now=moment).scan()]

        assert wider_step > step
        assert scan_at(first) == ["review_nag.ping"]
        assert scan_at(first + step - dt.timedelta(hours=1)) == []
        assert scan_at(first + step) == ["review_nag.ping"]
        assert scan_at(first + step) == []
        assert scan_at(first + step + wider_step - dt.timedelta(hours=1)) == []
        assert scan_at(first + step + wider_step) == ["review_nag.ping"]
        assert len(slack.posts) == 3
        post.refresh_from_db()
        assert post.nag_count == 3

    def test_rows_for_several_threads_run_one_after_another_post_once_per_thread(self) -> None:
        threads = ("ts.a", "ts.b", "ts.c")
        rows = [
            _seed(url=f"https://gitlab.example/x/-/merge_requests/{number}", thread_ts=thread, days_old=5.0)
            for number, thread in enumerate(threads * 4, start=1)
        ]
        slack = FakeSlack()

        first = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        second = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert [signal.kind for signal in first] == ["review_nag.ping"] * len(threads)
        assert second == []
        assert sorted(post["thread_ts"] for post in slack.posts) == sorted(threads)
        for row in rows:
            row.refresh_from_db()
            assert row.nag_count == 1


class TestReaskMention(_PermittingPostureMixin, TestCase):
    def _re_ask(self, slack: FakeSlack, *, overlay: str = "") -> str:
        url = f"https://gitlab.example/x/-/merge_requests/{ReviewRequestPost.objects.count() + 1}"
        _attribute(_seed(url=url, days_old=3.0), overlay)
        before = len(slack.posts)
        ReviewNagScanner(messaging=slack, host=FakeHost(), overlay_name=overlay).scan()
        return slack.posts[-1]["text"] if len(slack.posts) > before else ""

    def test_a_handle_the_usergroups_list_knows_renders_a_group_mention(self) -> None:
        self.enterContext(review_group_mention("S0REVIEWERS"))

        text = self._re_ask(FakeSlack(usergroups=[_REVIEWERS_GROUP]))

        assert text.startswith("<!subteam^")
        assert text == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_a_configured_request_recipient_is_excluded_from_reminders(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        slack = FakeSlack(
            thread_replies=[{"ts": "ts.1", "reactions": [{"name": "eyes", "users": [recipient]}]}],
            members=[active_member(recipient, "review-recipient")],
        )

        with review_request_mention("t3-teatree"):
            text = self._re_ask(slack, overlay="t3-teatree")

        assert text == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_an_engaged_reviewer_still_gets_the_reminder_when_the_request_recipient_also_engages(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        slack = FakeSlack(
            thread_replies=[{"ts": "ts.1", "reactions": [{"name": "eyes", "users": [recipient, "UPEER00"]}]}],
            members=[active_member(recipient, "review-recipient"), active_member("UPEER00", "peer")],
        )

        with review_request_mention("t3-teatree"):
            text = self._re_ask(slack, overlay="t3-teatree")

        assert text == "<@UPEER00> could you please have another look?"

    def test_an_empty_setting_posts_no_mention_and_looks_nothing_up(self) -> None:
        self.enterContext(review_group_mention(""))
        slack = FakeSlack(usergroups=[_REVIEWERS_GROUP])

        assert self._re_ask(slack) == ""
        assert slack.lookups == []

    def test_unresolved_requester_id_uses_group_even_with_engagement(self) -> None:
        self.enterContext(review_group_mention("S0REVIEWERS"))
        _seed(days_old=5.0)
        slack = FakeSlack(usergroups=[_REVIEWERS_GROUP], members=[active_member("UPEER00", "peer")])
        host = FakeHost(comments=[{"author": {"username": "peer"}}])

        ReviewNagScanner(messaging=slack, host=host, requester_slack_id="").scan()

        assert slack.posts[0]["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_requester_is_not_mentioned_as_the_engaged_reviewer(self) -> None:
        self.enterContext(review_group_mention("S0REVIEWERS"))
        _seed(days_old=5.0)
        slack = FakeSlack(usergroups=[_REVIEWERS_GROUP], members=[active_member("UOWNER", "owner")])
        host = FakeHost(comments=[{"author": {"username": "owner"}}])

        ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER").scan()

        assert slack.posts[0]["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_a_requested_reviewer_who_has_not_reviewed_is_not_named(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(members=[active_member("UPEER00", "peer")])
        host = FakeHost(requested_reviewers=[{"username": "peer"}])

        ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER").scan()

        assert slack.posts[0]["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_a_colleague_who_replied_in_the_thread_is_named_instead_of_the_group(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(
            thread_replies=[{"ts": _recent_ts(72), "user": "UPEER00"}], members=[active_member("UPEER00", "peer")]
        )

        ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert slack.posts[0]["text"] == "<@UPEER00> could you please have another look?"

    def test_the_factory_and_the_author_never_make_anyone_engaged(self) -> None:
        _seed(days_old=5.0)
        slack = FakeSlack(
            thread_replies=[
                {"ts": _recent_ts(72), "user": "UBOT0001", "bot_id": "B1"},
                {"ts": _recent_ts(70), "user": "UAUTHOR1"},
            ],
            members=[{**active_member("UBOT0001", "factory"), "is_bot": True}, active_member("UAUTHOR1", "owner")],
        )

        ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert slack.posts[0]["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_no_safe_mention_refuses_the_post_and_releases_the_claim(self) -> None:
        self.enterContext(review_group_mention(""))
        post = _seed(days_old=5.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.mention_held"]
        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 0

    def test_held_reask_does_not_walk_the_directory_on_every_tick(self) -> None:
        self.enterContext(review_group_mention(""))
        _seed(days_old=5.0)
        slack = FakeSlack()
        host = FakeHost(comments=[{"author": {"username": "absent_lookup_peer"}}])
        scanner = ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER")

        assert [signal.kind for signal in scanner.scan()] == ["review_nag.mention_held"]
        assert [signal.kind for signal in scanner.scan()] == ["review_nag.mention_held"]
        assert "users.list" not in slack.lookups

    def test_held_reask_repeated_case_starts_with_empty_cache(self) -> None:
        self.enterContext(review_group_mention(""))
        _seed(days_old=5.0)
        slack = FakeSlack()
        host = FakeHost(comments=[{"author": {"username": "absent_lookup_peer"}}])

        signals = ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.mention_held"]
        assert "users.list" not in slack.lookups

    def test_batch_thread_holds_once_with_one_directory_lookup(self) -> None:
        self.enterContext(review_group_mention(""))
        _seed(days_old=5.0)
        _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=5.0)
        slack = FakeSlack()
        host = FakeHost(comments=[{"author": {"username": "single_lookup_peer"}}])

        signals = ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.mention_held"]
        assert "users.list" not in slack.lookups
        assert slack.posts == []


class TestMrStateGate(_PermittingPostureMixin, TestCase):
    def test_merged_mr_reacts_and_closes_without_pinging(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        host = FakeHost(open_state=PrOpenState.MERGED, author="a-colleague")
        scanner = ReviewNagScanner(messaging=slack, host=host, identities=("owner",))

        with patch.object(
            cold_reader,
            "mapping_setting",
            return_value={"gitlab.example": ["owner-bot"]},
        ):
            signal = scanner._settled_skip(post, slack, timezone.now(), host, review_ask_decision(post.mr_url, host))

        assert slack.posts == []
        assert slack.reactions == [{"channel": _CHANNEL, "ts": "ts.1", "emoji": "merge"}]
        post.refresh_from_db()
        assert post.done_at is not None
        assert signal is not None
        assert signal.kind == "review_request_merge_react.reacted"

    def test_closed_mr_marks_done_without_pinging(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(open_state=PrOpenState.CLOSED)).scan()
        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is not None
        assert [s.kind for s in signals] == ["review_nag.mr_closed"]

    def test_draft_mr_is_skipped_not_closed(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(draft_state=DraftState.DRAFT)).scan()
        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None  # a draft may become ready later — never closed
        assert [s.kind for s in signals] == ["review_nag.mr_draft"]

    def test_unreadable_draft_state_skips_the_group_ping(self) -> None:
        """An unreadable draft flag must not @-mention the group (fail CLOSED).

        The re-ping is a colleague-visible post, so "the forge did not answer"
        cannot license nagging about an MR that may be held back as a Draft. The
        row stays open and unstamped, so the next tick retries.
        """
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(draft_state=DraftState.UNKNOWN)).scan()
        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None
        assert post.last_nag_at is None
        assert [s.kind for s in signals] == ["review_nag.mr_state_unreadable"]

    def test_approved_mr_is_skipped_not_closed(self) -> None:
        register_owner_aliases("request-owner")
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        forge_head(post.mr_url, ForgeHead("a" * 40, approved_at_head=True, votes=(HeadVote("reviewer", current=True),)))
        host = FakeHost(approved_by=["reviewer"], user="request-owner")
        signals = ReviewNagScanner(messaging=slack, host=host).scan()
        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None  # left open so a later merge-react still fires
        assert [s.kind for s in signals] == ["review_nag.mr_approved"]

    def test_an_approval_count_with_no_reviewer_activity_holds_the_reminder(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(approvals_left=0, approval_count=1)).scan()
        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None  # left open so a later merge-react still fires
        assert [s.kind for s in signals] == ["review_nag.mr_state_unreadable"]

    def test_no_required_approvals_and_no_votes_still_pings(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(approvals_left=0, approval_count=0)).scan()
        assert len(slack.posts) == 1
        assert [s.kind for s in signals] == ["review_nag.ping"]

    def test_unreadable_approval_count_holds_the_ping(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost(approval_count=None)).scan()
        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.mr_state_unreadable"]


class TestNagOnlyWhenNobodyActed(_PermittingPostureMixin, TestCase):
    def _scan(self, host: FakeHost) -> tuple[ReviewRequestPost, FakeSlack, list[str]]:
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=host, identities=("owner",)).scan()
        post.refresh_from_db()
        return post, slack, [signal.kind for signal in signals]

    def test_own_bot_and_system_notes_still_nag(self) -> None:
        host = FakeHost(
            review_activity=[
                {"author": {"username": "owner"}, "system": False, "body": "self-review"},
                {"author": {"username": "a-colleague"}, "system": True, "body": "requested review"},
                {"author": {"username": "ci-bot", "bot": True}, "system": False, "body": "pipeline"},
                {"author": {"username": "project_42_bot_abc"}, "system": False, "body": "token bot"},
            ]
        )

        _, slack, kinds = self._scan(host)

        assert kinds == ["review_nag.ping"]
        assert len(slack.posts) == 1

    def test_a_colleague_comment_suppresses_the_nag(self) -> None:
        host = FakeHost(review_activity=[{"author": {"username": "a-colleague"}, "system": False, "body": "nit"}])

        post, slack, kinds = self._scan(host)

        assert kinds == ["review_nag.mr_reviewed"]
        assert slack.posts == []
        assert (post.done_at, post.last_nag_at, post.nag_count) == (None, None, 0)

    def test_a_changes_requested_review_suppresses_the_nag(self) -> None:
        host = FakeHost(review_activity=[{"user": {"login": "a-colleague"}, "state": "CHANGES_REQUESTED"}])

        _, slack, kinds = self._scan(host)

        assert kinds == ["review_nag.mr_reviewed"]
        assert slack.posts == []

    def test_a_suppressed_row_is_not_read_again_on_the_next_tick(self) -> None:
        _, _, kinds = self._scan(FakeHost(review_activity=[{"author": {"username": "a-colleague"}}]))
        unreachable = FakeHost(raise_on_author=AssertionError("held"), raise_on_lookup=AssertionError("held"))
        slack = FakeSlack(raise_on_thread_read=AssertionError("held"))

        again = ReviewNagScanner(messaging=slack, host=unreachable, identities=("owner",)).scan()

        assert kinds == ["review_nag.mr_reviewed"]
        assert again == []
        assert slack.posts == []

    def test_an_unreadable_review_activity_does_not_nag(self) -> None:
        post, slack, kinds = self._scan(FakeHost(raise_on_review_activity=RuntimeError("gitlab 500")))

        assert kinds == ["review_nag.mr_state_unreadable"]
        assert slack.posts == []
        assert post.last_nag_at is None

    def test_an_approved_row_with_unreadable_reviewer_activity_holds_the_reminder(self) -> None:
        host = FakeHost(
            approved_by=["BobExample"],
            approvals_left=0,
            raise_on_review_activity=RuntimeError("forge unavailable"),
        )

        post, slack, kinds = self._scan(host)

        assert kinds == ["review_nag.mr_state_unreadable"]
        assert slack.posts == []
        assert (post.done_at, post.last_nag_at, post.nag_count) == (None, None, 0)


class TestUnreadableMrStateFailsClosed(_PermittingPostureMixin, TestCase):
    """An unverifiable merge request is never @-mentioned to the group.

    The harmful direction is POSTING: every one of these paths ends in a
    colleague-visible ping about a merge request whose state nothing could
    establish. Each leaves the row open and unstamped, so the next tick retries
    once the read works again.
    """

    def test_the_same_fixture_without_the_failure_does_ping(self) -> None:
        """The control: nothing about this scanner or fake suppresses the ping on its own."""
        _seed(days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert len(slack.posts) == 1
        assert [s.kind for s in signals] == ["review_nag.ping"]

    def test_unreadable_approval_state_skips_the_group_ping(self) -> None:
        """The approval probe answered neither approved nor unapproved — so no nag.

        An approval probe that reported "not approved" on a failed read would
        re-ping the group about a merge request review has already finished on.
        """
        post = _seed(days_old=3.0)
        slack = FakeSlack()
        host = FakeHost(raise_on_approvals=RuntimeError("gitlab 500"))

        signals = ReviewNagScanner(messaging=slack, host=host).scan()

        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None
        assert post.last_nag_at is None
        assert post.nag_count == 0
        assert [s.kind for s in signals] == ["review_nag.mr_state_unreadable"]

    def test_unknown_open_state_skips_the_group_ping(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(open_state=PrOpenState.UNKNOWN)).scan()

        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None
        assert post.last_nag_at is None
        assert [s.kind for s in signals] == ["review_nag.mr_state_unreadable"]

    def test_open_state_lookup_failure_skips_the_group_ping(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        host = FakeHost(raise_on_lookup=RuntimeError("gitlab 500"))

        signals = ReviewNagScanner(messaging=slack, host=host).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.mr_state_unreadable"]

    def test_no_host_skips_the_group_ping(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=None).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.authorship_unreadable"]

    def test_an_unparsable_url_skips_the_group_ping(self) -> None:
        """A URL without a forge leaves authorship unknown."""
        _seed(url="not-a-url", days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), identities=("owner",)).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.authorship_unreadable"]


class TestPausedRequestIsNeverPinged(_PermittingPostureMixin, TestCase):
    """A request the owner reacted "hold" on is theirs to release, not ours to escalate."""

    def test_the_requesters_own_pause_reaction_still_holds_the_nag(self) -> None:
        _seed(days_old=10.0)
        pause = {"name": "double_vertical_bar", "users": ["UOWNER"], "count": 1}
        slack = FakeSlack(thread_replies=[{"ts": "ts.1", "reactions": [pause]}], root_reactions=[pause])
        host = FakeHost()

        with (
            patch.object(host, "get_pr_open_state", wraps=host.get_pr_open_state) as open_read,
            patch.object(slack, "fetch_message", wraps=slack.fetch_message) as root_read,
        ):
            signals = ReviewNagScanner(messaging=slack, host=host, requester_slack_id="UOWNER").scan()

        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.mr_paused"]
        open_read.assert_called_once()
        root_read.assert_not_called()

    def test_closed_paused_request_is_marked_done(self) -> None:
        post = _seed(days_old=10.0)
        pause = {"name": "double_vertical_bar", "users": ["UOWNER"], "count": 1}
        slack = FakeSlack(thread_replies=[{"ts": "ts.1", "reactions": [pause]}])

        signals = ReviewNagScanner(
            messaging=slack, host=FakeHost(open_state=PrOpenState.CLOSED), requester_slack_id="UOWNER"
        ).scan()

        post.refresh_from_db()
        assert post.done_at is not None
        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.mr_closed"]

    def test_not_yet_due_paused_request_emits_no_signal(self) -> None:
        _seed(days_old=0.5)
        pause = {"name": "double_vertical_bar", "users": ["UOWNER"], "count": 1}
        slack = FakeSlack(thread_replies=[{"ts": "ts.1", "reactions": [pause]}])

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert signals == []
        assert slack.posts == []

    def test_pause_on_a_reply_still_checks_the_root(self) -> None:
        _seed(days_old=10.0)
        pause = {"name": "double_vertical_bar", "users": ["UOWNER"], "count": 1}
        slack = FakeSlack(thread_replies=[{"ts": "ts.2", "reactions": [pause]}])

        with patch.object(slack, "fetch_message", wraps=slack.fetch_message) as root_read:
            signals = ReviewNagScanner(messaging=slack, host=FakeHost(), requester_slack_id="UOWNER").scan()

        assert [signal.kind for signal in signals] == ["review_nag.ping"]
        root_read.assert_called_once()

    def test_a_paused_request_is_not_nagged(self) -> None:
        post = _seed(days_old=10.0)
        slack = FakeSlack(root_reactions=[{"name": "double_vertical_bar", "count": 1}])

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert slack.posts == []
        post.refresh_from_db()
        assert post.done_at is None
        assert post.last_nag_at is None
        assert post.nag_count == 0
        assert [s.kind for s in signals] == ["review_nag.mr_paused"]

    def test_an_unreadable_pause_state_is_not_nagged(self) -> None:
        _seed(days_old=10.0)
        slack = FakeSlack(raise_on_message_read=RuntimeError("slack down"))

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.mr_paused"]

    def test_an_empty_root_message_is_not_nagged(self) -> None:
        _seed(days_old=10.0)
        slack = FakeSlack(root_message_missing=True)

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.mr_paused"]

    def test_an_unrelated_reaction_on_the_root_does_not_hold_the_nag(self) -> None:
        """The control: only a configured PAUSE reaction holds it."""
        _seed(days_old=10.0)
        slack = FakeSlack(root_reactions=[{"name": "tada", "count": 1}])

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert len(slack.posts) == 1
        assert [s.kind for s in signals] == ["review_nag.ping"]


class TestPostFailure(_PermittingPostureMixin, TestCase):
    def test_not_in_channel_releases_claim_and_reports_failure(self) -> None:
        post = _seed(days_old=3.0)
        slack = FakeSlack(raise_on_post=RuntimeError("not_in_channel"))
        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        post.refresh_from_db()
        assert post.last_nag_at is None  # claim released so a future tick retries
        assert [s.kind for s in signals] == ["review_nag.post_failed"]

    def test_api_failure_body_releases_claim_and_reports_failure(self) -> None:
        post = _seed(days_old=3.0)
        signals = ReviewNagScanner(
            messaging=FakeSlack(post_response={"ok": False, "error": "missing_scope"}),
            host=FakeHost(),
        ).scan()
        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 0
        assert [signal.kind for signal in signals] == ["review_nag.post_failed"]


class TestConcurrentTickPingsOnce(_PermittingPostureMixin, TestCase):
    def test_two_snapshots_ping_once(self) -> None:
        _seed(days_old=3.0, thread_ts="ts.77")
        scanner = ReviewNagScanner(messaging=FakeSlack(), host=FakeHost())
        snap_a = ReviewRequestPost.objects.get(slack_thread_ts="ts.77")
        snap_b = ReviewRequestPost.objects.get(slack_thread_ts="ts.77")
        slack = FakeSlack()
        right_now = timezone.now()
        with patch("teatree.loop.scanners.review_nag._consult_guard_before_nag", return_value=None):
            sig_a = scanner._post_reask(snap_a, slack, right_now, dt.timedelta(days=2))
            sig_b = scanner._post_reask(snap_b, slack, right_now, dt.timedelta(days=2))
        assert len(slack.posts) == 1
        assert [s.kind for s in (sig_a, sig_b) if s is not None] == ["review_nag.ping"]


class TestReconcileBeforeNag(_PermittingPostureMixin, TestCase):
    def test_out_of_band_reconcile_skips_the_ping(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        target = GuardTarget(channel_id=_CHANNEL, channel_name="rev", token="xoxb")
        with (
            patch("teatree.core.gates.review_request_guard.resolve_guard_target", return_value=target),
            patch(
                "teatree.core.gates.review_request_guard.reconcile_out_of_band",
                return_value=ReconcileResult(
                    ReconcileStatus.RECONCILED,
                    "https://team.slack.com/archives/C/p1",
                ),
            ),
        ):
            signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert slack.posts == []
        assert any(s.kind == "review_nag.reconciled" for s in signals)

    def test_unreadable_guard_refuses_before_claim(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()
        with (
            patch("teatree.core.gates.review_request_guard.resolve_guard_target", return_value=None),
            patch("teatree.loop.scanners.review_nag.ReviewNagClaim.take") as take,
        ):
            signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        take.assert_not_called()
        assert slack.posts == []
        assert [signal.kind for signal in signals] == ["review_nag.guard_unreadable"]


class TestMisc(_PermittingPostureMixin, TestCase):
    def test_done_row_is_skipped(self) -> None:
        post = _seed(days_old=10.0)
        ReviewRequestPost.objects.filter(pk=post.pk).update(done_at=timezone.now())
        slack = FakeSlack()
        assert ReviewNagScanner(messaging=slack, host=FakeHost()).scan() == []

    def test_no_messaging_backend_is_a_noop(self) -> None:
        _seed(days_old=3.0)
        assert ReviewNagScanner(messaging=None, host=FakeHost()).scan() == []

    def test_scanner_name(self) -> None:
        assert ReviewNagScanner(messaging=FakeSlack()).name == "review_nag"

    def test_multiple_rows_each_pinged(self) -> None:
        _seed(url="https://gitlab.example/x/-/merge_requests/11", thread_ts="ts.A", days_old=3.0)
        _seed(url="https://gitlab.example/x/-/merge_requests/12", thread_ts="ts.B", days_old=4.0)
        slack = FakeSlack()
        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()
        assert {p["thread_ts"] for p in slack.posts} == {"ts.A", "ts.B"}
        assert [s.kind for s in signals] == ["review_nag.ping", "review_nag.ping"]


class TestCustomNow(_PermittingPostureMixin, TestCase):
    def test_now_override_gates_the_two_day_window(self) -> None:
        ReviewRequestPost.objects.create(
            mr_url="https://gitlab.example/x/-/merge_requests/99",
            overlay="",
            slack_channel_id=_CHANNEL,
            slack_thread_ts="ts.99",
            created_at=dt.datetime(2026, 5, 1, 12, 0, tzinfo=dt.UTC),
        )
        slack = FakeSlack()
        # +1 day → within window → no ping.
        ReviewNagScanner(messaging=slack, host=FakeHost(), now=dt.datetime(2026, 5, 2, 12, 0, tzinfo=dt.UTC)).scan()
        assert slack.posts == []
        # +3 days → past the window → ping.
        ReviewNagScanner(messaging=slack, host=FakeHost(), now=dt.datetime(2026, 5, 4, 12, 0, tzinfo=dt.UTC)).scan()
        assert len(slack.posts) == 1


class TestNagPatienceFollowsTheRepoOwner(_PermittingPostureMixin, TestCase):
    """A slow-review repository keeps a longer interval.

    The interval is the only thing that varies — the mention and the text are the
    same wherever the MR lives.
    """

    _DEVOPS_MR = "https://gitlab.example/group/charts/-/merge_requests/3"

    @staticmethod
    def _devops_everywhere(_slug: str) -> RepoOwner:
        return RepoOwner.DEVOPS

    def test_an_engineering_repo_still_pings_after_two_idle_days(self) -> None:
        _seed(days_old=3.0)
        slack = FakeSlack()

        ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert len(slack.posts) == 1

    def test_a_devops_repo_is_still_waiting_at_three_idle_days(self) -> None:
        _seed(url=self._DEVOPS_MR, days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=self._devops_everywhere).scan()

        assert slack.posts == []
        assert signals == []

    def test_a_devops_repo_pings_once_its_own_window_passes(self) -> None:
        _seed(url=self._DEVOPS_MR, days_old=8.0)
        slack = FakeSlack()

        ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=self._devops_everywhere).scan()

        assert len(slack.posts) == 1

    def test_the_patient_owner_re_pings_on_its_own_interval_too(self) -> None:
        """``last_nag_at`` is read against the same interval, not a fixed two days."""
        _seed(url=self._DEVOPS_MR, days_old=30.0, last_nag_at=timezone.now() - dt.timedelta(days=3))
        slack = FakeSlack()

        ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=self._devops_everywhere).scan()

        assert slack.posts == []

    def test_the_text_is_the_same_whoever_owns_the_repo(self) -> None:
        _seed(url=self._DEVOPS_MR, days_old=8.0)
        slack = FakeSlack()

        ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=self._devops_everywhere).scan()

        assert slack.posts[0]["text"] == "<!subteam^S0REVIEWERS> could you please have another look?"

    def test_the_resolver_is_asked_about_the_repo_slug_not_the_url(self) -> None:
        seen: list[str] = []

        def _record(slug: str) -> RepoOwner:
            seen.append(slug)
            return RepoOwner.ENGINEERING

        _seed(url=self._DEVOPS_MR, days_old=3.0)
        ReviewNagScanner(
            messaging=FakeSlack(),
            host=FakeHost(),
            identities=("owner",),
            repo_owner=_record,
        ).scan()

        assert seen == ["group/charts"]

    def test_an_unidentified_forge_stops_before_requesting_the_repository_rota(self) -> None:
        seen: list[str] = []

        def _record(slug: str) -> RepoOwner:
            seen.append(slug)
            return RepoOwner.DEVOPS

        _seed(url="not-a-url", days_old=3.0)
        ReviewNagScanner(
            messaging=FakeSlack(),
            host=FakeHost(),
            identities=("owner",),
            repo_owner=_record,
        ).scan()

        assert seen == []


class TestSuccessiveNagsWidenOnTheFibonacciSchedule(_PermittingPostureMixin, TestCase):
    """Each unanswered re-ask waits the admin's Fibonacci days: 1, 2, 3, 5.

    Each row is probed an hour BEFORE its window closes as well as after, so a
    schedule that widened too little would post early and fail here rather than
    pass on the later assertion alone.
    """

    _START = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
    _GAP_DAYS = (1, 2, 3, 5)

    def test_the_gap_between_re_asks_follows_the_schedule(self) -> None:
        post = ReviewRequestPost.objects.create(
            mr_url="https://gitlab.example/x/-/merge_requests/7",
            overlay="",
            slack_channel_id=_CHANNEL,
            slack_thread_ts="ts.7",
            created_at=self._START - dt.timedelta(days=100),
            last_nag_at=self._START,
        )
        slack = FakeSlack()
        moment = self._START

        for nags_so_far, gap_days in enumerate(self._GAP_DAYS):
            just_short = moment + dt.timedelta(days=gap_days, hours=-1)
            ReviewNagScanner(messaging=slack, host=FakeHost(), now=just_short).scan()
            assert len(slack.posts) == nags_so_far, f"posted early at gap {gap_days}d"

            moment += dt.timedelta(days=gap_days, hours=1)
            ReviewNagScanner(messaging=slack, host=FakeHost(), now=moment).scan()
            assert len(slack.posts) == nags_so_far + 1, f"did not post after gap {gap_days}d"
            post.refresh_from_db()
            assert post.nag_count == nags_so_far + 1


class TestNagCountRollsBackWithTheClaim(_PermittingPostureMixin, TestCase):
    """A nag that never reached Slack must not advance the backoff.

    ``nag_count`` is claimed in the same conditional ``UPDATE`` as
    ``last_nag_at``, so a post that is blocked or fails in transport releases
    both — otherwise a permanently-gated row would widen its own window to the
    ceiling without a single re-ask ever having been delivered.
    """

    def test_a_blocked_post_restores_both_the_stamp_and_the_count(self) -> None:
        post = _seed(days_old=30.0, nag_count=2)
        sibling = _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=30.0, nag_count=2)
        slack = FakeSlack()
        gated = TeaTreeConfig(user=UserSettings())
        seed_forbidding_posture()

        with patch("teatree.config.load_config", return_value=gated):
            signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert slack.posts == []
        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 2
        sibling.refresh_from_db()
        assert sibling.nag_count == 2
        assert [s.kind for s in signals] == ["review_nag.gated"]

    def test_a_failed_post_restores_both_the_stamp_and_the_count(self) -> None:
        post = _seed(days_old=30.0, nag_count=2)
        sibling = _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=30.0, nag_count=2)
        slack = FakeSlack(raise_on_post=RuntimeError("not_in_channel"))

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 2
        sibling.refresh_from_db()
        assert sibling.nag_count == 2
        assert [s.kind for s in signals] == ["review_nag.post_failed"]

    def test_a_delivered_re_ask_advances_the_count(self) -> None:
        """The control: the two rollbacks above are not asserting a count that never moves."""
        post = _seed(days_old=30.0, nag_count=2)

        ReviewNagScanner(messaging=FakeSlack(), host=FakeHost()).scan()

        post.refresh_from_db()
        assert post.nag_count == 3
        assert post.last_nag_at is not None


def _devops(_slug: str) -> RepoOwner:
    return RepoOwner.DEVOPS


class TestBackoffCapAsksTheOwnerInsteadOfNaggingForever(_PermittingPostureMixin, TestCase):
    """A slow-review repository has a ceiling: at the cap the owner is asked instead."""

    def test_at_the_cap_a_question_is_recorded_and_nothing_is_posted(self) -> None:
        post = _seed(days_old=200.0, nag_count=5)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=_devops).scan()

        assert slack.posts == []
        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 5
        question = DeferredQuestion.objects.get(dedupe_marker=mr_state_marker(post.mr_url))
        assert post.mr_url in question.question
        assert [s.kind for s in signals] == ["review_nag.backoff_exhausted"]

    def test_sibling_at_cap_holds_the_batch(self) -> None:
        primary = _seed(days_old=200.0)
        _seed(url="https://gitlab.example/x/-/merge_requests/2", days_old=200.0, nag_count=5)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=_devops).scan()

        assert slack.posts == []
        assert signals
        assert all(signal.kind == "review_nag.backoff_exhausted" for signal in signals)
        assert DeferredQuestion.objects.filter(dedupe_marker=mr_state_marker(primary.mr_url)).exists()

    def test_one_step_below_the_cap_still_re_asks_the_group(self) -> None:
        """The control: the cap, not the fixture's age or count, is what stops the nag."""
        _seed(days_old=200.0, nag_count=3)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=_devops).scan()

        assert len(slack.posts) == 1
        assert DeferredQuestion.objects.count() == 0
        assert [s.kind for s in signals] == ["review_nag.ping"]

    def test_a_refused_question_leaves_the_row_untouched_for_a_later_tick(self) -> None:
        post = _seed(days_old=200.0, nag_count=5)
        slack = FakeSlack()
        no_slots = TeaTreeConfig(
            user=UserSettings(),
        )

        with (
            patch("teatree.config.load_config", return_value=no_slots),
            patch.object(mr_state_question, "MAX_OPEN_QUESTIONS", 0),
        ):
            signals = ReviewNagScanner(messaging=slack, host=FakeHost(), repo_owner=_devops).scan()

        assert slack.posts == []
        assert DeferredQuestion.objects.count() == 0
        post.refresh_from_db()
        assert post.nag_count == 5
        assert signals == []


class TestAnEngineeringReminderNeverStops(_PermittingPostureMixin, TestCase):
    """Engineering reminders continue on the Fibonacci days, 34 and onward, with no owner card."""

    def test_after_the_21_day_gap_the_next_reminder_waits_34_days_and_is_sent(self) -> None:
        post = _seed(days_old=200.0, nag_count=7, last_nag_at=timezone.now() - dt.timedelta(days=35))
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert [s.kind for s in signals] == ["review_nag.ping"]
        assert DeferredQuestion.objects.count() == 0
        post.refresh_from_db()
        assert post.nag_count == 8

    def test_it_is_not_sent_before_the_34_days(self) -> None:
        _seed(days_old=200.0, nag_count=7, last_nag_at=timezone.now() - dt.timedelta(days=33))
        slack = FakeSlack()

        assert ReviewNagScanner(messaging=slack, host=FakeHost()).scan() == []
        assert slack.posts == []


class TestFactoryReviewedRepoIsNeverPinged(_PermittingPostureMixin, TestCase):
    """A repo the factory reviews itself never reaches a colleague's thread.

    The re-ping @-mentions colleagues, so the route the post command refuses on has to hold
    here too: a factory-reviewed repo's row enters the ledger by other doors — the
    manual-broadcast seeder — and nothing stood between that row and the group.
    """

    _FACTORY_MR = "https://gitlab.example/infra-org/deploy-charts/-/merge_requests/7"

    def _factory_reviews_deploy_charts(self) -> MagicMock:
        def route(slug: str, **_: str) -> ReviewRoute:
            return ReviewedByFactory.THE_FACTORY if slug == "infra-org/deploy-charts" else ReviewChannel("rev", "C1")

        return self.enterContext(patch("teatree.core.review.review_route.review_route_for_slug", side_effect=route))

    def test_a_factory_reviewed_repos_row_is_skipped_before_the_claim(self) -> None:
        self._factory_reviews_deploy_charts()
        post = _seed(url=self._FACTORY_MR, days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert slack.posts == []
        assert [s.kind for s in signals] == ["review_nag.mr_factory_reviewed"]
        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.nag_count == 0
        # Left open on purpose: the merge-react shares ``done_at`` and still closes the row.
        assert post.done_at is None

    def test_a_repo_the_factory_does_not_review_still_pings(self) -> None:
        self._factory_reviews_deploy_charts()
        _seed(url="https://gitlab.example/infra-org/shared-skills/-/merge_requests/7", days_old=3.0)
        slack = FakeSlack()

        signals = ReviewNagScanner(messaging=slack, host=FakeHost()).scan()

        assert len(slack.posts) == 1
        assert [s.kind for s in signals] == ["review_nag.ping"]

    def test_the_route_is_read_at_the_scanners_own_overlay(self) -> None:
        route = self._factory_reviews_deploy_charts()
        _attribute(_seed(url=self._FACTORY_MR, days_old=3.0), "t3-acme")

        ReviewNagScanner(messaging=FakeSlack(), host=FakeHost(), overlay_name="t3-acme").scan()

        assert {call.kwargs["overlay_name"] for call in route.call_args_list} == {"t3-acme"}


class TestTheNagReadsSettingsAtTheScannersOwnOverlay(TestCase):
    """Settings are read at the scanner's OWN overlay, never the tick's ambient scope.

    The loop builds one nag scanner per registered overlay from a process that belongs to
    none of them, so an ambient read resolves the global scope and an overlay's own row is
    unreachable by construction. The backoff ceiling is the observable: a tight per-overlay
    ceiling exhausts the backoff, while another overlay keeps the global one and pings.
    """

    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(_CHANNEL)
        ambient = TeaTreeConfig(user=UserSettings())
        patcher = patch("teatree.config.load_config", return_value=ambient)
        patcher.start()
        self.addCleanup(patcher.stop)
        seed_permitting_posture()
        identity_patcher = patch.object(
            cold_reader,
            "mapping_setting",
            return_value={"gitlab.example": ["owner"]},
        )
        identity_patcher.start()
        self.addCleanup(identity_patcher.stop)
        self.enterContext(review_group_mention("S0REVIEWERS"))

    def test_the_guard_reads_the_scanners_overlay_and_the_posts_own_channel(self) -> None:
        post = _attribute(_seed(days_old=3.0), "t3-acme")
        target = GuardTarget(channel_id=post.slack_channel_id, channel_name="", token="xoxb-test")

        with patch("teatree.core.gates.review_request_guard.resolve_guard_target", return_value=target) as resolve:
            ReviewNagScanner(messaging=FakeSlack(), host=FakeHost(), overlay_name="t3-acme").scan()

        resolve.assert_called_once_with(post.slack_channel_id, overlay_name="t3-acme")
