from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.sync_issues import fetch_assigned_issues, fetch_issue_labels
from teatree.core.models import ConfigSetting, ImplementedIssueMarker, LoopLease, Ticket
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.types import RawAPIDict, SyncResult
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

ROOT = "https://gitlab.example"
API_ROOT = f"{ROOT}/api/v4"
ALPHA = "org/alpha"
BRAVO = "org/bravo"


def _issue(iid: int, *assignees: str, project: str = ALPHA, due: str | None = None) -> RawAPIDict:
    return {
        "web_url": f"{ROOT}/{project}/-/issues/{iid}",
        "iid": iid,
        "due_date": due,
        "assignees": [{"username": name} for name in assignees],
        "state": "opened",
    }


def _url(iid: int) -> str:
    return str(_issue(iid)["web_url"])


def _overlay(*projects: str) -> MagicMock:
    overlay = MagicMock()
    overlay.intake_assignee_scope.return_value = (("first", "second"), projects)
    return overlay


def _sync(host: GitLabCodeHost, overlay: MagicMock) -> SyncResult:
    result = SyncResult()
    fetch_assigned_issues(host, result, overlay=overlay)
    return result


class _Forge:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], list[RawAPIDict] | int] = {}
        self.reads: list[tuple[str, str, str | None]] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        project = request.url.path.removeprefix("/api/v4/projects/").removesuffix("/issues")
        who = request.url.params.get("assignee_username", "")
        self.reads.append((project, who, request.url.params.get("order_by")))
        payload = self.rows.get((project, who), [])
        if isinstance(payload, int):
            return httpx.Response(payload)
        return httpx.Response(200, json=payload, headers={"x-next-page": ""})

    @contextmanager
    def host(self) -> Generator[GitLabCodeHost]:
        with (
            httpx.Client(transport=httpx.MockTransport(self.respond)) as client,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=client),
        ):
            yield GitLabCodeHost(token="sample-token", base_url=API_ROOT)


