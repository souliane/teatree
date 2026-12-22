"""``workspace ticket``'s forge read happens before the control-DB write lock is taken.

Every ``atomic()`` opens ``BEGIN IMMEDIATE``, so a forge read inside one holds SQLite's
write lock for as long as the forge takes, up to its 60 s timeout, while every other
writer waits at most the 30 s busy timeout.
"""

import os
from contextlib import suppress
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils.module_loading import import_string

import teatree.core.overlay_loader as overlay_loader_mod
import teatree.utils.run as utils_run_mod
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.management.commands._workspace import ticket_intake as ticket_intake_mod
from teatree.core.models import Finding, ReviewHoldDisposition, ReviewVerdict, Session, Ticket, Worktree
from teatree.core.runners.base import RunnerResult
from tests._git_repo import make_git_repo, run_git
from tests.factories import TaskFactory
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_core.management_commands._overlays import FULL_OVERLAY, SETTINGS

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning"
    ),
    pytest.mark.usefixtures("linked_checkout_on_stubbed_worktree_add"),
]


class _WorkspaceTicketTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            patch.object(utils_run_mod.subprocess, "run", return_value=MagicMock(returncode=0, stdout="", stderr=""))
        )
        # ``cut_start_point`` reads origin through Popen, which the ``subprocess.run`` mock never reaches.
        self.enterContext(patch("teatree.core.runners.provision.git.cut_start_point", return_value="origin/main"))
        workspace = Path(os.environ["HOME"]) / "workspace"
        for repo in ("backend", "frontend"):
            (workspace / repo / ".git").mkdir(parents=True, exist_ok=True)


class TestTheIssueTitleIsReadOutsideTheWriteTransaction(_WorkspaceTicketTestCase):
    @override_settings(**SETTINGS)
    def test_the_title_fetch_runs_at_the_callers_transaction_depth(self) -> None:
        depth_at_fetch: list[int] = []

        def _title(_url: str) -> str:
            depth_at_fetch.append(len(connection.atomic_blocks))
            return "Fix Login Flow"

        overlay = import_string(FULL_OVERLAY)()
        overlay.get_issue_title = _title
        caller_depth = len(connection.atomic_blocks)

        with patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": overlay}):
            ticket_id = cast("int", call_command("workspace", "ticket", "https://example.com/issues/4913"))

        assert depth_at_fetch == [caller_depth]
        assert Ticket.objects.get(pk=ticket_id).extra["description"] == "Fix Login Flow"


class TestTheIssueAuthorBecomesTheRequester(_WorkspaceTicketTestCase):
    def _ticket_for(self, issue_url: str, issue: dict | Exception) -> Ticket:
        host = MagicMock()
        if isinstance(issue, Exception):
            host.get_issue.side_effect = issue
        else:
            host.get_issue.return_value = issue
        overlay = import_string(FULL_OVERLAY)()
        overlay.get_issue_title = lambda _url: "Fix Login Flow"
        with (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": overlay}),
            patch.object(ticket_intake_mod, "get_code_host_for_url", return_value=host),
            override_settings(**SETTINGS),
        ):
            return Ticket.objects.get(pk=cast("int", call_command("workspace", "ticket", issue_url)))

    def test_a_gitlab_issue_author_is_recorded(self) -> None:
        ticket = self._ticket_for("https://gitlab.com/acme/app/-/issues/12", {"author": {"username": "Bob"}})
        assert ticket.requested_by == "gitlab:bob"

    def test_the_first_author_is_never_overwritten(self) -> None:
        url = "https://gitlab.com/acme/app/-/issues/13"
        self._ticket_for(url, {"author": {"username": "Alice"}})
        assert self._ticket_for(url, {"author": {"username": "Mallory"}}).requested_by == "gitlab:alice"

    def test_an_unreadable_issue_leaves_the_requester_unknown_and_still_creates_the_ticket(self) -> None:
        with self.assertLogs(ticket_intake_mod.logger, level="WARNING") as logs:
            ticket = self._ticket_for("https://gitlab.com/acme/app/-/issues/14", httpx.ConnectError("forge down"))
        assert ticket.requested_by == ""
        assert "forge down" in logs.output[0]

    def test_an_issue_on_a_host_that_is_not_gitlab_leaves_the_requester_unknown(self) -> None:
        for url in ("https://example.com/issues/15", "https://github.com/acme/app/issues/16"):
            with self.subTest(url=url):
                ticket = self._ticket_for(url, {"author": {"username": "Alice"}})
                assert ticket.requested_by == ""


