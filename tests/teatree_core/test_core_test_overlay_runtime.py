"""A teatree test run repairs a project environment from another operating system."""

from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from teatree.core.models import Worktree
from teatree.visual_qa import MAX_PAGES
from tests._core_test_overlay import TeatreeReview, TeatreeRuntime


def test_empty_project_venv_is_rebuilt_before_tests(tmp_path):
    (tmp_path / ".venv").mkdir()
    worktree = SimpleNamespace(worktree_path=str(tmp_path))

    steps = TeatreeRuntime().pre_run_steps(worktree, "tests")

    assert [step.name for step in steps] == ["sync-dependencies"]


def test_visual_qa_syncs_frozen_before_start_even_with_a_ready_venv(tmp_path):
    worktree = Worktree(repo_path=str(tmp_path), extra={"worktree_path": str(tmp_path)})
    runtime = TeatreeRuntime()

    with patch.dict(TeatreeRuntime.pre_run_steps.__globals__, {"_python_env_ready": lambda _repo: True}):
        steps = runtime.pre_run_steps(worktree, "visual_qa")

    assert [step.name for step in steps] == ["sync-dependencies"]
    run_checked = Mock()
    with patch.dict(steps[0].callable.__globals__, {"run_checked": run_checked}):
        steps[0].callable()
    run_checked.assert_called_once_with(["uv", "sync", "--frozen"], cwd=tmp_path)
    command = runtime.visual_qa_server(worktree)
    assert command.args == ["uv", "--directory", str(tmp_path), "run", "--no-sync", "python", "e2e/dash/serve.py"]
    assert command.cwd == tmp_path
    assert command.env == {"DJANGO_SETTINGS_MODULE": "e2e.dash.settings"}


def test_teatree_visual_qa_targets_dashboard_and_admin_pages() -> None:
    targets = TeatreeReview().visual_qa_targets(["src/teatree/dash/templates/dash/sessions.html"])

    assert len(targets) == MAX_PAGES
    assert "/dash/board/" in targets
    assert "/dash/board/lifecycle/" in targets
    assert "/admin/" in targets
    assert "/admin/login/" in targets
    assert "/" not in targets


def test_teatree_visual_qa_targets_nothing_for_a_change_outside_the_dashboard() -> None:
    assert TeatreeReview().visual_qa_targets(["README.md"]) == []


def test_incompatible_project_python_is_rebuilt_before_tests(tmp_path):
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("not a Python executable")
    python.chmod(0o755)
    worktree = SimpleNamespace(worktree_path=str(tmp_path))

    steps = TeatreeRuntime().pre_run_steps(worktree, "tests")

    assert [step.name for step in steps] == ["sync-dependencies"]

    def simulate_command(args, **_kwargs):
        if args[0] == str(python):
            raise OSError

    run_checked = Mock(side_effect=simulate_command)
    with patch.dict(steps[0].callable.__globals__, {"run_checked": run_checked}):
        steps[0].callable()
    assert not (tmp_path / ".venv").exists()
    assert run_checked.call_count == 2
    assert run_checked.call_args_list[-1] == call(["uv", "sync"], cwd=tmp_path)


def test_a_probe_timeout_reaches_the_environment_repair_step(tmp_path):
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("stalled interpreter")
    worktree = SimpleNamespace(worktree_path=str(tmp_path))

    def simulate_command(args, **_kwargs):
        if args[0] == str(python):
            raise TimeoutExpired(args, 5)

    run_checked = Mock(side_effect=simulate_command)
    with patch.dict(TeatreeRuntime.pre_run_steps.__globals__, {"run_checked": run_checked}):
        steps = TeatreeRuntime().pre_run_steps(worktree, "tests")

    assert [step.name for step in steps] == ["sync-dependencies"]
    with patch.dict(steps[0].callable.__globals__, {"run_checked": run_checked}):
        steps[0].callable()

    assert not (tmp_path / ".venv").exists()
    assert run_checked.call_args_list[-1] == call(["uv", "sync"], cwd=tmp_path)


def test_unusable_venv_symlink_is_removed_without_touching_its_target(tmp_path):
    target = tmp_path / "shared-environment"
    target.mkdir()
    sentinel = target / "keep"
    sentinel.write_text("shared")
    (tmp_path / ".venv").symlink_to(target, target_is_directory=True)
    worktree = SimpleNamespace(worktree_path=str(tmp_path))

    steps = TeatreeRuntime().pre_run_steps(worktree, "tests")

    assert [step.name for step in steps] == ["sync-dependencies"]

    def simulate_command(args, **_kwargs):
        if args[0] == str(tmp_path / ".venv" / "bin" / "python"):
            raise OSError

    run_checked = Mock(side_effect=simulate_command)
    with patch.dict(steps[0].callable.__globals__, {"run_checked": run_checked}):
        steps[0].callable()

    assert not (tmp_path / ".venv").is_symlink()
    assert sentinel.read_text() == "shared"
    assert run_checked.call_args_list[-1] == call(["uv", "sync"], cwd=tmp_path)
