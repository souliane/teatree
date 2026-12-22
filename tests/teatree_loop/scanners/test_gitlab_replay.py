"""The replay driver lists what changed since a project's cursor and hands it to ``ingest``; the reactions decide.

The driver, ``ingest``, the registry and the lifecycle reaction run for real on recorded-shape payloads; only the GitLab
API is faked.
"""

from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.gitlab.http_client import ProjectInfo
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.intake.replay_projects import followed_gitlab_jobs, tracked_issue_projects, tracked_projects
from teatree.core.models import ForgeIngestCounter, IncomingEvent, PullRequest, ReplayCursor, Ticket
from teatree.core.views._gitlab_subject import GitLabMergeRequestRef, merge_request_ref
from teatree.core.views._webhook_persistence import ingest
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.gitlab_replay import GitLabIssueReplayScanner, GitLabJobReplayScanner, GitLabReplayScanner
from tests._signalled_events import signalled
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    IID,
    MR_URL,
    PROJECT,
    delivered,
    merge_request_webhook,
)
from tests.teatree_loop.scanners.event_reactions.test_lifecycle import LifecycleTestCase
from tests.teatree_loop.scanners.event_reactions.test_own_mr import delivered as delivered_pipeline
from tests.teatree_loop.scanners.event_reactions.test_own_mr import pipeline_webhook

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MERGED_MR: dict[str, Any] = {
    "iid": IID,
    "state": "merged",
    "title": "Show the delivery date",
    "created_at": "2026-11-25T09:00:00.000Z",
    "updated_at": "2026-11-25T10:00:00.000Z",
    "web_url": MR_URL,
    "sha": "a" * 40,
    "source_branch": "feature",
    "target_branch": "main",
}
HUMAN_NOTE = {
    "id": 50,
    "body": "Please rename it",
    "author": {"username": "colleague"},
    "noteable_type": "MergeRequest",
    "created_at": "2026-11-25T11:30:00.000Z",
    "updated_at": "2026-11-25T11:30:00.000Z",
    "system": False,
}
SYSTEM_NOTE = {**HUMAN_NOTE, "id": 51, "body": "merged", "system": True}
FAILED_HEAD_PIPELINE = {
    "id": 901,
    "sha": "a" * 40,
    "status": "failed",
    "ref": f"refs/merge-requests/{IID}/head",
    "updated_at": "2026-11-25T11:40:00Z",
}


class FakeGitLabApi:
    def __init__(
        self,
        merge_requests: list[dict[str, Any]],
        notes: list[dict[str, Any]] | None = None,
        commits: list[dict[str, Any]] | None = None,
    ) -> None:
        self.merge_requests = merge_requests
        self.notes = notes or []
        self.commits = commits or []
        self.jobs: list[dict[str, Any]] = []
        self.issues: list[dict[str, Any]] = []
        self.mr_pipelines: list[dict[str, Any]] = []
        self.current_merge_requests: list[dict[str, Any]] = []
        self.commits_by_sha: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []

    def resolve_project(self, slug: str) -> ProjectInfo | None:
        if slug.startswith("broken"):
            msg = "forge down"
            raise ConnectionError(msg)
        return ProjectInfo(project_id=101, path_with_namespace=slug, short_name="project")

    def get_json(self, endpoint: str) -> dict[str, Any]:
        self.reads.append(endpoint)
        return self.commits_by_sha[endpoint.rsplit("/", 1)[-1]]

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, Any]]:
        self.reads.append(endpoint)
        params = parse_qs(urlsplit(endpoint).query)
        if "/repository/commits" in endpoint:
            return self.commits
        if "/pipelines?" in endpoint:
            return self.mr_pipelines if params.get("source") == ["merge_request_event"] else [{"id": 900}]
        if "/pipelines/900/jobs" in endpoint:
            return self.jobs
        if "/issues?" in endpoint:
            return self.issues
        if "iids[]" in params:
            return self.current_merge_requests
        return self.notes if "/notes" in endpoint else self.merge_requests


def replayer(api: FakeGitLabApi, *projects: str) -> GitLabReplayScanner:
    return GitLabReplayScanner(projects=lambda: dict.fromkeys(projects), api=api)


