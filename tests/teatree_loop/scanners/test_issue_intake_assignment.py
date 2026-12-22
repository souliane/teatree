"""Issue intake takes only what is assigned to the factory identity alone, in the order of the forge's board.

Each test runs a whole tick through ``IssueIntakeScanner.scan()`` against a host that answers every list method the
way a forge does, so a scanner that asked a different question than "what is assigned to us" would be handed the issue
and claim it.
"""

from dataclasses import dataclass, field

import pytest
from django.test import TestCase

from teatree.core.models import DeferredQuestion, ImplementedIssueMarker, Ticket
from teatree.core.models.config_setting import ConfigSetting
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.types import RawAPIDict
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

BOT = "factory-bot"
ADMIN_ALIAS = "owner-login"
COLLEAGUE = "a-colleague"
REPO = "acme/widgets"


def _url(number: int) -> str:
    return f"https://gitlab.com/{REPO}/-/issues/{number}"


def _mr_url(number: int) -> str:
    return f"https://gitlab.com/{REPO}/-/merge_requests/{number}"


def _issue(
    number: int,
    *,
    author: str = ADMIN_ALIAS,
    assignees: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    **fields: object,
) -> RawAPIDict:
    return {
        "web_url": _url(number),
        "title": f"issue {number}",
        "state": "opened",
        "labels": list(labels),
        "author": {"username": author},
        "assignees": [{"username": handle} for handle in assignees],
        "created_at": "2026-11-01T00:00:00Z",
        "description": "",
        **fields,
    }


def _mr(number: int, *, branch: str, title: str = "", description: str = "") -> RawAPIDict:
    return {
        "web_url": _mr_url(number),
        "source_branch": branch,
        "title": title or f"change {number}",
        "description": description,
    }


