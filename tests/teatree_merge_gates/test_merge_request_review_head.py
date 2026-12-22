import logging
import os
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents import harness as harness_mod
from teatree.agents import runner as runner_mod
from teatree.agents import skill_assurance as skill_assurance_mod
from teatree.agents import skill_injection as skill_injection_mod
from teatree.agents.runner import run_agent
from teatree.core.backend_protocols import PrMergeState
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE, LiveHeadRead
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_UNRECORDABLE_PREFIX
from teatree.core.models import AutoReviewDispatch, DeferredQuestion, RedMrFixAttempt, Session, Task, Ticket, Worktree
from teatree.merge_gates.merge_request_review_head import hold_or_arm_review
from teatree.skill_support import index as skill_index

_SLUG = "example-group/tooling/example-factory"
_PR_ID = 7
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_FORGE_URL = f"https://gitlab.com/{_SLUG}.git"
_MARKER = "own-mr-review-held:"
_GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_GIT_ENV)
    return done.stdout.strip()


class _HarnessOpenedError(AssertionError):
    pass


@dataclass
class _Forge:
    head: str
    state: str = "OPENED"
    checks: str = "green"
    reads: int = 0

    def live_head_read(self) -> LiveHeadRead:
        self.reads += 1
        return LiveHeadRead.of(self.head)

    def pr_merge_state(self) -> PrMergeState:
        self.reads += 1
        return PrMergeState(state=self.state, merge_commit_oid="")

    def required_checks_status(self) -> str:
        self.reads += 1
        return self.checks


