"""The MR-triage surveyor surfaces verdicts and asks the owner when needed.

The scanner's whole job is to run the operator's own open MRs through the pure
ladder and say what each one needs. It never posts to colleagues or dispatches,
but it does create owner questions for missing review requests. The cases below
pin both the facts it reads and the bounded effects it owns.
"""

import datetime as dt
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import ClassVar
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.backend_registry import ReviewSearchSpec
from teatree.core.gates.review_request_guard import GuardTarget
from teatree.core.models import DeferredQuestion, PullRequest, ReviewRequestPost, Ticket
from teatree.core.publishing.forge_head import ForgeHead, HeadVote
from teatree.core.review.mr_state_question import mr_state_marker
from teatree.core.review.mr_triage import RepoOwner, TriageAction, TriageReason
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory, ReviewRoute
from teatree.loop.scanner_factories import _mr_triage_scanner_for
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner
from teatree.types import RawAPIDict
from tests._control_store import bound_control_store
from tests._expedite_kit import due_today
from tests._forge_heads import forge_head
from tests._owner_aliases import OwnerNamedCase
from tests.teatree_loop.test_scanners import FakeCodeHost as _BaseFakeCodeHost

_REPO = "https://gitlab.example.com/group/repo/-/merge_requests"
_OTHER_REPO = "https://gitlab.example.com/other/repo/-/merge_requests"
_SCOPE = ("https://gitlab.example.com/group/",)


@dataclass
class FakeCodeHost(_BaseFakeCodeHost):
    review_activity: list[RawAPIDict] = field(default_factory=list)

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        return DraftState.NOT_DRAFT

    def get_pr_author(self, *, pr_url: str) -> str:
        return self.user

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> RawAPIDict:
        return {
            "approvals_left": 1,
            "approved_by": [],
            "count": len(self.review_activity),
            **super().get_mr_approvals(repo=repo, pr_iid=pr_iid),
        }

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self.review_activity


def _mr(iid: int, **payload: object) -> dict[str, object]:
    if isinstance(pipeline := payload.get("head_pipeline"), dict):
        payload["head_pipeline"] = {"sha": f"{iid:040d}", **pipeline}
    return {"iid": iid, "title": f"MR {iid}", "web_url": f"{_REPO}/{iid}", "sha": f"{iid:040d}", **payload}


def _green(iid: int, **payload: object) -> dict[str, object]:
    return _mr(iid, head_pipeline={"status": "success"}, **payload)


def _opened(iid: int, *, days_ago: float = 2.0, **payload: object) -> dict[str, object]:
    """A green merge request carrying the creation stamp the channel read is measured against."""
    return _green(iid, created_at=(timezone.now() - dt.timedelta(days=days_ago)).isoformat(), **payload)


def _no_pipeline(iid: int, *, days_ago: float = 2.0, **payload: object) -> dict[str, object]:
    """GitLab's list shape: an open merge request whose payload carries no pipeline at all."""
    return _mr(iid, created_at=(timezone.now() - dt.timedelta(days=days_ago)).isoformat(), **payload)


@contextmanager
def _channel() -> Generator[None]:
    target = GuardTarget(channel_id="C1", channel_name="reviews", token="xoxb-bot")
    with patch("teatree.loop.scanners.mr_triage_scan.resolve_guard_target", return_value=target):
        yield


@contextmanager
def _reads(*, ok: bool = True, asked: tuple[str, ...] = ()) -> Generator[None]:
    """Stage the review channel's history. ``ok=False`` is a FAILED read, never an empty one."""
    now = timezone.now().timestamp()
    matches = [type("M", (), {"pr_url": url, "ts": f"{now:.6f}"})() for url in asked]
    read = type("R", (), {"ok": ok, "matches": matches})
    provider = type("P", (), {"read_recent_review_matches": lambda _spec: read()})
    with patch("teatree.core.backend_registry.get_backend_provider", return_value=provider):
        yield


