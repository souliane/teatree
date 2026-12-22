import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.cleanup_proof import capture, live_remote, working_files
from teatree.cleanup_proof.removal_verdict import Removal, assess_removal
from teatree.core.cleanup.unshipped_work import COMMITS_SUFFIX, UNCOMMITTED_SUFFIX, bundle_path, capture_unshipped_work
from teatree.utils.run import CommandFailedError, TimeoutExpired
from tests._cleanup_proof_kit import GIT, Scene, git_env, plant_index_only_change, plant_regenerable_files, run_git

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@dataclass(frozen=True)
class Captured:
    dirty_paths: list[str] = field(default_factory=list)
    uncommitted_patch: str = ""
    unpushed_commits: list[str] = field(default_factory=list)
    commits_patch: str = ""
    unreadable: str = ""

    @property
    def exists(self) -> bool:
        return bool(self.dirty_paths or self.unpushed_commits or self.unreadable)


def capture_bundle(checkout: Path, root: Path) -> Captured:
    record = capture_unshipped_work(checkout, branch="feat", overlay="t3-teatree", artifact_root=root)
    if record is None:
        return Captured()

    def bundled(suffix: str) -> str:
        path = bundle_path(record.artifact_prefix, suffix)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    return Captured(
        dirty_paths=record.dirty_paths,
        uncommitted_patch=bundled(UNCOMMITTED_SUFFIX),
        unpushed_commits=record.unpushed_commits,
        commits_patch=bundled(COMMITS_SUFFIX),
        unreadable=record.unreadable,
    )


