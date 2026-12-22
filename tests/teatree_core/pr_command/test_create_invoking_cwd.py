"""``pr create`` takes its bearings from the DECLARED invocation cwd.

Under the containerized ``t3`` the process cwd is the image WORKDIR
(``/home/teatree``), which is not a git repository at all — so reading the
invoking branch from ``"."`` recorded nothing, and the ship fell through to
``worktrees.first()``: another repo's row entirely. The host launcher translates the
host cwd into container coordinates and exports it; ``invocation_cwd()`` is the
only reader that sees it.
"""

from contextlib import nullcontext
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree import visual_qa
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV
from teatree.core.management.commands import pr as pr_command
from teatree.core.management.commands._ship import checks as ship_checks
from teatree.core.models import Session, Ticket, Worktree
from tests.teatree_core.models._shared import _init_repo_with_branch

from ._shared import _MOCK_OVERLAY

pytestmark = pytest.mark.usefixtures("readable_ship_tree")


def _attest_shipping_phases(ticket: Ticket) -> None:
    """Satisfy the phase gate so the run reaches the diff-rendering gates."""
    session = Session.objects.create(ticket=ticket, overlay="test")
    for phase in ("testing", "reviewing", "retro"):
        session.visit_phase(phase)


class _InvokingCwdCase(TestCase):
    @pytest.fixture(autouse=True)
    def _inject(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch


def _self_reviewed_ticket_over(checkouts: list[Path], *, number: int) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="test", issue_url=f"https://example.test/-/issues/{number}", state=Ticket.State.SELF_REVIEWED
    )
    _attest_shipping_phases(ticket)
    for checkout in checkouts:
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(checkout),
            branch=f"{number}-ticket",
            extra={"worktree_path": str(checkout)},
        )
    return ticket


def _dry_run_create(ticket: Ticket, *, adopt: MagicMock | None = None) -> dict[str, object]:
    adopting = (
        patch("teatree.core.management.commands._pr_worktree.adopt_worktree_for_ticket", adopt)
        if adopt is not None
        else nullcontext()
    )
    with (
        patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        adopting,
        patch.object(ship_checks, "run_visual_qa_gate", return_value=None),
        patch.object(ship_checks, "validate_pr_metadata", return_value=None),
    ):
        return cast(
            "dict[str, object]",
            pr_command.Command().create(str(ticket.id), dry_run=True, adopt_worktree=adopt is not None),
        )


class TestInvokingBranchComesFromInvocationCwd(_InvokingCwdCase):
    """The recorded ship branch is the DECLARED cwd's branch, not the process cwd's."""

    def test_records_the_declared_cwd_branch(self) -> None:
        checkout = self._tmp_path / "frontend"
        _init_repo_with_branch(checkout, branch="42-feat-thing", commits_ahead=0)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(checkout))

        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.NOT_STARTED)
        Session.objects.create(ticket=ticket, overlay="test")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="frontend",
            branch="42-feat-thing",
            extra={"worktree_path": str(checkout)},
        )

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(ship_checks, "run_visual_qa_gate", return_value=None),
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
            patch("teatree.core.tasks.execute_ship", MagicMock()),
        ):
            pr_command.Command().create(str(ticket.id))

        ticket.refresh_from_db()
        assert (ticket.extra or {}).get("ship_invoking_branch") == "42-feat-thing"


