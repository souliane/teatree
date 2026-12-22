"""A coding round on a ticket with no checkout row registers the checkout it cut by hand."""

import os
import tempfile
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.intake.resolve import WorktreeNotFoundError, resolve_worktree
from teatree.core.management.commands._e2e_discovery import linked_env_cache, resolve_linked_worktree
from teatree.core.management.commands._e2e_runners import _project_worktree_path
from teatree.core.management.commands._pr_worktree import _adopt_invoking_worktree, resolve_ship_target
from teatree.core.modelkit.advisory_lock import try_advisory_transaction_lock
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from teatree.core.models.checkout_exit import checkout_exit_scope
from teatree.core.models.errors import DirtyWorktreeError
from teatree.core.models.ticket_worktree_checks import dispatch_worktree, worktree_holding
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError, acquire
from teatree.core.provision.worktree_adopt import WorktreeAdoptError, adopt_worktree_for_ticket
from teatree.core.runners.provision_disposal import ProvisioningSlot
from teatree.core.worktree.checkout_attest import checkout_rows
from teatree.core.worktree.checkout_scope import checkout_scope_refusal
from teatree.core.worktree.reconcile import Drift, _collect_stale_worktree_dirs
from teatree.core.worktree.ticket_workspace import TicketWorkspaceDivergenceError
from teatree.core.worktree.worktree_location import resolve_worktree_path
from teatree.utils.git_sync import RemoteReadError
from tests._git_repo import make_git_repo, run_git
from tests._mount_table import patched_mount_table
from tests._ssh_forge import ssh_forge_config
from tests._write_window_io import in_window_io
from tests.factories import planned_ticket
from tests.teatree_core._self_review_helpers import completed_self_review

_CODED = {"summary": "fixed", "files_modified": [{"path": "a.py", "action": "modified"}]}


def _overlay_of(checkout: Path) -> str | None:
    """The overlay registry of this test: the translations repo is the ticket's overlay's, teatree another one's."""
    origin = run_git(checkout, "remote", "get-url", "origin")
    return {"example-translations": "test", "example-client": "test", "teatree": "t3-teatree"}.get(
        origin.rsplit("/", 1)[-1].removesuffix(".git")
    )


