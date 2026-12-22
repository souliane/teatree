"""The GitHub replay lists what changed since a repository's cursor and hands it to ``ingest``, as GitLab's does.

The driver, the record builder and ``ingest`` run for real on invented REST answers; only GitHub's API is faked.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.github.replay_reads import GitHubReplayReads
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.intake.replay_projects import tracked_issue_projects, tracked_projects
from teatree.core.models import ForgeIngestCounter, IncomingEvent, PullRequest, ReplayCursor, Ticket
from teatree.core.views._github_record import github_ingestion_record
from teatree.core.views._webhook_persistence import ingest
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.github_replay import GitHubIssueReplayScanner, GitHubReplayRefusedError, GitHubReplayScanner
from teatree.loop.scanners.replay_driver import OVERLAP, Replayed
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError
from tests import _github_deliveries as deliveries
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._signalled_events import signalled

NOW = datetime(2026, 12, 1, 10, 30, tzinfo=UTC)
REPO = deliveries.REPO
_PERSON = {"login": "example-person", "type": "User"}
PULL: dict[str, Any] = {
    "number": 7,
    "state": "open",
    "title": "Add the example feature",
    "html_url": f"https://github.com/{REPO}/pull/7",
    "created_at": "2026-12-01T09:00:00Z",
    "updated_at": deliveries.WHEN,
    "merged_at": None,
    "user": _PERSON,
    "head": {"sha": deliveries.HEAD, "ref": "example-branch"},
    "base": {"ref": "main"},
}
OLD_PULL = {**PULL, "number": 6, "updated_at": "2026-11-20T09:00:00Z"}
APPROVAL = {"id": 900010, "state": "APPROVED", "submitted_at": deliveries.WHEN, "user": {"login": "example-reviewer"}}
PENDING = {**APPROVAL, "id": 900011, "state": "PENDING", "submitted_at": None}
SUITE = {"id": 900020, "status": "completed", "conclusion": "success", "head_sha": deliveries.HEAD}
SUITE |= {"updated_at": deliveries.WHEN, "pull_requests": [{"number": 7}]}
RUNNING_SUITE = {**SUITE, "id": 900021, "status": "in_progress", "conclusion": None}
HEAD_COMMIT = {
    "sha": deliveries.HEAD,
    "commit": {"message": "Change the example", "committer": {"date": deliveries.WHEN}},
}
ISSUE = {
    "number": 11,
    "state": "open",
    "title": "An example issue",
    "created_at": "2026-12-01T09:00:00Z",
    "updated_at": deliveries.WHEN,
    "user": _PERSON,
}


class FakeGitHubApi:
    def __init__(self, **listed: list[RawAPIDict]) -> None:
        self.listed = listed
        self.reads: list[str] = []

    def get_json(self, endpoint: str) -> object:
        self.reads.append(endpoint)
        path, query = endpoint.partition("?")[0], parse_qs(urlsplit(endpoint).query)
        if path == f"repos/{REPO}":
            return {"id": deliveries.REPO_ID, "full_name": REPO, "default_branch": "main"}
        if path.endswith("/pulls"):
            page = int(query["page"][0])
            return self.listed.get("pulls", [])[(page - 1) * 100 : page * 100]
        return self.listed.get("commits", [])

    def get_json_paginated(self, endpoint: str, *, items_key: str = "") -> list[RawAPIDict]:
        self.reads.append(endpoint)
        if items_key == "check_suites":
            return self.listed.get("suites", [])
        return self.listed.get("reviews" if "/reviews" in endpoint else "issues", [])


class UnlistedPullsApi(FakeGitHubApi):
    def get_json(self, endpoint: str) -> object:
        return {"message": "an invented error"} if "/pulls?" in endpoint else super().get_json(endpoint)


def replayer(api: FakeGitHubApi | None) -> GitHubReplayScanner:
    return GitHubReplayScanner(projects=lambda: dict.fromkeys([REPO]), reads=lambda _slug: api)


def delivered(event: str, payload: RawAPIDict) -> None:
    ingest(
        github_ingestion_record(
            event=event, payload=payload, delivery="d-1", signer="repository-1", origin=IncomingEvent.Origin.WEBHOOK
        )
    )


class TestAGitHubReplay(TestCase):
    def test_a_change_already_delivered_is_a_duplicate_and_leaves_one_row(self) -> None:
        rows = [
            ("pull_request", deliveries.pull_request("synchronize"), FakeGitHubApi(pulls=[PULL])),
            ("pull_request_review", deliveries.review(), FakeGitHubApi(pulls=[PULL], reviews=[APPROVAL])),
            ("push", deliveries.push(), FakeGitHubApi(commits=[HEAD_COMMIT])),
        ]
        for event, payload, api in rows:
            with self.subTest(event=event):
                IncomingEvent.objects.all().delete()
                delivered(event, payload)

                with patch("django.utils.timezone.now", return_value=NOW):
                    replayer(api).replay_project(REPO)

                assert IncomingEvent.objects.filter(event_name=event).count() == 1
                assert set(IncomingEvent.objects.values_list("origin", flat=True)) <= {"webhook", "poll"}

    def test_a_pull_request_its_approval_and_its_finished_suite_are_replayed_and_the_cursor_moves(self) -> None:
        api = FakeGitHubApi(pulls=[PULL, OLD_PULL], reviews=[APPROVAL, PENDING], suites=[SUITE, RUNNING_SUITE])

        with patch("django.utils.timezone.now", return_value=NOW), signalled() as unstored:
            replayed = replayer(api).replay_project(REPO)

        assert (replayed.new, replayed.duplicate, replayed.skipped) == (3, 0, 0)
        stored = dict(IncomingEvent.objects.values_list("event_name", "action"))
        assert stored == {"pull_request": "edited", "pull_request_review": "submitted"}
        assert [(event.event_name, event.action, event.origin) for event in unstored] == [
            ("check_suite", "completed", "poll")
        ]
        review = IncomingEvent.objects.get(event_name="pull_request_review")
        assert (review.origin, review.payload_json["review"]["state"]) == ("poll", "approved")
        assert not any("/pulls/6/" in read for read in api.reads)
        cursor = ReplayCursor.objects.read_until(project=f"github:{REPO}", family=ReplayCursor.MERGE_REQUESTS)
        assert cursor == NOW - OVERLAP

    def test_a_merged_pull_request_is_replayed_as_its_closing_delivery(self) -> None:
        merged = {**PULL, "state": "closed", "merged_at": deliveries.WHEN}

        with patch("django.utils.timezone.now", return_value=NOW):
            replayer(FakeGitHubApi(pulls=[merged])).replay_project(REPO)

        event = IncomingEvent.objects.get()
        assert (event.action, event.payload_json["pull_request"]["merged"]) == ("closed", True)

    def test_the_issue_listing_s_pull_requests_are_left_to_the_pull_replay(self) -> None:
        api = FakeGitHubApi(issues=[ISSUE, {**ISSUE, "number": 7, "pull_request": {}}])
        scanner = GitHubIssueReplayScanner(projects=lambda: dict.fromkeys([REPO]), reads=lambda _slug: api)

        with patch("django.utils.timezone.now", return_value=NOW):
            replayed = scanner.replay_project(REPO)

        assert replayed.new == 1
        event = IncomingEvent.objects.get()
        assert (event.event_name, event.action, event.thread_ref) == ("issues", "edited", "11")

    def test_a_repository_no_token_reads_is_left_unread_and_keeps_its_cursor(self) -> None:
        with patch("django.utils.timezone.now", return_value=NOW):
            replayed = replayer(None).replay_project(REPO)

        assert (replayed, IncomingEvent.objects.count(), ReplayCursor.objects.count()) == (Replayed(), 0, 0)

    def test_a_listing_that_is_not_a_list_fails_the_scan_and_the_cursor_stays(self) -> None:
        with pytest.raises(ScannerError):
            replayer(UnlistedPullsApi()).scan()

        assert ReplayCursor.objects.count() == 0

    def test_a_change_with_no_key_is_skipped_and_counted(self) -> None:
        no_head = {**HEAD_COMMIT, "sha": None}

        with patch("django.utils.timezone.now", return_value=NOW):
            replayed = replayer(FakeGitHubApi(commits=[no_head])).replay_project(REPO)

        assert (replayed.skipped, IncomingEvent.objects.count()) == (1, 0)
        assert "github:replay_skipped" in set(ForgeIngestCounter.objects.values_list("kind", flat=True))


class TestCheckSuiteReplay(TestCase):
    since = NOW - timedelta(hours=1)
    suites = f"/repos/{REPO}/commits/{deliveries.HEAD}/check-suites?per_page=100"

    def setUp(self) -> None:
        self.api = FakeGitHub()
        self.suites_signalled: list[object] = []
        root = f"/repos/{REPO}"
        self.api.answer("GET", root, {"id": deliveries.REPO_ID, "full_name": REPO, "default_branch": "main"})
        self.api.answer("GET", f"{root}/pulls?state=all&sort=updated&direction=desc&per_page=100&page=1", [PULL])
        self.api.answer("GET", f"{root}/pulls/7/reviews?per_page=100", [])
        query = urlencode({"sha": "main", "since": self.since.isoformat(), "per_page": 1})
        self.api.answer("GET", f"{root}/commits?{query}", [])

    def replay(self) -> Replayed:
        reads = GitHubReplayReads(TOKEN)
        scanner = GitHubReplayScanner(projects=lambda: dict.fromkeys([REPO]), reads=lambda _slug: reads)
        with self.api.serving(), patch("django.utils.timezone.now", return_value=NOW), signalled() as unstored:
            replayed = scanner.replay_project(REPO, since=self.since)
        self.suites_signalled += [event.payload_json["check_suite"]["id"] for event in unstored]
        return replayed

    def test_completed_suite_on_the_next_page_is_signalled_by_each_replay_and_never_stored(self) -> None:
        page_two = self.suites + "&page=2"
        running = [{**RUNNING_SUITE, "id": index + 1} for index in range(100)]
        self.api.answer(
            "GET",
            self.suites,
            {"total_count": 101, "check_suites": running},
            headers={"Link": f'<https://api.github.com{page_two}>; rel="next"'},
        )
        key = ReplayCursor.project_key("github", REPO)
        ReplayCursor.objects.advance(project=key, family=ReplayCursor.MERGE_REQUESTS, to=self.since)
        self.api.answer("GET", page_two, {"message": "temporarily unavailable"}, status=503)
        with pytest.raises(CommandFailedError):
            self.replay()
        assert ReplayCursor.objects.get().read_until == self.since

        self.api.answer("GET", page_two, {"total_count": 101, "check_suites": [SUITE]})
        assert self.replay() == Replayed(new=1, duplicate=1)
        assert self.replay() == Replayed(new=1, duplicate=1)
        assert self.suites_signalled == [SUITE["id"]] * 2
        assert not IncomingEvent.objects.filter(event_name="check_suite").exists()
        assert ReplayCursor.objects.get().read_until == NOW - OVERLAP

    def test_a_delivered_suite_stands_the_pipeline_poll_down_and_its_replay_does_not(self) -> None:
        ticket = Ticket.objects.create(issue_url=f"https://github.com/{REPO}/issues/1")
        PullRequest.objects.create(
            ticket=ticket, url=PULL["html_url"], repo=REPO, iid="7", state=PullRequest.State.OPEN
        )
        self.api.answer("GET", self.suites, {"total_count": 1, "check_suites": [SUITE]})

        def stands_down() -> bool:
            return PullRequest.objects.pipeline_poll_stands_down(slug=REPO, pr_id=7, last_read=timezone.now())

        self.replay()
        with patch("django.utils.timezone.now", return_value=NOW):
            polled_only = stands_down()
            delivered("check_suite", deliveries.check_suite())

            assert (polled_only, stands_down()) == (False, True)

    def test_incomplete_or_malformed_suite_read_leaves_cursor_for_a_retry(self) -> None:
        for response in (
            {"total_count": 2, "check_suites": [SUITE]},
            {"total_count": 1},
            {"total_count": 1, "check_suites": [None]},
            {"total_count": 2, "check_suites": [SUITE, SUITE]},
            {"total_count": 1, "check_suites": [{**SUITE, "updated_at": "unknown"}]},
            {"total_count": False, "check_suites": []},
            {"total_count": 1, "check_suites": [{"id": SUITE["id"]}]},
        ):
            with self.subTest(response=response):
                self.api.answer("GET", self.suites, response)
                with pytest.raises((ValueError, GitHubReplayRefusedError)):
                    self.replay()
                assert not ReplayCursor.objects.exists()
        self.api.answer("GET", self.suites, {"total_count": 1, "check_suites": [SUITE]})
        assert self.replay().new == 1
        assert self.suites_signalled == [SUITE["id"]]
        assert not IncomingEvent.objects.filter(event_name="check_suite").exists()

    def test_an_unreadable_pull_cannot_hide_its_check_suites(self) -> None:
        pulls = f"/repos/{REPO}/pulls?state=all&sort=updated&direction=desc&per_page=100&page=1"
        for change in ({"updated_at": "unknown"}, {"head": {}}):
            with self.subTest(change=change):
                self.api.answer("GET", pulls, [{**PULL, **change}])
                with pytest.raises(GitHubReplayRefusedError):
                    self.replay()
                assert not ReplayCursor.objects.exists()


class TestTheGitHubRepositoriesFollowed(TestCase):
    def test_live_pull_requests_and_open_author_issues_name_the_repositories_each_forge_replays(self) -> None:
        own = Ticket.objects.create(
            overlay="example", role=Ticket.Role.AUTHOR, issue_url=f"https://github.com/{REPO}/issues/11"
        )
        PullRequest.objects.create(
            ticket=own,
            url=f"https://github.com/{REPO}/pull/7",
            repo=REPO,
            iid="7",
            overlay="example",
            create_verified_at=NOW - timedelta(hours=3),
        )
        Ticket.objects.create(
            overlay="example", role=Ticket.Role.AUTHOR, issue_url="https://gitlab.com/example-group/app/-/issues/2"
        )

        assert tracked_projects("github", overlay="example") == {REPO: NOW - timedelta(hours=3)}
        assert tracked_issue_projects("github", overlay="example") == {REPO: None}
        assert tracked_issue_projects("gitlab", overlay="example") == {"example-group/app": None}

    def test_housekeeping_runs_the_github_replays_beside_the_gitlab_ones(self) -> None:
        overlay = MagicMock()
        overlay.get_workspace_repos.return_value = []
        backend = OverlayBackends(
            name="example",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=MagicMock(spec=MessagingBackend),
            ready_labels=("ready",),
            overlay=overlay,
        )

        scanners = [job.scanner for job in jobs_for_domain(Domain.HOUSEKEEPING, backend, all_backends=())]

        assert any(isinstance(scanner, GitHubReplayScanner) for scanner in scanners)
        assert any(isinstance(scanner, GitHubIssueReplayScanner) for scanner in scanners)
