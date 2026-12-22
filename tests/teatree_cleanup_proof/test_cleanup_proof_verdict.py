"""Verdicts the entry-point scenarios reach only rarely: each reason the proof can give for keeping a checkout."""

import sys

import pytest

from teatree.cleanup_proof import call_sites, capture, live_remote, removal_verdict, working_files
from teatree.cleanup_proof.removal_verdict import Removal, assess_removal
from teatree.core.models import Ticket, Worktree
from teatree.utils.run import CommandFailedError
from tests._cleanup_proof_kit import Scene, run_git

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _verdict(scene: Scene, checkout, **kwargs) -> str:
    return assess_removal(
        Removal(scene.repo().clone, checkout.path, checkout.branch, checkout.row), **kwargs
    ).sentence()


class TestWhatTheCommitsDecide:
    def test_a_default_branch_that_only_fast_forwarded_to_a_commit_the_clone_holds_is_refreshed(
        self, scene: Scene
    ) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)
        scene.repo().fast_forward_main_to_a_squash_of("feat")
        scene.repo().delete_remote_branch("feat")

        assert scene.reap(checkout).action == "wiped"

    def test_a_default_branch_the_remote_did_not_return_proves_nothing(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout()
        monkeypatch.setattr(live_remote, "read_live_remote", lambda *_a, **_k: live_remote.LiveRemote())

        assert _verdict(scene, checkout)

    def test_a_commit_listing_git_refuses_is_a_reason_not_a_crash(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)

        def refuse(*_args: object, **_kwargs: object) -> list[str]:
            raise CommandFailedError(["git", "log"], 128, "", "bad object")

        monkeypatch.setattr(live_remote, "commits_on_no_live_ref", refuse)

        assert _verdict(scene, checkout)

    def test_every_commit_is_unshipped_when_the_remote_returned_no_tip(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        shipped = live_remote.commits_on_no_live_ref(str(checkout.path), "HEAD", live_remote.LiveRemote())

        assert len(shipped) == 2


class TestWhatTheFilesDecide:
    def test_plain_cached_entries_need_no_per_file_object_reads(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(push=True)
        per_file_reads: list[tuple[str, ...]] = []
        real_run_strict = working_files.git.run_strict

        def record_run_strict(*, repo: str, args: list[str]) -> str:
            if args[0] in {"hash-object", "rev-parse"}:
                per_file_reads.append(tuple(args))
            return real_run_strict(repo=repo, args=args)

        monkeypatch.setattr(working_files.git, "run_strict", record_run_strict)

        assert working_files.changed_paths(checkout.path, "HEAD") == []
        assert per_file_reads == []

    def test_an_unborn_head_has_no_commits_to_read(self, scene: Scene) -> None:
        unborn = scene.workspace / "unborn"
        unborn.mkdir()
        run_git(unborn, "init", "-q", "-b", "main")

        verdict = assess_removal(Removal(scene.repo().clone, unborn, "feat"))

        assert not verdict.admissible

    def test_a_tree_past_the_bound_keeps_the_checkout(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
        checkout = scene.checkout(push=True)
        for number in range(6):
            checkout.write(f"build-output/part-{number}.dat", "x")
        monkeypatch.setattr(working_files, "MAX_FILES_EXAMINED", 2)

        verdict = assess_removal(Removal(scene.repo().clone, checkout.path, checkout.branch, checkout.row))

        assert "ignored-tree-too-large" in verdict.reason_codes
        assert working_files.unproven_ignored(checkout.path).oversized

    def test_bytecode_with_no_source_beside_it_is_still_regenerable(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("stray.pyc", "x")
        checkout.write("gone/__pycache__/deleted.cpython-312.pyc", "x")

        assert working_files.unproven_ignored(checkout.path).unproven == ()


class TestWhatTheTicketsDecide:
    def test_a_sibling_row_whose_clone_cannot_be_found_cannot_be_asked_about(self, scene: Scene) -> None:
        ticket = scene.ticket()
        checkout = scene.checkout(push=True)
        scene.track(checkout, ticket=ticket)
        Worktree.objects.create(overlay="no-such-overlay", ticket=ticket, repo_path="ghost", branch="feat", extra={})

        assert _verdict(scene, checkout)

    def test_a_checkout_with_a_row_but_no_directory_is_judged_by_its_branch(self, scene: Scene) -> None:
        checkout = scene.checkout()
        scene.track(checkout)
        run_git(scene.repo().clone, "worktree", "remove", "--force", str(checkout.path))

        verdict = assess_removal(Removal(scene.repo().clone, None, checkout.branch, checkout.row))

        assert not verdict.admissible

    def test_commits_of_its_own_on_a_ticket_in_flight_are_not_a_fresh_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout, state=Ticket.State.WORK_STARTED)

        assert assess_removal(Removal(scene.repo().clone, checkout.path, checkout.branch, checkout.row)).admissible

    def test_a_forge_record_of_the_merged_tip_makes_it_more_than_a_fresh_checkout(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = scene.checkout(commits=0)
        scene.track(checkout, state=Ticket.State.WORK_STARTED)
        assert not assess_removal(Removal(scene.repo().clone, checkout.path, checkout.branch, checkout.row)).admissible
        monkeypatch.setattr(removal_verdict, "forge_merged_tip_captured", lambda *_a: True)

        assert assess_removal(Removal(scene.repo().clone, checkout.path, checkout.branch, checkout.row)).admissible


class TestWhatTheRowsShare:
    def test_sibling_rows_receive_one_ticket_scoped_database_name_when_provisioned(self, scene: Scene) -> None:
        ticket = scene.ticket()
        rows = [
            Worktree.objects.create(overlay="no-such-overlay", ticket=ticket, repo_path=name, branch="feat")
            for name in ("a", "b")
        ]

        for row in rows:
            row.provision()
            row.save()

        assert {row.db_name for row in rows} == {f"wt_{ticket.pk}"}


class TestRegenerableIgnoredFileShapes:
    def test_pytest_rewritten_bytecode_beside_its_source_is_regenerable(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(f"pkg/__pycache__/mod.{sys.implementation.cache_tag}-pytest-9.0.2.pyc", "bytecode")

        assert working_files.unproven_ignored(checkout.path).unproven == ()

    def test_an_individually_listed_file_under_a_tagged_cache_is_regenerable(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("cache/CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55\n")
        checkout.git("add", "cache/CACHEDIR.TAG")
        checkout.git("commit", "-q", "-m", "test: cache tag")
        checkout.write("cache/result.local", "cache")

        assert working_files.unproven_ignored(checkout.path).unproven == ()

    def test_a_checkout_that_is_gone_is_judged_by_the_branch_its_row_names(self, scene: Scene) -> None:
        checkout = scene.checkout()
        row = scene.track(checkout)
        run_git(scene.repo().clone, "worktree", "remove", "--force", str(checkout.path))

        assert call_sites.row_refusal(row, scene.workspace)


_TOOL_OUTPUT = (
    "pkg/__pycache__/mod.cpython-312.pyc",
    "old/__pycache__/removed.cpython-313.pyc",
    ".coverage",
    ".coverage.worker-3.12345",
    "sub/.coverage",
    ".pytest_cache/v/cache/lastfailed",
    ".ruff_cache/0.9.0/123",
    ".mypy_cache/3.13/mod.data.json",
    ".t3-cache/run.log",
)


class TestToolOutputNeverKeepsACheckout:
    def test_a_pushed_checkout_holding_only_tool_output_may_be_removed(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        for name in _TOOL_OUTPUT:
            checkout.write(name, "regenerated by the next run")

        assert working_files.unproven_ignored(checkout.path).unproven == ()
        assert _verdict(scene, checkout) == ""

    def test_one_untracked_file_still_keeps_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        for name in _TOOL_OUTPUT:
            checkout.write(name, "regenerated by the next run")
        checkout.write("draft-notes.md", "work nobody committed")

        assert "draft-notes.md" in _verdict(scene, checkout)

    def test_one_ignored_file_no_rule_recreates_still_keeps_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(".coverage", "regenerated by the next run")
        checkout.write("notes.txt", "kept out of git on purpose")

        assert working_files.unproven_ignored(checkout.path).unproven == ("notes.txt",)
        assert "nothing regenerates" in _verdict(scene, checkout)

    def test_an_unpushed_commit_still_keeps_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(".t3-cache/run.log", "regenerated by the next run")
        checkout.commit("later.txt", "committed, never pushed\n", "feat: later")

        assert _verdict(scene, checkout) != ""


class TestTheCaptureWhenGitCannotHelp:
    def test_an_unborn_head_is_unreadable_not_empty(self, scene: Scene) -> None:
        unborn = scene.workspace / "unborn"
        unborn.mkdir()
        run_git(unborn, "init", "-q", "-b", "main")

        assert capture.probe_what_the_proof_judges(unborn).unreadable

    def test_a_failing_read_is_unreadable_not_a_crash(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
        checkout = scene.checkout(push=True)

        def refuse(*_args: object) -> list[str]:
            raise CommandFailedError(["git", "diff"], 128, "", "boom")

        monkeypatch.setattr(working_files, "changed_paths", refuse)

        assert capture.probe_what_the_proof_judges(checkout.path).unreadable
