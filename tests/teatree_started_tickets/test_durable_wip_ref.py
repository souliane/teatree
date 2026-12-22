"""Whatever way a run ends, what its checkout holds reaches the remote under a kept ref and the next run is told."""

import filecmp
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agents.interrupted_work import keep_interrupted_work
from teatree.agents.previous_attempt_carryover import previous_attempt_lines
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_refs import BranchRef
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX
from teatree.core.models.worktree_occupancy import acquire
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_writer.rules.push_arguments import rescue_refs, wip_refs
from teatree.loop.queue_drain import drain_ready_batch
from teatree.started_tickets import interrupted_push, push_job, stranded
from tests._declared_repos import declaring
from tests._stranded_fixtures import BRANCH, Slot, git, record_checkout, stand_no_worker_up
from tests.teatree_started_tickets.test_started_tickets import _started

KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"
ENDINGS = {
    "success": (0, ""),
    "refusal": (0, "missing required evidence for phase 'coding'"),
    "crash": (1, "RuntimeError: the harness stopped answering"),
    "park": (0, f"{CHECKPOINT_PARKED_PREFIX}checkpoint: draining"),
    "deploy interruption": (1, KILLED),
}


def _ended(ticket: Ticket, ending: str = "crash") -> Task:
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="coding"),
        phase="coding",
        status=Task.Status.COMPLETED,
    )
    exit_code, error = ENDINGS[ending]
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=exit_code, error=error)
    return task