class TestARegisteredTicketHoldsNoLiveWork(_WorkspaceTicketTestCase):
    def _register(self, issue_url: str, *, issue_repos: list[str]) -> Ticket:
        overlay = import_string(FULL_OVERLAY)()
        overlay.get_issue_repos = lambda _url: issue_repos
        with (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": overlay}),
            override_settings(**SETTINGS),
            suppress(SystemExit),
        ):
            call_command("workspace", "ticket", issue_url, stderr=StringIO())
        return Ticket.objects.get(issue_url=issue_url)

    def _bulk_close(self, *tickets: Ticket) -> dict[str, object]:
        ids = ",".join(str(ticket.pk) for ticket in tickets)
        return cast("dict[str, object]", call_command("ticket", "bulk-close", "--ids", ids))

    def test_two_tickets_just_registered_with_and_without_a_checkout_close_in_one_bulk_close(self) -> None:
        provisioned = self._register("https://example.com/issues/5601", issue_repos=["backend"])
        unprovisioned = self._register("https://example.com/issues/5602", issue_repos=[])
        assert provisioned.worktrees.exists()
        assert not unprovisioned.worktrees.exists()

        registered = [provisioned, unprovisioned]
        open_sessions = list(Session.objects.filter(ticket__in=registered, ended_at__isnull=True).values("agent_id"))
        assert (open_sessions, self._bulk_close(*registered)) == (
            [],
            {"closed": True, "closed_ids": [provisioned.pk, unprovisioned.pk]},
        )

    def test_registering_a_ticket_whose_session_runs_a_pending_task_keeps_it_open_and_unclosable(self) -> None:
        url = "https://example.com/issues/5603"
        ticket = Ticket.objects.create(overlay="test", issue_url=url)
        working = TaskFactory(ticket=ticket, session__ticket=ticket)

        self._register(url, issue_repos=["backend"])

        assert Session.objects.get(pk=working.session.pk).ended_at is None
        result = self._bulk_close(ticket)
        assert result["refused"] is True
        assert f"{ticket.pk} (has pending or claimed work)" in cast("str", result["reason"])