@contextmanager
def _routed(routes: dict[str, ReviewRoute], *, unreadable: frozenset[str] = frozenset()) -> Generator[list[str]]:
    """Route each repository (a URL fragment) to its channel, and stage each channel's history.

    Yields the channel ids read, in order. A channel in *unreadable* answers a FAILED read.
    """
    read_channels: list[str] = []

    def route(url: str, **_: str) -> ReviewRoute:
        return next((declared for fragment, declared in routes.items() if fragment in url), None)

    def read(spec: ReviewSearchSpec) -> object:
        read_channels.append(spec.channel_id)
        return type("R", (), {"ok": spec.channel_id not in unreadable, "matches": []})()

    def resolve(channel_id: str, channel_name: str = "", **_: str) -> GuardTarget:
        return GuardTarget(channel_id=channel_id, channel_name=channel_name, token="xoxb-bot")

    provider = type("P", (), {"read_recent_review_matches": staticmethod(read)})
    with (
        patch("teatree.loop.scanners.mr_triage_scan.review_route_for_mr", side_effect=route),
        patch("teatree.loop.scanners.mr_triage_scan.resolve_guard_target", side_effect=resolve),
        patch("teatree.core.backend_registry.get_backend_provider", return_value=provider),
    ):
        yield read_channels


def _open_mr_questions() -> list[DeferredQuestion]:
    return list(DeferredQuestion.pending().filter(dedupe_marker__startswith="mr-state:"))


def _grouped(iid: int, *, repo: str = _REPO, **payload: object) -> dict[str, object]:
    """A merge request whose title shares a ticket reference with its siblings."""
    return _mr(iid, title=f"feat: part {iid} (repo#42)", web_url=f"{repo}/{iid}", **payload)


def _seed_request(iid: int, *, days_idle: float) -> ReviewRequestPost:
    return ReviewRequestPost.objects.create(
        mr_url=f"{_REPO}/{iid}",
        overlay="",
        slack_channel_id="C1",
        slack_thread_ts=f"ts.{iid}",
        created_at=timezone.now() - dt.timedelta(days=days_idle),
    )


def _actions(signals: list[ScanSignal]) -> list[object]:
    return [s.payload["action"] for s in signals]


@dataclass
class _RecordingCiEnricher:
    urls: list[str] = field(default_factory=list)
    status: str = "failed"

    observed: list[tuple[str, str]] = field(default_factory=list)

    def observe_open_prs(self, heads: Iterable[tuple[str, str]]) -> None:
        self.observed.extend(heads)

    def status_for(self, *, url: str, head_sha: str) -> str:
        _ = head_sha
        self.urls.append(url)
        return self.status


class TestAListingWithNoPipelineFieldStillReadsCi(TestCase):
    """GitLab's MR LIST payload carries no `head_pipeline`, so the enricher IS the CI source.

    Without one every merge request on that forge reads UNKNOWN forever: a green MR waits on
    `ci_not_green` every tick, the review-request ask never fires, and a group holding an
    unreadable sibling is held for good.
    """

    def test_the_factory_wired_surveyor_reads_ci_a_gitlab_listing_never_carried(self) -> None:
        enricher = _RecordingCiEnricher(status="success")
        host = FakeCodeHost(user="alice", my_prs=[_no_pipeline(40)])
        backend = OverlayBackends(name="overlay-a", hosts=(host,), identities=("alice",))

        with patch("teatree.loop.scanner_factories._allowed_url_prefixes_for_host", return_value=_SCOPE):
            scanner = _mr_triage_scanner_for(backend, ci_enricher=enricher)
        assert scanner is not None
        with _channel(), _reads():
            signals = scanner.scan()

        assert _actions(signals) == [TriageAction.REQUEST_REVIEW]
        assert enricher.urls == [f"{_REPO}/40"]
        assert [q.dedupe_marker for q in _open_mr_questions()] == [
            mr_state_marker(f"{_REPO}/40", head_sha=f"{40:040d}")
        ]

    def test_no_enricher_leaves_the_same_mr_waiting_on_unknown_ci(self) -> None:
        # The control: the verdict above is the enricher's doing, not the payload's.
        with _channel(), _reads():
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_no_pipeline(41)])
            ).scan()

        assert _actions(signals) == [TriageAction.WAIT]

    def test_it_reports_the_in_scope_mrs_the_payload_left_unread_before_reading_any(self) -> None:
        enricher = _RecordingCiEnricher(status="success")
        host = FakeCodeHost(
            user="alice",
            my_prs=[
                _no_pipeline(50),
                _no_pipeline(51),
                _opened(52),
                {**_no_pipeline(53), "web_url": f"{_OTHER_REPO}/53"},
            ],
        )

        with _channel(), _reads():
            list(MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host, ci_enricher=enricher).triaged())

        assert sorted(enricher.observed) == [(f"{_REPO}/50", f"{50:040d}"), (f"{_REPO}/51", f"{51:040d}")]

    def test_a_payload_that_carries_its_own_pipeline_never_queries_the_enricher(self) -> None:
        enricher = _RecordingCiEnricher(status="success")

        with _channel(), _reads():
            MrTriageScanner(
                allowed_url_prefixes=_SCOPE,
                host=FakeCodeHost(user="alice", my_prs=[_opened(42)]),
                ci_enricher=enricher,
            ).scan()

        assert enricher.urls == [], "the payload short-circuit bounds the per-tick read budget"