class TestAdoptWorktreeAttachesTheInvokingOne(_InvokingCwdCase):
    """``--adopt-worktree`` attaches the invoking worktree even when rows exist."""

    def test_does_not_short_circuit_on_an_unrelated_repos_row(self) -> None:
        checkout = self._tmp_path / "frontend"
        _init_repo_with_branch(checkout, branch="42-feat-thing", commits_ahead=0)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(checkout))

        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.NOT_STARTED)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat/stale-earlier-workstream",
            extra={"worktree_path": str(self._tmp_path / "backend")},
        )

        adopt = MagicMock(
            side_effect=lambda _ticket, *, cwd: Worktree.objects.create(
                ticket=_ticket,
                overlay="test",
                repo_path="frontend",
                branch="42-feat-thing",
                extra={"worktree_path": cwd},
            )
        )
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch("teatree.core.management.commands._pr_worktree.adopt_worktree_for_ticket", adopt),
            patch.object(ship_checks, "run_visual_qa_gate", return_value=None),
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
            patch("teatree.core.tasks.execute_ship", MagicMock()),
        ):
            pr_command.Command().create(str(ticket.id), adopt_worktree=True)

        adopt.assert_called_once()
        assert adopt.call_args.kwargs["cwd"] == str(checkout)

    def test_an_already_recorded_invoking_worktree_resolves_without_adopting(self) -> None:
        checkout = self._tmp_path / "frontend"
        _init_repo_with_branch(checkout, branch="42-feat-thing", commits_ahead=0)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(checkout))

        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.NOT_STARTED)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat/stale-earlier-workstream",
            extra={"worktree_path": str(self._tmp_path / "backend")},
        )
        already = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="frontend",
            branch="42-feat-thing",
            extra={"worktree_path": str(checkout)},
        )

        adopt = MagicMock()
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch("teatree.core.management.commands._pr_worktree.adopt_worktree_for_ticket", adopt),
            patch.object(ship_checks, "run_visual_qa_gate", return_value=None),
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
            patch("teatree.core.tasks.execute_ship", MagicMock()),
        ):
            pr_command.Command().create(str(ticket.id), adopt_worktree=True)

        adopt.assert_not_called()
        assert ticket.worktrees.filter(pk=already.pk).exists()


class TestSharedBranchNameShipsTheInvokingRepo(_InvokingCwdCase):
    """The canonical layout gives every repo of a ticket the SAME branch name.

    ``workspace ticket`` provisions ``<workspace>/<branch>/<repo-leaf>`` and mints
    ``Worktree.branch`` as ``<N>-ticket`` per repo, so branch-name matching alone
    resolves the earliest row — shipping a repo the operator never named, with no
    refusal. The invoking cwd is what tells the rows apart.
    """

    def test_dry_run_ships_the_repo_the_operator_stands_in(self) -> None:
        backend = self._tmp_path / "9001-ticket" / "backend"
        _init_repo_with_branch(backend, branch="9001-ticket", commits_ahead=0)
        frontend = self._tmp_path / "9001-ticket" / "frontend"
        _init_repo_with_branch(frontend, branch="9001-ticket", commits_ahead=0)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(frontend))

        ticket = _self_reviewed_ticket_over([backend, frontend], number=9001)

        result = _dry_run_create(ticket)

        assert result.get("repo") == str(frontend), f"unexpected result: {result}"


class TestASlotInACheckoutWithNothingToShipShipsTheOneThatHasIt(_InvokingCwdCase):
    """A slot's cwd is the ticket's first checkout; when another carries the commits, that is the one to ship."""

    def test_dry_run_ships_the_checkout_carrying_the_commits_and_records_its_root(self) -> None:
        empty = self._tmp_path / "9002-ticket" / "product"
        carrier = self._tmp_path / "9002-ticket" / "workspace"
        _init_repo_with_branch(empty, branch="9002-ticket", commits_ahead=0)
        _init_repo_with_branch(carrier, branch="9002-ticket", commits_ahead=1)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(empty))
        ticket = _self_reviewed_ticket_over([empty, carrier], number=9002)

        result = _dry_run_create(ticket)

        assert result.get("repo") == str(carrier), f"unexpected result: {result}"
        ticket.refresh_from_db()
        assert (ticket.extra or {}).get("ship_invoking_path") == str(carrier)


class TestSeveralCheckoutsAheadShipTheOneTheOperatorStandsIn(_InvokingCwdCase):
    """With commits in more than one checkout none is "the" carrier, so the invoking checkout stays the target."""

    def test_dry_run_ships_the_checkout_the_operator_stands_in(self) -> None:
        for invoking in (0, 1):
            with self.subTest(invoking=invoking):
                number = 144 + invoking
                checkouts = [
                    self._tmp_path / f"{number}-ticket" / "product",
                    self._tmp_path / f"{number}-ticket" / "workspace",
                ]
                for ahead, checkout in enumerate(checkouts, start=1):
                    _init_repo_with_branch(checkout, branch=f"{number}-ticket", commits_ahead=ahead)
                self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(checkouts[invoking]))
                ticket = _self_reviewed_ticket_over(checkouts, number=number)

                result = _dry_run_create(ticket)

                assert result.get("repo") == str(checkouts[invoking]), f"unexpected result: {result}"
                ticket.refresh_from_db()
                assert (ticket.extra or {}).get("ship_invoking_path") == str(checkouts[invoking])


