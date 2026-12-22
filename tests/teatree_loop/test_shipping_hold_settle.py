"""Public settlement pass over held author tickets."""

import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.held_review_card import CODE_THEM_AGAIN, HELD_REVIEW_MARKER_PREFIX, SHIP_THEM, hold_card_after
from teatree.core.models import DeferredQuestion, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.question_actions import delegated_refusal
from teatree.core.models.question_subject import held_review_holds
from teatree.core.models.shippable_work import ShippableWork
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.loop.shipping_hold_evidence import Evidence, disk_evidence
from teatree.loop.shipping_hold_settle import Settlement, settle_held_tickets
from teatree.utils.git_run import run_with_status
from tests.factories import record_test_plan


class _Host:
    def __init__(self, branches: list[str] | None = None) -> None:
        self.branches = branches or []
        self.calls = 0
        self.repos: list[str] = []
        self.prefixes: list[str] = []

    def list_unshipped_branches(self, *, repo: str, prefix: str) -> list[str]:
        self.calls += 1
        self.repos.append(repo)
        self.prefixes.append(prefix)
        return [name for name in self.branches if name.startswith(prefix)]


def _git(path: Path, *args: str) -> None:
    executable = shutil.which("git")
    assert executable is not None
    subprocess.run([executable, "-C", str(path), *args], check=True, capture_output=True)


def _staged_only_checkout(path: Path, branch: str, origin: str) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "--allow-empty", "-m", "base")
    _git(path, "checkout", "-b", branch)
    _git(path, "remote", "add", "origin", origin)
    (path / "fix.py").write_text("fixed = True\n")
    _git(path, "add", "fix.py")
    return path