class TestItSurfacesAVerdictPerMr(OwnerNamedCase):
    owner_handle = "alice"

    def test_a_red_mr_asks_for_the_ci_fix(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(1, head_pipeline={"status": "failed"})])

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.FIX_CI]

    def test_a_green_mr_with_no_ledger_row_is_an_owner_question_not_a_review_request(self) -> None:
        """No row does not prove nobody was asked, so the ladder must not act on it."""
        host = FakeCodeHost(user="alice", my_prs=[_green(2)])

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER]

    def test_a_requested_mr_past_its_window_names_the_group_ping(self) -> None:
        _seed_request(3, days_idle=3.0)
        host = FakeCodeHost(user="alice", my_prs=[_green(3)])

        signals = MrTriageScanner(
            allowed_url_prefixes=_SCOPE, host=host, repo_owner=lambda _slug: RepoOwner.ENGINEERING
        ).scan()

        assert _actions(signals) == [TriageAction.GROUP_PING]

    def test_the_same_mr_on_a_devops_repo_is_still_waiting(self) -> None:
        _seed_request(4, days_idle=3.0)
        host = FakeCodeHost(user="alice", my_prs=[_green(4)])

        signals = MrTriageScanner(
            allowed_url_prefixes=_SCOPE, host=host, repo_owner=lambda _slug: RepoOwner.DEVOPS
        ).scan()

        assert _actions(signals) == [TriageAction.WAIT]

    def test_an_approved_mr_needs_nothing(self) -> None:
        _seed_request(5, days_idle=30.0)
        host = FakeCodeHost(
            user="alice",
            my_prs=[_green(5)],
            approvals={"approvals_left": 0, "approved_by": ["bo"]},
        )
        host.review_activity = [{"state": "APPROVED", "author": {"username": "bo"}}]
        forge_head(f"{_REPO}/5", ForgeHead("a" * 40, approved_at_head=True, votes=(HeadVote("bo", current=True),)))

        signals = MrTriageScanner(host=host, allowed_url_prefixes=_SCOPE).scan()

        assert signals == []

    def test_expedited_devops_work_with_only_the_owners_approval_is_due(self) -> None:
        post = _seed_request(39, days_idle=13 / 24)
        PullRequest.objects.create(
            ticket=Ticket.objects.create(extra=due_today()), url=post.mr_url, repo="group/repo", iid="39"
        )
        host = FakeCodeHost(user="alice", my_prs=[_green(39)], approvals={"approvals_left": 0})
        host.review_activity = [{"state": "APPROVED", "author": {"username": "alice"}}]
        forge_head(post.mr_url, ForgeHead("a" * 40, approved_at_head=True, votes=(HeadVote("alice", current=True),)))
        scanner = MrTriageScanner(host=host, repo_owner=lambda _slug: RepoOwner.DEVOPS, allowed_url_prefixes=_SCOPE)

        assert _actions(scanner.scan()) == [TriageAction.GROUP_PING]

    def test_triage_waits_for_the_next_reminders_interval(self) -> None:
        post = _seed_request(43, days_idle=10)
        post.nag_count = 2
        post.last_nag_at = timezone.now() - dt.timedelta(days=2)
        post.save(update_fields=["nag_count", "last_nag_at"])
        scanner = MrTriageScanner(host=FakeCodeHost(user="alice", my_prs=[_green(43)]), allowed_url_prefixes=_SCOPE)

        assert _actions(scanner.scan()) == [TriageAction.WAIT]

    def test_a_github_threshold_without_readable_votes_holds_the_ping(self) -> None:
        _seed_request(38, days_idle=30.0)
        host = FakeCodeHost(user="alice", my_prs=[_green(38)], approvals={"approvals_left": 0, "count": 1})

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER]

    def test_a_draft_leaves_triage_entirely(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_green(6, draft=True)])

        assert MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan() == []


