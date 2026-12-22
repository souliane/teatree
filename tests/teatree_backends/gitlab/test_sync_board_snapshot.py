from typing import ClassVar
from unittest.mock import MagicMock, call

import httpx
from django.test import TestCase

from teatree.backends.gitlab.api import ProjectInfo
from teatree.backends.gitlab.sync_issues import fetch_assigned_issues, fetch_issue_labels
from teatree.core.admission_priority import admission_claim_order
from teatree.core.models import Session, Task, Ticket
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.issue_intake_discovery import IntakeDiscovery
from teatree.types import RawAPIDict, SyncResult


def _issue(repo: str, iid: int, rank: int, due: str | None = None, *, assignee: str = "factory") -> RawAPIDict:
    return {
        "web_url": f"https://gitlab.example/org/{repo}/-/issues/{iid}",
        "board_rank": rank,
        "due_date": due,
        "assignees": [{"username": assignee}],
    }


def _queue() -> list[str]:
    order = admission_claim_order()
    return list(
        Task.objects.annotate(**order.annotations).order_by(*order.order_by).values_list("ticket__issue_url", flat=True)
    )


class TestAssignedIssueSnapshot(TestCase):
    projects: ClassVar = ("Org/Alpha",)

    def setUp(self) -> None:
        self.host = MagicMock()
        self.host.client.base_url = "https://gitlab.example/api/v4"
        self.host.client.list_assigned_board_issues.side_effect = lambda _project: (
            self.host.list_assigned_issues.return_value
        )
        self.overlay = MagicMock()
        self.overlay.get_issue_tracker_projects.return_value = self.projects
        self.overlay.intake_assignee_scope.return_value = (("factory",), self.projects)

    def sync(self) -> SyncResult:
        result = SyncResult()
        fetch_assigned_issues(self.host, result, overlay=self.overlay)
        return result

    def test_scanner_planning_and_discovery_obey_the_same_board_order(self) -> None:
        issues = [
            _issue("alpha", 1, 0),
            _issue("alpha", 2, 1, "2026-01-01"),
            _issue("zulu", 1, 0, "2099-01-01"),
            _issue("bravo", 1, 0, "2099-01-01"),
        ]
        self.host.list_assigned_issues.return_value = issues
        discovered = IntakeDiscovery(self.host, ("factory",), self.projects, "intake").candidates()
        expected = [issues[index]["web_url"] for index in (1, 3, 2, 0)]
        actions = [
            DispatchAction(
                kind="agent",
                zone="t3:orchestrator",
                detail="assigned",
                payload={
                    "url": str(issue["web_url"]),
                    "auto_start": True,
                    "raw": issue,
                },
            )
            for issue in issues
        ]
        assert len(persist_agent_actions(actions)) == len(issues)
        assert ([issue["web_url"] for issue in discovered], _queue()) == (expected, expected)

    def test_invalid_list_preserves_the_whole_snapshot_and_records_the_failure(self) -> None:
        original = _issue("alpha", 4, 3, "2027-01-02")
        ticket = Ticket.objects.create(
            issue_url=original["web_url"], extra={"board_position": 3, "due_date": "2027-01-02"}
        )
        moved = {**original, "board_rank": 1}
        for invalid in (
            {},
            {**original, "web_url": "unreadable"},
            _issue("outside", 4, 0),
            {**original, "web_url": str(original["web_url"]).replace("issues", "work_items")},
            {**_issue("alpha", 5, 0), "iid": 6},
            {**_issue("alpha", 5, 0), "iid": True},
            {**_issue("alpha", 5, 0), "assignees": [{}]},
            _issue("alpha", 5, 0, ""),
            _issue("alpha", 5, 0, "2026-02-31"),
        ):
            with self.subTest(invalid=invalid):
                self.host.list_assigned_issues.return_value = [moved, invalid]
                result = self.sync()
                ticket.refresh_from_db()
                assert result.errors
                assert ticket.extra == {"board_position": 3, "due_date": "2027-01-02"}
                assert Ticket.objects.count() == 1

    def test_only_exclusive_assignments_in_the_owned_scope_gain_or_keep_positions(self) -> None:
        first, second = _issue("alpha", 1, 0), _issue("alpha", 2, 1, assignee="second")
        shared = {**_issue("alpha", 3, 2), "assignees": [{"username": "factory"}, {"username": "person"}]}
        foreign = _issue("alpha", 4, 3)
        other = Ticket.objects.create(issue_url=foreign["web_url"], overlay="other")
        reassigned = Ticket.objects.create(issue_url=shared["web_url"], extra={"board_position": 8})
        self.overlay.intake_assignee_scope.return_value = (("factory", "second"), self.projects)
        self.host.client.list_assigned_board_issues.return_value = [first, second, shared, foreign]
        self.host.client.list_assigned_board_issues.side_effect = None
        self.host.list_assigned_issues.side_effect = [[first, shared, foreign], [second]]
        assert self.sync().errors == []
        assert self.host.list_assigned_issues.call_args_list == [
            call(assignee=who, repo_slugs=("org/alpha",)) for who in ("factory", "second")
        ]
        assert Ticket.objects.get(issue_url=second["web_url"]).extra["board_position"] == 1
        other.refresh_from_db()
        reassigned.refresh_from_db()
        assert "board_position" not in other.extra
        assert "board_position" not in reassigned.extra
        self.host.client.list_assigned_board_issues.return_value = []
        self.host.list_assigned_issues.side_effect = [[], []]
        assert self.sync().errors == []
        assert not Ticket.objects.filter(extra__has_key="board_position").exists()

    def test_case_alias_and_two_factory_assignees_refresh_one_owned_ticket(self) -> None:
        issue = _issue("alpha", 1, 0)
        issue["assignees"] = [{"username": who} for who in ("factory", "second")]
        stored = str(issue["web_url"]).replace("alpha", "Alpha").replace("issues", "work_items")
        ticket = Ticket.objects.create(issue_url=stored, extra={"board_position": 4})
        self.overlay.intake_assignee_scope.return_value = (("factory", "second"), self.projects)
        self.host.list_assigned_issues.return_value = [issue]
        self.host.list_assigned_issues.side_effect = [[issue], [issue]]
        result = self.sync()
        ticket.refresh_from_db()
        assert (result.errors, result.issues_found, Ticket.objects.count(), ticket.extra["board_position"]) == (
            [],
            1,
            1,
            0,
        )

    def test_invalid_detail_date_preserves_verified_date_and_records_the_error(self) -> None:
        issue = _issue("alpha", 4, 3, "2027-01-02")
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"due_date": "2027-01-02"})
        self.host.client.resolve_project.return_value = ProjectInfo(1, "org/alpha", "alpha")
        self.host.client.get_issue.return_value = {"web_url": issue["web_url"], "due_date": ""}
        result = SyncResult()
        fetch_issue_labels(self.host.client, result)
        ticket.refresh_from_db()
        assert (bool(result.errors), ticket.extra["due_date"]) == (True, "2027-01-02")

    def test_failed_second_identity_preserves_all_positions(self) -> None:
        issue = _issue("alpha", 1, 0)
        ticket = Ticket.objects.create(issue_url=issue["web_url"], extra={"board_position": 4})
        self.overlay.intake_assignee_scope.return_value = (("factory", "second"), self.projects)
        self.host.list_assigned_issues.return_value = [issue]
        self.host.list_assigned_issues.side_effect = [[issue], httpx.ReadError("interrupted")]
        result = self.sync()
        ticket.refresh_from_db()
        assert (bool(result.errors), ticket.extra["board_position"]) == (True, 4)

    def test_malformed_stored_positions_and_dates_cannot_advance_a_wait(self) -> None:
        extras = [
            {"board_position": -1},
            {"board_position": True},
            {"board_position": "0"},
            {"due_date": ""},
            {"due_date": "2026-02-31"},
            {"due_date": "2027-01-01"},
            {"board_position": 1},
        ]
        urls = []
        for number, extra in enumerate(extras, start=1):
            url = f"https://gitlab.example/org/alpha/-/issues/{number}"
            ticket = Ticket.objects.create(issue_url=url, extra=extra)
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
            urls.append(url)
        assert _queue()[:2] == [urls[-1], urls[-2]]
