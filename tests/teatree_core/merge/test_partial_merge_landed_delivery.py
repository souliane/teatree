"""A merge request that only mentions its open issue settles once its reviewed work is proven where it landed.

The board's rule A runs for real on a real git origin; only the GitLab transport, the issue read and the
open-request read are stubbed. Rule A reads each merged request on the board's read threads, which have database
connections of their own, so the scene is committed for them to see it.
"""

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.backends.gitlab import client as gitlab_client
from teatree.core.backend_protocols import PrOpenState
from teatree.core.merge.forge_merge_record import ForgeMerge
from teatree.core.models import MergeAudit, MergeClear, PullRequest, Rubric, Ticket
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.loop.scanners import board_reconcile
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardAction, BoardReconcileReport
from teatree.utils.pr_ref import PrRef
from tests._git_repo import run_git
from tests._gitlab_merge_stub import patch_gitlab
from tests._ssh_forge import ssh_forge_env
from tests.teatree_core.intake.test_ticket_default_branch_proof import _checkout, _grade
from tests.teatree_core.merge.partial_merge_helpers import PrBodiesClient

pytestmark = pytest.mark.django_db(transaction=True)

_REPO = "souliane/teatree"
_REQUEST = PrRef(_REPO, 859, host="gitlab.com")
_MENTION = "Renames the sort base class.\n\nPart of #4242\n"
_CRITERION = "Rename the sort base class, other classes extend it"
_PROSE_ISSUE = "## Description\n\nRename `SortMixin` to `Sortable`.\n\n## Impact\n\nThe name reads oddly.\n"
_UNPROVEN = "the pull request neither closes the issue nor is delivered on the default branch"


@pytest.fixture
def origins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, value in ssh_forge_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    return tmp_path


def _ticket() -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/{_REPO}/-/issues/4242",
        repos=[_REPO],
        state=Ticket.State.REVIEW_REQUESTED,
    )
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{_REPO}/-/merge_requests/859",
        repo=_REPO,
        iid="859",
        state=PullRequest.State.MERGED,
    )
    return ticket


def _merge_reviewed_work(ticket: Ticket, origins: Path, *, unreviewed_push: bool = False) -> tuple[Path, str]:
    checkout = _checkout(ticket, origins, _REPO)
    run_git(checkout, "switch", "-c", "rename")
    (checkout / "form").write_text("OrderedModel")
    run_git(checkout, "commit", "-am", "rename the base class")
    _grade(Rubric.populate(ticket, [_CRITERION]), checkout)
    if unreviewed_push:
        (checkout / "form").write_text("OrderedModel, changed after the review")
        run_git(checkout, "commit", "-am", "change it after the review")
    run_git(checkout, "switch", "main")
    (checkout / "manual").write_text("a colleague's chapter")
    run_git(checkout, "add", "manual")
    run_git(checkout, "commit", "-m", "a colleague's change lands first")
    run_git(checkout, "merge", "--no-ff", "--no-edit", "rename")
    run_git(checkout, "push", str(origins / f"{_REPO}.git"), "HEAD:main")
    return checkout, run_git(checkout, "rev-parse", "HEAD")


def _colleague_edits_the_same_file(checkout: Path, origins: Path) -> None:
    (checkout / "form").write_text("OrderedModel\nwith a colleague's later line")
    run_git(checkout, "commit", "-am", "a colleague edits the reviewed file a day later")
    run_git(checkout, "push", str(origins / f"{_REPO}.git"), "HEAD:main")


def _record_forge_merge(ticket: Ticket, landed: str) -> None:
    ForgeMerge(_REQUEST, landed, merged_by="owner").record_on(ticket)
    ticket.refresh_from_db()


def _record_keystone_merge(ticket: Ticket, landed: str) -> None:
    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=859,
        slug=_REPO,
        host_kind="gitlab",
        reviewed_sha="a" * 40,
        reviewer_identity="independent-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    MergeAudit.objects.create(clear=clear, merged_sha=landed, required_checks_status="green", repo_slug=_REPO)


@contextlib.contextmanager
def _forge(ticket: Ticket, issue_body: str) -> Iterator[MagicMock]:
    issue = {"state": "opened", "description": issue_body, "labels": []}
    with (
        patch_gitlab(PrBodiesClient({"859": _MENTION})),
        patch.object(gitlab_client.GitLabCodeHost, "get_issue", return_value=issue),
        patch.object(gitlab_client.GitLabCodeHost, "close_issue") as close_issue,
        patch.object(board_reconcile, "pr_open_state", lambda _url: PrOpenState.UNKNOWN),
        patch.object(
            type(get_overlay_for_ticket(ticket)),
            "repo_clone_url",
            return_value=f"https://gitlab.com/{_REPO}.git",
        ),
    ):
        yield close_issue


def _rows(report: BoardReconcileReport, ticket: Ticket) -> list[tuple[str, str]]:
    return [(row.action, row.error) for row in report.transitions if row.ticket_id == ticket.pk]


class TestAMergeThatMentionsItsOpenIssue:
    @pytest.mark.parametrize("record", [_record_forge_merge, _record_keystone_merge])
    def test_an_open_issue_with_no_checklist_settles_on_the_reviewed_work_landed_on_the_default_branch(
        self, origins: Path, record: Callable[[Ticket, str], None]
    ) -> None:
        ticket = _ticket()
        _, landed = _merge_reviewed_work(ticket, origins)
        record(ticket, landed)

        with _forge(ticket, _PROSE_ISSUE) as close_issue:
            first = reconcile_board()
            second = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert _rows(first, ticket) == [(BoardAction.ADVANCED_MERGED, "")]
        assert _rows(second, ticket) == []
        close_issue.assert_not_called()

    def test_a_later_edit_of_a_reviewed_file_on_the_default_branch_does_not_unprove_the_landed_work(
        self, origins: Path
    ) -> None:
        ticket = _ticket()
        checkout, landed = _merge_reviewed_work(ticket, origins)
        _record_forge_merge(ticket, landed)
        _colleague_edits_the_same_file(checkout, origins)

        with _forge(ticket, _CRITERION):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert _rows(report, ticket) == [(BoardAction.ADVANCED_MERGED, "")]

    def test_work_changed_after_its_review_is_not_proven_where_it_landed(self, origins: Path) -> None:
        ticket = _ticket()
        _, landed = _merge_reviewed_work(ticket, origins, unreviewed_push=True)
        _record_forge_merge(ticket, landed)

        with _forge(ticket, _PROSE_ISSUE):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert _rows(report, ticket) == [(BoardAction.REFUSED, _UNPROVEN)]

    def test_a_merge_recorded_for_another_request_proves_nothing_once_the_default_tip_moved(
        self, origins: Path
    ) -> None:
        ticket = _ticket()
        checkout, landed = _merge_reviewed_work(ticket, origins)
        ForgeMerge(PrRef(_REPO, 860, host="gitlab.com"), landed).record_on(ticket)
        ticket.refresh_from_db()
        _colleague_edits_the_same_file(checkout, origins)

        with _forge(ticket, _CRITERION):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert _rows(report, ticket) == [(BoardAction.REFUSED, _UNPROVEN)]