class TestWhatItCannotKnowBecomesAQuestion(TestCase):
    def test_an_mr_with_no_review_request_row_and_no_ci_is_an_owner_question(self) -> None:
        """Neither signal is readable, so the ladder's fallback is the honest answer."""
        host = FakeCodeHost(user="alice", my_prs=[_mr(7)])

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER]

    def test_an_unreadable_approval_probe_does_not_claim_the_mr_is_unapproved(self) -> None:
        _seed_request(8, days_idle=30.0)
        host = FakeCodeHost(user="alice", my_prs=[_green(8)], raise_on_approvals=RuntimeError("forge down"))

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER]


class TestItIsBoundedAndScoped(TestCase):
    def test_it_stops_at_the_per_tick_cap(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_green(n) for n in range(10)])

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host, max_mrs_per_tick=3).scan()

        assert len(signals) == 3

    def test_an_mr_outside_the_overlays_url_claim_is_skipped(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_green(9)])

        signals = MrTriageScanner(host=host, allowed_url_prefixes=("https://gitlab.example.com/other/",)).scan()

        assert signals == []

    def test_the_factory_wires_the_overlay_url_claim_into_the_surveyor(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_green(9)])
        backend = OverlayBackends(name="overlay-a", hosts=(host,), identities=("alice",))

        with patch(
            "teatree.loop.scanner_factories._allowed_url_prefixes_for_host",
            return_value=("https://gitlab.example.com/other/",),
        ):
            scanner = _mr_triage_scanner_for(backend, ci_enricher=_RecordingCiEnricher())

        assert scanner is not None
        assert scanner.scan() == []


class TestAWorkGroupIsHeldUntilEveryMemberIsReady(TestCase):
    def test_a_red_sibling_holds_the_green_member(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[
                _grouped(20, head_pipeline={"status": "success"}),
                _grouped(21, head_pipeline={"status": "failed"}),
            ],
        )

        held = [
            s
            for s in MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()
            if s.payload["url"] == f"{_REPO}/20"
        ]

        assert [s.payload["action"] for s in held] == [TriageAction.WAIT]
        assert held[0].payload["reason"] is TriageReason.WORK_GROUP_NOT_READY
        assert held[0].payload["detail"] == f"{_REPO}/20"

    def test_a_draft_sibling_holds_the_group_it_belongs_to(self) -> None:
        """The draft leaves triage on its own account; its group still waits for it."""
        host = FakeCodeHost(
            user="alice",
            my_prs=[_grouped(22, head_pipeline={"status": "success"}), _grouped(23, draft=True)],
        )

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.WAIT]

    def test_a_group_whose_members_are_all_green_is_not_held(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[
                _grouped(24, head_pipeline={"status": "success"}),
                _grouped(25, head_pipeline={"status": "success"}),
            ],
        )

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER, TriageAction.ASK_OWNER]

    def test_a_merge_request_that_shares_no_signal_is_never_held_by_its_own_group(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_green(26), _grouped(27, head_pipeline={"status": "failed"})])

        surfaced = [
            s
            for s in MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()
            if s.payload["url"] == f"{_REPO}/26"
        ]

        assert [s.payload["action"] for s in surfaced] == [TriageAction.ASK_OWNER]
        assert surfaced[0].payload["detail"] == ""

    def test_an_outside_sibling_the_listing_cannot_show_green_holds_the_group_unread(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[
                _grouped(28, head_pipeline={"status": "success"}, created_at=timezone.now().isoformat()),
                _grouped(29, repo=_OTHER_REPO),
            ],
        )
        enricher = _RecordingCiEnricher()
        scanner = MrTriageScanner(host=host, allowed_url_prefixes=(f"{_REPO}/",), ci_enricher=enricher)

        with _channel(), _reads():
            survey = scanner._survey(("alice",))
            signals = scanner.scan()

        assert list(survey.merge_requests) == [f"{_REPO}/28"]
        assert [(s.payload["url"], s.payload["action"]) for s in signals] == [(f"{_REPO}/28", TriageAction.WAIT)]
        assert signals[0].payload["reason"] is TriageReason.WORK_GROUP_NOT_READY
        assert enricher.urls == []
        assert _open_mr_questions() == []

    def test_an_outside_red_sibling_holds_the_green_member(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[
                _grouped(30, head_pipeline={"status": "success"}),
                _grouped(31, repo=_OTHER_REPO, head_pipeline={"status": "failed"}),
            ],
        )

        signals = MrTriageScanner(host=host, allowed_url_prefixes=(f"{_REPO}/",)).scan()

        assert [(s.payload["url"], s.payload["action"]) for s in signals] == [(f"{_REPO}/30", TriageAction.WAIT)]