class TestAReplayOfAMissedMerge(LifecycleTestCase):
    def test_a_merge_missed_while_the_factory_was_down_settles_by_the_reaction_a_delivery_would_have_run(self) -> None:
        api = FakeGitLabApi([MERGED_MR])

        with patch("django.utils.timezone.now", return_value=NOW):
            replayed = replayer(api).replay_project(PROJECT)

        assert (replayed.new, replayed.duplicate) == (1, 0)
        (event,) = IncomingEvent.objects.all()
        assert (event.origin, event.event_name, event.action, event.processed_at) == (
            "poll",
            "merge_request",
            "merge",
            None,
        )
        assert self.deliver_stored() == ["processed"]
        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)

    def test_a_change_the_webhook_already_delivered_is_a_duplicate_and_leaves_one_row(self) -> None:
        self.deliver(delivered(merge_request_webhook("merge")))

        replayed = replayer(FakeGitLabApi([MERGED_MR])).replay_project(PROJECT)

        assert (replayed.new, replayed.duplicate) == (0, 1)
        assert IncomingEvent.objects.count() == 1
        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)

    def test_a_human_note_is_replayed_and_a_system_note_is_not(self) -> None:
        api = FakeGitLabApi([{**MERGED_MR, "state": "opened"}], notes=[HUMAN_NOTE, SYSTEM_NOTE])

        with patch("django.utils.timezone.now", return_value=NOW):
            replayed = replayer(api).replay_project(PROJECT)

        assert replayed.new == 2
        assert sorted(IncomingEvent.objects.values_list("event_name", flat=True)) == ["merge_request", "note"]

    def test_a_pipeline_that_finishes_after_the_mr_cursor_has_passed_is_replayed_once(self) -> None:
        api = FakeGitLabApi([])
        api.current_merge_requests = [{**MERGED_MR, "labels": ["factory::kube-box"]}]
        api.mr_pipelines = [FAILED_HEAD_PIPELINE]
        previous_cursor = NOW - timedelta(minutes=30)
        ReplayCursor.objects.advance(project=PROJECT, family=ReplayCursor.MERGE_REQUESTS, to=previous_cursor)

        with patch("django.utils.timezone.now", return_value=NOW), signalled() as unstored:
            replayed = replayer(api).replay_project(PROJECT)

        assert replayed.new == 1
        (event,) = unstored
        assert (event.origin, event.event_name, event.action) == ("poll", "pipeline", "failed")
        assert event.thread_ref == str(IID)
        subject = event.payload_json["merge_request"]
        assert (subject["web_url"], subject["labels"]) == (MR_URL, [{"title": "factory::kube-box"}])
        assert merge_request_ref(event.payload_json) == GitLabMergeRequestRef(PROJECT, IID, "a" * 40)
        pipeline_read = next(read for read in api.reads if "/pipelines?" in read)
        assert parse_qs(urlsplit(pipeline_read).query)["updated_after"] == [previous_cursor.isoformat()]

        ingest(delivered_pipeline(pipeline_webhook("failed", pipeline_id=901)))
        assert IncomingEvent.objects.count() == 0

    def test_a_merged_result_uses_its_source_parent_even_if_the_mr_has_advanced(self) -> None:
        api = FakeGitLabApi([])
        api.current_merge_requests = [{**MERGED_MR, "sha": "b" * 40}]
        synthetic = "d" * 40
        api.mr_pipelines = [
            {**FAILED_HEAD_PIPELINE, "sha": synthetic, "ref": f"refs/merge-requests/{IID}/merge"},
            {**FAILED_HEAD_PIPELINE, "id": 902, "ref": f"refs/merge-requests/{IID}/train"},
            {**FAILED_HEAD_PIPELINE, "id": 903, "sha": ""},
        ]
        api.commits_by_sha[synthetic] = {"parent_ids": ["c" * 40, "a" * 40]}

        with patch("django.utils.timezone.now", return_value=NOW), signalled() as unstored:
            replayed = replayer(api).replay_project(PROJECT)

        assert replayed.new == 1
        (event,) = unstored
        assert event.payload_json["object_attributes"]["sha"] == synthetic
        assert merge_request_ref(event.payload_json) == GitLabMergeRequestRef(PROJECT, IID, "a" * 40)

    def test_the_newest_commit_the_default_branch_gained_is_replayed_as_a_push_once_per_head(self) -> None:
        api = FakeGitLabApi([], commits=[{"id": "c" * 40}, {"id": "b" * 40}])

        first = replayer(api).replay_project(PROJECT)
        second = replayer(api).replay_project(PROJECT)

        assert ((first.new, first.duplicate), (second.new, second.duplicate)) == ((1, 0), (0, 1))
        (push,) = IncomingEvent.objects.all()
        assert (push.origin, push.event_name, push.channel_ref) == ("poll", "push", PROJECT)
        assert "ref_name=main" in api.reads[-1]

    def deliver_stored(self) -> list[str]:
        return [handle_incoming_event(row).value for row in IncomingEvent.objects.filter(processed_at__isnull=True)]