class TestACodingRoundThatCutItsCheckoutByHand(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"))
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / "t3-teatree"
        self.root.mkdir()
        self.workspace = workspace
        self.forge = workspace / "forge"
        self.forge.mkdir()
        self.clone = self._clone("example-translations", "gitlab.com:example-group/example-translations")
        self.ticket = planned_ticket(
            overlay="test",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.PLAN_RECORDED,
            issue_url="https://gitlab.com/example-group/example-translations/-/issues/46",
        )
        self.enterContext(patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=self.root))
        self.resolve_overlay = self.enterContext(
            patch("teatree.core.provision.worktree_adopt._overlay_name_for_cwd", side_effect=_overlay_of)
        )

    def _clone(self, name: str, address: str) -> Path:
        make_git_repo(self.forge / f"{address.split(':', 1)[1]}.git", bare=True)
        clone = make_git_repo(self.workspace / name)
        run_git(clone, "remote", "add", "origin", f"git@{address}.git")
        for key, value in ssh_forge_config(self.forge).items():
            run_git(clone, "config", key, value)
        return clone

    def _claimed_coding_task(self) -> Task:
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
        task.claim(claimed_by="coder")
        return task

    def _complete_coding(self) -> None:
        self._claimed_coding_task().complete()

    def test_the_checkout_named_for_the_issue_is_registered_on_the_ticket(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-fix-cost-labels", str(checkout))

        self._complete_coding()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        (row,) = Worktree.objects.filter(ticket=self.ticket)
        assert (row.repo_path, row.branch) == ("example-translations", "46-fix-cost-labels")
        assert Path(row.worktree_path) == checkout.resolve()

    def test_registering_the_checkout_and_the_attempt_is_one_completion(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        task = self._claimed_coding_task()

        attempt = task.complete_with_attempt(result={"summary": "done"})

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert task.attempts.get() == attempt
        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()

    def _assert_adopted_with_no_io_in_the_write_window(self, complete: Callable[[Task], object]) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        task = self._claimed_coding_task()

        with in_window_io() as attempted:
            complete(task)

        assert attempted == []
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()

    def test_a_plain_completion_reads_the_hand_cut_checkout_before_its_write_window(self) -> None:
        self._assert_adopted_with_no_io_in_the_write_window(Task.complete)

    def test_a_completion_with_its_attempt_reads_the_hand_cut_checkout_before_its_write_window(self) -> None:
        self._assert_adopted_with_no_io_in_the_write_window(lambda task: task.complete_with_attempt(result=_CODED))

    def test_a_recorded_envelope_reads_the_hand_cut_checkout_before_its_write_window(self) -> None:
        self._assert_adopted_with_no_io_in_the_write_window(
            lambda task: record_result_envelope(task, dict(_CODED), phase="coding")
        )

    def test_an_operator_completion_reads_the_hand_cut_checkout_before_its_write_window(self) -> None:
        self._assert_adopted_with_no_io_in_the_write_window(Task.complete_surfacing_advance_failure)

    def test_a_replayed_completion_reads_the_hand_cut_checkout_before_its_write_window(self) -> None:
        def complete_then_replay(task: Task) -> None:
            Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
            assert Task.objects.replay_orphaned_transitions() == 1

        self._assert_adopted_with_no_io_in_the_write_window(complete_then_replay)

    def test_read_ahead_cannot_claim_a_checkout_or_override_a_new_owner(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        with self.ticket.read_git_before_completing("coding", strict=True):
            self.resolve_overlay.assert_called_once_with(checkout.resolve())
            assert not self.ticket.worktrees.exists()
            other = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                ticket=other, repo_path="example-translations", branch="46-new", extra={"worktree_path": str(checkout)}
            )
            with pytest.raises(WorktreeProbeUnverifiableError, match="ownership changed"):
                self._complete_coding()

        assert not self.ticket.worktrees.exists()
        assert other.worktrees.count() == 1
        assert self.resolve_overlay.call_count == 2

    def test_an_owner_recorded_through_an_alias_after_read_ahead_still_owns_the_checkout(self) -> None:
        self._assert_owner_through_alias(legacy=False)

    def test_an_owner_recorded_in_an_absolute_repo_path_also_prevents_adoption(self) -> None:
        self._assert_owner_through_alias(legacy=True)

    def _assert_owner_through_alias(self, *, legacy: bool) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        alias = self.workspace / "other-name"
        alias.symlink_to(checkout, target_is_directory=True)

        with self.ticket.read_git_before_completing("coding", strict=True):
            other = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                ticket=other,
                repo_path=str(alias) if legacy else "example-translations",
                branch="46-new",
                extra={} if legacy else {"worktree_path": str(alias)},
            )
            with pytest.raises(WorktreeProbeUnverifiableError, match="ownership changed"):
                self._complete_coding()

        assert not self.ticket.worktrees.exists()
        assert other.worktrees.count() == 1

    def _legacy_checkout(self) -> tuple[Path, Worktree]:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        alias = self.workspace / "other-name"
        alias.symlink_to(checkout, target_is_directory=True)
        return checkout, Worktree.objects.create(ticket=self.ticket, repo_path=str(alias), branch="46-new", extra={})

    def test_workspace_doctor_never_offers_to_remove_a_registered_legacy_checkout(self) -> None:
        checkout, row = self._legacy_checkout()
        drift = Drift(ticket_pk=self.ticket.pk)
        _collect_stale_worktree_dirs(drift, [row], self.ticket, self.workspace)
        assert not drift.stale_worktree_dirs
        assert checkout.is_dir()

    def test_a_ticket_hint_cannot_move_a_synthetic_row_to_a_split_workspace(self) -> None:
        checkout, row = self._legacy_checkout()
        synthetic = Ticket.objects.create(issue_url=f"auto:{row.branch}", overlay="test")
        Worktree.objects.filter(pk=row.pk).update(ticket=synthetic)
        sibling = self.workspace / "other" / "example-client"
        sibling.mkdir(parents=True)
        Worktree.objects.create(
            ticket=self.ticket, repo_path="example-client", branch="46-other", extra={"worktree_path": str(sibling)}
        )
        with pytest.raises(TicketWorkspaceDivergenceError):
            resolve_worktree(str(checkout), ticket_hint=self.ticket)
        row.refresh_from_db()
        assert row.ticket == synthetic

    def test_discard_preserves_the_resolvers_publication_into_the_same_slot(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        slot = ProvisioningSlot.take(self.ticket, "example-translations", "46-new", checkout, None)
        published = resolve_worktree(str(checkout), ticket_hint=self.ticket)
        assert published.pk == slot.row.pk
        slot.discard()
        assert self.ticket.worktrees.get().worktree_path == str(checkout)

    def test_a_nested_legacy_alias_limits_exit_to_the_owning_ticket(self) -> None:
        checkout, _ = self._legacy_checkout()
        nested = checkout / "nested"
        run_git(self.clone, "worktree", "add", "-b", "47-new", str(nested))
        alias = self.workspace / "external"
        alias.symlink_to(nested, target_is_directory=True)
        other = Ticket.objects.create()
        Worktree.objects.create(ticket=other, repo_path=str(alias), branch="47-new")
        assert f"ticket {other.pk}" in checkout_scope_refusal(checkout, ticket_id=self.ticket.pk)

    def test_a_registered_checkout_changing_origin_at_exit_cannot_complete(self) -> None:
        checkout, _ = self._legacy_checkout()

        def move_origin(*_args: object) -> None:
            run_git(checkout, "remote", "set-url", "origin", "git@github.com:example/other.git")

        with checkout_exit_scope(move_origin), pytest.raises(WorktreeProbeUnverifiableError):
            self._complete_coding()

    def test_a_tracked_edit_during_claim_preserves_literal_filename_bytes(self) -> None:
        self._assert_changed_during_claim(staged=False, filename="file\rname.py")

    def test_a_legacy_alias_is_the_recorded_checkout_for_cleanup(self) -> None:
        checkout, row = self._legacy_checkout()
        assert Path(resolve_worktree_path(self.workspace, row)).resolve() == checkout.resolve()

    def test_a_legacy_holder_is_visible_to_a_second_ticket_at_the_real_path(self) -> None:
        checkout, row = self._legacy_checkout()
        acquire(row, holder="operator:other")
        other = Worktree.objects.create(
            ticket=Ticket.objects.create(),
            repo_path="example-translations",
            branch=row.branch,
            extra={"worktree_path": str(checkout)},
        )
        assert {candidate.pk for candidate in checkout_rows(str(checkout))} == {other.pk, row.pk}
        with pytest.raises(WorktreeOccupiedError):
            acquire(other, holder="operator:second")

    def test_a_legacy_holder_excludes_a_verified_mount_alias(self) -> None:
        checkout, row = self._legacy_checkout()
        alias = self.root / "mounted"
        alias.mkdir()
        other = Worktree.objects.create(
            ticket=Ticket.objects.create(),
            repo_path="example-translations",
            branch=row.branch,
            extra={"worktree_path": str(alias)},
        )
        with patched_mount_table(("259:2", "/ws", str(checkout.resolve())), ("259:2", "/ws", str(alias.resolve()))):
            acquire(row, holder="operator:first")
            with pytest.raises(WorktreeOccupiedError):
                acquire(other, holder="operator:second")

    def test_an_unreadable_remote_cannot_conceal_a_dirty_named_checkout(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        (checkout / "edit").write_text("pending")
        run_git(checkout, "add", "edit")
        with patch("teatree.core.provision.worktree_adopt.remote_heads", side_effect=RemoteReadError("offline")):
            self._assert_unsettled_checkout()

    def test_the_project_suite_uses_the_resolved_legacy_checkout(self) -> None:
        checkout, row = self._legacy_checkout()
        with patch("teatree.core.management.commands._e2e_runners.resolve_worktree", return_value=row):
            assert Path(_project_worktree_path()).resolve() == checkout.resolve()

    def test_the_linked_suite_includes_a_legacy_backend_and_reads_its_cache(self) -> None:
        checkout, row = self._legacy_checkout()
        Worktree.objects.create(
            ticket=self.ticket,
            repo_path="frontend",
            branch="46-frontend",
            extra={"worktree_path": str(self.root / "web")},
        )
        with patch(
            "teatree.core.management.commands._e2e_discovery._runs_backend_stack", side_effect=lambda wt: wt == row
        ):
            assert resolve_linked_worktree(self.ticket) == row
        cache = checkout / "env"
        cache.write_text("SERVICE_PORT=7000\n")
        with patch("teatree.core.management.commands._e2e_discovery._find_env_cache", return_value=cache):
            assert linked_env_cache(row) == {"SERVICE_PORT": "7000"}

    def test_a_task_claim_holds_legacy_siblings_too(self) -> None:
        _, row = self._legacy_checkout()
        sibling = self.root / "other"
        sibling.mkdir()
        primary = Worktree.objects.create(
            ticket=self.ticket, repo_path="other", branch="46-other", extra={"worktree_path": str(sibling)}
        )
        acquire(primary, holder="task:123")
        row.refresh_from_db()
        assert row.occupied_by == "task:123"

    def test_a_legacy_main_clone_does_not_hide_a_nested_linked_checkout(self) -> None:
        Worktree.objects.create(ticket=Ticket.objects.create(), repo_path=str(self.clone), branch="main")
        nested = self.clone / ".worktrees" / "nested"
        run_git(self.clone, "worktree", "add", "-b", "46-nested", str(nested))

        row = resolve_worktree(str(nested), ticket_hint=self.ticket)
        assert row.ticket == self.ticket
        assert row.worktree_path == str(nested)

    def test_an_unnumbered_sibling_joins_the_owner_of_a_legacy_linked_checkout(self) -> None:
        self._legacy_checkout()
        clone = self._clone("example-client", "gitlab.com:example-group/example-client")
        sibling = self.root / "example-client"
        run_git(clone, "worktree", "add", "-b", "feature", str(sibling))

        assert resolve_worktree(str(sibling)).ticket == self.ticket

    def test_a_legacy_checkout_carries_its_worktree_path_to_every_dispatch_consumer(self) -> None:
        checkout, registered = self._legacy_checkout()
        head = run_git(checkout, "rev-parse", "HEAD")
        for row in (dispatch_worktree(self.ticket), worktree_holding(self.ticket, head)):
            assert row == registered
            assert Path(row.worktree_path).resolve() == checkout.resolve()

    def test_resolving_a_legacy_checkout_does_not_create_a_second_registration(self) -> None:
        checkout, registered = self._legacy_checkout()
        assert resolve_worktree(str(checkout), ticket_hint=self.ticket) == registered
        assert self.ticket.worktrees.get() == registered

    def test_adopting_the_invoking_checkout_returns_its_legacy_registration(self) -> None:
        checkout, registered = self._legacy_checkout()
        with patch(
            "teatree.core.management.commands._pr_worktree.declared_invocation_cwd_with_problem",
            return_value=(checkout, ""),
        ):
            assert _adopt_invoking_worktree(self.ticket) == registered
        assert self.ticket.worktrees.get() == registered

    def test_a_renamed_legacy_checkout_wins_over_a_siblings_stored_branch_when_shipping(self) -> None:
        checkout, registered = self._legacy_checkout()
        run_git(checkout, "branch", "-m", "46-renamed")
        sibling = self._clone("example-client", "gitlab.com:example-group/example-client")
        run_git(sibling, "switch", "-c", "46-renamed")
        Worktree.objects.create(
            ticket=self.ticket, repo_path="example-client", branch="46-renamed", extra={"worktree_path": str(sibling)}
        )

        with patch("teatree.core.management.commands._pr_worktree.invocation_cwd", return_value=checkout):
            assert resolve_ship_target(self.ticket, registered, adopted=True) == registered
        registered.refresh_from_db()
        assert registered.branch == "46-renamed"

    def test_two_repos_ahead_do_not_redirect_a_normal_ship_from_a_legacy_checkout(self) -> None:
        checkout, registered = self._legacy_checkout()
        clone = self._clone("example-client", "gitlab.com:example-group/example-client")
        sibling = self.root / "example-client-wt-46"
        run_git(clone, "worktree", "add", "-b", "46-client", str(sibling))
        for path in (checkout, sibling):
            run_git(path, "commit", "--allow-empty", "-m", "change")
        Worktree.objects.create(
            ticket=self.ticket, repo_path="example-client", branch="46-client", extra={"worktree_path": str(sibling)}
        )
        with patch("teatree.core.management.commands._pr_worktree.invocation_cwd", return_value=checkout):
            assert resolve_ship_target(self.ticket, registered, adopted=False) == registered

    def test_a_legacy_checkout_keeps_its_physical_workspace_when_a_sibling_joins(self) -> None:
        _checkout, registered = self._legacy_checkout()
        clone = self._clone("example-client", "gitlab.com:example-group/example-client")
        outside = self.workspace / "other" / "example-client"
        run_git(clone, "worktree", "add", "-b", "46-elsewhere", str(outside))
        with pytest.raises(WorktreeAdoptError):
            adopt_worktree_for_ticket(self.ticket, cwd=str(outside))
        assert self.ticket.worktrees.get() == registered

        inside = self.root / "example-client"
        run_git(clone, "worktree", "add", "-b", "46-inside", str(inside))
        assert adopt_worktree_for_ticket(self.ticket, cwd=str(inside)).ticket == self.ticket

    def test_a_main_clone_does_not_select_an_ambiguous_ship_by_its_legacy_path(self) -> None:
        row = Worktree.objects.create(ticket=self.ticket, repo_path=str(self.clone), branch="46-new")
        Worktree.objects.create(ticket=self.ticket, repo_path="example-client", branch="46-new")
        with patch("teatree.core.management.commands._pr_worktree.invocation_cwd", return_value=self.clone):
            refusal = resolve_ship_target(self.ticket, row, adopted=False)
        assert isinstance(refusal, dict)
        assert "spans 2 repos" in refusal["error"]

    def test_a_legacy_row_cannot_make_a_main_clone_an_invoking_worktree(self) -> None:
        Worktree.objects.create(ticket=self.ticket, repo_path=str(self.clone), branch="46-new", extra={})
        with pytest.raises(WorktreeNotFoundError, match="main clone"):
            resolve_worktree(str(self.clone), read_only=True)
        with patch(
            "teatree.core.management.commands._pr_worktree.declared_invocation_cwd_with_problem",
            return_value=(self.clone, ""),
        ):
            refused = _adopt_invoking_worktree(self.ticket)
        assert isinstance(refused, dict)
        assert "main clone" in refused["error"]

    def test_staged_changes_at_exit_stop_registration_and_coding_together(self) -> None:
        self._assert_staging_is_detected(outer=False)

    def test_exit_invalidates_contents_an_outer_caller_already_read(self) -> None:
        self._assert_staging_is_detected(outer=True)

    def _assert_staging_is_detected(self, *, outer: bool) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        def stage(*_args: object) -> None:
            (checkout / "new.py").write_text("value = 1\n")
            run_git(checkout, "add", "new.py")

        ahead = self.ticket.read_git_before_completing("coding", strict=True) if outer else nullcontext()
        with ahead, checkout_exit_scope(stage), pytest.raises(DirtyWorktreeError):
            self._complete_coding()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PLAN_RECORDED
        assert not self.ticket.worktrees.exists()

    def test_a_replayed_coding_completion_registers_the_checkout_before_advancing(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        Task.objects.create(ticket=self.ticket, session=session, phase="coding", status=Task.Status.COMPLETED)

        assert Task.objects.replay_orphaned_transitions() == 1

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()

    def test_a_held_checkout_reads_the_fix_round_reflog_before_registering(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-held", str(checkout))
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.TESTED)
        self.ticket.refresh_from_db()
        held = completed_self_review(self.ticket, "hold", reviewed_sha=run_git(checkout, "rev-parse", "HEAD"))
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        task = Task.objects.create(ticket=self.ticket, session=session, phase="coding", parent_task=held)
        task.claim(claimed_by="coder")

        task.complete()

        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()
        assert DeferredQuestion.objects.filter(parked_task=task).exists()

    def test_the_repository_list_current_at_completion_includes_a_new_sibling(self) -> None:
        frontend = self._clone("example-client", "gitlab.com:example-group/example-client")
        checkout = self.root / "example-client-wt-46"
        run_git(frontend, "worktree", "add", "-b", "46-new", str(checkout))
        task = self._claimed_coding_task()
        assert "example-client" not in task.ticket.repos
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-translations", "example-client"])

        task.complete()

        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()

    def test_an_unreadable_index_keeps_the_coding_attempt(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        admin = Path(run_git(checkout, "rev-parse", "--absolute-git-dir"))
        (admin / "index").write_bytes(b"corrupt")
        self._assert_unsettled_checkout()

    def test_an_unreadable_tracked_path_keeps_the_coding_attempt(self) -> None:
        (self.clone / "lib").mkdir()
        (self.clone / "lib" / "existing.py").write_text("value = 1\n")
        run_git(self.clone, "add", "lib")
        run_git(self.clone, "commit", "-m", "track a source file")
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        (checkout / "lib").rename(checkout / "old")
        (checkout / "lib").write_text("replacement")
        self._assert_unsettled_checkout()

    def _assert_unsettled_checkout(self) -> None:
        task = self._claimed_coding_task()
        attempt = task.complete_with_attempt(result={"summary": "work retained"})
        task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert self.ticket.state == Ticket.State.PLAN_RECORDED
        assert "checkout" in attempt.error
        assert attempt.result == {"summary": "work retained"}
        assert task.attempts.get() == attempt
        assert not self.ticket.worktrees.exists()

    def test_a_registered_checkout_switching_branches_during_exit_cannot_complete(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        Worktree.objects.create(
            ticket=self.ticket,
            repo_path="example-translations",
            branch="46-new",
            extra={"worktree_path": str(checkout)},
        )

        def switch(*_args: object) -> None:
            run_git(checkout, "switch", "-c", "47-other")

        with checkout_exit_scope(switch), pytest.raises(WorktreeProbeUnverifiableError):
            self._complete_coding()

    def _assert_changed_during_claim(
        self,
        *,
        staged: bool,
        linked: bool = True,
        filename: str = "existing.py",
        index_override: bool = False,
        submodule: bool = False,
    ) -> None:
        if submodule:
            inner = make_git_repo(self.workspace / "nested")
            (inner / filename).write_text("value = 0\n")
            run_git(inner, "add", filename)
            run_git(inner, "commit", "-m", "track nested file")
            run_git(self.clone, "-c", "protocol.file.allow=always", "submodule", "add", str(inner), "nested")
            run_git(self.clone, "commit", "-m", "register module")
        (self.clone / filename).write_text("value = 1\n")
        run_git(self.clone, "add", filename)
        run_git(self.clone, "commit", "-m", "track a source file")
        if linked:
            checkout = self.root / "example-translations-wt-46"
            run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        else:
            checkout = self.clone
            run_git(checkout, "switch", "-c", "46-new")
        Worktree.objects.create(
            ticket=self.ticket,
            repo_path="example-translations",
            branch="46-new",
            extra={"worktree_path": str(checkout)},
        )
        file = checkout / filename
        index = Path(run_git(checkout, "rev-parse", "--absolute-git-dir")) / "index"
        file.write_text("value = 2\n")
        run_git(checkout, "add", filename)
        replacement = index.read_bytes()
        run_git(checkout, "reset", "--hard", "HEAD")
        if submodule:
            file = checkout / "nested" / filename
        task = self._claimed_coding_task()
        advance = task._advance_ticket

        def concurrent_edit() -> None:
            if staged:
                index.write_bytes(replacement)
            else:
                file.write_text("value = 2\n")
            advance()

        with (
            patch.dict(os.environ, GIT_INDEX_FILE=str(self.workspace / "other-index"))
            if index_override
            else nullcontext(),
            patch.object(task, "_advance_ticket", side_effect=concurrent_edit),
            pytest.raises(WorktreeProbeUnverifiableError),
        ):
            task.complete()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PLAN_RECORDED

    def test_a_tracked_edit_during_claim_ignores_an_inherited_index(self) -> None:
        self._assert_changed_during_claim(staged=False, index_override=True)

    def test_a_tracked_edit_during_claim_in_a_populated_submodule_stops_advance(self) -> None:
        self._assert_changed_during_claim(staged=False, linked=False, submodule=True)

    def test_a_tracked_edit_during_claim_stops_a_registered_feature_clone(self) -> None:
        self._assert_changed_during_claim(staged=False, linked=False)

    def test_a_staged_edit_during_claim_stops_a_registered_feature_clone(self) -> None:
        self._assert_changed_during_claim(staged=True, linked=False)

    def _assert_late_candidate_stops_advance(self, *, rename: bool) -> None:
        named = self.root / "example-translations-wt-46"
        before = self.root / "unrelated" if rename else named
        run_git(self.clone, "worktree", "add", "-b", "46-new" if rename else "47-other", str(before))
        if not rename:
            run_git(before, "branch", "46-new")
        (before / "new.py").write_text("value = 1\n")
        run_git(before, "add", "new.py")
        head = Path(run_git(before, "rev-parse", "--absolute-git-dir")) / "HEAD"
        task = self._claimed_coding_task()
        advance = task._advance_ticket

        def arrive() -> None:
            if rename:
                before.rename(named)
            else:
                head.write_text("ref: refs/heads/46-new\n")
            advance()

        with patch.object(task, "_advance_ticket", side_effect=arrive), pytest.raises(WorktreeProbeUnverifiableError):
            task.complete()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PLAN_RECORDED

    def test_a_dirty_candidate_renamed_during_claim_cannot_go_unseen(self) -> None:
        self._assert_late_candidate_stops_advance(rename=True)

    def test_a_dirty_candidate_switched_during_claim_cannot_go_unseen(self) -> None:
        self._assert_late_candidate_stops_advance(rename=False)

    def test_a_staged_change_to_a_registered_checkout_during_claim_stops_advance(self) -> None:
        self._assert_changed_during_claim(staged=True)

    def test_a_tracked_edit_to_a_registered_checkout_during_claim_stops_advance(self) -> None:
        self._assert_changed_during_claim(staged=False)

    def test_a_registered_checkout_survives_a_repo_list_updated_before_completion(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        registered = Worktree.objects.create(
            ticket=self.ticket,
            repo_path="example-translations",
            branch="46-new",
            extra={"worktree_path": str(checkout)},
        )
        task = self._claimed_coding_task()
        assert "example-client" not in task.ticket.repos
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-translations", "example-client"])

        task.complete()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED
        assert self.ticket.worktrees.get() == registered

    def test_a_branch_switched_at_exit_is_not_adopted_from_the_old_snapshot(self) -> None:
        self._assert_checkout_changed_at_exit("46-new", "47-other")

    def test_a_checkout_switched_to_the_ticket_with_staged_changes_at_exit_blocks_completion(self) -> None:
        self._assert_checkout_changed_at_exit("47-other", "46-new")

    def test_a_checkout_created_at_exit_with_staged_changes_blocks_completion(self) -> None:
        self._assert_checkout_changed_at_exit("", "46-new")

    def _assert_checkout_changed_at_exit(self, before: str, after: str) -> None:
        checkout = self.root / "example-translations-wt-46"
        if before:
            run_git(self.clone, "worktree", "add", "-b", before, str(checkout))
        task = self._claimed_coding_task()

        def switch_branch(*_args: object) -> None:
            if before:
                run_git(checkout, "switch", "-c", after)
            else:
                run_git(self.clone, "worktree", "add", "-b", after, str(checkout))
            if after == "46-new":
                (checkout / "new.py").write_text("value = 1\n")
                run_git(checkout, "add", "new.py")

        with checkout_exit_scope(switch_branch):
            attempt = task.complete_with_attempt(result={"summary": "done"})

        task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert self.ticket.state == Ticket.State.PLAN_RECORDED
        assert "checkout" in attempt.error
        assert attempt.result == {"summary": "done"}
        assert not self.ticket.worktrees.exists()

    def test_a_change_of_overlay_after_the_preflight_stops_registration(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        with self.ticket.read_git_before_completing("coding", strict=True):
            run_git(checkout, "remote", "set-url", "origin", "git@github.com:souliane/teatree.git")
            with pytest.raises(WorktreeProbeUnverifiableError, match="checkout"):
                self._complete_coding()

        assert not self.ticket.worktrees.exists()

    def test_unstaged_changes_during_the_registration_wait_block_completion(self) -> None:
        (self.clone / "existing.py").write_text("value = 1\n")
        run_git(self.clone, "add", "existing.py")
        run_git(self.clone, "commit", "-m", "track a source file")
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        def acquire(name: str) -> bool:
            (checkout / "existing.py").write_text("value = 2\n")
            return try_advisory_transaction_lock(name)

        with (
            patch("teatree.core.worktree.path_lookup.try_advisory_transaction_lock", side_effect=acquire),
            pytest.raises(WorktreeProbeUnverifiableError, match="checkout"),
        ):
            self._complete_coding()
        assert not self.ticket.worktrees.exists()

    def test_registration_rechecks_the_head_after_waiting_for_the_registry(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        head = Path(run_git(checkout, "rev-parse", "--absolute-git-dir")) / "HEAD"

        def acquire(name: str) -> bool:
            head.write_text("ref: refs/heads/47-other\n")
            return try_advisory_transaction_lock(name)

        with (
            patch("teatree.core.worktree.path_lookup.try_advisory_transaction_lock", side_effect=acquire),
            pytest.raises(WorktreeProbeUnverifiableError, match="checkout"),
        ):
            self._complete_coding()
        assert not self.ticket.worktrees.exists()

    def test_staged_changes_after_the_preflight_stop_registration(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        with self.ticket.read_git_before_completing("coding", strict=True):
            (checkout / "new.py").write_text("value = 1\n")
            run_git(checkout, "add", "new.py")
            with pytest.raises(WorktreeProbeUnverifiableError, match="checkout"):
                self._complete_coding()

        assert not self.ticket.worktrees.exists()

    def test_unstaged_edits_after_an_outer_preflight_block_completion(self) -> None:
        (self.clone / "existing.py").write_text("value = 1\n")
        run_git(self.clone, "add", "existing.py")
        run_git(self.clone, "commit", "-m", "track a source file")
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        with self.ticket.read_git_before_completing("coding", strict=True):
            (checkout / "existing.py").write_text("value = 2\n")
            with pytest.raises(DirtyWorktreeError):
                self._complete_coding()

        assert not self.ticket.worktrees.exists()

    def test_an_outer_preflight_without_candidates_cannot_hide_a_new_checkout(self) -> None:
        self._assert_new_candidate_after_preflight(existing=False)

    def test_an_outer_preflight_on_another_branch_cannot_hide_a_new_candidate(self) -> None:
        self._assert_new_candidate_after_preflight(existing=True)

    def _assert_new_candidate_after_preflight(self, *, existing: bool) -> None:
        checkout = self.root / "example-translations-wt-46"
        if existing:
            run_git(self.clone, "worktree", "add", "-b", "47-other", str(checkout))
        with self.ticket.read_git_before_completing("coding", strict=True):
            if existing:
                run_git(checkout, "switch", "-c", "46-new")
            else:
                run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
            (checkout / "new.py").write_text("value = 1\n")
            run_git(checkout, "add", "new.py")
            with pytest.raises(WorktreeProbeUnverifiableError, match="checkout"):
                self._complete_coding()
        assert not self.ticket.worktrees.exists()

    def test_a_change_of_overlay_at_exit_cannot_register_a_foreign_checkout(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))

        def change_origin(*_args: object) -> None:
            run_git(checkout, "remote", "set-url", "origin", "git@github.com:souliane/teatree.git")

        with checkout_exit_scope(change_origin), pytest.raises(WorktreeProbeUnverifiableError, match="checkout"):
            self._complete_coding()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PLAN_RECORDED
        assert not self.ticket.worktrees.exists()

    def test_the_first_checkout_wait_cannot_hide_new_staging_in_a_sibling(self) -> None:
        frontend = self._clone("example-client", "gitlab.com:example-group/example-client")
        first = self.root / "work-46" / "example-translations"
        second = first.parent / "example-client"
        run_git(self.clone, "worktree", "add", "-b", "46-back", str(first))
        run_git(frontend, "worktree", "add", "-b", "46-front", str(second))
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-translations", "example-client"])
        self.ticket.refresh_from_db()
        index = Path(run_git(second, "rev-parse", "--absolute-git-dir")) / "index"
        (second / "new.py").write_text("value = 1\n")
        run_git(second, "add", "new.py")
        changed = index.read_bytes()
        run_git(second, "restore", "--staged", "new.py")
        (second / "new.py").unlink()

        def acquire(name: str) -> bool:
            index.write_bytes(changed)
            acquire_lock.side_effect = try_advisory_transaction_lock
            return try_advisory_transaction_lock(name)

        with (
            patch("teatree.core.provision.worktree_adopt.named_checkouts", return_value=[first, second]),
            patch(
                "teatree.core.worktree.path_lookup.try_advisory_transaction_lock", side_effect=acquire
            ) as acquire_lock,
            pytest.raises(WorktreeProbeUnverifiableError, match="checkout"),
        ):
            self._complete_coding()
        assert not self.ticket.worktrees.exists()

    def test_two_eligible_repositories_join_only_the_same_workspace(self) -> None:
        frontend = self._clone("example-client", "gitlab.com:example-group/example-client")
        first = self.root / "work-46" / "example-translations"
        second = self.root / "work-46" / "example-client"
        elsewhere = self.root / "other-46" / "example-translations"
        run_git(self.clone, "worktree", "add", "-b", "46-back", str(first))
        run_git(frontend, "worktree", "add", "-b", "46-front", str(second))
        run_git(self.clone, "worktree", "add", "-b", "46-other", str(elsewhere))
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-translations", "example-client"])
        self.ticket.refresh_from_db()
        with patch("teatree.core.provision.worktree_adopt.named_checkouts", return_value=[first, elsewhere, second]):
            self._complete_coding()

        assert {Path(row.worktree_path) for row in self.ticket.worktrees.all()} == {first.resolve(), second.resolve()}

    def test_an_alias_of_a_named_checkout_is_one_candidate(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        (self.root / "alias-46").symlink_to(checkout, target_is_directory=True)

        self._complete_coding()

        assert Path(self.ticket.worktrees.get().worktree_path) == checkout.resolve()
        self.resolve_overlay.assert_called_once_with(checkout.resolve())

    def test_a_different_checkout_registered_at_exit_stops_the_transition_before_any_git(self) -> None:
        checkout = self.root / "example-translations-wt-46"
        run_git(self.clone, "worktree", "add", "-b", "46-new", str(checkout))
        task = self._claimed_coding_task()

        def register_other(*_args: object) -> None:
            Worktree.objects.create(
                ticket=self.ticket,
                repo_path="example-translations",
                branch="other",
                extra={"worktree_path": str(self.clone)},
            )

        with checkout_exit_scope(register_other):
            attempt = task.complete_with_attempt(result={"summary": "done"})

        task.refresh_from_db()
        self.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert self.ticket.state == Ticket.State.PLAN_RECORDED
        assert "ownership changed" in attempt.error
        assert attempt.result == {"summary": "done"}
        assert task.attempts.get() == attempt
        assert self.ticket.worktrees.get().branch == "other"

    def test_a_checkout_whose_number_another_ticket_shares_is_left_alone(self) -> None:
        Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/example-group/example-product/-/issues/46")
        run_git(self.clone, "worktree", "add", "-b", "46-fix-cost-labels", str(self.root / "example-product-wt-46"))

        self._complete_coding()

        assert not Worktree.objects.filter(ticket=self.ticket).exists()

    def test_a_checkout_of_another_overlays_repo_with_the_same_number_is_left_alone(self) -> None:
        teatree = self._clone("teatree", "github.com:souliane/teatree")
        run_git(teatree, "worktree", "add", "-b", "46-teatree-issue-46", str(self.root / "teatree-wt-46"))

        self._complete_coding()

        assert not Worktree.objects.filter(ticket=self.ticket).exists()

    def test_a_sibling_repos_checkout_is_registered_only_once_the_ticket_records_that_repo(self) -> None:
        frontend = self._clone("example-client", "gitlab.com:example-group/example-client")
        run_git(frontend, "worktree", "add", "-b", "46-e2e-spec", str(self.root / "example-client-wt-46"))

        self._complete_coding()
        assert not Worktree.objects.filter(ticket=self.ticket).exists()

        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-translations", "example-client"])
        self.ticket.refresh_from_db()
        self._complete_coding()
        assert list(Worktree.objects.filter(ticket=self.ticket).values_list("repo_path", flat=True)) == [
            "example-client"
        ]

    def test_a_checkout_on_a_branch_of_another_issue_is_left_alone(self) -> None:
        run_git(self.clone, "worktree", "add", "-b", "1846-other-work", str(self.root / "example-translations-wt-46"))

        self._complete_coding()

        assert not Worktree.objects.filter(ticket=self.ticket).exists()
