"""The factory repository's open ready merge requests are reviewed whether or not they name a reviewer."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from unittest.mock import patch

import pytest

from teatree.core.backend_protocols import CodeHostBackend, DraftState, PrOpenState, ReviewState
from teatree.core.models import DeferredQuestion, IncomingEvent, PullRequest, Task, Ticket
from teatree.core.models.ticket_review_admission import AUTOMATIC, ORIGIN_KEY
from teatree.core.models.ticket_start_record import StartSource, approve_start, start_approval
from teatree.core.review.pristine import Refusal
from teatree.loop.dispatch import dispatch
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_reactions import wired
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.types import RawAPIDict
from tests._declared_repos import FORMER_GROUP_ACTIONS, declaring, entry
from tests._overlay_hooks import stub_overlay
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core.conftest import record_review_context_for_test
from tests.teatree_loop._review_fixture import complete_review_task
from tests.teatree_loop.scanners.event_reactions._merge_request_events import AdmittedLoopsCase

OWNER = "the-owner"
FACTORY_ACCOUNT = "factory-account"
BOT = "factory-bot"
REPO = "team/project"
OTHER_REPO = "team/elsewhere"
HEAD = "a" * 40
PUSHED = "b" * 40


def _mr(
    iid: int,
    *,
    repo: str = REPO,
    author: str = "a-colleague",
    draft: bool = False,
    reviewers: tuple[str, ...] = (),
) -> RawAPIDict:
    return {
        "iid": iid,
        "project_id": 101,
        "web_url": f"https://gitlab.example/{repo}/-/merge_requests/{iid}",
        "created_at": "2026-11-27T09:00:00.000Z",
        "updated_at": "2026-11-27T09:00:00.000Z",
        "author": {"username": author},
        "state": "opened",
        "draft": draft,
        "sha": HEAD,
        "source_branch": f"feature-{iid}",
        "reviewers": [{"username": name} for name in reviewers],
        "assignees": [],
    }


def poll(scanner: ReviewerPrsScanner) -> None:
    """One poll: the signals it still owns are persisted, and what it stored for intake is handled by the worker."""
    previous = wired.register_deciders(ReviewerPrsScanner, lambda: [scanner])
    try:
        persist_agent_actions(dispatch(scanner.scan()))
        for row in IncomingEvent.objects.filter(processed_at__isnull=True):
            handle_incoming_event(row)
    finally:
        wired.register_deciders(ReviewerPrsScanner, previous)


def _overlays() -> dict[str, object]:
    return {"t3-teatree": stub_overlay()}


@dataclass
class FakeForge:
    """The forge as the scanner lists it and as the existing admission reads one merge request."""

    open_by_repo: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    listed_repos: list[str] = field(default_factory=list)
    activity: list[RawAPIDict] = field(default_factory=list)
    head: str = HEAD
    review_state: ReviewState = ReviewState.NONE

    def current_user(self) -> str:
        return FACTORY_ACCOUNT

    def list_review_requested_prs(self, *, reviewer: str, updated_after: str | None = None) -> list[RawAPIDict]:
        return []

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]:
        self.listed_repos.append(repo)
        return list(self.open_by_repo.get(repo, []))

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        return self.review_state

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN

    def _mr(self, pr_url: str) -> dict[str, Any]:
        mrs = (mr for listed in self.open_by_repo.values() for mr in listed)
        return cast("dict[str, Any]", next(mr for mr in mrs if mr["web_url"] == pr_url))

    def get_pr_author(self, *, pr_url: str) -> str:
        return str(self._mr(pr_url)["author"]["username"])

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        mr = self._mr(f"https://gitlab.example/{slug}/-/merge_requests/{pr_id}")
        return {"author": mr["author"], "source_branch": "feature"}

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...]:
        _ = by_hand
        mr = self._mr(pr_url)
        return tuple(str(node["username"]) for key in ("reviewers", "assignees") for node in mr[key])

    def host(self) -> CodeHostBackend:
        return cast("CodeHostBackend", self)

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        return DraftState.NOT_DRAFT

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self.activity

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.head

    def get_repo(self, *, repo: str) -> RawAPIDict:
        """A GitHub repository as its read answers it: the id a polled change's key needs."""
        return {"id": 7, "full_name": repo, "html_url": f"https://github.com/{repo}"}

    def get_messaging(self, overlay: object) -> None:
        return None

    def get_code_host_for_url(self, overlay: object, url: str) -> "FakeForge":
        return self