DEPLOY_JOB: dict[str, Any] = {
    "id": 31,
    "name": "deploy",
    "status": "success",
    "ref": "main",
    "finished_at": "2026-11-25T11:40:00.000Z",
    "user": {"username": "colleague"},
    "pipeline": {"id": 900, "sha": "c" * 40},
}


class TestTheJobsAnOverlayFollows(TestCase):
    def followed(self, *jobs: dict[str, Any], names: frozenset[str] = frozenset({"deploy"})) -> FakeGitLabApi:
        api = FakeGitLabApi([])
        api.jobs = list(jobs)
        GitLabJobReplayScanner(jobs=lambda: {PROJECT: names}, api=api).scan()
        return api

    def test_a_finished_run_on_the_default_branch_is_stored_once_as_the_job_event_of_its_status(self) -> None:
        api = self.followed(DEPLOY_JOB)
        self.followed(DEPLOY_JOB)

        (event,) = IncomingEvent.objects.all()
        assert (event.origin, event.event_name, event.action, event.channel_ref, event.actor) == (
            "poll",
            "build",
            "success",
            PROJECT,
            "colleague",
        )
        assert event.idempotency_key == "gitlab:101:build:31:success"
        assert next(read for read in api.reads if "/pipelines?" in read).startswith(
            "projects/101/pipelines?ref=main&updated_after="
        )

    def test_a_run_that_fails_after_it_succeeded_is_another_event(self) -> None:
        self.followed(DEPLOY_JOB)
        self.followed({**DEPLOY_JOB, "status": "failed"})

        assert sorted(IncomingEvent.objects.values_list("action", flat=True)) == ["failed", "success"]

    def test_a_job_nobody_follows_and_a_run_still_under_way_are_not_stored(self) -> None:
        self.followed({**DEPLOY_JOB, "name": "lint"}, {**DEPLOY_JOB, "id": 32, "finished_at": None})

        assert not IncomingEvent.objects.exists()

    def test_jobs_have_their_own_cursor_and_the_merge_request_replay_reads_only_mr_pipelines(self) -> None:
        with patch("django.utils.timezone.now", return_value=NOW):
            self.followed(DEPLOY_JOB)
        assert ReplayCursor.objects.projects_read_since(NOW - timedelta(days=1)) == frozenset()
        api = FakeGitLabApi([])
        replayer(api, PROJECT).scan()
        assert ReplayCursor.objects.projects_read_since(NOW - timedelta(days=1)) == {PROJECT}

        (pipeline_read,) = [read for read in api.reads if "/pipelines" in read]
        assert parse_qs(urlsplit(pipeline_read).query)["source"] == ["merge_request_event"]
        cursors = dict(ReplayCursor.objects.values_list("family", "read_until"))
        assert cursors["job"] == NOW - timedelta(minutes=2)
        assert cursors["merge_request"] != cursors["job"]

    def test_a_project_that_fails_is_named_and_keeps_its_cursor(self) -> None:
        scanner = GitLabJobReplayScanner(jobs=lambda: {"broken/one": frozenset({"deploy"})}, api=FakeGitLabApi([]))

        with pytest.raises(ScannerError, match="broken/one"):
            scanner.scan()

        assert not ReplayCursor.objects.exists()

    def test_the_inbox_slice_carries_the_job_replay_only_for_an_overlay_that_follows_a_job(self) -> None:
        backend = OverlayBackends(name="example", hosts=(), messaging=None, ready_labels=(), overlay=MagicMock())
        followed = "teatree.loop.domain_optional_scanner_jobs.followed_gitlab_jobs"

        with patch(followed, return_value={PROJECT: frozenset({"deploy"})}):
            wired = [job.scanner for job in jobs_for_domain(Domain.INBOX, backend)]
        with patch(followed, return_value={}):
            unwired = jobs_for_domain(Domain.INBOX, backend)

        assert [type(scanner) for scanner in wired] == [GitLabJobReplayScanner]
        assert unwired == []

    def test_each_overlay_declares_its_jobs_and_one_that_declares_none_follows_none(self) -> None:
        declaring, silent = MagicMock(), MagicMock()
        declaring.replayed_jobs = lambda: {PROJECT: frozenset({"deploy"})}
        silent.replayed_jobs = None
        overlays = {"example": declaring, "other": silent}

        with patch("teatree.core.intake.replay_projects.get_all_overlays", return_value=overlays):
            assert followed_gitlab_jobs() == {PROJECT: frozenset({"deploy"})}
            assert followed_gitlab_jobs(overlay="other") == {}

    def test_the_catch_up_verb_replays_a_project_that_only_has_a_followed_job(self) -> None:
        api, out = FakeGitLabApi([]), StringIO()
        api.jobs = [DEPLOY_JOB]

        with (
            patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=api),
            patch(
                "teatree.ops.management.commands.events.followed_gitlab_jobs",
                return_value={PROJECT: frozenset({"deploy"})},
            ),
        ):
            call_command("events", "catch-up", stdout=out)

        assert f"{PROJECT}: 1 new, 0 already received" in out.getvalue()