class _MergeRequestClone:
    """A real bare origin publishing the merge request head ref, and a worktree clone of its branch."""

    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self.work = root / "work"
        self._seed = root / "seed"
        self._global_config = root / "home" / ".gitconfig"
        self._global_config.parent.mkdir()
        self.point_the_forge_at(self.origin)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=_GIT_ENV)
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self._seed)], check=True, env=_GIT_ENV)
        _git(self._seed, "remote", "add", "origin", str(self.origin))
        (self._seed / "app.py").write_text("print('base')\n", encoding="utf-8")
        _git(self._seed, "add", "app.py")
        self.head = self._publish("base")
        _git(self._seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        subprocess.run(["git", "clone", "-q", "-b", "feat", str(self.origin), str(self.work)], check=True, env=_GIT_ENV)
        _git(self.work, "config", "remote.origin.url", _FORGE_URL)

    def point_the_forge_at(self, target: Path) -> None:
        self._global_config.write_text(f'[url "{target}"]\n\tinsteadOf = {_FORGE_URL}\n', encoding="utf-8")

    def _publish(self, subject: str, *, add: str = "") -> str:
        if add:
            (self._seed / add).write_text("pushed\n", encoding="utf-8")
            _git(self._seed, "add", add)
        _git(self._seed, "commit", "-q", "--allow-empty", "-m", subject)
        head = _git(self._seed, "rev-parse", "HEAD")
        _git(self._seed, "push", "-q", "origin", f"HEAD:refs/merge-requests/{_PR_ID}/head", "HEAD:refs/heads/feat")
        return head

    def forge_moves_on(self, *, add: str = "") -> str:
        self.head = self._publish("pushed from elsewhere", add=add)
        return self.head

    def commit_locally(self, subject: str) -> str:
        _git(self.work, "commit", "-q", "--allow-empty", "-m", subject)
        return _git(self.work, "rev-parse", "HEAD")

    def commit_file_locally(self, name: str, text: str, *, author: str = "t") -> str:
        (self.work / name).write_text(text, encoding="utf-8")
        _git(self.work, "add", name)
        _git(
            self.work,
            "-c",
            f"user.name={author}",
            "commit",
            "-q",
            f"--author={author} <{author}@example.test>",
            "-m",
            name,
        )
        return _git(self.work, "rev-parse", "HEAD")

    def forge_carries_the_same_patch(self, name: str, text: str) -> str:
        (self._seed / name).write_text(text, encoding="utf-8")
        _git(self._seed, "add", name)
        self.head = self._publish(f"the same fix, committed elsewhere: {name}")
        return self.head

    def edit_tracked(self) -> None:
        (self.work / "app.py").write_text("print('edited')\n", encoding="utf-8")

    def head_of_worktree(self) -> str:
        return _git(self.work, "rev-parse", "HEAD")


@pytest.mark.usefixtures("cold_config_store")
class _OwnMergeRequestReview(TestCase):
    """Drives ``run_agent`` for a reviewing task, with the harness replaced by a double that records its opening."""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clone = _MergeRequestClone(Path(directory.name))
        self.enterContext(patch.dict(os.environ, {"HOME": str(Path(directory.name) / "home")}))
        self.forge = _Forge(head=self.clone.head)
        self.spawned: list[object] = []
        for_ref = patch.object(CodeHostQuery, "for_ref", side_effect=lambda _ref, **_kwargs: self.forge)
        self.for_ref = for_ref.start()
        self.addCleanup(for_ref.stop)

    def _author_ticket(self, *, extra: dict[str, object] | None = None) -> Ticket:
        ticket = Ticket.objects.create(
            issue_url=_MR_URL,
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            short_description="The widget rollout plan",
            extra=extra or {},
        )
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=ticket,
            repo_path=_SLUG,
            branch="feat",
            extra={"worktree_path": str(self.clone.work)},
        )
        return ticket

    @staticmethod
    def _task(ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        return Task.objects.create(ticket=ticket, session=session, phase="reviewing")

    def _run(self, task: Task) -> Task:
        def _open(*, options: object = None, **_: object) -> object:
            self.spawned.append(options)
            raise _HarnessOpenedError

        with TemporaryDirectory() as directory:
            for name in (
                "code-review",
                "interactive",
                "internals",
                "slack-formatting",
                "rules",
                "platforms",
                "review",
                "code",
                "ac-python",
                "ac-django",
            ):
                skill = Path(directory) / name / "SKILL.md"
                skill.parent.mkdir()
                skill.write_text(f"# {name}\n", encoding="utf-8")
            with (
                patch.object(runner_mod.shutil, "which", return_value="/usr/bin/claude"),
                patch.object(harness_mod, "ClaudeSDKClient", _open),
                patch.object(skill_injection_mod, "harness_skills_dirs", return_value=[Path(directory)]),
                patch.object(skill_assurance_mod, "harness_skills_dirs", return_value=[Path(directory)]),
                patch.object(skill_index, "install_roots", return_value=[Path(directory)]),
                suppress(_HarnessOpenedError),
            ):
                run_agent(task, phase="reviewing", overlay_skill_metadata={})
        task.refresh_from_db()
        return task

    def _dispatch(self, ticket: Ticket) -> Task:
        return self._run(self._task(ticket))

    @staticmethod
    def _owner_questions() -> list[DeferredQuestion]:
        return list(
            DeferredQuestion.objects.filter(
                audience=DeferredQuestion.Audience.ADMIN_QUESTION, dedupe_marker__startswith=_MARKER
            )
        )

    @staticmethod
    def _armed_head(ticket: Ticket) -> str:
        ticket.refresh_from_db()
        return str((ticket.extra or {}).get("reviewed_sha", ""))

    def _assert_held(self, task: Task, ticket: Ticket) -> None:
        assert self.spawned == [], "an unlanded review must never open the harness"
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > timezone.now() + timedelta(minutes=10)
        assert self._armed_head(ticket) == ""

    @staticmethod
    def _held_summary(task: Task) -> str:
        return str(task.attempts.order_by("-pk").first().result["summary"])


class TestAnInSyncWorktreeIsReviewedAtTheForgeHead(_OwnMergeRequestReview):
    def test_a_clean_worktree_at_the_forge_head_arms_that_head_and_opens_the_harness(self) -> None:
        ticket = self._author_ticket()

        self._dispatch(ticket)

        assert self.spawned, "a head the worktree and the forge share must be reviewed"
        assert self._armed_head(ticket) == self.clone.head

    def test_pending_ci_still_arms_the_head(self) -> None:
        self.forge.checks = "pending"
        ticket = self._author_ticket()

        self._dispatch(ticket)

        assert self.spawned
        assert self._armed_head(ticket) == self.clone.head

    def test_a_stale_head_from_an_earlier_review_is_replaced_by_the_current_one(self) -> None:
        ticket = self._author_ticket(extra={"reviewed_sha": "0" * 40})

        self._dispatch(ticket)

        assert self._armed_head(ticket) == self.clone.head


class TestAnUnlandedWorktreeIsHeldAndTheOwnerAskedOnce(_OwnMergeRequestReview):
    def test_an_unpushed_commit_holds_the_review_and_asks_the_owner_once(self) -> None:
        ticket = self._author_ticket()
        self.clone.commit_locally("fix(gating): checkout gating")

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        [question] = self._owner_questions()
        assert "1 unpushed commit(s)" in question.evidence["checked"][1]
        summary = self._held_summary(task)
        assert "fix(gating): checkout gating" in summary
        assert str(self.clone.work) in summary
        assert self.clone.head[:12] in summary

    def test_the_same_state_checked_again_adds_neither_a_question_nor_an_attempt(self) -> None:
        ticket = self._author_ticket()
        self.clone.commit_locally("fix(gating): checkout gating")
        task = self._dispatch(ticket)
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        task.refresh_from_db()

        self._run(task)

        assert len(self._owner_questions()) == 1
        assert task.attempts.count() == 1
        assert self.spawned == []

    def test_a_new_unlanded_state_asks_once_more_and_an_answered_question_is_not_resurrected(self) -> None:
        ticket = self._author_ticket()
        self.clone.commit_locally("first")
        task = self._dispatch(ticket)
        [first] = self._owner_questions()
        DeferredQuestion.objects.filter(pk=first.pk).update(answered_at=timezone.now())
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        self._run(Task.objects.get(pk=task.pk))
        assert len(self._owner_questions()) == 1

        self.clone.commit_locally("second")
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        self._run(Task.objects.get(pk=task.pk))

        assert len(self._owner_questions()) == 2

    def test_tracked_uncommitted_changes_hold_the_review_and_name_the_path(self) -> None:
        ticket = self._author_ticket()
        self.clone.edit_tracked()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        [question] = self._owner_questions()
        assert "1 tracked change(s)" in question.evidence["checked"][1]
        assert "app.py" in self._held_summary(task)

    def test_a_diverged_worktree_is_held_and_the_owner_is_told_to_merge_never_rebase(self) -> None:
        ticket = self._author_ticket()
        self.clone.commit_locally("local only")
        self.forge.head = self.clone.forge_moves_on()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        [question] = self._owner_questions()
        assert "never rebase" in question.evidence["why"]


class TestLocalCommitsTheForgeHeadAlreadyHoldsAreDropped(_OwnMergeRequestReview):
    def test_a_patch_equivalent_local_commit_is_dropped_the_flag_cleared_and_the_new_head_reviewed(self) -> None:
        ticket = self._author_ticket(extra={"unpublished_checkout": "2 commit(s) of feat are on no remote"})
        self.clone.commit_file_locally("fix.py", "print('fixed')\n")
        self.forge.head = self.clone.forge_carries_the_same_patch("fix.py", "print('fixed')\n")

        self._dispatch(ticket)

        assert self.clone.head_of_worktree() == self.forge.head
        assert self._armed_head(ticket) == self.forge.head
        assert "unpublished_checkout" not in (ticket.extra or {})
        assert self._owner_questions() == []
        assert self.spawned

    def test_a_bot_named_commit_the_forge_head_does_not_hold_keeps_the_hold(self) -> None:
        ticket = self._author_ticket()
        local = self.clone.commit_file_locally("fix.py", "print('only here')\n", author="factory-bot")

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self.clone.head_of_worktree() == local
        [question] = self._owner_questions()
        assert "1 unpushed commit(s)" in question.evidence["checked"][1]

    def test_an_empty_local_commit_is_never_taken_for_one_the_forge_head_holds(self) -> None:
        ticket = self._author_ticket()
        local = self.clone.commit_locally("local only, no change")
        self.forge.head = self.clone.forge_moves_on()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self.clone.head_of_worktree() == local

    def test_a_contained_commit_under_uncommitted_changes_is_never_moved(self) -> None:
        ticket = self._author_ticket()
        local = self.clone.commit_file_locally("fix.py", "print('fixed')\n")
        self.forge.head = self.clone.forge_carries_the_same_patch("fix.py", "print('fixed')\n")
        self.clone.edit_tracked()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self.clone.head_of_worktree() == local


class TestACleanWorktreeBehindTheForgeIsFastForwarded(_OwnMergeRequestReview):
    def test_the_worktree_is_moved_to_the_forge_head_and_that_head_is_armed(self) -> None:
        old_head = self.clone.head_of_worktree()
        newer = self.clone.forge_moves_on()
        self.forge.head = newer
        ticket = self._author_ticket()

        self._dispatch(ticket)

        assert self.clone.head_of_worktree() == newer != old_head
        assert self._armed_head(ticket) == newer
        assert self.spawned


class TestARedHeadIsNotReviewed(_OwnMergeRequestReview):
    def test_red_ci_without_a_spent_fix_holds_quietly(self) -> None:
        self.forge.checks = "failed"
        ticket = self._author_ticket()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self._owner_questions() == []

    def test_red_ci_whose_one_fix_attempt_is_spent_asks_the_owner_once(self) -> None:
        self.forge.checks = "failed"
        RedMrFixAttempt.objects.create(pr_url=_MR_URL, head_sha=self.clone.head, kind=RedMrFixAttempt.Kind.CI_RED)
        ticket = self._author_ticket()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        [question] = self._owner_questions()
        assert question.evidence["checked"][1].startswith("The one automatic fix attempt")
        assert self.clone.head[:12] in self._held_summary(task)

    def test_red_ci_with_a_fix_run_still_active_does_not_ask(self) -> None:
        self.forge.checks = "failed"
        RedMrFixAttempt.objects.create(pr_url=_MR_URL, head_sha=self.clone.head, kind=RedMrFixAttempt.Kind.CI_RED)
        ticket = self._author_ticket()
        Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="debugging"),
            phase="debugging",
            status=Task.Status.PENDING,
        )

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self._owner_questions() == []

    def test_unreadable_ci_holds_without_asking(self) -> None:
        self.forge.checks = "unreadable"
        ticket = self._author_ticket()

        task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self._owner_questions() == []