@contextmanager
def _present_hours(forge: FakeForge) -> Iterator[None]:
    with (
        patch("teatree.core.review.pr_open_state.get_backend_provider", return_value=forge),
        patch("teatree.core.review.pr_open_state.get_overlay_for_ticket", return_value=object()),
        patch("teatree.core.review.pr_open_state.colleague_review_held_by_posture", return_value=False),
        patch("teatree.core.review.forge_actors.declared_identities_for_url", return_value=(BOT,)),
    ):
        yield


class TestUnrequestedRepositoryReview(AdmittedLoopsCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases(*[OWNER])

    def _review_tasks(self, forge: FakeForge, repos: tuple[str, ...]) -> list[Task]:
        scanner = ReviewerPrsScanner(host=forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        with (
            declaring(
                entry(repo.rpartition("/")[2], repo, actions=["read", "review", "review_unasked"]) for repo in repos
            ),
            _present_hours(forge),
        ):
            poll(scanner)
        return list(Task.objects.filter(phase="reviewing"))

    def test_a_merge_request_with_no_reviewer_in_a_listed_repository_gets_one_automatic_review(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1)]})

        [task] = self._review_tasks(forge, (REPO,))

        assert task.ticket.issue_url == _mr(1)["web_url"]
        assert task.ticket.role == Ticket.Role.REVIEWER
        assert task.ticket.extra[ORIGIN_KEY] == AUTOMATIC
        assert self._review_tasks(forge, (REPO,)) == [task]

    def test_unasked_dispatch_preserves_the_former_repository_groups(self) -> None:
        repos = {group: f"team/project-{i}" for i, group in enumerate(FORMER_GROUP_ACTIONS, 1)}
        changes = {slug: [_mr(i, repo=slug)] for i, slug in enumerate(repos.values(), 1)}
        forge = FakeForge(open_by_repo=changes)
        scanner = ReviewerPrsScanner(host=forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        with (
            declaring(entry(group, slug, actions=list(FORMER_GROUP_ACTIONS[group])) for group, slug in repos.items()),
            _present_hours(forge),
        ):
            poll(scanner)

        [review] = Task.objects.filter(phase="reviewing")
        assert review.ticket.issue_url == changes[repos["bot-authored"]][0]["web_url"]

    def test_drafts_the_owners_own_and_the_factorys_own_merge_requests_get_no_review(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1, draft=True), _mr(2, author=OWNER), _mr(3, author=BOT)]})

        assert self._review_tasks(forge, (REPO,)) == []

    def test_a_merge_request_someone_else_approved_is_left_to_the_existing_admission(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1)]}, activity=[{"state": "APPROVED", "user": {"login": "x"}}])

        assert self._review_tasks(forge, (REPO,)) == []
        assert Ticket.objects.get().extra["review_skip_reason"] == "approved"

    def test_a_merge_request_another_box_owns_gets_no_review(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1), _mr(2)]})
        ours = _mr(1)["web_url"]

        with patch("teatree.loop.scanners.reviewer_prs.owns_forge_item", side_effect=lambda pr: pr["web_url"] == ours):
            [task] = self._review_tasks(forge, (REPO,))

        assert task.ticket.issue_url == ours

    def test_a_repository_that_is_not_listed_is_not_read(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1)], OTHER_REPO: [_mr(2, repo=OTHER_REPO)]})

        [task] = self._review_tasks(forge, (REPO,))

        assert task.ticket.issue_url == _mr(1)["web_url"]
        assert set(forge.listed_repos) == {REPO}

    def test_a_merge_request_that_names_another_reviewer_is_reviewed_all_the_same(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1, reviewers=("another-colleague",))]})

        [task] = self._review_tasks(forge, (REPO,))

        assert task.ticket.issue_url == _mr(1)["web_url"]

    def test_a_merge_request_assigned_to_another_colleague_is_reviewed_all_the_same(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [{**_mr(1), "assignees": [{"username": "another-colleague"}]}]})

        [task] = self._review_tasks(forge, (REPO,))

        assert task.ticket.issue_url == _mr(1)["web_url"]

    def test_a_merge_request_naming_only_the_factory_bot_or_us_is_still_reviewed(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1, reviewers=("project_7_bot",)), _mr(2, reviewers=(OWNER,))]})

        assert sorted(task.ticket.issue_url for task in self._review_tasks(forge, (REPO,))) == sorted(
            [_mr(1)["web_url"], _mr(2)["web_url"]]
        )

    def test_an_overlay_names_no_repository_unless_it_says_so(self) -> None:
        forge = FakeForge(open_by_repo={REPO: [_mr(1)]})

        assert self._review_tasks(forge, ()) == []
        assert forge.listed_repos == []