class TestTheCursor(TestCase):
    def test_a_replay_starts_an_hour_back_then_from_its_cursor_and_never_moves_it_backwards(self) -> None:
        api = FakeGitLabApi([])
        with patch("django.utils.timezone.now", return_value=NOW):
            replayer(api).replay_project(PROJECT)
        assert "updated_after=2026-11-25T11%3A00%3A00%2B00%3A00" in api.reads[0]

        later = NOW + timedelta(hours=3)
        with patch("django.utils.timezone.now", return_value=later):
            replayer(api).replay_project(PROJECT)
        mr_reads = [endpoint for endpoint in api.reads if "/merge_requests?" in endpoint]
        assert "updated_after=2026-11-25T11%3A58%3A00%2B00%3A00" in mr_reads[1]
        assert ReplayCursor.objects.get().read_until == later - timedelta(minutes=2)

        ReplayCursor.objects.advance(project=PROJECT, family="merge_request", to=NOW)
        assert ReplayCursor.objects.get().read_until == later - timedelta(minutes=2)

    def test_a_slower_pipeline_scan_cannot_overwrite_a_cursor_after_its_own_row_read(self) -> None:
        family = ReplayCursor.MERGE_REQUESTS
        stale = ReplayCursor.objects.create(project=PROJECT, family=family, read_until=NOW)
        later = NOW + timedelta(minutes=2)
        ReplayCursor.objects.advance(project=PROJECT, family=family, to=later)
        with patch.object(type(ReplayCursor.objects.all()), "get_or_create", return_value=(stale, False)):
            ReplayCursor.objects.advance(project=PROJECT, family=family, to=NOW + timedelta(minutes=1))

        assert ReplayCursor.objects.get().read_until == later

    def test_a_project_with_no_cursor_reaches_back_to_the_first_merge_request_followed_in_it_but_never_past_a_week(
        self,
    ) -> None:
        api = FakeGitLabApi([])
        with patch("django.utils.timezone.now", return_value=NOW):
            replayer(api).replay_project(PROJECT, followed_since=NOW - timedelta(hours=5))
            ReplayCursor.objects.all().delete()
            replayer(api).replay_project(PROJECT, followed_since=NOW - timedelta(days=90))

        assert "updated_after=2026-11-25T07%3A00%3A00%2B00%3A00" in api.reads[0]
        mr_reads = [endpoint for endpoint in api.reads if "/merge_requests?" in endpoint]
        assert "updated_after=2026-11-18T12%3A00%3A00%2B00%3A00" in mr_reads[1]

    def test_a_project_that_fails_keeps_its_cursor_while_the_others_move_and_the_failure_is_named(self) -> None:
        scanner = replayer(FakeGitLabApi([]), "broken/one", PROJECT)

        with patch("django.utils.timezone.now", return_value=NOW), pytest.raises(ScannerError, match="broken/one"):
            scanner.scan()

        assert list(ReplayCursor.objects.values_list("project", flat=True)) == [PROJECT]

    def test_a_successful_pass_moves_the_cursor_of_every_followed_project(self) -> None:
        scanner = replayer(FakeGitLabApi([]), "team/one", "team/two", "team/three")

        with patch("django.utils.timezone.now", return_value=NOW):
            scanner.scan()

        assert dict(ReplayCursor.objects.values_list("project", "read_until")) == dict.fromkeys(
            ("team/one", "team/two", "team/three"), NOW - timedelta(minutes=2)
        )

    def test_a_failing_pass_is_logged_with_its_project_and_leaves_that_cursor(self) -> None:
        scanner = replayer(FakeGitLabApi([]), "broken/one", PROJECT)

        with (
            patch("django.utils.timezone.now", return_value=NOW),
            self.assertLogs("teatree.loop.scanners.replay_driver", level="ERROR") as logs,
            pytest.raises(ScannerError),
        ):
            scanner.scan()

        assert any("broken/one" in line and "its cursor stays" in line for line in logs.output)
        assert not ReplayCursor.objects.filter(project="broken/one").exists()

    def test_a_failed_pipeline_read_preserves_the_window_for_the_next_replay(self) -> None:
        api = FakeGitLabApi([])
        previous_cursor = NOW - timedelta(minutes=30)
        ReplayCursor.objects.advance(project=PROJECT, family=ReplayCursor.MERGE_REQUESTS, to=previous_cursor)
        read = api.get_json_paginated

        def fail_pipeline_read(endpoint: str, *, require_list: bool = False) -> list[dict[str, Any]]:
            if "/pipelines?" in endpoint:
                msg = "pipeline read unavailable"
                raise ConnectionError(msg)
            return read(endpoint, require_list=require_list)

        with (
            patch.object(api, "get_json_paginated", side_effect=fail_pipeline_read),
            patch("django.utils.timezone.now", return_value=NOW),
            pytest.raises(ConnectionError, match="pipeline read unavailable"),
        ):
            replayer(api).replay_project(PROJECT)

        assert ReplayCursor.objects.get().read_until == previous_cursor

    def test_a_project_the_forge_does_not_know_is_left_alone(self) -> None:
        api = FakeGitLabApi([])
        with patch.object(api, "resolve_project", return_value=None):
            assert replayer(api).replay_project(PROJECT).new == 0

        assert not ReplayCursor.objects.exists()