class TestTheCaptureHoldsWhatTheProofJudges:
    def test_distinct_staged_and_working_blobs_are_both_captured(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("base.txt", "staged blob\n")
        checkout.git("add", "base.txt")
        checkout.write("base.txt", "working blob\n")

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert "base.txt" in work.dirty_paths
        assert "+staged blob" in work.uncommitted_patch
        assert "+working blob" in work.uncommitted_patch

    def test_an_assume_unchanged_working_edit_is_captured(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.git("update-index", "--assume-unchanged", "base.txt")
        checkout.write("base.txt", "working blob\n")

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert "base.txt" in work.dirty_paths
        assert "+working blob" in work.uncommitted_patch

    @pytest.mark.parametrize("state", ["MM", "AD"])
    def test_index_only_work_and_its_staged_blob_are_captured(self, scene: Scene, state: str) -> None:
        checkout = scene.checkout(push=True)
        path, content = plant_index_only_change(checkout, state)

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert path in work.dirty_paths
        assert content in work.uncommitted_patch

    def test_an_ignored_file_is_listed_and_its_patch_restores_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("notes.local", "only copy\n")

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert "notes.local" in work.dirty_paths
        restored = scene.root / "restored"
        run_git(scene.repo().clone, "worktree", "add", "-q", "--detach", str(restored), checkout.tip())
        subprocess.run(
            [GIT, "-C", str(restored), "apply", "-"], input=work.uncommitted_patch, text=True, check=True, env=git_env()
        )
        assert (restored / "notes.local").read_text(encoding="utf-8") == "only copy\n"

    def test_files_a_rule_regenerates_are_not_work(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        plant_regenerable_files(checkout)

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert work.dirty_paths == []
        assert not work.exists

    def test_a_commit_only_a_stale_tracking_ref_holds_is_listed(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().delete_remote_branch("feat")

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert [line.split()[0] for line in work.unpushed_commits] == [checkout.tip()[:7]]
        assert checkout.tip() in work.commits_patch

    def test_a_dangling_head_is_read_from_the_tip_it_last_pointed_at(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().delete_remote_branch("feat")
        checkout.drop_branch_ref()
        checkout.write("scratch.txt", "wip\n")

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert work.unreadable == ""
        assert "scratch.txt" in work.dirty_paths
        assert len(work.unpushed_commits) == 1

    def test_a_refused_throwaway_index_degrades_to_the_tracked_delta(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("base.txt", "edited\n")
        real = capture.run_checked

        def refuse_throwaway_diff(command: list[str], **kwargs: object) -> object:
            if "diff" in command and "--cached" in command:
                raise CommandFailedError(command, 1, "", "refused")
            return real(command, **kwargs)

        monkeypatch.setattr(capture, "run_checked", refuse_throwaway_diff)

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert "edited" in work.uncommitted_patch
        assert work.unreadable == ""
        assert "+edited" in work.uncommitted_patch

    def test_a_refused_throwaway_index_still_captures_the_staged_blob(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        path, content = plant_index_only_change(checkout, "MM")
        real = capture.run_checked

        def refuse_throwaway_diff(command: list[str], **kwargs: object) -> object:
            if "diff" in command and "--cached" in command:
                raise CommandFailedError(command, 1, "", "refused")
            return real(command, **kwargs)

        monkeypatch.setattr(capture, "run_checked", refuse_throwaway_diff)

        work = capture_bundle(checkout.path, scene.root / "bundles")

        assert path in work.dirty_paths
        assert content in work.uncommitted_patch


class TestTheProofOnCheckoutsGitCannotOpenHere:
    def test_a_gitdir_pointer_into_another_execution_context_is_unproven(self, scene: Scene) -> None:
        foreign = scene.workspace / "elsewhere" / "myrepo"
        foreign.mkdir(parents=True)
        (foreign / ".git").write_text("gitdir: /not/in/this/context/.git/worktrees/x\n", encoding="utf-8")

        verdict = assess_removal(Removal(scene.repo().clone, foreign, "feat"))

        assert not verdict.admissible
        assert "does not exist in this execution context" in verdict.sentence()

    def test_a_directory_git_never_claimed_holds_no_checkout_to_lose(self, scene: Scene) -> None:
        plain = scene.workspace / "plain"
        plain.mkdir()

        assert assess_removal(Removal(scene.repo().clone, plain, "no-such-branch")).admissible

    def test_a_branch_with_unshipped_commits_is_still_judged_when_its_checkout_is_gone(self, scene: Scene) -> None:
        checkout = scene.checkout()
        run_git(scene.repo().clone, "worktree", "remove", "--force", str(checkout.path))

        verdict = assess_removal(Removal(scene.repo().clone, checkout.path, "feat"))

        assert not verdict.admissible
        assert "commit(s) on no ref the remote holds" in verdict.sentence()

    def test_nothing_is_at_stake_for_a_checkout_and_a_branch_that_are_both_gone(self, scene: Scene) -> None:
        assert assess_removal(Removal(scene.repo().clone, scene.workspace / "gone", "never-existed")).admissible

    def test_a_clone_that_is_not_there_has_nothing_git_could_remove(self, scene: Scene) -> None:
        assert assess_removal(Removal(scene.workspace / "no-clone", None, "feat")).admissible
        assert assess_removal(Removal(scene.workspace / "no-clone", scene.workspace / "gone", "feat")).admissible

    def test_a_checkout_whose_clone_moved_away_is_kept(self, scene: Scene) -> None:
        checkout = scene.checkout()
        (checkout.path / "unsaved.txt").write_text("not committed\n", encoding="utf-8")
        clone = scene.repo().clone
        clone.rename(clone.with_name("moved"))

        verdict = assess_removal(Removal(clone, checkout.path, "feat"))

        assert not verdict.admissible
        assert "cannot be found" in verdict.sentence()


class TestAskingTheRemote:
    def test_a_remote_that_answers_makes_up_for_one_that_does_not(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        mirror = scene.root / "mirror.git"
        run_git(scene.repo().clone, "clone", "-q", "--bare", str(scene.repo().remote), str(mirror))
        run_git(scene.repo().clone, "remote", "add", "mirror", str(mirror))
        run_git(scene.repo().clone, "push", "-q", "mirror", "feat")
        scene.repo().break_remote()

        live = live_remote.read_live_remote(str(scene.repo().clone))

        assert live.failure == ""
        assert checkout.tip() in live.tips
        assert "origin/main" not in live.heads

    def test_a_tag_is_a_tip_the_remote_holds_but_not_a_branch_head(self, scene: Scene) -> None:
        checkout = scene.checkout()
        checkout.git("tag", "release-candidate")
        checkout.git("push", "-q", "origin", "release-candidate")

        live = live_remote.read_live_remote(str(scene.repo().clone))

        assert checkout.tip() in live.tips
        assert not any(name.endswith("release-candidate") for name in live.heads)
        assert live_remote.commits_on_no_live_ref(str(checkout.path), "HEAD", live) == []

    def test_no_answering_remote_is_a_failure_that_names_them(self, scene: Scene) -> None:
        scene.repo().break_remote()

        live = live_remote.read_live_remote(str(scene.repo().clone))

        assert "no remote answered" in live.failure
        assert live.tips == frozenset()

    def test_a_remote_that_times_out_does_not_answer(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
        command = "git ls-remote"

        def hang(**_kwargs: object) -> None:
            raise TimeoutExpired(command, live_remote.LS_REMOTE_TIMEOUT_SECONDS)

        monkeypatch.setattr(live_remote, "run_with_status", hang)

        assert "no remote answered" in live_remote.read_live_remote(str(scene.repo().clone)).failure

    def test_a_clone_without_a_remote_has_nobody_to_ask(self, scene: Scene) -> None:
        run_git(scene.repo().clone, "remote", "remove", "origin")

        assert "no remote to ask" in live_remote.read_live_remote(str(scene.repo().clone)).failure

    def test_an_answer_is_reused_only_within_the_age_the_caller_allows(self, scene: Scene) -> None:
        repo = scene.repo()
        with patch.object(live_remote, "run_with_status", wraps=live_remote.run_with_status) as asks:
            first = live_remote.read_live_remote(str(repo.clone), max_age=60)
            repo.advance_main()

            assert live_remote.read_live_remote(str(repo.clone), max_age=60) == first
            assert asks.call_count == 1
            assert live_remote.read_live_remote(str(repo.clone), max_age=0) != first
            assert asks.call_count == 2

    def test_a_commit_under_a_tip_the_clone_never_fetched_is_found_shipped(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        repo = scene.repo()
        run_git(repo.other, "fetch", "-q", "origin")
        run_git(repo.other, "checkout", "-q", "-B", "feat", "origin/feat")
        repo._write(repo.other, "more.txt", "on top\n")
        run_git(repo.other, "add", "-A")
        run_git(repo.other, "commit", "-q", "-m", "feat: on top")
        run_git(repo.other, "push", "-q", "origin", "feat")
        live = live_remote.read_live_remote(str(repo.clone))

        assert live_remote.commits_on_no_live_ref(str(checkout.path), "HEAD", live) == []


class TestTheExaminationOfIgnoredFilesIsBounded:
    def test_a_tree_past_the_bound_is_reported_not_guessed_at(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        for number in range(10):
            checkout.write(f"build-output/part-{number}.dat", "x")
        monkeypatch.setattr(working_files, "MAX_FILES_EXAMINED", 3)

        found = working_files.unproven_ignored(checkout.path)

        assert found.oversized
        assert found.unproven

    def test_what_is_under_a_rebuildable_artefact_is_never_examined(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        for number in range(10):
            checkout.write(f"node_modules/dep/part-{number}.js", "x")
        monkeypatch.setattr(working_files, "MAX_FILES_EXAMINED", 3)

        assert working_files.unproven_ignored(checkout.path) == working_files.IgnoredFiles()

    def test_an_artefact_nothing_can_rebuild_is_examined_like_any_other_directory(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        (checkout.path / "package-lock.json").unlink()
        checkout.git("rm", "-q", "--cached", "package-lock.json")
        checkout.write("node_modules/dep/index.js", "x")

        assert working_files.unproven_ignored(checkout.path).unproven == ("node_modules/dep/index.js",)


class TestCleanupProofCapture:
    def test_a_directory_the_probe_cannot_enter_is_unproven(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        locked = checkout.path / "build-output"
        locked.mkdir()
        (locked / "x.dat").write_text("x", encoding="utf-8")
        real_iterdir = working_files.Path.iterdir

        def iterdir(path: Path) -> Iterator[Path]:
            if path == locked:
                message = "unreadable fixture directory"
                raise PermissionError(message)
            return real_iterdir(path)

        monkeypatch.setattr(working_files.Path, "iterdir", iterdir)

        verdict = assess_removal(Removal(scene.repo().clone, checkout.path, "feat"))

        assert "could not be read" in verdict.sentence()