def _judged(judge: ReviewedPrHeadJudge) -> list[ScanSignal]:
    urls = Ticket.objects.filter(role=Ticket.Role.REVIEWER).values_list("issue_url", flat=True)
    judged = (judge.judge(ticket) for url in urls for ticket in judge.watched(url))
    return [signal for signal in judged if signal is not None]


class TestAMergeRequestReviewedUnaskedGetsOneAutomaticReview(AdmittedLoopsCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases(*[OWNER])
        self.enterContext(declaring([entry("reviewed-unasked", REPO, actions=["read", "review", "review_unasked"])]))

    def _run(self, scanner: ReviewerPrsScanner | ReviewedPrHeadJudge, forge: FakeForge) -> None:
        with _present_hours(forge):
            if isinstance(scanner, ReviewerPrsScanner):
                poll(scanner)
                return
            signals = _judged(scanner)
            for signal in signals:
                signal.payload.setdefault("overlay", "t3-teatree")
            persist_agent_actions(dispatch(signals))

    def _reviews_after_a_push(self, named: tuple[str, ...], rescan: type) -> int:
        forge = FakeForge(open_by_repo={REPO: [_mr(1)]})
        listing = ReviewerPrsScanner(host=forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        self._run(listing, forge)
        [first] = Task.objects.filter(phase="reviewing")
        record_review_context_for_test(first.ticket)
        complete_review_task(first)

        forge.open_by_repo[REPO] = [{**_mr(1, reviewers=named), "sha": PUSHED}]
        forge.head = PUSHED
        again = (
            listing
            if rescan is ReviewerPrsScanner
            else ReviewedPrHeadJudge(host=forge.host(), overlay_name="t3-teatree")
        )
        self._run(again, forge)
        return Task.objects.filter(phase="reviewing").count()

    def test_a_new_head_is_reviewed_again_only_when_the_factory_is_named(self) -> None:
        cases = (
            ("nobody", (), 1),
            ("a colleague", ("another-colleague",), 1),
            ("the factory account", (FACTORY_ACCOUNT,), 2),
            ("an alias of the admin", (OWNER,), 2),
        )
        for rescan in (ReviewerPrsScanner, ReviewedPrHeadJudge):
            for case, named, reviews in cases:
                with self.subTest(rescan=rescan.__name__, named=case):
                    Task.objects.all().delete()
                    Ticket.objects.all().delete()

                    assert self._reviews_after_a_push(named, rescan) == reviews


@pytest.mark.real_start_gate
class TestTheStartGateOnAColleaguesMergeRequest(AdmittedLoopsCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases(*[OWNER])
        self.enterContext(declaring([entry("reviewed-unasked", REPO, actions=["read", "review", "review_unasked"])]))
        self.forge = FakeForge(open_by_repo={REPO: [_mr(1)]})

    def _review_tasks(self) -> list[Task]:
        scanner = ReviewerPrsScanner(host=self.forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        with _present_hours(self.forge):
            poll(scanner)
        return list(Task.objects.filter(phase="reviewing"))

    def test_a_colleagues_merge_request_is_reviewed_with_no_start_card(self) -> None:
        [task] = self._review_tasks()

        assert task.ticket.issue_url == _mr(1)["web_url"]
        assert start_approval(task.ticket) is None
        assert not DeferredQuestion.objects.exists()

    def test_a_merge_request_a_factory_ticket_delivers_waits_for_that_tickets_start(self) -> None:
        author = Ticket.objects.create(issue_url="https://gitlab.example/team/project/-/issues/4", overlay="t3-teatree")
        PullRequest.objects.create(ticket=author, url=str(_mr(1)["web_url"]), repo=REPO, iid="1")

        assert self._review_tasks() == []

        approve_start(author, by="slack:U0ADMIN", source=StartSource.CARD)

        assert [task.ticket.issue_url for task in self._review_tasks()] == [_mr(1)["web_url"]]

    def test_a_merge_request_whose_author_cannot_be_read_is_not_started(self) -> None:
        with patch.object(FakeForge, "get_pr_author", return_value=""):
            assert self._review_tasks() == []
        assert Ticket.objects.get().extra["review_skip_reason"] == Refusal.UNREADABLE