OPENED_ISSUE: dict[str, Any] = {
    "iid": 482,
    "state": "opened",
    "title": "Handle GitLab events once",
    "description": "the scope",
    "labels": ["factory::box-a"],
    "created_at": "2026-11-25T10:00:00.000Z",
    "updated_at": "2026-11-25T10:00:00.000Z",
    "web_url": f"https://gitlab.com/{PROJECT}/-/issues/482",
}


def issue_replayer(api: FakeGitLabApi, *projects: str) -> GitLabIssueReplayScanner:
    return GitLabIssueReplayScanner(projects=lambda: dict.fromkeys(projects), api=api)


class TestAReplayOfIssues(TestCase):
    def test_a_changed_issue_is_stored_once_as_the_issue_event_its_webhook_carries_with_its_labels(self) -> None:
        api = FakeGitLabApi([])
        api.issues = [OPENED_ISSUE, {**OPENED_ISSUE, "iid": 483, "state": "closed"}]

        first = issue_replayer(api).replay_project(PROJECT)
        second = issue_replayer(api).replay_project(PROJECT)

        assert ((first.new, first.duplicate), (second.new, second.duplicate)) == ((2, 0), (0, 2))
        opened, closed = IncomingEvent.objects.order_by("thread_ref")
        assert (opened.origin, opened.event_name, opened.action, opened.thread_ref) == ("poll", "issue", "open", "482")
        assert (closed.action, closed.thread_ref) == ("close", "483")
        assert opened.payload_json["labels"] == [{"title": "factory::box-a"}]

    def test_the_issues_have_their_own_cursor_and_the_merge_request_replay_reads_no_issue(self) -> None:
        api = FakeGitLabApi([])
        api.issues = [OPENED_ISSUE]

        with patch("django.utils.timezone.now", return_value=NOW):
            replayer(api).replay_project(PROJECT)
            issue_replayer(api).replay_project(PROJECT)

        assert sorted(ReplayCursor.objects.values_list("family", flat=True)) == ["issue", "merge_request"]
        assert [endpoint for endpoint in api.reads if "/issues?" in endpoint] == [api.reads[-1]]

    def test_a_project_that_fails_keeps_its_issue_cursor_and_the_failure_is_named(self) -> None:
        scanner = issue_replayer(FakeGitLabApi([]), "broken/one", PROJECT)

        with patch("django.utils.timezone.now", return_value=NOW), pytest.raises(ScannerError, match="broken/one"):
            scanner.scan()

        assert list(ReplayCursor.objects.values_list("project", "family")) == [(PROJECT, "issue")]

    def test_a_scan_replays_each_followed_project_and_returns_nothing_to_decide(self) -> None:
        api = FakeGitLabApi([])
        api.issues = [OPENED_ISSUE]

        assert issue_replayer(api, PROJECT).scan() == []
        assert IncomingEvent.objects.get().event_name == "issue"

    def test_a_project_the_forge_does_not_know_is_left_alone(self) -> None:
        api = FakeGitLabApi([])
        with patch.object(api, "resolve_project", return_value=None):
            assert issue_replayer(api).replay_project(PROJECT).new == 0

        assert not ReplayCursor.objects.exists()

    def test_the_catch_up_verb_replays_the_issues_of_a_named_project(self) -> None:
        api, out = FakeGitLabApi([]), StringIO()
        api.issues = [OPENED_ISSUE]

        with patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=api):
            call_command("events", "catch-up", "--project", PROJECT, stdout=out)

        assert f"{PROJECT}: 1 new, 0 already received" in out.getvalue()
        assert IncomingEvent.objects.get().event_name == "issue"