class _RunEnded(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        git("config", "user.name", "t", cwd=self.slot.path)
        git("config", "user.email", "t@example.test", cwd=self.slot.path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _ticket(self, number: int) -> Ticket:
        ticket = _started(number, state=Ticket.State.PLAN_RECORDED)
        record_checkout(ticket, self.slot)
        return ticket

    def _dirty(self) -> None:
        (self.slot.path / "work.txt").write_text("edited and not committed\n")
        (self.slot.path / "draft.txt").write_text("never added\n")

    def _checkout_state(self) -> tuple[str, str, str]:
        at = self.slot.path
        return self.slot.local_head, git("status", "--porcelain", cwd=at), git("rev-parse", "HEAD", cwd=at)

    def _rescued(self) -> dict[str, str]:
        listed = git("for-each-ref", "--format=%(refname) %(objectname)", rescue_refs(), cwd=self.slot.origin)
        return dict(line.split() for line in listed.splitlines())

    def _kept_in_the_clone_only(self, number: int) -> bool:
        task = _ended(self._ticket(number))

        keep_interrupted_work(task, after_attempt=0)
        drain_ready_batch(max_jobs=10)

        local = git("for-each-ref", "--format=%(refname)", rescue_refs(), cwd=self.slot.path).splitlines()
        recorded = list(task.attempts.values_list("kept_ref", "pushed_sha"))
        return self._rescued() == {} and len(local) == 1 and recorded == [(local[0], "")]

    def _flagged_line(self) -> str:
        return "api_" + "token=" + "Zq7" * 8 + "\n"


class TestTheWorkOfEveryRunIsKept(_RunEnded):
    def test_a_killed_run_leaves_its_whole_tree_on_the_remote_and_its_checkout_as_it_was(self) -> None:
        task = _ended(self._ticket(1970), "deploy interruption")
        self._dirty()
        before = self._checkout_state()

        keep_interrupted_work(task, after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [(ref, sha)] = self._rescued().items()
        restored = self.root / "restored"
        git("clone", "-q", str(self.slot.origin), str(restored), cwd=self.root)
        git("checkout", "-q", sha, cwd=restored)
        compared = filecmp.dircmp(self.slot.path, restored, ignore=[".git"])
        assert (compared.left_only, compared.right_only, compared.diff_files) == ([], [], [])
        assert git("rev-parse", f"{sha}^", cwd=restored) == before[0]
        assert self._checkout_state() == before
        assert not git("for-each-ref", rescue_refs(), cwd=self.slot.path)
        assert list(task.attempts.exclude(kept_ref="").values_list("kept_ref", "pushed_sha")) == [(ref, sha)]

    def test_every_way_a_run_ends_leaves_the_rescue_ref(self) -> None:
        self._dirty()

        for number, ending in enumerate(ENDINGS, start=1971):
            with self.subTest(ending):
                keep_interrupted_work(_ended(self._ticket(number), ending), after_attempt=0)
                drain_ready_batch(max_jobs=10)

                assert any(ref.startswith(f"{wip_refs()}{Ticket.objects.latest('pk').pk}-") for ref in self._rescued())

    def test_kept_work_reaches_the_remote_on_one_rescue_ref_that_opens_no_merge_request(self) -> None:
        task = _ended(self._ticket(1990))
        self._dirty()
        branches_before = git("for-each-ref", "--format=%(refname)", "refs/heads/", cwd=self.slot.origin).splitlines()
        real = push_job.push_branch
        pushes: list[dict[str, object]] = []

        def recording(**given: object) -> PushOutcome:
            pushes.append(given)
            return real(**given)

        with patch.object(push_job, "push_branch", side_effect=recording):
            keep_interrupted_work(task, after_attempt=0)
            drain_ready_batch(max_jobs=10)

        [(ref, _sha)] = self._rescued().items()
        branches_after = git("for-each-ref", "--format=%(refname)", "refs/heads/", cwd=self.slot.origin).splitlines()
        assert set(branches_after) - set(branches_before) == {ref}
        assert [
            given["ship_opens_pr"]
            for given in pushes
            if isinstance(branch := given["branch"], BranchRef) and f"refs/heads/{branch.name}" == ref
        ] == [False]

    def test_the_rescue_ref_lands_while_the_next_run_holds_the_checkout(self) -> None:
        ticket = self._ticket(1980)
        self._dirty()
        keep_interrupted_work(_ended(ticket), after_attempt=0)
        acquire(Worktree.objects.get(ticket=ticket), holder="task:9999", holder_session="the-next-run")

        drain_ready_batch(max_jobs=10)

        assert len(self._rescued()) == 1

    def test_the_next_run_is_told_the_ref_and_the_sha(self) -> None:
        task = _ended(self._ticket(1981))
        self._dirty()

        keep_interrupted_work(task, after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [(ref, sha)] = self._rescued().items()
        told = " ".join(previous_attempt_lines(task))
        assert ref in told
        assert sha in told

    def test_an_unrecorded_kill_is_stamped_on_the_attempt_recorded_after_it(self) -> None:
        ticket = self._ticket(1982)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="coding"),
            phase="coding",
            status=Task.Status.COMPLETED,
        )
        self._dirty()

        keep_interrupted_work(task, after_attempt=0)
        late = TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=KILLED)
        drain_ready_batch(max_jobs=10)

        assert list(task.attempts.exclude(kept_ref="").values_list("pk", "kept_ref", "pushed_sha")) == [
            (late.pk, *next(iter(self._rescued().items())))
        ]

    def test_a_clean_and_published_checkout_writes_no_ref_and_no_job(self) -> None:
        ticket = self._ticket(1983)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        keep_interrupted_work(_ended(ticket), after_attempt=0)

        assert not DBTaskResult.objects.filter(task_path__endswith=".push_interrupted_work").exists()
        assert not git("for-each-ref", rescue_refs(), cwd=self.slot.path)
        assert not TaskAttempt.objects.filter(task__ticket=ticket).exclude(kept_ref="").exists()

    def test_a_local_settings_file_alone_writes_no_ref_and_no_job(self) -> None:
        ticket = self._ticket(1997)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        (self.slot.path / "settings.local.json").write_text("{}\n")

        keep_interrupted_work(_ended(ticket), after_attempt=0)

        assert not DBTaskResult.objects.filter(task_path__endswith=".push_interrupted_work").exists()
        assert not git("for-each-ref", rescue_refs(), cwd=self.slot.path)
        assert not TaskAttempt.objects.filter(task__ticket=ticket).exclude(kept_ref="").exists()

    def test_a_local_settings_file_adds_no_commit_to_unpushed_work(self) -> None:
        (self.slot.path / "settings.local.json").write_text("{}\n")

        keep_interrupted_work(_ended(self._ticket(1998)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert list(self._rescued().values()) == [self.slot.local_head]

    def test_committed_work_no_remote_has_is_kept_at_the_branch_tip_and_pushed_to_the_branch(self) -> None:
        keep_interrupted_work(_ended(self._ticket(1984)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert list(self._rescued().values()) == [self.slot.local_head]
        assert self.slot.origin_head == self.slot.local_head
        assert stranded.Checkout(self.slot.path, BRANCH).reading(max_age=0.0) is None

    def test_a_dirty_tree_that_fails_the_push_content_check_is_kept_in_the_clone_only(self) -> None:
        task = _ended(self._ticket(1985))
        self._dirty()
        (self.slot.path / "flagged.cfg").write_text("api_" + "token=" + "Zq7" * 8 + "\n")

        keep_interrupted_work(task, after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert self._rescued() == {}
        [local] = git("for-each-ref", "--format=%(refname)", rescue_refs(), cwd=self.slot.path).splitlines()
        assert "flagged.cfg" in git("ls-tree", "-r", "--name-only", local, cwd=self.slot.path)
        assert list(task.attempts.values_list("kept_ref", "pushed_sha")) == [(local, "")]

    def test_the_snapshot_holds_untracked_files_and_leaves_ignored_ones_out(self) -> None:
        task = _ended(self._ticket(1986))
        (self.slot.path / ".gitignore").write_text("scratch/\n")
        (self.slot.path / "scratch").mkdir()
        (self.slot.path / "scratch" / "cache.bin").write_text("ignored\n")

        keep_interrupted_work(task, after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [sha] = self._rescued().values()
        assert git("ls-tree", "-r", "--name-only", sha, cwd=self.slot.origin).splitlines() == [".gitignore", "work.txt"]

    def test_the_snapshot_goes_to_the_origin_of_the_checkout_and_to_no_other_remote(self) -> None:
        elsewhere = self.root / "elsewhere.git"
        git("init", "-q", "--bare", str(elsewhere), cwd=self.root)
        git("remote", "add", "elsewhere", str(elsewhere), cwd=self.slot.path)
        self._dirty()

        keep_interrupted_work(_ended(self._ticket(1987)), after_attempt=0)
        with patch.object(push_job, "push_branch", wraps=push_job.push_branch) as pushed:
            drain_ready_batch(max_jobs=10)

        assert len(self._rescued()) == 1
        assert not git("for-each-ref", cwd=elsewhere)
        assert {name for call in pushed.call_args_list for name in call.kwargs} == {
            "repo",
            "branch",
            "replaces",
            "ship_opens_pr",
            "gates_waived",
        }
        assert "remote" not in push_job.Request.__annotations__

    def test_a_file_the_checkout_marks_as_not_diffable_is_scanned_by_its_content(self) -> None:
        (self.slot.path / ".gitattributes").write_text("*.cfg -diff\n")
        (self.slot.path / "flagged.cfg").write_text("api_" + "token=" + "Zq7" * 8 + "\n")

        assert self._kept_in_the_clone_only(1988)

    def test_a_file_with_a_text_conversion_driver_is_scanned_by_its_content(self) -> None:
        git("config", "diff.masked.textconv", "echo masked", cwd=self.slot.path)
        (self.slot.path / ".gitattributes").write_text("*.cfg diff=masked\n")
        (self.slot.path / "flagged.cfg").write_text("api_" + "token=" + "Zq7" * 8 + "\n")

        assert self._kept_in_the_clone_only(1989)

    def test_a_binary_change_keeps_the_snapshot_in_the_clone(self) -> None:
        (self.slot.path / "blob.bin").write_bytes(b"plain\x00bytes\n")

        assert self._kept_in_the_clone_only(1990)

    def test_a_change_that_cannot_be_read_as_text_keeps_the_snapshot_in_the_clone(self) -> None:
        (self.slot.path / "blob.bin").write_bytes(b"\xff\xfe\xfd\n")

        with self.assertLogs("teatree.started_tickets.interrupted_push", level="WARNING"):
            assert self._kept_in_the_clone_only(1991)

    def test_a_change_over_the_size_limit_keeps_the_snapshot_in_the_clone(self) -> None:
        self._dirty()

        with patch.object(interrupted_push, "MAX_IGNORED_PATCH_BYTES", 4):
            assert self._kept_in_the_clone_only(1992)

    def test_a_deleted_file_and_a_plain_text_change_still_push(self) -> None:
        (self.slot.path / "work.txt").unlink()
        (self.slot.path / "notes.txt").write_text("plain text\n")

        keep_interrupted_work(_ended(self._ticket(1993)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [sha] = self._rescued().values()
        assert git("ls-tree", "-r", "--name-only", sha, cwd=self.slot.origin).splitlines() == ["notes.txt"]

    def test_a_file_whose_name_ends_in_a_space_has_its_own_content_scanned(self) -> None:
        (self.slot.path / "flagged.cfg ").write_text(self._flagged_line())

        assert self._kept_in_the_clone_only(1994)

    def test_a_file_whose_name_starts_with_a_dash_has_its_own_content_scanned(self) -> None:
        (self.slot.path / "-flagged.cfg").write_text(self._flagged_line())

        assert self._kept_in_the_clone_only(1995)

    def test_a_file_with_a_newline_in_its_name_has_its_own_content_scanned(self) -> None:
        (self.slot.path / "flagged\n.cfg").write_text(self._flagged_line())

        assert self._kept_in_the_clone_only(1996)

    def test_a_plain_file_whose_name_starts_with_a_space_still_pushes(self) -> None:
        (self.slot.path / " notes.txt").write_text("plain text\n")

        keep_interrupted_work(_ended(self._ticket(1997)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [sha] = self._rescued().values()
        assert "\t notes.txt" in git("ls-tree", "-r", sha, cwd=self.slot.origin)

    def test_a_symlink_is_not_read_as_a_file_and_keeps_the_snapshot_in_the_clone(self) -> None:
        (self.slot.path / "link.txt").symlink_to("work.txt")

        assert self._kept_in_the_clone_only(1998)

    def test_a_nested_repository_is_not_read_as_a_file_and_keeps_the_snapshot_in_the_clone(self) -> None:
        nested = self.slot.path / "nested"
        nested.mkdir()
        git("init", "-q", cwd=nested)
        git("commit", "-q", "--allow-empty", "-m", "nested", cwd=nested)

        assert self._kept_in_the_clone_only(1999)


class TestAStealthInstancePushesOnlyCommits(_RunEnded):
    def test_what_is_not_committed_stays_in_the_clone_while_the_branch_is_pushed(self) -> None:
        task = _ended(self._ticket(1990), "deploy interruption")
        self._dirty()

        with declaring(branch_prefix="factory/"), patch.dict(os.environ, {MODE_SETTING: "personal"}):
            keep_interrupted_work(task, after_attempt=0)
            drain_ready_batch(max_jobs=10)

        assert self._rescued() == {}
        assert git("rev-parse", BRANCH, cwd=self.slot.origin) == self.slot.local_head
        [local] = git("for-each-ref", "--format=%(refname)", rescue_refs(), cwd=self.slot.path).splitlines()
        assert list(task.attempts.values_list("kept_ref", "pushed_sha")) == [(local, "")]
        assert git("show", "--format=", "--name-only", local, cwd=self.slot.path).split() == ["draft.txt", "work.txt"]


class TestOnlyWhatTheSnapshotAddsIsChecked(_RunEnded):
    def _committed_and_on_the_remote(self, name: str, content: str) -> None:
        (self.slot.path / name).write_text(content)
        git("add", name, cwd=self.slot.path)
        git("commit", "-q", "-m", f"finished {name}", cwd=self.slot.path)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

    def test_a_flagged_line_the_snapshot_did_not_add_still_pushes(self) -> None:
        self._committed_and_on_the_remote("settings.env", self._flagged_line())
        (self.slot.path / "settings.env").write_text(self._flagged_line() + "plain text\n")

        keep_interrupted_work(_ended(self._ticket(2000)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        [sha] = self._rescued().values()
        assert git("show", f"{sha}:settings.env", cwd=self.slot.origin).endswith("plain text")

    def test_a_flagged_line_added_to_a_committed_file_keeps_the_snapshot_in_the_clone(self) -> None:
        self._committed_and_on_the_remote("settings.env", "plain text\n")
        (self.slot.path / "settings.env").write_text("plain text\n" + self._flagged_line())

        assert self._kept_in_the_clone_only(2001)

    def test_a_line_that_is_flagged_only_with_the_line_added_after_it_keeps_the_snapshot_in_the_clone(self) -> None:
        self._committed_and_on_the_remote("request.txt", "x-api-" + "key:\n")
        (self.slot.path / "request.txt").write_text("x-api-" + "key:\n" + "Zq7" * 8 + "\n")

        assert self._kept_in_the_clone_only(2003)

    def test_a_flagged_line_committed_in_the_run_and_never_pushed_keeps_the_snapshot_in_the_clone(self) -> None:
        (self.slot.path / "settings.env").write_text(self._flagged_line())
        git("add", "settings.env", cwd=self.slot.path)
        git("commit", "-q", "-m", "finished settings.env", cwd=self.slot.path)
        (self.slot.path / "notes.txt").write_text("plain text\n")

        assert self._kept_in_the_clone_only(2004)

    def test_a_flagged_line_that_moved_down_under_a_new_line_still_pushes(self) -> None:
        self._committed_and_on_the_remote("settings.env", "first\n" + self._flagged_line())
        (self.slot.path / "settings.env").write_text("new\nfirst\n" + self._flagged_line())

        keep_interrupted_work(_ended(self._ticket(2005)), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert len(self._rescued()) == 1

    def test_a_committed_file_that_grew_over_the_size_limit_keeps_the_snapshot_in_the_clone(self) -> None:
        self._committed_and_on_the_remote("notes.txt", "a\n")
        (self.slot.path / "notes.txt").write_text("a\nb\nc\n")

        with patch.object(interrupted_push, "MAX_IGNORED_PATCH_BYTES", 4):
            assert self._kept_in_the_clone_only(2002)