class TestAnUnresolvedScopeReadsNothing(TestCase):
    """An empty scope is an unresolved one — never every merge request the credential can list."""

    def test_an_empty_scope_neither_lists_nor_asks_the_owner(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_opened(34)])

        with _channel(), _reads(), patch.object(host, "list_my_prs", wraps=host.list_my_prs) as listing:
            signals = MrTriageScanner(host=host, allowed_url_prefixes=()).scan()

        assert signals == []
        listing.assert_not_called()
        assert _open_mr_questions() == []

    def test_the_factory_with_an_unresolved_scope_asks_the_owner_nothing(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_opened(35)])
        backend = OverlayBackends(name="overlay-a", hosts=(host,), identities=("alice",))

        with patch("teatree.loop.scanner_factories._allowed_url_prefixes_for_host", return_value=()):
            scanner = _mr_triage_scanner_for(backend, ci_enricher=_RecordingCiEnricher())
        assert scanner is not None
        with _channel(), _reads():
            assert scanner.scan() == []

        assert _open_mr_questions() == []


class TestAMissingReviewIsProvedAgainstTheChannel(TestCase):
    """The one fact no ledger can supply: nobody has been asked yet.

    An absent ledger row is silence, so the surveyor reads the review channel
    itself. What it earns there is the ladder's review-request rung — the first
    time a merge request nobody ever asked about becomes visible as such.
    """

    def test_a_green_mr_the_channel_never_carried_is_a_review_request(self) -> None:
        with _channel(), _reads():
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_opened(30)])
            ).scan()

        assert _actions(signals) == [TriageAction.REQUEST_REVIEW]

    def test_an_ask_already_in_the_channel_is_not_a_second_request(self) -> None:
        """Asked out of band, so the ledger holds no clock — it waits rather than ask again."""
        with _channel(), _reads(asked=(f"{_REPO}/31",)):
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_opened(31)])
            ).scan()

        assert _actions(signals) == [TriageAction.WAIT]
        assert _open_mr_questions() == []

    def test_a_failed_channel_read_is_never_a_missing_review(self) -> None:
        with _channel(), _reads(ok=False):
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_opened(32)])
            ).scan()

        assert _actions(signals) == [TriageAction.ASK_OWNER]

    def test_the_missing_review_is_a_question_not_only_the_statusline(self) -> None:
        """The surveyor's question is the factory's own: only the review-request sender asks the owner."""
        with _channel(), _reads():
            MrTriageScanner(allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_opened(33)])).scan()

        [question] = _open_mr_questions()
        assert question.dedupe_marker == mr_state_marker(f"{_REPO}/33", head_sha=f"{33:040d}")
        assert question.audience == DeferredQuestion.Audience.INTERNAL

    def test_a_surveyor_whose_verdict_a_sender_acts_on_asks_nothing(self) -> None:
        with _channel(), _reads():
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE,
                host=FakeCodeHost(user="alice", my_prs=[_opened(38)]),
                ask_owner_on_missing_review=False,
            ).scan()

        assert _actions(signals) == [TriageAction.REQUEST_REVIEW]
        assert _open_mr_questions() == []

    def test_a_held_group_member_asks_the_owner_nothing(self) -> None:
        host = FakeCodeHost(
            user="alice",
            my_prs=[_opened(34, title="feat: part a (repo#7)"), _opened(35, title="feat: part b (repo#7)", draft=True)],
        )

        with _channel(), _reads():
            MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _open_mr_questions() == []


