"""A review without a ticket checkout still starts in a private directory."""

import os
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions
from django.test import TestCase

from teatree.agents.compaction_guard import CompactionGuard
from teatree.agents.review_task_checkout import provisioned_review_checkout
from teatree.agents.runner import run_agent
from teatree.agents.runner_preparation import PreparedRun
from teatree.core.models import Session, Task, Ticket
from teatree.utils.review_checkout import StaleReviewCheckoutError
from tests._git_repo import make_git_repo, run_git

_HEAD = "1f4b9c2ad0e7f61c83b25d90ac174e5f60a1b2c3"


def _task() -> Task:
    ticket = Ticket.objects.create(
        issue_url="https://github.com/souliane/teatree/pull/5782",
        role=Ticket.Role.REVIEWER,
        extra={"reviewed_sha": _HEAD},
    )
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket),
        phase="reviewing",
    )


class ReviewTaskCheckoutTest(TestCase):
    def test_scratch_cleanup_error_does_not_replace_a_recorded_outcome(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
                patch("teatree.agents.review_task_checkout.shutil.rmtree", side_effect=OSError("busy")),
                self.assertLogs("teatree.agents.review_task_checkout", level="WARNING") as logs,
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd is not None
            assert "Could not remove review scratch" in logs.output[0]

    def test_pushed_head_resume_uses_the_same_cwd(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = make_git_repo(root / "origin.git", bare=True)
            seed = make_git_repo(root / "seed")
            run_git(seed, "remote", "add", "origin", str(origin))
            run_git(seed, "push", "-q", "origin", "HEAD:refs/pull/5782/head")
            head = run_git(seed, "rev-parse", "HEAD")
            source = make_git_repo(root / "source", initial_commit=False)
            run_git(source, "remote", "add", "origin", str(origin))
            task = _task()
            task.ticket.merge_extra(set_keys={"reviewed_sha": head})
            task.ticket.refresh_from_db()
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=source),
            ):
                with provisioned_review_checkout(task, phase="reviewing") as first:
                    assert first is not None
                    assert run_git(Path(first), "rev-parse", "HEAD") == head
                with provisioned_review_checkout(task, phase="reviewing") as resumed:
                    assert resumed == first
                    assert run_git(Path(resumed), "rev-parse", "HEAD") == head

    def test_resume_uses_the_same_cwd_after_checkout_cleanup(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            child = Task.objects.create(
                ticket=task.ticket,
                session=task.session,
                parent_task=task,
                phase="reviewing",
                session_continuation=Task.SessionContinuation.PARENT,
            )
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            ):
                with provisioned_review_checkout(task, phase="reviewing") as first:
                    assert first is not None
                    assert Path(first).exists()
                with provisioned_review_checkout(child, phase="reviewing") as resumed:
                    assert resumed == first
                    assert Path(resumed).exists()
                assert not Path(first).exists()

    def test_leftover_scratch_is_replaced_for_a_retry(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            scratch = Path(tmp) / f"t3-review-task-{task.pk}"
            scratch.mkdir()
            (scratch / "stale.txt").write_text("previous attempt")
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd == str(scratch)
                assert scratch.is_dir()
                assert not (scratch / "stale.txt").exists()

    def test_registered_leftover_worktree_is_replaced_with_real_git(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = make_git_repo(root / "origin.git", bare=True)
            seed = make_git_repo(root / "seed")
            run_git(seed, "remote", "add", "origin", str(origin))
            run_git(seed, "push", "-q", "origin", "HEAD:refs/pull/5782/head")
            head = run_git(seed, "rev-parse", "HEAD")
            source = make_git_repo(root / "source", initial_commit=False)
            run_git(source, "remote", "add", "origin", str(origin))
            run_git(source, "fetch", "-q", "origin", "refs/pull/5782/head")
            task = _task()
            task.ticket.merge_extra(set_keys={"reviewed_sha": head})
            task.ticket.refresh_from_db()
            scratch = root / f"t3-review-task-{task.pk}"
            scratch.mkdir()
            run_git(source, "worktree", "add", "-q", "--detach", str(scratch / "head"), head)
            (scratch / "stale.txt").write_text("previous attempt")

            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=source),
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd == str(scratch / "head")
                assert run_git(Path(cwd), "rev-parse", "HEAD") == head
                assert not (scratch / "stale.txt").exists()

    def test_second_level_continuation_uses_the_original_cwd(self) -> None:
        with TemporaryDirectory() as tmp:
            root = _task()
            child = Task.objects.create(
                ticket=root.ticket,
                session=root.session,
                parent_task=root,
                phase="reviewing",
                session_continuation=Task.SessionContinuation.PARENT,
            )
            grandchild = Task.objects.create(
                ticket=root.ticket,
                session=root.session,
                parent_task=child,
                phase="reviewing",
                session_continuation=Task.SessionContinuation.PARENT,
            )
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            ):
                with provisioned_review_checkout(root, phase="reviewing") as first:
                    assert first is not None
                with provisioned_review_checkout(grandchild, phase="reviewing") as resumed:
                    assert resumed == first

    def test_review_checkout_removes_runtime_clone_from_allowed_dirs(self) -> None:
        prepared = PreparedRun(
            prompt="review",
            options=ClaudeAgentOptions(cwd="/runtime", add_dirs=["/runtime", "/runtime/skills", "/handoff"]),
            compaction_guard=CompactionGuard(),
            skill_assurance={
                "requested": [],
                "found": [],
                "injected": [],
                "explicit_load": [],
                "missing": [],
                "evidence": [],
                "observed_loads": [],
                "status": "unverified",
            },
        )

        isolated = prepared.with_review_checkout("/review")

        assert isolated.options.cwd == "/review"
        assert isolated.options.add_dirs == ["/review", "/handoff"]

    def test_preflight_refusal_does_not_provision_checkout(self) -> None:
        task = _task()
        with (
            patch("teatree.agents.runner.pre_harness_refusal", return_value="preflight refused"),
            patch("teatree.agents.runner.provisioned_review_checkout", side_effect=AssertionError("provisioned")),
        ):
            attempt = run_agent(task, phase="reviewing", overlay_skill_metadata={})
        assert attempt.error == "preflight refused"

    def test_failed_checkout_removal_reports_the_leftover_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=Path(tmp)),
                patch("teatree.agents.review_task_checkout.add_review_worktree_at_head", return_value=tmp),
                patch("teatree.agents.review_task_checkout.worktree_remove", return_value=False),
                self.assertLogs("teatree.agents.review_task_checkout", level="WARNING") as logs,
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd == tmp
            assert "Could not remove review checkout" in logs.output[0]

    def test_no_source_clone_uses_a_private_scratch_directory_and_removes_it(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd is not None
                path = Path(cwd)
                assert path.is_dir()
                assert path.is_relative_to(Path(tmp))
                assert not (path / ".git").exists()
            assert not path.exists()

    def test_unfetchable_head_uses_the_private_scratch_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=Path(tmp)),
                patch(
                    "teatree.agents.review_task_checkout.add_review_worktree_at_head",
                    side_effect=StaleReviewCheckoutError("head changed"),
                ),
                provisioned_review_checkout(task, phase="reviewing") as cwd,
            ):
                assert cwd is not None
                assert Path(cwd).is_dir()
                assert not (Path(cwd) / ".git").exists()

    def test_unavailable_checkout_uses_private_scratch_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            task = _task()
            for error in (OSError("git unavailable"), TimeoutExpired(["git", "fetch"], 120)):
                with (
                    self.subTest(error=type(error).__name__),
                    patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": tmp}),
                    patch("teatree.core.worktree.clone_paths.matching_clone", return_value=Path(tmp)),
                    patch("teatree.agents.review_task_checkout.add_review_worktree_at_head", side_effect=error),
                    provisioned_review_checkout(task, phase="reviewing") as cwd,
                ):
                    assert cwd is not None
                    assert Path(cwd).is_dir()
                    assert not (Path(cwd) / ".git").exists()

    def test_non_review_phase_keeps_its_existing_cwd_resolution(self) -> None:
        task = _task()
        with (
            patch("teatree.agents.review_task_checkout._resolve_task_cwd", side_effect=AssertionError("resolved")),
            provisioned_review_checkout(task, phase="coding") as cwd,
        ):
            assert cwd is None