class TestAnUnverifiableForgeStampsNothing(_OwnMergeRequestReview):
    def test_an_unreadable_forge_head_holds_without_a_stamp_or_a_question_and_warns(self) -> None:
        self.forge.head = HEAD_SHA_UNREADABLE
        ticket = self._author_ticket()

        with self.assertLogs("teatree.merge_gates.merge_request_review_head", level=logging.WARNING):
            task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self._owner_questions() == []

    def test_a_merge_state_the_forge_did_not_return_holds_without_a_stamp(self) -> None:
        self.forge.state = ""
        ticket = self._author_ticket()

        with self.assertLogs("teatree.merge_gates.merge_request_review_head", level=logging.WARNING):
            task = self._dispatch(ticket)

        self._assert_held(task, ticket)

    def test_a_worktree_that_cannot_fetch_the_merge_request_head_holds_without_a_stamp(self) -> None:
        self.clone.point_the_forge_at(self.clone.work / "missing")
        ticket = self._author_ticket()

        with self.assertLogs("teatree.merge_gates.merge_request_review_head", level=logging.WARNING):
            task = self._dispatch(ticket)

        self._assert_held(task, ticket)
        assert self._owner_questions() == []

    def test_a_fast_forward_git_refuses_holds_without_a_stamp(self) -> None:
        self.forge.head = self.clone.forge_moves_on(add="new.txt")
        (self.clone.work / "new.txt").write_text("untracked and in the way\n", encoding="utf-8")
        ticket = self._author_ticket()

        with self.assertLogs("teatree.merge_gates.merge_request_review_head", level=logging.WARNING):
            task = self._dispatch(ticket)

        self._assert_held(task, ticket)

    def test_a_forge_that_raises_is_logged_and_left_to_the_core_hold(self) -> None:
        def _boom(*_: object) -> object:
            msg = "forge down"
            raise RuntimeError(msg)

        self.for_ref.side_effect = _boom
        ticket = self._author_ticket()

        with self.assertLogs("teatree.merge_gates.merge_request_review_head", level=logging.ERROR):
            task = self._dispatch(ticket)

        assert self.spawned == []
        assert task.status == Task.Status.PENDING
        assert "the forge did not answer" in self._held_summary(task)
        assert self._owner_questions() == []