@dataclass
class _Forge:
    """Every issue the forge holds; each list method answers as the real one does and records that it was asked."""

    issues: list[RawAPIDict] = field(default_factory=list)
    open_prs: list[RawAPIDict] = field(default_factory=list)
    merged_prs: list[RawAPIDict] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.asked.append(f"assigned:{assignee}")
        return [issue for issue in self.issues if assignee in _assignees(issue)]

    def list_authored_issues(self, *, author: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.asked.append(f"authored:{author}")
        return [issue for issue in self.issues if issue["author"] == {"username": author}]

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        self.asked.append(f"labeled:{label}")
        return [issue for issue in self.issues if label in issue["labels"]]

    def list_my_prs(self, *, author: str, enrich: bool = True) -> list[RawAPIDict]:
        return self.open_prs

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        return [{"url": _mr_url(3), "state": "merged", "closes": True}] if issue_url == _url(31) else []

    def list_my_merged_prs(self, *, author: str) -> list[RawAPIDict]:
        return self.merged_prs


def _assignees(issue: RawAPIDict) -> list[str]:
    return [entry["username"] for entry in issue["assignees"]]  # type: ignore[index, union-attr]


class IntakeFollowsAssignmentTests(TestCase):
    def setUp(self) -> None:
        self.fleet = FleetClaimStub().install(self)

    def _scan(self, forge: _Forge, *, max_concurrent: int = 0) -> list[str]:
        scanner = IssueIntakeScanner(
            host=forge,  # type: ignore[arg-type]
            overlay_name="acme",
            identities=(ADMIN_ALIAS,),
            factory_identities=(BOT,),
            repo_slugs=(REPO,),
            max_concurrent=max_concurrent,
        )
        return [str(signal.payload["url"]) for signal in scanner.scan()]

    def _nothing_started(self) -> None:
        assert not Ticket.objects.exists()
        assert not ImplementedIssueMarker.objects.exists()
        assert not DeferredQuestion.objects.exists()

    def test_an_issue_the_owners_alias_filed_and_nobody_holds_is_not_taken(self) -> None:
        forge = _Forge(issues=[_issue(1, author=ADMIN_ALIAS, labels=("backend", "frontend"))])

        assert self._scan(forge) == []
        assert forge.asked == [f"assigned:{BOT}"]
        self._nothing_started()

    def test_there_is_no_fallback_to_the_calling_users_login(self) -> None:
        forge = _Forge(issues=[_issue(5, assignees=(ADMIN_ALIAS,)), _issue(6, assignees=(BOT,))])
        scanner = IssueIntakeScanner(host=forge, overlay_name="acme", identities=(ADMIN_ALIAS,), repo_slugs=(REPO,))  # type: ignore[arg-type]

        with pytest.raises(ScannerError, match="no factory bot account is configured"):
            scanner.scan()

        assert forge.asked == []
        self._nothing_started()

    def test_an_issue_assigned_to_the_factory_alone_is_taken_with_no_question(self) -> None:
        forge = _Forge(issues=[_issue(2, assignees=(BOT,))])

        assert self._scan(forge) == [_url(2)]
        assert not DeferredQuestion.objects.exists()

    def test_an_issue_shared_with_a_person_is_not_taken(self) -> None:
        forge = _Forge(issues=[_issue(3, assignees=(BOT, ADMIN_ALIAS)), _issue(4, assignees=(COLLEAGUE,))])

        assert self._scan(forge) == []
        self._nothing_started()

    def test_issues_are_taken_in_board_order_with_standing_start_labelled_ones_last_whatever_else(self) -> None:
        ConfigSetting.objects.set_value("standing_start_label", "go-ahead")
        forge = _Forge(
            issues=[
                _issue(10, assignees=(BOT,), board_rank=2, labels=("nit",), created_at="2025-01-01T00:00:00Z"),
                _issue(11, assignees=(BOT,), created_at="2020-01-01T00:00:00Z", labels=("hotfix",)),
                _issue(12, assignees=(BOT,), board_rank=0, created_at="2026-11-24T00:00:00Z"),
                _issue(13, assignees=(BOT,), board_rank=1, labels=("go-ahead",)),
            ]
        )

        assert self._scan(forge) == [_url(12), _url(10), _url(11), _url(13)]

    def test_within_one_board_place_the_earliest_due_date_goes_first_and_undated_issues_last(self) -> None:
        forge = _Forge(
            issues=[
                _issue(30, assignees=(BOT,), created_at="2020-01-01T00:00:00Z"),
                _issue(37, assignees=(BOT,), due_date="2997-01-10"),
                _issue(32, assignees=(BOT,), due_date="2996-12-20", created_at="2026-11-02T00:00:00Z"),
                _issue(33, assignees=(BOT,), due_date="2996-12-20", created_at="2026-10-01T00:00:00Z"),
                _issue(34, assignees=(BOT,), labels=("due:2996-12-25", "due:2997-03-01")),
                _issue(35, assignees=(BOT,), board_rank=0, due_date="2997-06-01"),
                _issue(36, assignees=(BOT,), due_date="not a date"),
            ]
        )

        assert self._scan(forge) == [_url(35), _url(33), _url(32), _url(34), _url(37), _url(30), _url(36)]

    def test_an_overdue_issue_is_flagged_when_it_is_admitted(self) -> None:
        forge = _Forge(
            issues=[
                _issue(40, assignees=(BOT,), due_date="2020-01-01"),
                _issue(41, assignees=(BOT,), due_date="2999-01-01"),
            ]
        )
        scanner = IssueIntakeScanner(
            host=forge,  # type: ignore[arg-type]
            overlay_name="acme",
            identities=(ADMIN_ALIAS,),
            factory_identities=(BOT,),
            repo_slugs=(REPO,),
        )

        summaries = [signal.summary for signal in scanner.scan()]

        assert summaries == [
            "Admitted for auto-implement: issue 40 (overdue: due 2020-01-01)",
            "Admitted for auto-implement: issue 41",
        ]

    def test_the_one_free_seat_goes_to_the_first_issue_on_the_board(self) -> None:
        forge = _Forge(
            issues=[
                _issue(20, assignees=(BOT,), board_rank=1, labels=("nit",)),
                _issue(21, assignees=(BOT,), board_rank=0, created_at="2026-11-24T00:00:00Z"),
            ]
        )

        assert self._scan(forge, max_concurrent=1) == [_url(21)]

    def test_a_merged_request_that_only_cites_the_issue_does_not_count_as_work(self) -> None:
        forge = _Forge(
            issues=[_issue(30, assignees=(BOT,))],
            merged_prs=[_mr(1, branch="docs-guide", description=f"Leaves {_url(30)} and #30 untouched.")],
        )

        assert self._scan(forge) == [_url(30)]

    def test_a_merged_branch_that_only_contains_the_number_does_not_count_as_work(self) -> None:
        forge = _Forge(issues=[_issue(38, assignees=(BOT,))], merged_prs=[_mr(2, branch="factory/fold-38")])

        assert self._scan(forge) == [_url(38)]

    def test_a_merged_request_that_closes_the_issue_counts_as_work(self) -> None:
        forge = _Forge(issues=[_issue(31, assignees=(BOT,))], merged_prs=[_mr(3, branch="x", description="Closes #31")])

        assert self._scan(forge) == []

    def test_a_merged_request_on_the_ticket_branch_leaves_the_issue_eligible(self) -> None:
        forge = _Forge(issues=[_issue(32, assignees=(BOT,))], merged_prs=[_mr(4, branch="factory/32-the-fix")])

        assert self._scan(forge) == [_url(32)]

    def test_an_open_request_that_cites_the_issue_still_counts_as_work(self) -> None:
        forge = _Forge(
            issues=[_issue(33, assignees=(BOT,))],
            open_prs=[_mr(5, branch="docs-guide", description=f"Part of {_url(33)}")],
        )

        assert self._scan(forge) == []
