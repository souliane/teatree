import sys
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import OperationalError

from teatree.cleanup_proof import generated_files, working_files
from teatree.core.cleanup.orphan_worktrees import reap_orphan_raw_worktrees
from teatree.core.models import Ticket, UnshippedWorkRecord, Worktree
from teatree.core.models.worktree_occupancy import acquire
from teatree.core.runners.provision import _reconcile_leftover_worktree
from teatree.core.runners.worktree_provision import _append_envrc_lines
from teatree.core.runners.worktree_teardown import WorktreeTeardownRunner
from teatree.core.worktree.ticket_workspace_repair import _move_one
from teatree.core.worktree.worktree_done import reap_done_worktrees_detailed
from tests._cleanup_proof_kit import Scene, plant_index_only_change, plant_regenerable_files, run_git

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


_GENERATED = {".t3-docker-entrypoint.sh": '#!/bin/sh\nexec "$@"\n', "docker-compose.override.yml": "services: {}\n"}


def _write_generated(checkout_path: Path, name: str) -> None:
    generated_files.write_text_if_absent(checkout_path, checkout_path / name, _GENERATED[name])


def _write_provisioning_files(checkout) -> tuple[str, ...]:
    _append_envrc_lines(str(checkout.path), ["dotenv ../.t3-cache/myrepo/.t3-env.cache"])
    for name in _GENERATED:
        _write_generated(checkout.path, name)
    return (".envrc", *_GENERATED)