class TestEverythingElseKeepsTheCoreBehaviour(_OwnMergeRequestReview):
    def test_a_merge_request_that_is_no_longer_open_is_left_to_the_core_refusal(self) -> None:
        self.forge.state = "CLOSED"
        ticket = self._author_ticket()

        task = self._dispatch(ticket)

        assert self.spawned == []
        assert task.attempts.excluding_parks().get().error.startswith(REVIEW_UNRECORDABLE_PREFIX)
        assert self._armed_head(ticket) == ""

    def test_a_phase_that_records_no_verdict_is_never_judged(self) -> None:
        task = self._task(self._author_ticket())

        assert hold_or_arm_review(task, phase="coding") is None
        assert self.for_ref.call_count == 0

    def test_a_reviewer_ticket_without_a_head_is_still_refused(self) -> None:
        ticket = Ticket.objects.create(issue_url=_MR_URL, overlay="t3-teatree", role=Ticket.Role.REVIEWER)

        task = self._dispatch(ticket)

        assert self.spawned == []
        assert task.attempts.excluding_parks().get().error.startswith(REVIEW_UNRECORDABLE_PREFIX)
        assert self.for_ref.call_count == 0

    def test_an_author_ticket_keyed_by_an_issue_never_reads_the_forge(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=f"https://gitlab.com/{_SLUG}/-/work_items/401", overlay="t3-teatree", role=Ticket.Role.AUTHOR
        )

        self._dispatch(ticket)

        assert self.spawned
        assert self.for_ref.call_count == 0

    def test_a_task_carrying_an_auto_review_dispatch_is_not_judged_here(self) -> None:
        ticket = self._author_ticket()
        task = self._task(ticket)
        AutoReviewDispatch.objects.create(task=task, slug=_SLUG, pr_id=_PR_ID, head_sha=self.clone.head, pr_url=_MR_URL)

        self._run(task)

        assert self.for_ref.call_count == 0
