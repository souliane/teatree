"""Follow-up-PR worktree adoption seam.

Adoption attaches an existing on-disk worktree to a terminal ticket as a new
``Worktree`` row so ``pr create`` can open PR-B after PR-A merged and its row
was torn down. The guardrails are load-bearing — adoption must never become a
way to re-ship merged work — so the dup-row and path-claimed refusals, and the
reopen edge's terminal scoping, are pinned here.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.cleanup.cleanup_busy_guards import WorktreeBusyError, checkout_removal_lock
from teatree.core.intake.resolve import WorktreePathConflictError, resolve_worktree
from teatree.core.modelkit.advisory_lock import try_advisory_transaction_lock
from teatree.core.models import Ticket, Worktree
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError, acquire
from teatree.core.provision.followup_adopt import reopen_ticket_for_followup
from teatree.core.provision.worktree_adopt import (
    NotAWorktreeError,
    UnreachableGitdirError,
    WorktreeAdoptError,
    _register,
    adopt_worktree_for_ticket,
    read_adoption_git,
)
from teatree.core.runners.provision import WorktreeProvisioner, _RepoPlan
from teatree.core.runners.provision_disposal import ProvisioningSlot
from teatree.core.worktree.path_lookup import registration_keys
from teatree.core.worktree.ticket_workspace import TicketWorkspaceDivergenceError
from teatree.utils.git_replay import read_ahead
from tests._competing_writes import competing_write
from tests._git_repo import make_git_repo, run_git

_BRANCH = "teatree.core.provision.worktree_adopt.git.current_branch"


class TestAdoptWorktreeForTicket(TestCase):
    @pytest.fixture(autouse=True)
    def _inject(self, tmp_path: Path) -> None:
        self._tmp = tmp_path

    def _make_worktree(self, name: str = "backend") -> Path:
        clone = make_git_repo(self._tmp / "projects" / name)
        wt = self._tmp / name
        run_git(clone, "worktree", "add", "-b", "4321-followup", str(wt))
        return wt

    def _make_unreachable_worktree(self, name: str = "backend") -> Path:
        """A linked worktree whose gitdir is absent in THIS venue."""
        wt = self._tmp / name
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: /elsewhere/backend/.git/worktrees/{name}\n")
        return wt

    def _published_checkout(self, remote: str = "origin") -> tuple[Path, Path]:
        source = make_git_repo(self._tmp / "published")
        run_git(source, "switch", "-c", "topic")
        clone = self._tmp / "clone"
        run_git(self._tmp, "clone", "--origin", remote, str(source), str(clone))
        run_git(clone, "switch", "-c", "other")
        checkout = self._tmp / "checkout"
        run_git(clone, "worktree", "add", str(checkout), "topic")
        return source, checkout

    def test_adopting_a_published_branch_fetches_its_current_tip_and_keeps_local_work(self) -> None:
        source, checkout = self._published_checkout("upstream")
        head = run_git(checkout, "rev-parse", "HEAD")
        (checkout / "local-note").write_text("unfinished")
        run_git(source, "commit", "--allow-empty", "-m", "update")
        ticket = Ticket.objects.create(overlay="test")

        row = adopt_worktree_for_ticket(ticket, cwd=str(checkout))

        assert run_git(checkout, "rev-parse", "upstream/topic") == run_git(source, "rev-parse", "HEAD")
        assert run_git(checkout, "rev-parse", "HEAD") == head
        assert (checkout / "local-note").read_text() == "unfinished"
        assert row.branch == "topic"

    def test_failed_remote_read_leaves_no_registration_and_allows_retry(self) -> None:
        source, checkout = self._published_checkout()
        run_git(checkout, "remote", "set-url", "origin", str(self._tmp / "missing"))
        ticket = Ticket.objects.create(overlay="test")

        with pytest.raises(WorktreeAdoptError, match="origin"):
            adopt_worktree_for_ticket(ticket, cwd=str(checkout))
        assert not ticket.worktrees.exists()
        run_git(checkout, "remote", "set-url", "origin", str(source))
        assert adopt_worktree_for_ticket(ticket, cwd=str(checkout)).branch == "topic"

    def test_vanished_upstream_is_distinct_from_a_new_local_branch(self) -> None:
        source, checkout = self._published_checkout()
        run_git(source, "switch", "main")
        run_git(source, "branch", "-D", "topic")
        ticket = Ticket.objects.create(overlay="test")

        with pytest.raises(WorktreeAdoptError, match="topic"):
            adopt_worktree_for_ticket(ticket, cwd=str(checkout))
        assert not ticket.worktrees.exists()
        run_git(checkout, "switch", "-c", "local-work")
        assert adopt_worktree_for_ticket(ticket, cwd=str(checkout)).branch == "local-work"

    def test_refuses_a_checkout_whose_gitdir_is_unreachable_here(self) -> None:
        # Its `.git` is a file and `git` answers nothing, so the earlier refusal was
        # "not on a feature branch (branch=<none>)" — accurate, wrong cause, and it
        # sent the operator auditing the branch instead of the missing mount.
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_unreachable_worktree()

        with (
            patch(_BRANCH, return_value=""),
            pytest.raises(UnreachableGitdirError, match="gitdir"),
        ):
            adopt_worktree_for_ticket(ticket, cwd=str(wt))
        assert not Worktree.objects.exists()

    def test_unreachable_gitdir_refusal_names_the_pointer(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_unreachable_worktree()

        with patch(_BRANCH, return_value=""), pytest.raises(UnreachableGitdirError) as caught:
            adopt_worktree_for_ticket(ticket, cwd=str(wt))
        assert "/elsewhere/backend/.git/worktrees/backend" in str(caught.value)

    def test_creates_row_for_terminal_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_worktree()

        with patch(_BRANCH, return_value="4321-followup"):
            row = adopt_worktree_for_ticket(ticket, cwd=str(wt))

        assert row.ticket_id == ticket.pk
        assert row.overlay == "test"
        assert row.repo_path == "backend"
        assert row.branch == "4321-followup"
        assert row.extra["worktree_path"] == str(wt.resolve())

    def test_refuses_non_git_worktree_path(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        plain = self._tmp / "plain"
        plain.mkdir()

        # NotAWorktreeError, not the base: the CLI routes on it to tell "the
        # operator stood outside a worktree" from "their directory never crossed
        # the container boundary" — same refusal, opposite fixes.
        with (
            patch(_BRANCH, return_value="4321-followup"),
            pytest.raises(NotAWorktreeError, match="not a git worktree"),
        ):
            adopt_worktree_for_ticket(ticket, cwd=str(plain))
        assert not Worktree.objects.exists()

    def test_not_a_worktree_error_is_a_worktree_adopt_error(self) -> None:
        # Subtyping is what keeps every existing `except WorktreeAdoptError`
        # catching the refusal it always caught.
        assert issubclass(NotAWorktreeError, WorktreeAdoptError)

    def test_unreachable_gitdir_error_is_a_worktree_adopt_error(self) -> None:
        assert issubclass(UnreachableGitdirError, WorktreeAdoptError)

    def test_refuses_main_clone_dot_git_directory(self) -> None:
        # A main clone keeps .git as a DIRECTORY — the main-clone refusal.
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        clone = self._tmp / "clone"
        (clone / ".git").mkdir(parents=True)

        with (
            patch(_BRANCH, return_value="4321-followup"),
            pytest.raises(WorktreeAdoptError, match="not a git worktree"),
        ):
            adopt_worktree_for_ticket(ticket, cwd=str(clone))

    def test_refuses_non_feature_branch(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_worktree()

        with patch(_BRANCH, return_value="main"), pytest.raises(WorktreeAdoptError, match="feature branch"):
            adopt_worktree_for_ticket(ticket, cwd=str(wt))

    def test_refuses_duplicate_ticket_repo_branch_row(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_worktree()
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="4321-followup",
            extra={"worktree_path": "/somewhere/else"},
        )

        with (
            patch(_BRANCH, return_value="4321-followup"),
            pytest.raises(WorktreeAdoptError, match="refusing to adopt a duplicate"),
        ):
            adopt_worktree_for_ticket(ticket, cwd=str(wt))

    def test_refuses_path_claimed_by_another_row(self) -> None:
        owner = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        adopter = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        wt = self._make_worktree()
        Worktree.objects.create(
            ticket=owner,
            overlay="test",
            repo_path="backend",
            branch="4321-followup",
            extra={"worktree_path": str(wt.resolve())},
        )

        with patch(_BRANCH, return_value="9999-other"), pytest.raises(WorktreeAdoptError, match="already records"):
            adopt_worktree_for_ticket(adopter, cwd=str(wt))


class TestReopenTicketForFollowup(TestCase):
    def test_merged_reopens_to_reviewed(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)

        reopen_ticket_for_followup(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_delivered_reopens_to_reviewed(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.DELIVERED)

        reopen_ticket_for_followup(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_shipped_is_left_untouched(self) -> None:
        # PR_OPENED is already a legal ship() source — the edge must not fire and
        # drag it backward to SELF_REVIEWED.
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.PR_OPENED)

        reopen_ticket_for_followup(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED

    def test_ignored_is_left_untouched(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.IGNORED)

        reopen_ticket_for_followup(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED


@pytest.mark.django_db(transaction=True)
class TestConcurrentRegistration:
    def test_discard_waits_for_a_concurrent_publication_before_testing_its_placeholder(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create()
        slot = ProvisioningSlot.take(ticket, "repo", "feature", tmp_path, None)

        def publish() -> bool:
            return bool(
                Worktree.objects.filter(pk=slot.row.pk).update(
                    extra={"worktree_path": str(tmp_path), "clone_path": str(tmp_path / "source")}
                )
            )

        def discard() -> bool:
            slot.discard()
            return Worktree.objects.filter(pk=slot.row.pk).exists()

        assert competing_write(publish, discard)
        assert ticket.worktrees.get().worktree_path == str(tmp_path)

    def test_two_resolvers_cannot_repoint_one_unbound_row_at_different_siblings(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        ticket = Ticket.objects.create()
        Worktree.objects.create(ticket=ticket, repo_path="clone", branch="topic")
        first, second = tmp_path / "a", tmp_path / "b"
        for path in (first, second):
            run_git(clone, "worktree", "add", "-b", path.name, str(path))

        def register(path: Path) -> bool:
            return bool(resolve_worktree(str(path), ticket_hint=ticket))

        assert competing_write(lambda: register(first), lambda: register(second))
        assert {row.worktree_path for row in ticket.worktrees.all()} == {str(first), str(second)}

    def test_registration_waits_for_the_ticket_before_locking_the_path_registry(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create()
        checkout = tmp_path / "topic"
        clone = make_git_repo(tmp_path / "clone")
        run_git(clone, "worktree", "add", "-b", "topic", str(checkout))
        row = Worktree(ticket=ticket, repo_path="clone", branch="topic", extra={"worktree_path": str(checkout)})

        def hold_ticket() -> bool:
            return bool(Ticket.objects.select_for_update().get(pk=ticket.pk))

        def register() -> bool:
            return bool(_register(row))

        def registry_free() -> None:
            assert all(try_advisory_transaction_lock(key) for key in registration_keys(checkout))

        assert competing_write(hold_ticket, register, while_blocked=registry_free)

    def test_replaying_two_tickets_does_not_deadlock_a_concurrent_registration(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        first, second = tmp_path / "first", tmp_path / "second"
        for path in (first, second):
            run_git(clone, "worktree", "add", "-b", path.name, str(path))
        one, two = Ticket.objects.create(), Ticket.objects.create()

        def continue_batch() -> None:
            Ticket.objects.select_for_update(nowait=True).get(pk=two.pk)

        assert competing_write(
            lambda: bool(adopt_worktree_for_ticket(one, cwd=str(first))),
            lambda: bool(adopt_worktree_for_ticket(two, cwd=str(second))),
            while_blocked=continue_batch,
        )
        assert Worktree.objects.count() == 2

    def test_the_same_branch_in_two_clones_cannot_deadlock_an_outer_replay(self, tmp_path: Path) -> None:
        first, second = tmp_path / "first", tmp_path / "second"
        for path in (first, second):
            clone = make_git_repo(tmp_path / "clones" / path.name / "clone")
            run_git(clone, "worktree", "add", "-b", "46-feature", str(path))
        one, two = Ticket.objects.create(), Ticket.objects.create()

        def continue_batch() -> None:
            Ticket.objects.select_for_update(nowait=True).get(pk=two.pk)

        def register() -> bool:
            try:
                return bool(adopt_worktree_for_ticket(two, cwd=str(second)))
            except WorktreeAdoptError:
                return False

        assert not competing_write(
            lambda: bool(adopt_worktree_for_ticket(one, cwd=str(first))), register, while_blocked=continue_batch
        )
        assert Worktree.objects.get().ticket == one

    def test_replacing_a_checkout_after_adoption_read_ahead_cannot_reuse_the_old_repository(
        self, tmp_path: Path
    ) -> None:
        clone, other = make_git_repo(tmp_path / "clone"), make_git_repo(tmp_path / "other")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        ticket = Ticket.objects.create()
        with read_ahead(lambda: read_adoption_git(str(checkout))):
            checkout.rename(checkout.with_name("moved"))
            run_git(other, "worktree", "add", "-b", "46-feature", str(checkout))
            with pytest.raises(WorktreeAdoptError):
                adopt_worktree_for_ticket(ticket, cwd=str(checkout))
        assert not ticket.worktrees.exists()

    def test_retargeting_an_alias_after_read_ahead_cannot_adopt_a_different_checkout(self, tmp_path: Path) -> None:
        clone, other = make_git_repo(tmp_path / "clone"), make_git_repo(tmp_path / "other")
        first, second = tmp_path / "ticket" / "first", tmp_path / "ticket" / "second"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(first))
        run_git(other, "worktree", "add", "-b", "46-other", str(second))
        alias = tmp_path / "alias"
        alias.symlink_to(first, target_is_directory=True)
        ticket = Ticket.objects.create()
        with read_ahead(lambda: read_adoption_git(str(alias))):
            alias.unlink()
            alias.symlink_to(second, target_is_directory=True)
            with pytest.raises(WorktreeAdoptError):
                adopt_worktree_for_ticket(ticket, cwd=str(alias))
        assert not ticket.worktrees.exists()

    def test_swapping_repositories_on_the_same_branch_refuses_public_adoption(self, tmp_path: Path) -> None:
        clone, other = make_git_repo(tmp_path / "clone"), make_git_repo(tmp_path / "other")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        ticket = Ticket.objects.create()

        def identify(_path: Path) -> str:
            checkout.rename(checkout.with_name("moved"))
            run_git(other, "worktree", "add", "-b", "46-feature", str(checkout))
            return "clone"

        with (
            patch("teatree.core.provision.worktree_adopt.repo_name_for_checkout", side_effect=identify),
            pytest.raises(WorktreeAdoptError),
        ):
            adopt_worktree_for_ticket(ticket, cwd=str(checkout))
        assert not ticket.worktrees.exists()

    def test_a_live_sibling_registered_after_preflight_keeps_its_path_and_branch(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout, sibling = tmp_path / "ticket" / "clone", tmp_path / "ticket" / "other"
        ticket = Ticket.objects.create()
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        plan = _RepoPlan("clone", "46-feature", clone, adopt_path=str(checkout))
        run_git(clone, "worktree", "add", "-b", "46-other", str(sibling))
        existing = adopt_worktree_for_ticket(ticket, cwd=str(sibling))

        with pytest.raises(TicketWorkspaceDivergenceError):
            WorktreeProvisioner(ticket)._provision_repo(plan, checkout)
        existing.refresh_from_db()
        assert (existing.worktree_path, existing.branch) == (str(sibling), "46-other")

    @pytest.mark.parametrize("detached", [True, False])
    def test_an_explicit_adoption_branch_is_not_replaced_by_the_checkout_head(
        self, tmp_path: Path, *, detached: bool
    ) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "branch", "46-explicit")
        run_git(clone, "worktree", "add", "-b", "46-current", str(checkout))
        if detached:
            run_git(checkout, "switch", "--detach")
        ticket = Ticket.objects.create(
            repos=["clone"], extra={"branch": "46-explicit", "adopt": {"clone": str(checkout)}}
        )
        with patch("teatree.core.runners.provision.clone_root", return_value=tmp_path):
            result = WorktreeProvisioner(ticket).run()
        assert result.ok, result.detail
        assert ticket.worktrees.get().branch == "46-explicit"

    @pytest.mark.parametrize("replacement", ["switch", "gone", "clone", "other-repo"])
    def test_a_changed_checkout_between_resolution_and_registration_is_refused(
        self, tmp_path: Path, replacement: str
    ) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        ticket = Ticket.objects.create()

        def identify(_path: Path) -> str:
            if replacement == "switch":
                run_git(checkout, "switch", "-c", "47-other")
            else:
                checkout.rename(checkout.with_name("moved"))
                if replacement == "clone":
                    make_git_repo(checkout)
                if replacement == "other-repo":
                    other = make_git_repo(tmp_path / "other")
                    run_git(other, "worktree", "add", "-b", "46-feature", str(checkout))
            return "clone"

        with (
            patch("teatree.core.intake.resolve.repo_name_for_checkout", side_effect=identify),
            pytest.raises(WorktreePathConflictError),
        ):
            resolve_worktree(str(checkout), ticket_hint=ticket)
        assert not ticket.worktrees.exists()

    @pytest.mark.parametrize("guard", ["plain", "removal", "occupancy"])
    def test_provisioning_cannot_publish_a_slot_another_ticket_adopted(self, tmp_path: Path, guard: str) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        ticket, other = Ticket.objects.create(), Ticket.objects.create()
        provisioner = WorktreeProvisioner(ticket)
        plan = _RepoPlan("clone", "46-feature", clone, adopt_path=str(checkout))

        def claimed(_plan: _RepoPlan, path: Path) -> tuple[str, Path]:
            adopt_worktree_for_ticket(other, cwd=str(path))
            if guard == "removal":
                with pytest.raises(WorktreeBusyError), checkout_removal_lock(path):
                    pytest.fail("cleanup acquired a competing checkout")
            elif guard == "occupancy":
                row = ticket.worktrees.get()
                with pytest.raises(WorktreeOccupiedError):
                    acquire(row, holder="task:1")
                row.refresh_from_db()
                assert not row.occupied_by
                assert not row.worktree_path
            return str(path), clone

        with patch.object(provisioner, "_create", side_effect=claimed), pytest.raises(TicketWorkspaceDivergenceError):
            provisioner._provision_repo(plan, checkout)
        assert not ticket.worktrees.exists()
        assert other.worktrees.get().worktree_path == str(checkout)

    @pytest.mark.parametrize("route", ["adopt", "resolve"])
    def test_a_public_adoption_rechecks_the_head_after_locking(self, tmp_path: Path, route: str) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout = tmp_path / "ticket" / "clone"
        run_git(clone, "worktree", "add", "-b", "46-feature", str(checkout))
        ticket = Ticket.objects.create()
        head = Path(run_git(checkout, "rev-parse", "--absolute-git-dir")) / "HEAD"

        def acquire(name: str) -> bool:
            head.write_text("ref: refs/heads/47-other\n")
            return try_advisory_transaction_lock(name)

        def register() -> None:
            if route == "resolve":
                resolve_worktree(str(checkout), ticket_hint=ticket)
            else:
                adopt_worktree_for_ticket(ticket, cwd=str(checkout))

        with (
            patch("teatree.core.worktree.path_lookup.try_advisory_transaction_lock", side_effect=acquire),
            pytest.raises((WorktreeAdoptError, WorktreePathConflictError), match="checkout"),
        ):
            register()
        assert not ticket.worktrees.exists()

    @pytest.mark.parametrize("rival", ["adoption", "workspace", "same-branch", "resolution"])
    def test_a_second_registrar_cannot_commit_between_the_ownership_check_and_insert(
        self, tmp_path: Path, rival: str
    ) -> None:
        clone = make_git_repo(tmp_path / "clone")
        checkout = tmp_path / "ticket" / "clone"
        branch = "46-feature"
        run_git(clone, "worktree", "add", "-b", branch, str(checkout))
        first = Worktree(
            ticket=Ticket.objects.create(), repo_path="clone", branch=branch, extra={"worktree_path": str(checkout)}
        )
        other = Ticket.objects.create()
        target, repo = checkout, "clone"
        if rival in {"workspace", "same-branch"}:
            other = first.ticket
            if rival == "workspace":
                target, repo, branch = tmp_path / "elsewhere" / "other", "other", "46-other"
            else:
                target = checkout.parent / "other"
                clone = make_git_repo(tmp_path / "second" / "clone")
            run_git(clone, "worktree", "add", "-b", branch, str(target))
        second = Worktree(ticket=other, repo_path=repo, branch=branch, extra={"worktree_path": str(target)})

        def contend() -> bool:
            try:
                if rival == "resolution":
                    resolve_worktree(str(target), ticket_hint=other)
                else:
                    _register(second)
            except (WorktreeAdoptError, WorktreePathConflictError):
                return False
            return True

        assert not competing_write(lambda: bool(_register(first)), contend)
        assert Worktree.objects.get() == first