class TestAssignmentBoardHTTP(TestCase):
    def setUp(self) -> None:
        self.claims = FleetClaimStub().install(self)
        self.forge = _Forge()

    @staticmethod
    def scanner(host: GitLabCodeHost) -> IssueIntakeScanner:
        return IssueIntakeScanner(
            host, factory_identities=("first", "second"), repo_slugs=(ALPHA,), readback_enabled=False
        )

    def test_positions_are_comparable_across_assignees_in_sync_and_intake(self) -> None:
        first = _issue(8, "second")
        second = _issue(2, "first", due="2997-01-01")
        self.forge.rows = {(ALPHA, ""): [first, second], (ALPHA, "first"): [second], (ALPHA, "second"): [first]}
        with self.forge.host() as host:
            signals = self.scanner(host).scan()
            assert [signal.payload["url"] for signal in signals] == [first["web_url"], second["web_url"]]
            assert len(persist_agent_actions(dispatch(signals))) == 2
            assert list(Ticket.objects.order_by("pk").values_list("extra__board_position", flat=True)) == [0, 1]
            assert not _sync(host, _overlay(ALPHA)).errors
        assert list(Ticket.objects.order_by("pk").values_list("extra__board_position", flat=True)) == [0, 1]
        assert [read for read in self.forge.reads if read[2] == "relative_position"] == [
            (ALPHA, "", "relative_position"),
            (ALPHA, "", "relative_position"),
        ]

    def test_scanner_rejects_an_incomplete_or_unreadable_snapshot(self) -> None:
        issue = _issue(1, "first")
        for invalid in (403, [{**_issue(2, "second"), "web_url": "unreadable"}]):
            with self.subTest(invalid=invalid):
                self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue], (ALPHA, "second"): invalid}
                with self.forge.host() as host, pytest.raises(ScannerError):
                    self.scanner(host).scan()
                assert not ImplementedIssueMarker.objects.exists()

    def test_sync_rejects_an_issue_returned_by_the_wrong_project(self) -> None:
        issue = _issue(3, "first", project=BRAVO)
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"board_position": 7})
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}
        with self.forge.host() as host:
            assert _sync(host, _overlay(ALPHA, BRAVO)).errors
        ticket.refresh_from_db()
        assert ticket.extra["board_position"] == 7

    def test_sync_rejects_contradictory_shared_assignments(self) -> None:
        issue = _issue(3, "first", "second", due="2027-01-03")
        ticket = Ticket.objects.create(
            issue_url=issue["web_url"], extra={"board_position": 7, "due_date": "2027-01-03"}
        )
        for second in (
            [{**issue, "due_date": "2027-01-02"}],
            [],
            [{**issue, "assignees": [{"username": "second"}]}],
        ):
            with self.subTest(second=second):
                self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue], (ALPHA, "second"): second}
                with self.forge.host() as host:
                    assert _sync(host, _overlay(ALPHA)).errors
                ticket.refresh_from_db()
                assert ticket.extra == {"board_position": 7, "due_date": "2027-01-03"}

    def test_unreadable_board_assignees_preserve_positions_and_withhold_intake(self) -> None:
        first, second = _issue(3, "first"), _issue(4, "second")
        first_ticket = Ticket.objects.create(issue_url=first["web_url"], extra={"board_position": 0})
        second_ticket = Ticket.objects.create(issue_url=second["web_url"], extra={"board_position": 1})
        for malformed in (
            {key: value for key, value in first.items() if key != "assignees"},
            {**first, "assignees": []},
            {**first, "assignees": "first"},
            {**first, "assignees": {}, "assignee": {"username": "first"}},
        ):
            with self.subTest(malformed=malformed):
                self.forge.rows = {(ALPHA, ""): [second, malformed], (ALPHA, "second"): [second]}
                with self.forge.host() as host:
                    errors = _sync(host, _overlay(ALPHA)).errors
                    first_ticket.refresh_from_db()
                    second_ticket.refresh_from_db()
                    assert (bool(errors), first_ticket.extra, second_ticket.extra) == (
                        True,
                        {"board_position": 0},
                        {"board_position": 1},
                    )
                    with pytest.raises(ScannerError):
                        self.scanner(host).scan()
                assert not ImplementedIssueMarker.objects.exists()

    def test_default_scope_includes_standalone_trackers_and_uses_the_queried_host(self) -> None:
        overlay = _overlay()
        overlay.intake_assignee_scope = None
        overlay.merge_candidate_repo_slugs.return_value = []
        overlay.get_followup_repos.return_value = []
        overlay.get_issue_tracker_projects.return_value = [ALPHA]
        issue = _issue(3, "first")
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}
        with (
            patch(
                "teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting",
                return_value={
                    "gitlab.example": ["first"],
                    "elsewhere.example": ["second"],
                },
            ),
            self.forge.host() as host,
        ):
            assert not _sync(host, overlay).errors
        assert Ticket.objects.get(issue_url=issue["web_url"]).extra["board_position"] == 0
        assert {who for _, who, _ in self.forge.reads} == {"", "first"}

    def test_detail_refresh_checks_owner_forge_and_issue_identity(self) -> None:
        owned = Ticket.objects.create(issue_url=_url(3), extra={"due_date": "2027-01-03"})
        wrong_issue = Ticket.objects.create(issue_url=_url(4), extra={"due_date": "2027-01-03"})
        Ticket.objects.create(issue_url=_url(5), overlay="other", extra={"due_date": "2027-01-03"})
        Ticket.objects.create(
            issue_url=_url(3).replace("gitlab.example/org/alpha", "other.example/org/Alpha"),
            extra={"due_date": "2027-01-03"},
        )
        detail = _issue(3, "first", due="2027-01-01")
        reads: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.casefold().endswith("/org/alpha"):
                return httpx.Response(200, json={"id": 8, "path_with_namespace": ALPHA, "path": "alpha"})
            reads.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=detail)

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=http),
        ):
            result = SyncResult()
            fetch_issue_labels(GitLabCodeHost(token="sample-token", base_url=API_ROOT).client, result)
        owned.refresh_from_db()
        wrong_issue.refresh_from_db()
        assert owned.extra["due_date"] == "2027-01-01"
        assert wrong_issue.extra["due_date"] == "2027-01-03"
        assert sorted(reads) == ["3", "4"]
        assert Ticket.objects.filter(extra__due_date="2027-01-03").count() == 3

    def test_delayed_scanner_action_releases_the_claim_without_creating_work(self) -> None:
        issue = _issue(3, "first", due="2027-01-03")
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}
        assigned = self.forge.rows
        with self.forge.host() as host:
            actions = dispatch(self.scanner(host).scan())
            assert _url(3) in self.claims.held
            self.forge.rows = {}
            assert not _sync(host, _overlay(ALPHA)).errors
            with (
                patch("teatree.core.fleet.wire.resolve_claim_repo", return_value="."),
                patch("teatree.core.fleet.wire.forge_write_env", return_value={}),
                patch(
                    "teatree.core.fleet.claim.release",
                    side_effect=lambda claim, **_kwargs: self.claims.held.remove(claim.work_key),
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                assert persist_agent_actions(actions) == []
            assert not Ticket.objects.exists()
            assert ImplementedIssueMarker.objects.in_flight_count("") == 0
            assert _url(3) not in self.claims.held
            self.forge.rows = assigned
            fresh_actions = dispatch(self.scanner(host).scan())
            assert persist_agent_actions(actions) == []
            assert ImplementedIssueMarker.objects.in_flight_count("") == 1
            assert len(persist_agent_actions(fresh_actions)) == 1
        assert Ticket.objects.get(issue_url=issue["web_url"]).extra["board_position"] == 0

    def test_delayed_detail_cannot_replace_the_newer_board_due_date(self) -> None:
        issue = _issue(3, "first", due="2027-01-01")
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"due_date": "2027-01-03"})
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.casefold().endswith("/org/alpha"):
                return httpx.Response(200, json={"id": 8, "path_with_namespace": ALPHA, "path": "alpha"})
            with self.forge.host() as board_host:
                assert not _sync(board_host, _overlay(ALPHA)).errors
            return httpx.Response(200, json={**issue, "due_date": "2027-01-02"})

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=http),
        ):
            result = SyncResult()
            fetch_issue_labels(GitLabCodeHost(token="sample-token", base_url=API_ROOT).client, result)
        ticket.refresh_from_db()
        assert (result.errors, ticket.extra["due_date"]) == ([], "2027-01-01")

    def test_label_refresh_does_not_reserve_an_intake_revision_for_a_merge_request(self) -> None:
        Ticket.objects.create(issue_url=f"{ROOT}/{ALPHA}/-/merge_requests/3")
        result = SyncResult()

        with self.forge.host() as host:
            fetch_issue_labels(host.client, result)

        assert not result.errors
        assert self.forge.reads == []
        assert not LoopLease.objects.filter(name="revision:assignment-board:").exists()

    def test_delayed_not_found_does_not_stop_refreshing_a_confirmed_issue(self) -> None:
        ConfigSetting.objects.set_value("tracker_status_label_scope", "Status::")
        issue = _issue(3, "first")
        ticket = Ticket.objects.create(issue_url=issue["web_url"])
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}
        detail_reads = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal detail_reads
            if request.url.path.casefold().endswith("/org/alpha"):
                return httpx.Response(200, json={"id": 8, "path_with_namespace": ALPHA, "path": "alpha"})
            detail_reads += 1
            if detail_reads == 1:
                with self.forge.host() as board_host:
                    assert not _sync(board_host, _overlay(ALPHA)).errors
                return httpx.Response(404)
            return httpx.Response(200, json={**issue, "labels": ["Status::review"]})

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=http),
        ):
            result = SyncResult()
            client = GitLabCodeHost(token="sample-token", base_url=API_ROOT).client
            fetch_issue_labels(client, result)
            fetch_issue_labels(client, result)

        ticket.refresh_from_db()
        assert not result.errors
        assert "tracker_404" not in ticket.extra
        assert ticket.extra["tracker_status"] == "Status::review"

    def test_a_later_assignment_confirms_a_previously_missing_issue(self) -> None:
        issue = _issue(3, "first")
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"tracker_404": True})
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}
        with self.forge.host() as host:
            assert not _sync(host, _overlay(ALPHA)).errors

        ticket.refresh_from_db()
        assert "tracker_404" not in ticket.extra

    def test_an_older_detail_cannot_replace_a_newer_not_found_result(self) -> None:
        issue = _issue(3, "first")
        ticket = Ticket.objects.create(issue_url=issue["web_url"])
        detail_reads = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal detail_reads
            if request.url.path.casefold().endswith("/org/alpha"):
                return httpx.Response(200, json={"id": 8, "path_with_namespace": ALPHA, "path": "alpha"})
            detail_reads += 1
            if detail_reads == 1:
                fetch_issue_labels(client, result)
                return httpx.Response(200, json={**issue, "labels": ["Status::review"]})
            return httpx.Response(404)

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=http),
        ):
            result = SyncResult()
            client = GitLabCodeHost(token="sample-token", base_url=API_ROOT).client
            fetch_issue_labels(client, result)

        ticket.refresh_from_db()
        assert not result.errors
        assert ticket.extra["tracker_404"] is True
        assert "tracker_status" not in ticket.extra

    def test_delayed_board_updates_positions_without_replacing_a_newer_detail_date(self) -> None:
        issue = _issue(3, "first", due="2027-01-02")
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"board_position": 7})
        self.forge.rows = {(ALPHA, ""): [issue], (ALPHA, "first"): [issue]}

        def detail_response(request: httpx.Request) -> httpx.Response:
            if request.url.path.casefold().endswith("/org/alpha"):
                return httpx.Response(200, json={"id": 8, "path_with_namespace": ALPHA, "path": "alpha"})
            return httpx.Response(200, json={**issue, "due_date": "2027-01-01"})

        def board_response(request: httpx.Request) -> httpx.Response:
            if not request.url.params.get("assignee_username"):
                with patch("teatree.backends.gitlab.http_client.client_for_url", return_value=detail_http):
                    result = SyncResult()
                    fetch_issue_labels(GitLabCodeHost(token="sample-token", base_url=API_ROOT).client, result)
                    assert not result.errors
            return self.forge.respond(request)

        with (
            httpx.Client(transport=httpx.MockTransport(detail_response)) as detail_http,
            httpx.Client(transport=httpx.MockTransport(board_response)) as board_http,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=board_http),
        ):
            assert not _sync(GitLabCodeHost(token="sample-token", base_url=API_ROOT), _overlay(ALPHA)).errors
        ticket.refresh_from_db()
        assert (ticket.extra["board_position"], ticket.extra["due_date"]) == (0, "2027-01-01")