class TestTheSummaryReportsTheCheckout(TestCase):
    """The intake summary names the branch each worktree is on, and a refusal names git's error."""

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.tmp = tmp_path

    def _ticket(self, branch: str, *, worktree_path: str = "", recorded_branch: str = "") -> Ticket:
        ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.com/issues/4967", repos=["repo-a"], extra={"branch": branch}
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="repo-a",
            branch=recorded_branch or branch,
            extra={"worktree_path": worktree_path} if worktree_path else {},
        )
        return ticket

    def _finalize_after(self, ticket: Ticket, result: RunnerResult) -> tuple[str, int]:
        out: list[str] = []
        provisioner = MagicMock()
        provisioner.run.return_value = result
        with patch.object(ticket_intake_mod, "WorktreeProvisioner", return_value=provisioner):
            rc = ticket_intake_mod.finalize_ticket_provision(out.append, lambda _s: None, ticket, None)
        return "\n".join(out), rc

    def test_names_the_branch_actually_checked_out(self) -> None:
        clone = make_git_repo(self.tmp / "repo-a")
        checkout = self.tmp / "requested-y" / "repo-a"
        run_git(clone, "worktree", "add", "-q", "-b", "actual-x", str(checkout))
        ticket = self._ticket("requested-y", worktree_path=str(checkout))

        summary, rc = self._finalize_after(ticket, RunnerResult(ok=True, detail="provisioned 1 worktree(s)"))

        assert rc == ticket.pk
        assert "on actual-x (ticket records requested-y)" in summary
        assert "Branch: requested-y" not in summary

    def test_a_row_with_no_checkout_never_reads_the_current_directory(self) -> None:
        ticket = self._ticket("4967-no-path")

        summary, _rc = self._finalize_after(ticket, RunnerResult(ok=False, detail="failed to create worktrees for: x"))

        assert "repo-a: worktree #" in summary
        assert "no readable checkout" in summary

    def test_a_detached_checkout_is_labelled_detached(self) -> None:
        clone = make_git_repo(self.tmp / "repo-a")
        checkout = self.tmp / "4967-detached" / "repo-a"
        run_git(clone, "worktree", "add", "-q", "--detach", str(checkout))
        ticket = self._ticket("4967-detached", worktree_path=str(checkout))

        summary, _rc = self._finalize_after(ticket, RunnerResult(ok=True, detail="provisioned 1 worktree(s)"))

        assert "on detached HEAD (ticket records 4967-detached)" in summary

    def _finalize_against_a_real_clone(self, *, break_origin: bool) -> tuple[int, int, list[str]]:
        origin = make_git_repo(self.tmp / "origin" / "repo-a.git", bare=True)
        clone = make_git_repo(self.tmp / "workspace" / "repo-a")
        run_git(clone, "remote", "add", "origin", str(origin))
        run_git(clone, "push", "-q", "origin", "main")
        if break_origin:
            run_git(clone, "remote", "set-url", "origin", str(self.tmp / "gone.git"))
        else:
            run_git(clone, "remote", "remove", "origin")
        ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.com/issues/4968", repos=["repo-a"], extra={"branch": "4968-x"}
        )
        pk, errs = int(ticket.pk), []
        worktrees = self.tmp / "workspace" / "t3-workspaces"
        with (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": CommandOverlay()}),
            patch.object(Path, "home", return_value=self.tmp),
            patch("teatree.core.runners.provision.clone_root", return_value=self.tmp / "workspace"),
            patch("teatree.core.runners.provision.worktree_root", return_value=worktrees),
            patch.object(ticket_intake_mod, "worktree_root", return_value=worktrees),
        ):
            rc = ticket_intake_mod.finalize_ticket_provision(lambda _s: None, errs.append, ticket, None)
        return pk, rc, errs

    def test_a_retryable_refusal_keeps_the_ticket_for_the_workers_retry(self) -> None:
        pk, rc, errs = self._finalize_against_a_real_clone(break_origin=True)

        assert rc == 0
        assert Ticket.objects.filter(pk=pk).exists(), "the CLI discarded a ticket the worker retries"
        assert errs[0].startswith("  Provisioning deferred:")
        assert "does not appear to be a git repository" in errs[0]

    def test_a_refusal_no_retry_can_clear_discards_the_unattested_ticket(self) -> None:
        pk, rc, errs = self._finalize_against_a_real_clone(break_origin=False)

        assert rc == 0
        assert not Ticket.objects.filter(pk=pk).exists()
        (reported,) = errs
        assert reported.startswith("  Provisioning failed:")
        assert "has no origin remote" in reported


class TestDiscardingATicketThatHoldsADispositionedHold(TestCase):
    def test_the_failed_provision_discard_takes_the_verdicts_and_their_dispositions_with_it(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.com/issues/5452", repos=["repo-a"], extra={"branch": "5452-x"}
        )
        verdicts = {
            "slug": "souliane/teatree",
            "pr_id": 7,
            "reviewed_sha": "a" * 40,
            "ticket": ticket,
        }
        hold = ReviewVerdict.record(
            verdict="hold",
            reviewer_identity="first-reviewer",
            findings=[Finding(severity="major", summary="behaviour no test pins", file="a.py", line=3)],
            **verdicts,
        )
        clearing = ReviewVerdict.record(verdict="merge_safe", reviewer_identity="independent-reviewer", **verdicts)
        ReviewHoldDisposition.record(
            hold=hold,
            clearing_verdict=clearing,
            points=[{"index": 0, "classification": "disproved_premise", "citation": "pinned by test_x at this head"}],
        )
        provisioner = MagicMock()
        provisioner.run.return_value = RunnerResult(ok=False, detail="no origin remote")
        pk = int(ticket.pk)

        with patch.object(ticket_intake_mod, "WorktreeProvisioner", return_value=provisioner):
            rc = ticket_intake_mod.finalize_ticket_provision(lambda _s: None, lambda _s: None, ticket, None)

        assert rc == 0
        assert not Ticket.objects.filter(pk=pk).exists()
        assert not ReviewVerdict.objects.filter(pr_id=7).exists()
        assert not ReviewHoldDisposition.objects.exists()


def test_adoption_refuses_an_unresolvable_forge_identity_before_binding_a_ticket() -> None:
    issue = "https://git.example.test/project/-/issues/7"
    overlay = import_string(FULL_OVERLAY)()
    with patch.object(ticket_intake_mod, "get_code_host_for_url", side_effect=BackendResolutionError("unknown forge")):
        refusal = ticket_intake_mod.adopt_target_refusal(overlay, issue, allow_closed=False)
    assert refusal is not None
    assert issue in refusal
    assert "cannot be validated" in refusal
    assert "unknown forge" in refusal