class TestAnAdoptedCheckoutStaysTheShipTarget(_InvokingCwdCase):
    """``--adopt-worktree`` names the checkout to ship, so an older row that reads as ahead does not take over."""

    def test_dry_run_ships_the_adopted_checkout_not_the_older_one_with_commits(self) -> None:
        leftover = self._tmp_path / "114-ticket" / "product"
        adopted = self._tmp_path / "114-followup" / "workspace"
        _init_repo_with_branch(leftover, branch="114-ticket", commits_ahead=1)
        _init_repo_with_branch(adopted, branch="114-followup", commits_ahead=0)
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(adopted))
        ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.test/-/issues/114", state=Ticket.State.MERGED
        )
        _attest_shipping_phases(ticket)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(leftover),
            branch="114-ticket",
            extra={"worktree_path": str(leftover)},
        )
        adopt = MagicMock(
            side_effect=lambda _ticket, *, cwd: Worktree.objects.create(
                ticket=_ticket, overlay="test", repo_path=cwd, branch="114-followup", extra={"worktree_path": cwd}
            )
        )

        result = _dry_run_create(ticket, adopt=adopt)

        assert result.get("repo") == str(adopted), f"unexpected result: {result}"


class TestGatesSurviveTheBranchReconcile(_InvokingCwdCase):
    """A rename reconciled mid-``create`` must not strand the gates on a dead key.

    ``resolve_ship_target`` resolves the row, then ``resolve_and_reconcile_branch``
    rewrites ``Worktree.branch`` to the worktree's real git branch. The gates then
    re-resolved from ``extra['ship_invoking_branch']``, which the reconcile left
    naming the old name — matching no row, so a multi-repo ticket raised
    ``ShipWorktreeAmbiguousError`` straight out of the ``manage.py`` subprocess.
    """

    def test_pr_create_returns_a_result_instead_of_crashing(self) -> None:
        checkout = self._tmp_path / "9001-ticket" / "backend"
        _init_repo_with_branch(checkout, branch="9001-feat-be", commits_ahead=0)
        outside = self._tmp_path / "outside"
        outside.mkdir()
        self._monkeypatch.setenv(INVOCATION_CWD_ENV, str(outside))

        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://example.test/-/issues/9001",
            state=Ticket.State.SELF_REVIEWED,
            extra={"ship_invoking_branch": "9001-ticket"},
        )
        _attest_shipping_phases(ticket)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(checkout),
            branch="9001-ticket",
            extra={"worktree_path": str(checkout)},
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(self._tmp_path / "9001-ticket" / "frontend"),
            branch="9001-feat-fe",
            extra={"worktree_path": str(self._tmp_path / "9001-ticket" / "frontend")},
        )

        scanned: dict[str, str] = {}

        def fake_changed_files(*, repo: str) -> list[str]:
            scanned["repo"] = repo
            return []

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
            patch.object(visual_qa, "changed_files", side_effect=fake_changed_files),
        ):
            result = cast("dict[str, object]", pr_command.Command().create(str(ticket.id), dry_run=True))

        assert result.get("repo") == str(checkout), f"unexpected result: {result}"
        assert result.get("branch") == "9001-feat-be", f"unexpected result: {result}"
        # End to end: the gate scanned the repo the ship resolved.
        assert scanned["repo"] == str(checkout)


class TestMultiRepoTicketRefusalReachesTheOperator(TestCase):
    """The ambiguity surfaces as a named refusal, never another repo's stale branch."""

    def test_pr_create_returns_the_ambiguity_message(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.NOT_STARTED)
        for repo, branch in (("backend", "feat/stale-earlier-workstream"), ("frontend", "42-feat-thing")):
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path=repo,
                branch=branch,
                extra={"worktree_path": f"/tmp/{repo}"},
            )

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = cast("dict[str, object]", pr_command.Command().create(str(ticket.id)))

        error = str(result["error"])
        assert "spans 2 repos" in error
        assert "backend" in error
        assert "frontend" in error
