import ast
from pathlib import Path

import pytest

from teatree.utils import git_replay
from teatree.utils.git_replay import GitFactMissingError, GitReplay, replay_round
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_bounded_group, run_checked


def _rounds_until_answered(replay: GitReplay, ask: list[list[str]], cwd: Path) -> tuple[int, list[str]]:
    for rounds in range(1, 10):
        answers: list[str] = []
        try:
            with replay_round(replay):
                for cmd in ask:
                    try:
                        answers.append(run_checked(cmd, cwd=cwd).stdout.strip())
                    except CommandFailedError as exc:
                        answers.append(f"failed {exc.returncode}")
        except GitFactMissingError:
            replay.read_pending()
            continue
        return rounds, answers
    pytest.fail("the replay never answered every command")


def test_each_git_command_is_read_once_outside_and_answered_in_order_inside(tmp_path: Path) -> None:
    run_checked(["git", "init", "--initial-branch=main", str(tmp_path)])
    replay = GitReplay()

    rounds, answers = _rounds_until_answered(
        replay, [["git", "rev-parse", "--is-inside-work-tree"], ["git", "rev-parse", "--verify", "HEAD"]], tmp_path
    )

    assert rounds == 3
    assert answers == ["true", "failed 128"]


def test_a_command_asked_out_of_order_is_read_again(tmp_path: Path) -> None:
    run_checked(["git", "init", "--initial-branch=main", str(tmp_path)])
    replay = GitReplay()
    _rounds_until_answered(replay, [["git", "rev-parse", "--is-inside-work-tree"]], tmp_path)

    rounds, answers = _rounds_until_answered(replay, [["git", "rev-parse", "--show-toplevel"]], tmp_path)

    assert rounds == 2
    assert answers == [str(tmp_path.resolve())]


def test_other_commands_and_calls_outside_a_round_run_as_written(tmp_path: Path) -> None:
    replay = GitReplay()
    with replay_round(replay):
        assert run_allowed_to_fail(["true"], cwd=tmp_path).returncode == 0
    assert run_allowed_to_fail(["git", "rev-parse", "--git-dir"], cwd=tmp_path, expected_codes=None).returncode == 128
    assert replay.pending is None


def test_a_round_answers_the_checked_and_the_bounded_runner_from_what_was_read(tmp_path: Path) -> None:
    run_checked(["git", "init", "--initial-branch=main", str(tmp_path)])
    checked = ["git", "-C", str(tmp_path), "rev-parse", "--is-inside-work-tree"]
    bounded = ["git", "-C", str(tmp_path), "rev-parse", "--git-dir"]
    replay = GitReplay()

    with replay_round(replay), pytest.raises(GitFactMissingError):
        run_checked(checked)
    replay.read_pending()
    with replay_round(replay):
        assert run_checked(checked).stdout.strip() == "true"
        with pytest.raises(GitFactMissingError):
            run_bounded_group(bounded, timeout=10)
    replay.read_pending()
    with replay_round(replay):
        answers = [run_checked(checked).stdout.strip(), run_bounded_group(bounded, timeout=10).stdout.strip()]

    assert answers == ["true", ".git"]
    assert replay.pending is None


_ANSWER_LAYERS = {"GitReplay", "GitObservations"}


def _a_second_mechanism(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("ContextVar") and node.args:
        return "git" in ast.unparse(node.args[0]).lower()
    if not isinstance(node, ast.ClassDef):
        return False
    answers = any(ast.unparse(base) == "GitAnswers" for base in node.bases) and node.name not in _ANSWER_LAYERS
    return answers or (node.name.startswith("Git") and node.name.endswith("MissingError"))


def test_git_read_outside_the_lock_has_one_scope_and_one_missing_fact() -> None:
    """A second git ContextVar, "not read yet" error or answers layer would be a second replay mechanism."""
    source_root = Path(git_replay.__file__).resolve().parents[1]
    home = Path(git_replay.__file__).resolve()
    elsewhere = [
        f"{path.relative_to(source_root)}:{node.lineno}"
        for path in sorted(source_root.rglob("*.py"))
        if path.resolve() != home
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _a_second_mechanism(node)
    ]
    assert elsewhere == []


def test_what_was_read_ahead_is_answered_inside_a_round_failures_included(tmp_path: Path) -> None:
    run_checked(["git", "init", "--initial-branch=main", str(tmp_path)])
    toplevel = ["git", "rev-parse", "--show-toplevel"]
    head = ["git", "rev-parse", "--verify", "HEAD"]

    def warm() -> None:
        run_checked(toplevel, cwd=tmp_path)
        with pytest.raises(CommandFailedError):
            run_checked(head, cwd=tmp_path)

    replay = GitReplay()
    with git_replay.read_ahead(warm), replay_round(replay):
        assert run_checked(toplevel, cwd=tmp_path).stdout.strip() == str(tmp_path.resolve())
        with pytest.raises(CommandFailedError):
            run_checked(head, cwd=tmp_path)
        with pytest.raises(GitFactMissingError):
            run_checked(["git", "rev-parse", "--git-dir"], cwd=tmp_path)
    assert replay.pending is not None
    assert replay.pending[0][1] == ("git", "rev-parse", "--git-dir")