class TestAChangeThatNamesNoIdentity(TestCase):
    def test_it_is_counted_and_logged_with_its_project_and_family_and_the_cursor_still_moves(self) -> None:
        nameless = {**MERGED_MR, "updated_at": None}
        api = FakeGitLabApi([nameless, MERGED_MR])

        with (
            patch("django.utils.timezone.now", return_value=NOW),
            self.assertLogs("teatree.loop.scanners.gitlab_replay", level="WARNING") as logs,
        ):
            replayed = replayer(api).replay_project(PROJECT)

        assert (replayed.new, replayed.skipped) == (1, 1)
        assert any(PROJECT in line and "merge_request" in line for line in logs.output)
        assert "gitlab:replay_skipped" in set(ForgeIngestCounter.objects.values_list("kind", flat=True))
        assert ReplayCursor.objects.get().read_until == NOW - timedelta(minutes=2)

    def test_the_catch_up_verb_says_how_many_it_skipped(self) -> None:
        api, out = FakeGitLabApi([{**MERGED_MR, "updated_at": None}]), StringIO()

        with patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=api):
            call_command("events", "catch-up", "--project", PROJECT, stdout=out)

        assert f"{PROJECT}: 0 new, 0 already received, 1 skipped for naming no identity" in out.getvalue()


class TestTheCatchUpCommand(TestCase):
    def test_it_replays_the_named_project_from_the_given_time_and_reports_what_was_new(self) -> None:
        api = FakeGitLabApi([MERGED_MR])
        out = StringIO()

        with patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=api):
            call_command("events", "catch-up", "--project", PROJECT, "--since", "2026-11-25T00:00:00+00:00", stdout=out)

        assert f"{PROJECT}: 1 new, 0 already received" in out.getvalue()
        assert "updated_after=2026-11-25T00%3A00%3A00%2B00%3A00" in api.reads[0]

    def test_with_no_project_named_it_replays_every_project_followed(self) -> None:
        own = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(ticket=own, url=MR_URL, repo=PROJECT, iid="7", overlay="example")
        out = StringIO()

        with patch("teatree.loop.scanners.gitlab_replay.GitLabAPI", return_value=FakeGitLabApi([MERGED_MR])):
            call_command("events", "catch-up", stdout=out)

        assert f"{PROJECT}: 1 new, 0 already received" in out.getvalue()