class TestConcurrentAssignmentSync(TransactionTestCase):
    def test_older_inflight_read_cannot_reinstate_a_cleared_position(self) -> None:
        issue = _issue(3, "first")
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"board_position": 7})
        old_reading = Event()
        release_old = Event()
        new_done = Event()
        read_in_write_window: list[bool] = []

        def old_response(request: httpx.Request) -> httpx.Response:
            read_in_write_window.append(connection.in_atomic_block)
            old_reading.set()
            assert release_old.wait(10)
            rows = [] if request.url.params.get("assignee_username") == "second" else [issue]
            return httpx.Response(200, json=rows, headers={"x-next-page": ""})

        def sync_in_thread(*, old: bool) -> SyncResult:
            response = old_response if old else _Forge().respond
            try:
                with httpx.Client(transport=httpx.MockTransport(response)) as client:
                    host = GitLabCodeHost(token="sample-token", base_url=API_ROOT)
                    with patch.object(
                        host.client, "_get", side_effect=lambda endpoint: client.get(f"{API_ROOT}/{endpoint}")
                    ):
                        return _sync(host, _overlay(ALPHA))
            finally:
                if not old:
                    new_done.set()
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            older = pool.submit(sync_in_thread, old=True)
            try:
                assert old_reading.wait(10)
                newer = pool.submit(sync_in_thread, old=False)
                newer_published_while_older_read = new_done.wait(5)
            finally:
                release_old.set()
            assert not older.result().errors
            assert not newer.result().errors
        ticket.refresh_from_db()
        assert newer_published_while_older_read
        assert read_in_write_window
        assert not any(read_in_write_window)
        assert "board_position" not in ticket.extra
