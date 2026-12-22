"""A git fact is read where it is asked for, unless a sweep is replaying what it read earlier."""

import ast
from pathlib import Path

import pytest

import teatree
from teatree.core.modelkit.git_observations import GitObservations, changes_while_held, head_when
from teatree.utils.git_replay import GitFactMissingError, asked, replay_round
from tests._git_repo import make_git_repo, run_git

_SRC = Path(teatree.__file__).parent


def _reader(value: str, calls: list[str]):
    def read() -> str:
        calls.append(value)
        return value

    return read


def test_with_no_sweep_active_the_fact_is_read_on_the_spot() -> None:
    calls: list[str] = []

    assert asked("head:/wt", _reader("abc", calls)) == "abc"
    assert calls == ["abc"]


def test_an_unknown_fact_raises_without_reading_and_is_read_later() -> None:
    calls: list[str] = []
    sweep = GitObservations()

    with replay_round(sweep), pytest.raises(GitFactMissingError):
        asked("head:/wt", _reader("abc", calls))
    assert calls == []

    sweep.read_missing(now="2026-11-17T18:00:00", out_of_time=lambda: False)
    with replay_round(sweep):
        assert asked("head:/wt", _reader("never", calls)) == "abc"
    assert calls == ["abc"]
    assert sweep.read_at == {"head:/wt": "2026-11-17T18:00:00"}


def test_a_git_command_raises_without_running_until_the_sweep_runs_commands() -> None:
    calls: list[str] = []
    sweep = GitObservations()
    command = ("run_checked", ("git", "status"), "status")

    with replay_round(sweep), pytest.raises(GitFactMissingError):
        asked(command, _reader("clean", calls))
    assert (calls, sweep.missed) == ([], True)

    sweep.runs_commands = True
    with replay_round(sweep):
        assert asked(command, _reader("clean", calls)) == "clean"
    assert (calls, sweep.missed) == (["clean"], False)


def test_a_head_at_a_past_instant_is_read_once_and_never_read_again(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "wt")
    head = run_git(repo, "rev-parse", "HEAD")
    sweep = GitObservations()

    with replay_round(sweep), pytest.raises(GitFactMissingError):
        head_when(str(repo), "2099-01-01 00:00:00 +0000")
    sweep.read_missing(now="t1", out_of_time=lambda: False)
    sweep.expire_oldest_changing(10)

    assert sweep.missing == {}
    with replay_round(sweep):
        assert head_when(str(repo), "2099-01-01 00:00:00 +0000") == head
    [(key, value)] = sweep.values.items()
    assert not changes_while_held(key, value)


def test_out_of_time_reads_one_fact_and_leaves_the_rest_for_the_next_pass() -> None:
    calls: list[str] = []
    sweep = GitObservations()
    for path in ("a", "b", "c"):
        with replay_round(sweep), pytest.raises(GitFactMissingError):
            asked(f"head:{path}", _reader(path, calls))

    sweep.read_missing(now="now", out_of_time=lambda: True)

    assert calls == ["a"]
    assert sorted(sweep.missing) == ["head:b", "head:c"]


def test_an_expired_fact_not_reached_keeps_its_last_value_and_date() -> None:
    calls: list[str] = []
    sweep = GitObservations(values={"head:a": "old-a", "head:b": "old-b"}, read_at={"head:a": "t0", "head:b": "t0"})
    sweep.expire("head:a")
    sweep.expire("head:b")
    for path in ("a", "b"):
        with replay_round(sweep), pytest.raises(GitFactMissingError):
            asked(f"head:{path}", _reader(f"new-{path}", calls))

    sweep.read_missing(now="t1", out_of_time=lambda: True)

    assert sweep.values == {"head:a": "new-a", "head:b": "old-b"}
    assert sweep.read_at == {"head:a": "t1", "head:b": "t0"}
    assert sweep.missing == {}


def test_a_head_or_a_commit_not_found_can_change_and_a_commit_found_cannot() -> None:
    assert changes_while_held("head:/wt", "abc")
    assert changes_while_held("head:/wt", "")
    assert changes_while_held("has:/wt:abc", "")
    assert not changes_while_held("has:/wt:abc", "yes")


def test_the_oldest_facts_that_can_change_are_read_again_from_git_in_one_round(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "wt")
    head = run_git(repo, "rev-parse", "HEAD")
    kept = {
        f"head:{repo}": "old",
        f"has:{repo}:{head}": "",
        f"has:{repo}:{'f' * 40}": "",
        f"has:{repo}:{'e' * 40}": "yes",
    }
    sweep = GitObservations(values=dict(kept), read_at=dict.fromkeys(kept, "t0") | {f"has:{repo}:{'f' * 40}": "t1"})

    sweep.expire_oldest_changing(2)
    assert sorted(sweep.missing) == sorted([f"head:{repo}", f"has:{repo}:{head}"])
    sweep.read_missing(now="t2", out_of_time=lambda: False)

    assert sweep.values == {
        f"head:{repo}": head,
        f"has:{repo}:{head}": "yes",
        f"has:{repo}:{'f' * 40}": "",
        f"has:{repo}:{'e' * 40}": "yes",
    }


def test_the_observation_keys_are_spelled_only_in_their_home() -> None:
    """A second spelling of a fact's key would be a fact the replay neither finds nor refreshes."""
    home = _SRC / "core/modelkit/git_observations.py"
    spelled = [
        f"{path.relative_to(_SRC)}:{node.lineno}"
        for path in sorted(_SRC.rglob("*.py"))
        if path != home
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(("has:", "head:", "reflog:"))
    ]
    assert spelled == []


def test_the_ticket_checkout_reads_git_only_through_asked() -> None:
    """Every git call of the module the replay reaches for a head sits in a reader handed to ``asked``."""
    replayed = {
        "worktree_holding",
        "worktree_head_sha",
        "delivery_head_sha",
        "has_commit_at",
        "head_at",
        "head_when",
        "_head_reader",
        "_commit_reader",
        "_reflog_reader",
        "_reader_of",
    }
    homes = ("core/models/ticket_worktree_checks.py", "core/modelkit/git_observations.py")
    functions = [
        node
        for home in homes
        for node in ast.parse((_SRC / home).read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name in replayed
    ]
    assert {function.name for function in functions} == replayed
    bare: list[str] = []
    for function in functions:
        readers = {
            id(inner) for inner in ast.walk(function) if isinstance(inner, ast.FunctionDef) and inner != function
        }
        inside_reader = {id(node) for inner in ast.walk(function) if id(inner) in readers for node in ast.walk(inner)}
        bare += [
            f"{function.name}:{node.lineno}"
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and id(node) not in inside_reader
            and ast.unparse(node.func).startswith(("git.", "run_allowed_to_fail", "subprocess."))
        ]
    assert bare == []


def test_the_replay_sweep_has_one_write_transaction_entry() -> None:
    """The replay opens write transactions only through ``redispatch_window``, plus one savepoint per ticket.

    The ``ExitStack`` holds the git read-ahead of a batch, entered before its write window opens.
    """
    tree = ast.parse((_SRC / "core/managers_task_sweeps.py").read_text())
    sweep = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "_ReplaySweep")
    opened = [
        ast.unparse(item.context_expr) for node in ast.walk(sweep) if isinstance(node, ast.With) for item in node.items
    ]
    assert sorted(set(opened)) == [
        "ExitStack()",
        "redispatch_window()",
        "rolled_back_unless_answered(self.git)",
        "transaction.atomic()",
    ]
    assert opened.count("transaction.atomic()") == 1