class TestShippingHoldSettlement(TestCase):
    def _ticket(self, number: int = 46) -> Ticket:
        now = timezone.now()
        return Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.SELF_REVIEWED,
            issue_url=f"https://github.com/souliane/teatree/issues/{number}",
            repos=["souliane/teatree"],
            extra={
                "shipping_hold": {
                    "reason": "no worktree row",
                    "skipped": "no shippable diff",
                    "held_at": now.isoformat(),
                    "checked_at": "",
                }
            },
        )

    def _run(self, root: Path, host: _Host, *, now: datetime | None = None, dry_run: bool = False) -> list[Settlement]:
        with (
            patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=root),
            patch("teatree.loop.shipping_hold_evidence.get_overlay", return_value=object()),
            patch("teatree.loop.shipping_hold_evidence.get_code_host_for_url", return_value=host),
        ):
            return settle_held_tickets(now=now, dry_run=dry_run)

    def test_rowless_ticket_whose_every_source_is_verified_empty_is_retired_with_a_note(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        ticket.refresh_from_db()
        assert results[0].action == "ignore"
        assert ticket.state == Ticket.State.IGNORED
        assert "shipping_hold" not in ticket.extra
        assert "nothing to ship" in ticket.context
        assert self._cards() == []

    def test_a_gitlab_work_item_whose_branches_all_shipped_is_retired_after_the_forge_is_read(self) -> None:
        ticket = self._ticket()
        ticket.issue_url = "https://gitlab.com/example-group/tooling/billingapi/-/work_items/48"
        ticket.repos = ["example-group/tooling/billingapi"]
        ticket.save()
        host = _Host()
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert (results[0].action, ticket.state) == ("ignore", Ticket.State.IGNORED)
        assert set(host.repos) == {"example-group/tooling/billingapi"}
        assert host.prefixes == ["48-", "factory/48-"]
        assert "nothing to ship: its rows" in ticket.context

    def test_a_ticket_with_no_issue_branch_checkout_or_open_merge_request_is_retired_with_a_note(self) -> None:
        ticket = self._ticket()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        ticket.refresh_from_db()
        assert results[0].action == "ignore"
        assert ticket.state == Ticket.State.IGNORED
        assert "no issue, no branch, no checkout and no open merge request" in ticket.context

    def test_a_ticket_with_no_issue_beside_a_checkout_named_for_it_stays_held(self) -> None:
        ticket = self._ticket()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / f"{ticket.pk}-self-improve").mkdir()
            (root / f"{ticket.pk}-self-improve" / ".git").write_text("gitdir: elsewhere\n")
            results = self._run(root, _Host())
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.extra["shipping_hold"]["reason"].startswith("unverified: a checkout named for it")

    def test_a_ticket_with_no_issue_but_a_recorded_branch_stays_held(self) -> None:
        ticket = self._ticket()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")
        ticket.refresh_from_db()
        ticket.merge_extra(set_keys={"branch": "self-improve-work"})
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"]["reason"].startswith("unverified: ")

    def test_a_ticket_with_no_issue_but_an_open_merge_request_stays_held(self) -> None:
        ticket = self._ticket()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="")
        PullRequest.objects.create(
            ticket=ticket, url="https://github.com/acme/repo/pull/9", repo="acme/repo", iid="9", state="open"
        )
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        assert (results[0].action, results[0].reason) == ("hold", "an open merge request")

    def _cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=HELD_REVIEW_MARKER_PREFIX))

    def test_every_hold_with_a_change_to_ship_shares_one_card_however_many_passes_follow(self) -> None:
        held = [self._ticket(46), self._ticket(5347)]
        host = _Host(["46-work", "5347-work"])
        due = timezone.now() + hold_card_after() + timedelta(hours=1)
        with TemporaryDirectory() as directory:
            self._run(Path(directory), host, now=timezone.now())
            assert self._cards() == []
            self._run(Path(directory), host, now=due)
            self._run(Path(directory), host, now=due + timedelta(days=2))

        [card] = self._cards()
        assert [pair["pk"] for pair in held_review_holds(card)] == [ticket.pk for ticket in held]
        assert delegated_refusal(card) is None

    def test_a_hold_that_cannot_be_judged_raises_no_card(self) -> None:
        self._ticket()
        host = _Host()
        due = timezone.now() + hold_card_after() + timedelta(hours=1)
        with (
            TemporaryDirectory() as directory,
            patch.object(host, "list_unshipped_branches", side_effect=RuntimeError("HTTP 500")),
        ):
            self._run(Path(directory), host, now=due)
        assert self._cards() == []

    def test_a_pass_over_more_holds_than_it_settles_still_raises_one_card(self) -> None:
        for number in range(7000, 7012):
            self._ticket(number)
        host = _Host([f"{number}-work" for number in range(7000, 7012)])
        due = timezone.now() + hold_card_after() + timedelta(hours=1)
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), host, now=due)
            results += self._run(Path(directory), host, now=due + timedelta(minutes=1))
        assert len(results) == 12
        assert len(self._cards()) == 1

    def test_ship_them_releases_every_hold_the_card_named_on_the_next_pass(self) -> None:
        held = [self._ticket(46), self._ticket(5347)]
        host = _Host(["46-work", "5347-work"])
        due = timezone.now() + hold_card_after() + timedelta(hours=1)
        with TemporaryDirectory() as directory:
            self._run(Path(directory), host, now=due)
            [card] = self._cards()
            DeferredQuestion.objects.filter(pk=card.pk).update(
                answered_at=timezone.now(), resolved_via=DeferredQuestion.ResolvedVia.SLACK, answer_text=SHIP_THEM
            )
            results = self._run(Path(directory), host, now=due + timedelta(hours=1))

        assert [result.action for result in results] == ["release", "release"]
        for ticket in held:
            ticket.refresh_from_db()
            assert "shipping_hold" not in ticket.extra

    def test_code_them_again_sends_every_hold_the_card_named_back_to_coding_on_the_next_pass(self) -> None:
        held = [self._ticket(46), self._ticket(5347)]
        for ticket in held:
            record_test_plan(ticket)
        host = _Host(["46-work", "5347-work"])
        due = timezone.now() + hold_card_after() + timedelta(hours=1)
        with TemporaryDirectory() as directory:
            self._run(Path(directory), host, now=due)
            [card] = self._cards()
            DeferredQuestion.objects.filter(pk=card.pk).update(
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                answer_text=CODE_THEM_AGAIN,
            )
            results = self._run(Path(directory), host, now=due + timedelta(hours=1))

        assert [result.action for result in results] == ["code", "code"]
        for ticket in held:
            ticket.refresh_from_db()
            assert ticket.state != Ticket.State.SELF_REVIEWED
            assert Task.objects.filter(ticket=ticket, phase="coding", execution_reason__contains="sent back to coding")
            assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_a_held_ticket_whose_shipping_is_already_queued_is_released_never_ignored(self) -> None:
        ticket = self._ticket()
        queued = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="shipping")
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        ticket.refresh_from_db()
        assert results[0].action == "release"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert list(Task.objects.filter(ticket=ticket, phase="shipping")) == [queued]

    def test_rowless_dry_run_reports_the_retirement_and_writes_nothing(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            [result] = self._run(Path(directory), _Host(), dry_run=True)
        assert (result.ticket_pk, result.action) == (ticket.pk, "ignore")
        ticket.refresh_from_db()
        assert ticket.extra["shipping_hold"]["checked_at"] == ""

    def test_row_with_verified_empty_sources_is_ignored(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host())
        ticket.refresh_from_db()
        assert results[0].action == "ignore"
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.extra["shipping_skipped"] == "no shippable diff"
        assert "shipping_hold" not in ticket.extra
        assert ticket.extra["ignored_from"] == Ticket.State.SELF_REVIEWED

    def test_base_name_row_with_issue_origin_and_empty_sources_is_ignored(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            _git(checkout, "init", "-b", "main")
            _git(checkout, "remote", "add", "origin", "https://github.com/souliane/teatree.git")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="teatree",
                branch="46-work",
                extra={"worktree_path": str(checkout)},
            )
            host = _Host()
            with (
                patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.NONE),
                patch("teatree.loop.shipping_hold_settle.disk_evidence", return_value=Evidence()),
            ):
                results = self._run(root, host)
        assert results[0].action == "ignore"
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert host.calls == 2
        assert set(host.repos) == {"souliane/teatree"}

    def test_a_ticket_filed_in_a_tracker_is_looked_up_in_the_project_of_its_row_only(self) -> None:
        ticket = self._ticket()
        ticket.issue_url = "https://gitlab.example/group/tracker/-/issues/46"
        ticket.repos = []
        ticket.save(update_fields=["issue_url", "repos"])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            _git(checkout, "init", "-b", "main")
            _git(checkout, "remote", "add", "origin", "https://gitlab.example/group/proj.git")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="proj",
                branch="46-work",
                extra={"worktree_path": str(checkout)},
            )
            host = _Host()
            with (
                patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.NONE),
                patch("teatree.loop.shipping_hold_settle.disk_evidence", return_value=Evidence()),
            ):
                results = self._run(root, host)
        assert results[0].action == "ignore"
        assert set(host.repos) == {"group/proj"}

    def test_a_row_in_another_project_than_the_issue_is_where_the_forge_is_asked(self) -> None:
        ticket = self._ticket()
        ticket.issue_url = "https://gitlab.example/group/proj/-/issues/46"
        ticket.repos = []
        ticket.save(update_fields=["issue_url", "repos"])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            _git(checkout, "init", "-b", "main")
            _git(checkout, "remote", "add", "origin", "https://gitlab.example/group/other-repo.git")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="other-repo",
                branch="46-work",
                extra={"worktree_path": str(checkout)},
            )
            host = _Host(["46-work"])
            with (
                patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.NONE),
                patch("teatree.loop.shipping_hold_settle.disk_evidence", return_value=Evidence()),
            ):
                results = self._run(root, host)
        assert (results[0].action, results[0].reason) == ("hold", "branch 46-work")
        assert set(host.repos) == {"group/other-repo"}

    def test_base_name_row_with_failed_forge_read_stays_held(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            _git(checkout, "init", "-b", "main")
            _git(checkout, "remote", "add", "origin", "https://github.com/souliane/teatree.git")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="teatree",
                branch="46-work",
                extra={"worktree_path": str(checkout)},
            )
            host = _Host()
            with (
                patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.NONE),
                patch("teatree.loop.shipping_hold_settle.disk_evidence", return_value=Evidence()),
                patch.object(host, "list_unshipped_branches", side_effect=RuntimeError("HTTP 500")),
                patch("teatree.loop.shipping_hold_evidence.run_with_status", wraps=run_with_status) as read_git,
            ):
                results = self._run(root, host)
        assert results[0].action == "hold"
        assert results[0].reason == "unverified: forge (RuntimeError: HTTP 500)"
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert any(call.kwargs.get("args") == ["remote", "get-url", "origin"] for call in read_git.call_args_list)

    def test_row_branch_outside_issue_prefix_is_scanned_on_forge(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="custom-work")
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host(["custom-work"]))
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert results[0].reason == "branch custom-work"
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_recorded_repo_other_than_the_issue_project_is_asked_for_its_branches(self) -> None:
        ticket = self._ticket()
        ticket.repos = []
        ticket.save(update_fields=["repos"])
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/other-repo", branch="46-work")
        host = _Host(["46-work"])

        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), host)

        assert (results[0].action, results[0].reason) == ("hold", "branch 46-work")
        assert set(host.repos) == {"souliane/other-repo"}
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_other_recorded_repo_checkout_is_evidence(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "46-work" / "other-repo"
            path.mkdir(parents=True)
            _git(path, "init", "-b", "main")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "base",
            )
            _git(path, "checkout", "-b", "46-work")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "work",
            )
            _git(path, "remote", "add", "origin", "https://github.com/souliane/other-repo.git")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="other-repo",
                branch="46-work",
                extra={"worktree_path": str(path)},
            )
            with patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=root):
                assert str(path) in disk_evidence(ticket).found

    def test_unreadable_recorded_checkout_stays_held(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        with (
            patch(
                "teatree.loop.shipping_hold_settle.shippable_work_of",
                side_effect=WorktreeProbeUnverifiableError("bad ref"),
            ),
            patch("teatree.loop.shipping_hold_settle.disk_evidence", return_value=Evidence()),
            patch("teatree.loop.shipping_hold_settle.forge_evidence", return_value=Evidence()),
        ):
            results = settle_held_tickets()
        assert results[0].action == "hold"
        assert results[0].reason == "unverified: git (bad ref)"

    def test_failed_candidates_back_off_so_later_tickets_are_reached(self) -> None:
        tickets = [self._ticket(number=5400 + index) for index in range(11)]
        failed_ids = {ticket.pk for ticket in tickets[:10]}
        now = timezone.now()

        def read_disk(ticket: Ticket) -> Evidence:
            if ticket.pk in failed_ids:
                message = "disk unavailable"
                raise RuntimeError(message)
            return Evidence()

        with (
            patch("teatree.loop.shipping_hold_settle.disk_evidence", side_effect=read_disk),
            patch("teatree.loop.shipping_hold_settle.forge_evidence", return_value=Evidence()),
        ):
            with pytest.raises(RuntimeError, match="shipping-hold settlement failed"):
                settle_held_tickets(now=now)
            results = settle_held_tickets(now=now)
        assert [result.ticket_pk for result in results] == [tickets[-1].pk]
        assert all(Ticket.objects.get(pk=ticket.pk).extra["shipping_hold"]["checked_at"] for ticket in tickets[:10])

    def test_partial_applied_results_survive_a_failed_ticket(self) -> None:
        failing = self._ticket(number=5410)
        applied = self._ticket(number=5411)

        def read_disk(ticket: Ticket) -> Evidence:
            if ticket.pk == failing.pk:
                message = "disk unavailable"
                raise RuntimeError(message)
            return Evidence()

        with (
            patch("teatree.loop.shipping_hold_settle.disk_evidence", side_effect=read_disk),
            patch("teatree.loop.shipping_hold_settle.forge_evidence", return_value=Evidence()),
            pytest.raises(RuntimeError) as error,
        ):
            settle_held_tickets()
        assert [result.ticket_pk for result in error.value.applied] == [applied.pk]

    def test_a_failed_overdue_question_keeps_the_failures_and_results_already_collected(self) -> None:
        failing = self._ticket(number=5412)
        applied = self._ticket(number=5413)

        def read_disk(ticket: Ticket) -> Evidence:
            if ticket.pk == failing.pk:
                message = "disk unavailable"
                raise RuntimeError(message)
            return Evidence()

        with (
            patch("teatree.loop.shipping_hold_settle.disk_evidence", side_effect=read_disk),
            patch("teatree.loop.shipping_hold_settle.forge_evidence", return_value=Evidence()),
            patch("teatree.loop.shipping_hold_settle.ask_about_overdue_holds", side_effect=RuntimeError("no card")),
            pytest.raises(RuntimeError, match="shipping-hold settlement failed") as error,
        ):
            settle_held_tickets()
        assert f"{failing.pk}: RuntimeError: disk unavailable" in str(error.value)
        assert "overdue question: RuntimeError: no card" in str(error.value)
        assert [result.ticket_pk for result in error.value.applied] == [applied.pk]

    def test_row_removed_before_ticket_lock_stays_held(self) -> None:
        ticket = self._ticket()
        row = Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        host = _Host()

        def remove_row(*, repo: str, prefix: str) -> list[str]:
            Worktree.objects.filter(pk=row.pk).delete()
            return []

        with TemporaryDirectory() as directory, patch.object(host, "list_unshipped_branches", side_effect=remove_row):
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert (
            ticket.extra["shipping_hold"]["reason"] == "worktree rows changed; awaiting the workspace and forge check"
        )
        assert "shipping_skipped" not in ticket.extra

    def test_row_branch_changed_after_scan_stays_held(self) -> None:
        ticket = self._ticket()
        row = Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-empty")
        host = _Host()

        def change_branch(*, repo: str, prefix: str) -> list[str]:
            row.branch = "46-new-work"
            row.save(update_fields=["branch"])
            return []

        with (
            TemporaryDirectory() as directory,
            patch.object(host, "list_unshipped_branches", side_effect=change_branch),
        ):
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_recorded_branch_changed_during_forge_scan_stays_held(self) -> None:
        ticket = self._ticket()
        ticket.merge_extra(set_keys={"branch": "old-branch"})
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-empty")
        host = _Host(["late-work"])

        def change_recorded_branch(*, repo: str, prefix: str) -> list[str]:
            Ticket.objects.get(pk=ticket.pk).merge_extra(set_keys={"branch": "late-work"})
            return []

        with (
            TemporaryDirectory() as directory,
            patch.object(host, "list_unshipped_branches", side_effect=change_recorded_branch),
        ):
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["branch"] == "late-work"

        with TemporaryDirectory() as directory:
            followup = self._run(Path(directory), host, now=timezone.now() + timedelta(minutes=16))
        assert followup[0].action == "hold"
        assert followup[0].reason == "branch late-work"

    def test_row_checkout_path_changed_after_scan_stays_held(self) -> None:
        ticket = self._ticket()
        row = Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-empty")
        host = _Host()

        def change_checkout(*, repo: str, prefix: str) -> list[str]:
            row.extra = {"worktree_path": "/tmp/46-new-checkout"}
            row.save(update_fields=["extra"])
            return []

        with (
            TemporaryDirectory() as directory,
            patch.object(host, "list_unshipped_branches", side_effect=change_checkout),
        ):
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_row_added_after_evidence_scan_is_rechecked_before_ignore(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-empty")
        host = _Host()
        with TemporaryDirectory() as directory, TemporaryDirectory() as checkout_dir:
            root = Path(directory)
            path = Path(checkout_dir) / "new-checkout"
            path.mkdir()
            _git(path, "init", "-b", "main")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "base",
            )
            _git(path, "checkout", "-b", "46-work")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "work",
            )

            def add_row(*, repo: str, prefix: str) -> list[str]:
                Worktree.objects.create(
                    ticket=ticket,
                    overlay="test",
                    repo_path="souliane/teatree",
                    branch="46-work",
                    extra={"worktree_path": str(path)},
                )
                return []

            with patch.object(host, "list_unshipped_branches", side_effect=add_row):
                results = self._run(root, host)
            ticket.refresh_from_db()
            assert results[0].action == "hold"
            assert ticket.state == Ticket.State.SELF_REVIEWED
            assert "shipping_skipped" not in ticket.extra
            assert self._run(root, _Host(), now=timezone.now() + timedelta(minutes=16))[0].action == "release"
        assert Task.objects.filter(ticket=ticket, phase="shipping").count() == 1

    def test_unreadable_forge_with_a_row_is_held_as_unverified_never_ignored(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        host = _Host()
        with (
            TemporaryDirectory() as directory,
            patch.object(host, "list_unshipped_branches", side_effect=RuntimeError("HTTP 500")),
        ):
            results = self._run(Path(directory), host)
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"]["reason"] == "unverified: forge (RuntimeError: HTTP 500)"

    def test_dangling_git_metadata_with_empty_forge_stays_held(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-empty")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "46-ticket"
            checkout.mkdir()
            (checkout / ".git").symlink_to("missing-gitdir")
            results = self._run(root, _Host())
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"]["reason"].startswith("unverified: git (")

    def test_pass_settles_the_ten_least_recently_checked_tickets(self) -> None:
        now = timezone.now()
        tickets = [self._ticket(7000 + index) for index in range(11)]
        for age, ticket in enumerate(tickets):
            stamp = (now - timedelta(hours=age + 1)).isoformat()
            ticket.merge_extra(set_keys={"shipping_hold": {**ticket.extra["shipping_hold"], "checked_at": stamp}})
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host([f"{7000 + index}-work" for index in range(11)]), now=now)
        assert len(results) == 10
        newest_checked = tickets[0]
        newest_checked.refresh_from_db()
        assert newest_checked.extra["shipping_hold"]["reason"] == "no worktree row"
        assert all(
            Ticket.objects.get(pk=t.pk).extra["shipping_hold"]["checked_at"] == now.isoformat() for t in tickets[1:]
        )

    def test_unmerged_forge_branch_keeps_hold(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            results = self._run(Path(directory), _Host(["46-work"]))
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.extra["shipping_hold"]["reason"] == "branch 46-work"

    def test_recorded_checkout_commits_release_once(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "checkout"
            path.mkdir()
            _git(path, "init", "-b", "main")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "base",
            )
            _git(path, "checkout", "-b", "46-work")
            _git(
                path,
                "-c",
                "user.email=test@example.com",
                "-c",
                "user.name=Test",
                "commit",
                "--allow-empty",
                "-m",
                "work",
            )
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="souliane/teatree",
                branch="46-work",
                extra={"worktree_path": str(path)},
            )
            assert self._run(Path(directory), _Host())[0].action == "release"
            assert self._run(Path(directory), _Host()) == []
        ticket.refresh_from_db()
        assert "shipping_hold" not in ticket.extra
        assert Task.objects.filter(ticket=ticket, phase="shipping").count() == 1

    def test_recheck_window_and_dry_run_do_not_write(self) -> None:
        ticket = self._ticket()
        host = _Host(["46-work"])
        now = timezone.now()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            assert self._run(root, host, now=now, dry_run=True)[0].action == "hold"
            ticket.refresh_from_db()
            assert ticket.extra["shipping_hold"]["checked_at"] == ""
            self._run(root, host, now=now)
            assert self._run(root, host, now=now + timedelta(minutes=14)) == []
            assert host.calls == 4
            self._run(root, host, now=now + timedelta(minutes=16))
            assert host.calls == 6

    def test_scheduling_failure_rolls_back_hold_removal(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        with (
            patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.COMMITS),
            patch.object(Ticket, "schedule_shipping", side_effect=RuntimeError("scheduler unavailable")),
            pytest.raises(RuntimeError, match="scheduler unavailable"),
        ):
            settle_held_tickets()
        ticket.refresh_from_db()
        assert ticket.extra["shipping_hold"]["reason"] == (
            "unverified: settlement failed (RuntimeError: scheduler unavailable)"
        )
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_claim_refusal_writes_nothing(self) -> None:
        ticket = self._ticket()
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="46-work")
        with (
            patch("teatree.loop.shipping_hold_settle.shippable_work_of", return_value=ShippableWork.COMMITS),
            patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value="quiescing"),
        ):
            assert settle_held_tickets() == []
        ticket.refresh_from_db()
        assert ticket.extra["shipping_hold"]["checked_at"] == ""
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_moved_ticket_is_not_settled_from_stale_forge_evidence(self) -> None:
        ticket = self._ticket()
        host = _Host()

        def move_ticket(*, repo: str, prefix: str) -> list[str]:
            Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)
            return []

        with TemporaryDirectory() as directory, patch.object(host, "list_unshipped_branches", side_effect=move_ticket):
            assert self._run(Path(directory), host) == []
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert "shipping_hold" in ticket.extra

    def test_a_recorded_checkout_holding_only_staged_work_queues_a_coding_round(self) -> None:
        ticket = self._ticket()
        record_test_plan(ticket)
        with TemporaryDirectory() as directory:
            path = _staged_only_checkout(
                Path(directory) / "checkout", "46-work", "https://github.com/souliane/teatree.git"
            )
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="souliane/teatree",
                branch="46-work",
                extra={"worktree_path": str(path)},
            )
            (Path(directory) / "workspaces").mkdir()
            results = self._run(Path(directory) / "workspaces", _Host())
        ticket.refresh_from_db()
        assert results[0].action == "code"
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert "shipping_hold" not in ticket.extra
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()
        [coding] = Task.objects.filter(ticket=ticket, phase="coding")
        assert "not committed" in coding.execution_reason
        assert "written code ends merged" in coding.execution_reason
        assert "If all of it was wrong to write, change nothing" in coding.execution_reason
        assert "remove them" not in coding.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_an_admin_ship_choice_still_sends_an_uncommitted_only_ticket_to_a_coding_round(self) -> None:
        ticket = self._ticket()
        record_test_plan(ticket)
        with TemporaryDirectory() as directory:
            path = _staged_only_checkout(
                Path(directory) / "checkout", "46-work", "https://github.com/souliane/teatree.git"
            )
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="souliane/teatree",
                branch="46-work",
                extra={"worktree_path": str(path)},
            )
            (Path(directory) / "workspaces").mkdir()
            with patch("teatree.loop.shipping_hold_settle.admin_chose_to_ship", return_value=True):
                results = self._run(Path(directory) / "workspaces", _Host())
        assert results[0].action == "code"
        assert Task.objects.filter(ticket=ticket, phase="coding").exists()
        assert not Task.objects.filter(ticket=ticket, phase="shipping").exists()

    def test_a_staged_only_ticket_with_no_plan_goes_back_to_planning(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            path = _staged_only_checkout(
                Path(directory) / "checkout", "46-work", "https://github.com/souliane/teatree.git"
            )
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="souliane/teatree",
                branch="46-work",
                extra={"worktree_path": str(path)},
            )
            (Path(directory) / "workspaces").mkdir()
            results = self._run(Path(directory) / "workspaces", _Host())
        ticket.refresh_from_db()
        assert results[0].action == "code"
        assert ticket.state == Ticket.State.WORK_STARTED
        assert [task.phase for task in Task.objects.filter(ticket=ticket)] == ["planning"]

    def test_a_rowless_ticket_beside_a_staged_checkout_of_its_project_stays_held(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            _staged_only_checkout(root / "46-work" / "teatree", "46-work", "https://github.com/souliane/teatree.git")
            results = self._run(root, _Host())
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_rowless_ticket_beside_a_staged_checkout_of_another_project_stays_held(self) -> None:
        ticket = self._ticket()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = _staged_only_checkout(
                root / "46-fix" / "other-repo", "46-fix", "https://github.com/souliane/other-repo.git"
            )
            results = self._run(root, _Host())
        ticket.refresh_from_db()
        assert results[0].action == "hold"
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert str(path) in ticket.extra["shipping_hold"]["reason"]