class TestAStaleTrackingRefIsNotProofOfShipping:
    def test_a_merged_ticket_whose_remote_branch_is_gone_keeps_its_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        tip = checkout.tip()
        scene.repo().delete_remote_branch("feat")

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()
        assert checkout.commit_exists(tip)
        assert str(checkout.path) in outcome.label

    def test_the_dry_run_says_what_the_live_run_does(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().delete_remote_branch("feat")

        dry = scene.reap(checkout, dry_run=True)
        live = scene.reap(checkout)

        assert (dry.action, live.action) == ("kept", "kept")


class TestIgnoredFiles:
    def test_a_non_regenerable_ignored_file_keeps_a_fully_pushed_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        checkout.write("notes.local", "only copy\n")

        dry = scene.reap(checkout, dry_run=True)
        live = scene.reap(checkout)

        assert (dry.action, live.action) == ("kept", "kept")
        assert (checkout.path / "notes.local").read_text(encoding="utf-8") == "only copy\n"
        assert "notes.local" in live.label

    def test_regenerable_ignored_files_do_not_keep_the_checkout(self, scene: Scene) -> None:
        """Positive control: proven-regenerable ignored files do not block removal."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        plant_regenerable_files(checkout)

        assert (outcome := scene.reap(checkout)).action == "wiped", outcome.label
        assert not checkout.path.exists()

    def test_bytecode_without_its_source_does_not_keep_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        checkout.write(f"pkg/__pycache__/ghost.{sys.implementation.cache_tag}.pyc", "x")

        assert (outcome := scene.reap(checkout)).action == "wiped", outcome.label

    @pytest.mark.parametrize(
        "plant",
        [
            pytest.param(
                lambda c: c.write("tagged-cache/CACHEDIR.TAG", "not the signature\n"), id="cachedir-without-signature"
            ),
            pytest.param(lambda c: c.write("build-output/result.dat", "x"), id="unknown-ignored-directory"),
        ],
    )
    def test_anything_else_ignored_keeps_the_checkout(self, scene: Scene, plant) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        plant(checkout)

        assert scene.reap(checkout).action == "kept"
        assert checkout.path.is_dir()


class TestAgentWorkingFiles:
    @pytest.mark.parametrize("entry_point", ["done-reaper", "forced-runner"])
    def test_a_tracked_edit_with_an_exact_debris_name_keeps_the_checkout(self, scene: Scene, entry_point: str) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(".claude-prompt", "committed\n")
        checkout.git("add", "-f", ".claude-prompt")
        checkout.git("commit", "-q", "-m", "feat: add prompt")
        checkout.push()
        row = scene.track(checkout)
        checkout.write(".claude-prompt", "only copy\n")

        if entry_point == "done-reaper":
            scene.reap(checkout)
        else:
            WorktreeTeardownRunner(row, force=True).run()

        assert (checkout.path / ".claude-prompt").read_text(encoding="utf-8") == "only copy\n"

    def test_an_untracked_exact_debris_file_does_not_keep_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        checkout.write(".claude-prompt", "regenerable\n")

        result = WorktreeTeardownRunner(row, force=True).run()

        assert result.ok
        assert not checkout.path.exists()

    def test_a_debris_file_removed_from_the_index_does_not_keep_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(".claude-prompt", "committed\n")
        checkout.git("add", "-f", ".claude-prompt")
        checkout.git("commit", "-q", "-m", "feat: add prompt")
        checkout.push()
        row = scene.track(checkout)
        checkout.git("rm", "-q", "--cached", ".claude-prompt")
        checkout.write(".claude-prompt", "regenerable\n")

        result = WorktreeTeardownRunner(row, force=True).run()

        assert result.ok
        assert not checkout.path.exists()

    @pytest.mark.parametrize("name", [".claude-prompt", ".commit-message.txt", ".t3-env.cache"])
    def test_a_debris_named_directory_keeps_the_checkout(self, scene: Scene, name: str) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        exclude = scene.repo().clone / ".git/info/exclude"
        exclude.write_text(exclude.read_text(encoding="utf-8") + f"/{name}/\n", encoding="utf-8")
        checkout.write(f"{name}/plan.md", "only copy\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert (checkout.path / name / "plan.md").read_text(encoding="utf-8") == "only copy\n"

    def test_a_nested_agent_worktree_with_uncommitted_work_survives_runner_teardown(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        nested = checkout.path / ".claude/worktrees/agent"
        run_git(scene.repo().clone, "worktree", "add", "-q", "-b", "agent", str(nested), "main")
        (nested / "agent-wip.txt").write_text("only copy\n", encoding="utf-8")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert (nested / "agent-wip.txt").read_text(encoding="utf-8") == "only copy\n"

    def test_a_nested_agent_worktree_with_uncommitted_work_survives_reaper_dry_and_live(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        nested = checkout.path / ".claude/worktrees/agent"
        run_git(scene.repo().clone, "worktree", "add", "-q", "-b", "agent", str(nested), "main")
        (nested / "agent-wip.txt").write_text("only copy\n", encoding="utf-8")

        dry = scene.reap(checkout, dry_run=True)
        live = scene.reap(checkout)

        assert (dry.action, live.action) == ("kept", "kept")
        assert (nested / "agent-wip.txt").read_text(encoding="utf-8") == "only copy\n"

    def test_a_path_that_only_starts_like_a_debris_file_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        checkout.write(".claude-prompts/plan.md", "only copy\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert (checkout.path / ".claude-prompts/plan.md").is_file()


class TestIndexFlags:
    @pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
    def test_a_flagged_tracked_edit_keeps_the_checkout(self, scene: Scene, flag: str) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        checkout.git("update-index", flag, "base.txt")
        checkout.write("base.txt", "only copy\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert (checkout.path / "base.txt").read_text(encoding="utf-8") == "only copy\n"

    def test_an_edit_hidden_by_both_index_flags_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        checkout.git("update-index", "--assume-unchanged", "base.txt")
        checkout.git("update-index", "--skip-worktree", "base.txt")
        checkout.write("base.txt", "only copy\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert (checkout.path / "base.txt").read_text(encoding="utf-8") == "only copy\n"


class TestRepositoryLocalRemotes:
    @pytest.mark.parametrize("remote_kind", ["path", "file-url", "symlink", "git-dir", "sibling-worktree"])
    def test_a_same_repository_remote_is_not_shipping_evidence(self, scene: Scene, remote_kind: str) -> None:
        checkout = scene.checkout()
        row = scene.track(checkout, state=Ticket.State.WORK_STARTED)
        repo = scene.repo()
        if remote_kind == "path":
            remote = str(repo.clone)
        elif remote_kind == "file-url":
            remote = repo.clone.resolve().as_uri()
        elif remote_kind == "symlink":
            link = scene.root / "self-remote"
            link.symlink_to(repo.clone, target_is_directory=True)
            remote = str(link)
        elif remote_kind == "git-dir":
            remote = str(repo.clone / ".git")
        else:
            sibling = scene.checkout("remote-sibling", commits=0)
            remote = str(sibling.path)
        run_git(repo.clone, "remote", "set-url", "origin", remote)
        tip = checkout.tip()

        result = WorktreeTeardownRunner(row, force=True).run()

        assert not result.ok
        assert checkout.path.is_dir()
        assert checkout.commit_exists(tip)
        assert checkout.branch_ref_exists()

    def test_an_orphan_is_not_shipped_to_the_repository_it_is_part_of(self, scene: Scene) -> None:
        checkout = scene.checkout()
        scene.work_from()
        run_git(scene.repo().clone, "remote", "set-url", "origin", str(scene.repo().clone))

        lines = reap_orphan_raw_worktrees(scene.workspace)

        assert any(line.startswith("KEPT orphan") for line in lines)
        assert checkout.path.is_dir()


class TestProvisioningLeftovers:
    def test_an_ignored_file_keeps_a_leftover_whose_remote_branch_disappeared(
        self, scene: Scene, caplog: pytest.LogCaptureFixture
    ) -> None:
        checkout = scene.checkout("leftover", push=True)
        checkout.write("notes.local", "only copy\n")
        scene.repo().delete_remote_branch("leftover")

        reconciled = _reconcile_leftover_worktree(scene.repo().clone, checkout.path, "replacement", ticket_id=None)

        assert reconciled is None
        assert (checkout.path / "notes.local").read_text(encoding="utf-8") == "only copy\n"
        assert "notes.local" in caplog.text

    def test_a_partial_slot_with_an_untracked_file_is_not_removed(self, scene: Scene) -> None:
        slot = scene.workspace / "replacement" / "myrepo"
        slot.mkdir(parents=True)
        (slot / "notes.txt").write_text("only copy\n", encoding="utf-8")

        reconciled = _reconcile_leftover_worktree(scene.repo().clone, slot, "replacement", ticket_id=None)

        assert reconciled is None
        assert (slot / "notes.txt").read_text(encoding="utf-8") == "only copy\n"


class TestRepairRelocation:
    def test_a_missing_gitdir_is_reported_as_unreadable_in_this_venue(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()
        (checkout.path / ".git").write_text("gitdir: /missing/gitdir\n", encoding="utf-8")

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert "/missing/gitdir" in error
        assert "HEAD is detached" not in error
        assert checkout.path.is_dir()
        assert not destination.exists()

    def test_a_dangling_head_with_an_unpushed_commit_stays_at_its_original_path(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        tip = checkout.commit("later.txt", "only copy\n", "feat: later")
        checkout.drop_branch_ref()
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert f"refs/heads/{checkout.branch}" in error
        assert checkout.path.is_dir()
        assert checkout.commit_exists(tip)
        assert working_files.base_revision(checkout.path) == tip
        assert not destination.exists()

    def test_a_detached_head_with_a_local_commit_stays_at_its_original_path(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.git("switch", "--detach")
        tip = checkout.commit("later.txt", "only copy\n", "feat: detached later")
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert "detached" in error
        assert checkout.path.is_dir()
        assert checkout.commit_exists(tip)
        assert not destination.exists()

    @pytest.mark.parametrize("state", ["MM", "AD"])
    def test_index_only_work_keeps_the_checkout_at_its_original_path(self, scene: Scene, state: str) -> None:
        checkout = scene.checkout(push=True)
        path, _content = plant_index_only_change(checkout, state)
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert path in error
        assert checkout.path.is_dir()
        assert not destination.exists()

    def test_an_ignored_file_keeps_the_checkout_at_its_original_path(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("notes.local", "only copy\n")
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert (checkout.path / "notes.local").read_text(encoding="utf-8") == "only copy\n"
        assert not destination.exists()

    def test_a_live_occupancy_lease_keeps_a_clean_checkout_even_for_a_stale_row(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        stale = Worktree.objects.get(pk=row.pk)
        acquire(row, holder="manual-integration", holder_session="attended", lease_seconds=3600)
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(stale, destination)

        assert error is not None
        assert "occupied" in error
        assert "manual-integration" in error
        assert checkout.path.is_dir()
        assert not destination.exists()

    def test_an_open_merge_request_does_not_block_relocation(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.forge.open_mr(scene.repo(), checkout.branch)
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is None
        assert destination.is_dir()
        assert not checkout.path.exists()

    def test_an_unpushed_commit_does_not_block_relocation(self, scene: Scene) -> None:
        checkout = scene.checkout()
        tip = checkout.tip()
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is None
        assert destination.is_dir()
        assert not checkout.path.exists()
        assert (
            run_git(scene.repo().clone, "for-each-ref", "--contains", tip, "--format=%(refname)") == "refs/heads/feat"
        )

    @pytest.mark.parametrize(
        ("path", "tracked"),
        [("base.txt", True), ("scratch.txt", False)],
        ids=["modified", "untracked"],
    )
    def test_working_file_changes_block_relocation(self, scene: Scene, path: str, *, tracked: bool) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(path, "only copy\n")
        if tracked:
            assert checkout.git("status", "--porcelain", "--", path).startswith("M")
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()

        error = _move_one(scene.track(checkout), destination)

        assert error is not None
        assert path in error
        assert checkout.path.is_dir()
        assert not destination.exists()


class TestWhatTheLandedLadderDecides:
    def test_squash_merged_is_removed(self, scene: Scene) -> None:
        """Positive control: vendored cleanup already removes a clean squash merge."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()

        assert scene.reap(checkout).action == "wiped"
        assert not checkout.path.exists()

    def test_squash_merged_with_a_later_unpushed_commit_is_kept(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        later = checkout.commit("later.txt", "later\n", "feat: later")

        outcome = scene.sweep_line(checkout)

        assert outcome.action == "kept"
        assert checkout.commit_exists(later)
        assert str(checkout.path) in outcome.label

    def test_rebased_then_squashed_is_removed(self, scene: Scene) -> None:
        """Positive control: vendored cleanup already removes a rebased squash merge."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().advance_main()
        scene.repo().fetch()
        checkout.git("rebase", "-q", "origin/main")
        checkout.push(force=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()

        assert scene.reap(checkout).action == "wiped"

    def test_a_plain_merge_is_removed(self, scene: Scene) -> None:
        """Positive control: vendored cleanup already removes a plain merge."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().plain_merge("feat")
        scene.repo().fetch()

        assert scene.reap(checkout).action == "wiped"

    def test_unpushed_commits_are_kept(self, scene: Scene) -> None:
        checkout = scene.checkout()
        scene.track(checkout)
        tip = checkout.tip()

        outcome = scene.sweep_line(checkout)

        assert outcome.action == "kept"
        assert checkout.commit_exists(tip)
        assert str(checkout.path) in outcome.label

    def test_a_squash_the_local_default_has_not_seen_yet_is_still_removed(self, scene: Scene) -> None:
        """Positive control: live remote state clears a stale local default ref."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().squash_merge("feat")

        assert scene.reap(checkout).action == "wiped"


class TestWhatOnlyTheForgeAndTheRemoteKnow:
    def test_an_open_merge_request_keeps_a_checkout_on_a_terminal_ticket(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.forge.open_mr(scene.repo(), "feat")

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()
        assert str(checkout.path) in outcome.label

    def test_an_open_merge_request_in_a_sibling_repo_keeps_the_checkout(self, scene: Scene) -> None:
        ticket = scene.ticket()
        own = scene.checkout(push=True)
        scene.track(own, ticket=ticket)
        sibling = scene.checkout(repo="sibling", push=True)
        scene.track(sibling, ticket=ticket)
        scene.forge.open_mr(scene.repo("sibling"), "feat")

        assert scene.reap(own).action == "kept"
        assert own.path.is_dir()

    def test_a_forge_that_cannot_answer_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.forge.unknown = True

        assert scene.reap(checkout).action == "kept"
        assert checkout.path.is_dir()

    def test_a_remote_that_cannot_be_read_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().break_remote()

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()


class TestALocalBranchRefThatIsGone:
    def test_with_the_remote_branch_gone_too_the_commit_is_kept_and_bundled(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        tip = checkout.tip()
        scene.repo().delete_remote_branch("feat")
        checkout.drop_branch_ref()

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()
        assert checkout.commit_exists(tip)
        record = UnshippedWorkRecord.objects.get(checkout_path=str(checkout.path))
        assert record.unreadable == ""
        assert tip in Path(f"{record.artifact_prefix}.commits.patch").read_text(encoding="utf-8")

    def test_with_the_tip_on_a_live_ref_the_checkout_is_removed(self, scene: Scene) -> None:
        """Positive control: vendored cleanup already removes a tip held by a live ref."""
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        checkout.drop_branch_ref()

        assert scene.reap(checkout).action == "wiped"


class TestTwoRowsOnOneCheckout:
    def test_a_row_of_an_in_flight_ticket_keeps_the_checkout_for_the_merged_one(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        merged = scene.track(checkout)
        scene.track(checkout, state=Ticket.State.WORK_STARTED)
        checkout.row = merged

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()


class TestAZeroCommitBranch:
    def test_on_an_in_flight_ticket_it_is_a_fresh_checkout_and_is_kept(self, scene: Scene) -> None:
        checkout = scene.checkout(commits=0)
        scene.track(checkout, state=Ticket.State.WORK_STARTED)

        outcome = scene.reap(checkout)

        assert outcome.action == "kept"
        assert checkout.path.is_dir()

    @pytest.mark.parametrize("state", [Ticket.State.MERGED, Ticket.State.RETRO_RECORDED])
    def test_on_a_finished_ticket_nothing_is_lost_by_removing_it(self, scene: Scene, state: str) -> None:
        """Positive control: vendored cleanup already removes a terminal zero-commit checkout."""
        checkout = scene.checkout(commits=0)
        scene.track(checkout, state=state)

        assert scene.reap(checkout).action == "wiped"

    @pytest.mark.parametrize("force", [False, True])
    def test_explicit_teardown_removes_an_in_flight_zero_commit_checkout(self, scene: Scene, *, force: bool) -> None:
        checkout = scene.checkout(commits=0)
        row = scene.track(checkout, state=Ticket.State.WORK_STARTED)

        result = WorktreeTeardownRunner(row, force=force).run()

        assert result.ok
        assert scene.docker_down == [(f"myrepo-wt{row.ticket_id}", True)]
        assert not Worktree.objects.filter(pk=row.pk).exists()
        assert not checkout.path.exists()

    def test_force_still_refuses_an_unpushed_commit(self, scene: Scene) -> None:
        checkout = scene.checkout()
        row = scene.track(checkout, state=Ticket.State.WORK_STARTED)
        tip = checkout.tip()

        result = WorktreeTeardownRunner(row, force=True).run()

        assert not result.ok
        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()
        assert checkout.commit_exists(tip)

    @pytest.mark.parametrize("state", ["MM", "AD"])
    def test_force_still_refuses_index_only_work(self, scene: Scene, state: str) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout, state=Ticket.State.WORK_STARTED)
        path, _content = plant_index_only_change(checkout, state)

        result = WorktreeTeardownRunner(row, force=True).run()

        assert not result.ok
        assert path in result.detail
        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()

    def test_the_worktree_teardown_command_removes_an_in_flight_zero_commit_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(commits=0)
        row = scene.track(checkout, state=Ticket.State.WORK_STARTED)

        call_command("worktree", "teardown", path=str(checkout.path))

        assert scene.docker_down == [(f"myrepo-wt{row.ticket_id}", True)]
        assert not Worktree.objects.filter(pk=row.pk).exists()
        assert not checkout.path.exists()


class TestProvisioningFiles:
    def test_explicit_teardown_removes_unchanged_generated_files(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        _write_provisioning_files(checkout)

        result = WorktreeTeardownRunner(row).run()

        assert result.ok
        assert scene.docker_down == [(f"myrepo-wt{row.ticket_id}", True)]
        assert not checkout.path.exists()

    def test_the_reaper_removes_unchanged_generated_files(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        _write_provisioning_files(checkout)

        assert scene.reap(checkout).action == "wiped"
        assert not checkout.path.exists()

    @pytest.mark.parametrize(
        "changed_path",
        [".envrc", ".t3-docker-entrypoint.sh", "docker-compose.override.yml"],
    )
    @pytest.mark.parametrize("entry_point", ["runner", "reaper"])
    def test_a_changed_generated_file_is_kept(self, scene: Scene, changed_path: str, entry_point: str) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        generated = _write_provisioning_files(checkout)
        target = checkout.path / changed_path
        target.write_bytes(target.read_bytes() + b"user byte\n")

        outcome = WorktreeTeardownRunner(row).run() if entry_point == "runner" else scene.reap(checkout)

        assert not outcome.ok if entry_point == "runner" else outcome.action == "kept"
        assert changed_path in (outcome.detail if entry_point == "runner" else outcome.label)
        assert target.read_bytes().endswith(b"user byte\n")
        record = UnshippedWorkRecord.objects.filter(checkout_path=str(checkout.path)).first()
        assert record is not None
        assert changed_path in record.dirty_paths
        assert not set(generated).difference({changed_path}).intersection(record.dirty_paths)

    def test_a_receipt_database_failure_keeps_the_generated_file(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)

        def unavailable(_checkout: Path) -> None:
            message = "control database unavailable"
            raise OperationalError(message)

        with monkeypatch.context() as receipt_db:
            receipt_db.setattr(generated_files, "_rows_for", unavailable)
            _write_generated(checkout.path, ".t3-docker-entrypoint.sh")

        target = checkout.path / ".t3-docker-entrypoint.sh"
        assert not generated_files.file_matches_record(checkout.path, target)

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert ".t3-docker-entrypoint.sh" in result.detail
        assert target.is_file()

    def test_an_unrecorded_ignored_file_still_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        _write_provisioning_files(checkout)
        checkout.write("notes.local", "only copy\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert "notes.local" in result.detail

    def test_a_foreign_envrc_line_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        _write_provisioning_files(checkout)
        with (checkout.path / ".envrc").open("a", encoding="utf-8") as envrc:
            envrc.write("export USER_SETTING=1\n")

        result = WorktreeTeardownRunner(row).run()

        assert not result.ok
        assert ".envrc" in result.detail


class TestSharedResources:
    def test_reaping_one_repo_of_a_ticket_leaves_the_database_its_sibling_uses(self, scene: Scene) -> None:
        ticket = scene.ticket()
        first = scene.checkout(push=True)
        scene.track(first, ticket=ticket)
        second = scene.checkout(repo="sibling", push=True)
        scene.track(second, ticket=ticket)

        assert scene.reap(first).action == "wiped"
        assert scene.dropped_dbs == []
        assert scene.docker_down == [(f"myrepo-wt{ticket.pk}", True)]

        assert scene.reap(second).action == "wiped"
        assert scene.dropped_dbs == [f"wt_{ticket.pk}"]
        assert scene.docker_down[-1] == (f"sibling-wt{ticket.pk}", True)

    def test_a_compose_project_two_rows_share_stays_up_until_the_last_one_goes(self, scene: Scene) -> None:
        ticket = scene.ticket()
        first = scene.checkout("feat", push=True)
        scene.track(first, ticket=ticket, compose="shared-project")
        second = scene.checkout("feat-two", push=True)
        scene.track(second, ticket=ticket, compose="shared-project")

        assert scene.reap(first).action == "wiped"
        assert scene.docker_down == []
        assert scene.dropped_dbs == []

        assert scene.reap(second).action == "wiped"
        assert scene.docker_down == [("shared-project", True)]
        assert scene.dropped_dbs == [f"wt_{ticket.pk}"]


class TestEverySweepLineNamesItsCheckout:
    def test_a_dry_run_names_the_path_of_every_disposition(self, scene: Scene) -> None:
        landed = scene.checkout("landed", push=True)
        scene.track(landed)
        scene.repo().squash_merge("landed")
        scene.repo().fetch()
        unpushed = scene.checkout("unpushed")
        scene.track(unpushed)
        in_flight = scene.checkout("in-flight", commits=0)
        scene.track(in_flight, state=Ticket.State.WORK_STARTED)

        labels = [outcome.label for outcome in reap_done_worktrees_detailed(scene.workspace, dry_run=True)]

        assert len(labels) == 3
        for checkout in (landed, unpushed, in_flight):
            assert sum(str(checkout.path) in label for label in labels) == 1