class TestAFactoryReviewedRepoIsNeverAskedAbout(TestCase):
    """R2 is a declared route the ladder already carries; the surveyor has to feed it."""

    def test_a_factory_reviewed_repo_surfaces_no_review_request(self) -> None:
        with _routed({"group/repo": ReviewedByFactory.THE_FACTORY}):
            signals = MrTriageScanner(
                allowed_url_prefixes=_SCOPE, host=FakeCodeHost(user="alice", my_prs=[_opened(36)])
            ).scan()

        assert signals == []

    def test_a_factory_reviewed_repo_still_owes_its_ci_fix(self) -> None:
        """The factory's own review answers for everything social and for nothing else."""
        host = FakeCodeHost(user="alice", my_prs=[_mr(37, head_pipeline={"status": "failed"})])

        with _routed({"group/repo": ReviewedByFactory.THE_FACTORY}):
            signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert _actions(signals) == [TriageAction.FIX_CI]


class TestEachRepositorysChannelIsReadOnceAndOnlyItsOwnVerdictsDependOnIt(TestCase):
    _OTHER = "https://gitlab.example.com/group/other/-/merge_requests"
    _ROUTES: ClassVar[dict[str, ReviewRoute]] = {
        "group/repo": ReviewChannel("crew", "C_CREW"),
        "group/other": ReviewChannel("ops", "C_OPS"),
    }

    def _scan(self, *, unreadable: frozenset[str] = frozenset()) -> tuple[dict[object, object], list[str]]:
        my_prs = [_opened(40), _opened(41, web_url=f"{self._OTHER}/41")]
        host = FakeCodeHost(user="alice", my_prs=my_prs)
        with _routed(self._ROUTES, unreadable=unreadable) as read_channels:
            signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()
        return {s.payload["url"]: s.payload["action"] for s in signals}, read_channels

    def test_each_declared_channel_is_read_once_for_its_own_merge_requests(self) -> None:
        actions, read_channels = self._scan()

        assert sorted(read_channels) == ["C_CREW", "C_OPS"]
        assert actions == dict.fromkeys((f"{_REPO}/40", f"{self._OTHER}/41"), TriageAction.REQUEST_REVIEW)

    def test_an_unreadable_channel_leaves_only_its_own_merge_requests_unknown(self) -> None:
        actions, _ = self._scan(unreadable=frozenset({"C_OPS"}))

        assert actions == {f"{_REPO}/40": TriageAction.REQUEST_REVIEW, f"{self._OTHER}/41": TriageAction.ASK_OWNER}

    def test_a_repository_with_no_route_reads_no_channel_and_is_asked_for_as_never_requested(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_opened(42)])

        with _routed({}) as read_channels:
            signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()

        assert read_channels == []
        assert _actions(signals) == [TriageAction.REQUEST_REVIEW]


class TestItNeverPostsToColleagues(TestCase):
    def test_surfacing_a_group_ping_posts_nothing_and_marks_nothing(self) -> None:
        post = _seed_request(10, days_idle=3.0)
        host = FakeCodeHost(user="alice", my_prs=[_green(10)])

        MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host, repo_owner=lambda _slug: RepoOwner.ENGINEERING).scan()

        post.refresh_from_db()
        assert post.last_nag_at is None
        assert post.done_at is None

    def test_every_signal_carries_the_mr_and_the_reason(self) -> None:
        host = FakeCodeHost(user="alice", my_prs=[_mr(11, head_pipeline={"status": "failed"})])

        signal = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host).scan()[0]

        assert signal.payload["url"] == f"{_REPO}/11"
        assert signal.payload["reason"]
        assert f"{_REPO}/11" in signal.summary or "11" in signal.summary


@dataclass
class _ListingByAuthorHost(FakeCodeHost):
    by_author: dict[str, list[dict[str, object]]] = field(default_factory=dict)

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[dict[str, object]]:
        _ = updated_after
        return self.by_author.get(author, [])


class TestItTriagesWhatTheFactoryBotOpened(TestCase):
    """The factory bot opens the factory's merge requests, so the owner's handles alone list none of them."""

    def setUp(self) -> None:
        self.control_store = bound_control_store(self)

    def test_a_red_mr_the_declared_bot_opened_asks_for_the_ci_fix(self) -> None:
        host = _ListingByAuthorHost(by_author={"factory-bot": [_mr(51, head_pipeline={"status": "failed"})]})
        self.control_store.set_setting("derived_forge_identities", {"gitlab.example.com": ["factory-bot"]})

        signals = MrTriageScanner(allowed_url_prefixes=_SCOPE, host=host, identities=("alice",)).scan()

        assert [s.payload["url"] for s in signals] == [f"{_REPO}/51"]
        assert _actions(signals) == [TriageAction.FIX_CI]