class TestTheProjectsFollowed(TestCase):
    def test_only_gitlab_projects_of_a_live_own_row_or_a_reviewed_merge_request_in_the_overlay_are_followed(
        self,
    ) -> None:
        own = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=own,
            url=MR_URL,
            repo=PROJECT,
            iid="7",
            overlay="example",
            create_verified_at=NOW - timedelta(hours=3),
        )
        settled = PullRequest.objects.create(
            ticket=own,
            url="https://gitlab.com/team/done/-/merge_requests/1",
            repo="team/done",
            iid="1",
            overlay="example",
        )
        PullRequest.objects.filter(pk=settled.pk).update(state=PullRequest.State.MERGED)
        PullRequest.objects.create(
            ticket=own, url="https://github.com/acme/widgets/pull/3", repo="acme/widgets", iid="3", overlay="example"
        )
        Ticket.objects.create(
            overlay="example",
            role=Ticket.Role.REVIEWER,
            issue_url="https://gitlab.com/team/reviewed/-/merge_requests/9",
        )
        Ticket.objects.create(
            overlay="other", role=Ticket.Role.REVIEWER, issue_url="https://gitlab.com/team/elsewhere/-/merge_requests/2"
        )

        assert tracked_projects("gitlab", overlay="example") == {
            PROJECT: NOW - timedelta(hours=3),
            "team/reviewed": None,
        }
        assert "team/elsewhere" in tracked_projects("gitlab")


class TestTheProjectsAnOverlayAlwaysFollows(TestCase):
    FACTORY = "example-group/tooling/example-factory"

    def declaring(self, *slugs: str) -> Any:
        overlay = MagicMock()
        overlay.always_followed_gitlab_projects = lambda: frozenset(slugs)
        return patch("teatree.core.intake.replay_projects.get_all_overlays", return_value={"example": overlay})

    def test_a_project_an_overlay_always_follows_is_replayed_though_no_merge_request_there_is_followed(self) -> None:
        with self.declaring(self.FACTORY):
            assert tracked_projects("gitlab", overlay="example") == {self.FACTORY: None}
            assert tracked_projects("gitlab", overlay="other") == {}

    def test_its_followed_since_is_the_one_a_followed_merge_request_gives_it(self) -> None:
        own = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR)
        url = f"https://gitlab.com/{self.FACTORY}/-/merge_requests/3"
        PullRequest.objects.create(
            ticket=own,
            url=url,
            repo=self.FACTORY,
            iid="3",
            overlay="example",
            create_verified_at=NOW - timedelta(hours=2),
        )

        with self.declaring(self.FACTORY):
            assert tracked_projects("gitlab", overlay="example") == {self.FACTORY: NOW - timedelta(hours=2)}

    def test_the_issue_projects_are_those_of_open_author_tickets_and_the_projects_always_followed(self) -> None:
        Ticket.objects.create(
            overlay="example", role=Ticket.Role.AUTHOR, issue_url=f"https://gitlab.com/{PROJECT}/-/issues/1"
        )
        Ticket.objects.create(
            overlay="example",
            role=Ticket.Role.AUTHOR,
            issue_url="https://gitlab.com/team/delivered/-/work_items/2",
            state=Ticket.State.DELIVERED,
        )
        Ticket.objects.create(
            overlay="example", role=Ticket.Role.AUTHOR, issue_url="https://github.com/acme/widgets/issues/3"
        )
        Ticket.objects.create(
            overlay="example",
            role=Ticket.Role.REVIEWER,
            issue_url="https://gitlab.com/team/reviewed/-/merge_requests/9",
        )

        with self.declaring(self.FACTORY):
            assert tracked_issue_projects("gitlab", overlay="example") == {self.FACTORY: None, PROJECT: None}


class TestTheWiring(TestCase):
    def test_the_housekeeping_slice_carries_the_replay_driver(self) -> None:
        overlay = MagicMock()
        overlay.get_workspace_repos.return_value = []
        backend = OverlayBackends(
            name="example",
            hosts=(MagicMock(spec=CodeHostBackend),),
            messaging=MagicMock(spec=MessagingBackend),
            ready_labels=("ready",),
            overlay=overlay,
        )

        jobs = jobs_for_domain(Domain.HOUSEKEEPING, backend, all_backends=())

        assert any(isinstance(job.scanner, GitLabReplayScanner) for job in jobs)
        assert any(isinstance(job.scanner, GitLabIssueReplayScanner) for job in jobs)
