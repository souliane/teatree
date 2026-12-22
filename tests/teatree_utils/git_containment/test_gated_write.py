"""The control plane's one commit and merge: gated by the repository's hooks in a slot, recorded on the judged tree.

The slot is stood in for by the very program a run pod is given for the job, run in the same checkout.
"""

import os
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox.run_directories import new_run_name
from teatree.agent_sandbox.runner import default_targets
from teatree.agent_sandbox.slot_jobs import JOB_TARGET, RESULT_SETTING, GateHooks, JobRequests
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.utils.git_containment import gated_write
from teatree.utils.git_containment.gated_write import SlotJudge
from teatree.utils.run import CommandFailedError
from tests._checkout_with_local_config import executable
from tests._control_plane import CONTROL_PLANE
from tests._git_repo import git_identity_env, make_git_repo, run_git

GATE_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "pre-merge-commit")


def _in_the_slot(repo: str, verb: str, message: str) -> str:
    request = JobRequests.encode(GateHooks(verb, message), new_run_name())
    with tempfile.TemporaryDirectory(prefix="job") as folder:
        done = subprocess.run(
            [*default_targets()[JOB_TARGET], request],
            cwd=repo,
            env={**os.environ, ROLE_SETTING: Role.AGENT_RUN, RESULT_SETTING: str(Path(folder) / "result.json")},
            capture_output=True,
            text=True,
            check=False,
        )
    return "" if done.returncode == 0 else f"the hooks refused ({done.returncode}): {done.stdout}{done.stderr}"


class Checkout:
    def __init__(self, path: Path, log: Path) -> None:
        self.path = path
        self.log = log

    def hook(self, name: str, body: str = "exit 0") -> None:
        executable(self.path / ".git" / "hooks" / name, f'echo "{name} $*" >> "{self.log}"\n{body}')

    def commit_unhooked(self, name: str, text: str, message: str) -> str:
        (self.path / name).write_text(text, encoding="utf-8")
        run_git(self.path, "add", name)
        run_git(self.path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", message)
        return self.head("HEAD")

    def head(self, ref: str) -> str:
        return run_git(self.path, "rev-parse", ref)

    def fired(self) -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return lines


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Checkout]:
    for name, value in {
        **{key: value for key, value in git_identity_env().items() if key.startswith("GIT_")},
        **CONTROL_PLANE,
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(name, value)
    scene = Checkout(make_git_repo(tmp_path / "checkout"), tmp_path / "hooks.log")
    for hook in GATE_HOOKS:
        scene.hook(hook)
    with patch.object(SlotJudge, "judge", _in_the_slot):
        yield scene


def _side_branch(scene: Checkout, *, main_moves: bool) -> tuple[str, str]:
    run_git(scene.path, "checkout", "-q", "-b", "side")
    side = scene.commit_unhooked("side.txt", "side\n", "side")
    run_git(scene.path, "checkout", "-q", "main")
    head = scene.commit_unhooked("main.txt", "main\n", "main moves") if main_moves else scene.head("HEAD")
    scene.fired()
    return head, side


class TestACommit:
    def test_its_hooks_run_in_the_slot_in_gits_order_and_it_is_recorded_on_the_judged_tree(
        self, checkout: Checkout
    ) -> None:
        parent = checkout.head("HEAD")
        (checkout.path / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(checkout.path, "add", "b.txt")
        staged = run_git(checkout.path, "write-tree")

        gated_write.commit(str(checkout.path), "add b")

        fired = checkout.fired()
        assert [line.split()[0] for line in fired] == ["pre-commit", "prepare-commit-msg", "commit-msg"]
        assert fired[1].endswith(" message")
        assert run_git(checkout.path, "log", "-1", "--format=%T %P %s") == f"{staged} {parent} add b"

    def test_a_refusing_hook_commits_nothing_and_leaves_the_change_staged(self, checkout: Checkout) -> None:
        checkout.hook("commit-msg", "exit 1")
        parent = checkout.head("HEAD")
        (checkout.path / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(checkout.path, "add", "b.txt")

        with pytest.raises(CommandFailedError, match="the hooks refused"):
            gated_write.commit(str(checkout.path), "add b")

        assert checkout.head("HEAD") == parent
        assert run_git(checkout.path, "diff", "--cached", "--name-only") == "b.txt"

    def test_an_index_that_changed_while_its_hooks_ran_is_not_committed(self, checkout: Checkout) -> None:
        (checkout.path / "c.txt").write_text("c\n", encoding="utf-8")
        checkout.hook("pre-commit", "git add c.txt")
        parent = checkout.head("HEAD")
        (checkout.path / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(checkout.path, "add", "b.txt")

        with pytest.raises(CommandFailedError, match="changed while its hooks ran"):
            gated_write.commit(str(checkout.path), "add b")

        assert checkout.head("HEAD") == parent

    def test_with_no_slot_verdict_in_the_process_nothing_is_committed(self, checkout: Checkout) -> None:
        parent = checkout.head("HEAD")
        (checkout.path / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(checkout.path, "add", "b.txt")

        with patch.object(SlotJudge, "judge", None), pytest.raises(CommandFailedError, match="in a slot"):
            gated_write.commit(str(checkout.path), "add b")

        assert checkout.head("HEAD") == parent
        assert checkout.fired() == []

    def test_where_no_run_writes_the_checkouts_git_runs_the_hooks_itself(
        self, checkout: Checkout, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING)
        (checkout.path / "b.txt").write_text("b\n", encoding="utf-8")
        run_git(checkout.path, "add", "b.txt")

        with patch.object(SlotJudge, "judge", None):
            gated_write.commit(str(checkout.path), "add b")

        assert [line.split()[0] for line in checkout.fired()] == ["pre-commit", "prepare-commit-msg", "commit-msg"]


class TestAMerge:
    def test_a_merge_commit_runs_the_merge_hooks_in_the_slot_and_keeps_both_parents(self, checkout: Checkout) -> None:
        head, side = _side_branch(checkout, main_moves=True)

        done = gated_write.merge(str(checkout.path), ["--no-ff", "-m", "Merge part side", "side"])

        assert done.returncode == 0, done.stderr
        fired = checkout.fired()
        assert [line.split()[0] for line in fired] == ["pre-merge-commit", "prepare-commit-msg", "commit-msg"]
        assert fired[1].endswith(" merge")
        assert run_git(checkout.path, "log", "-1", "--format=%P %s") == f"{head} {side} Merge part side"

    def test_a_merge_that_can_fast_forward_does_and_asks_no_hook(self, checkout: Checkout) -> None:
        _head, side = _side_branch(checkout, main_moves=False)

        done = gated_write.merge(str(checkout.path), ["--no-edit", "side"])

        assert done.returncode == 0, done.stderr
        assert checkout.head("HEAD") == side
        assert checkout.fired() == []

    def test_a_refusing_merge_hook_aborts_the_merge_and_leaves_the_branch_where_it_was(
        self, checkout: Checkout
    ) -> None:
        head, _side = _side_branch(checkout, main_moves=True)
        checkout.hook("pre-merge-commit", "exit 3")

        done = gated_write.merge(str(checkout.path), ["--no-edit", "side"])

        assert done.returncode != 0
        assert "the hooks refused (3)" in done.stderr
        assert checkout.head("HEAD") == head
        assert run_git(checkout.path, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False) == ""
        assert run_git(checkout.path, "status", "--porcelain") == ""

    def test_a_conflict_is_left_for_the_caller_and_no_hook_is_asked(self, checkout: Checkout) -> None:
        run_git(checkout.path, "checkout", "-q", "-b", "side")
        checkout.commit_unhooked("same.txt", "side\n", "side")
        run_git(checkout.path, "checkout", "-q", "main")
        checkout.commit_unhooked("same.txt", "main\n", "main")
        checkout.fired()

        done = gated_write.merge(str(checkout.path), ["--no-edit", "side"])

        assert done.returncode != 0
        assert "same.txt" in run_git(checkout.path, "ls-files", "--unmerged")
        assert checkout.fired() == []
