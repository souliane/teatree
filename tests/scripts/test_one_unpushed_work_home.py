"""One path keeps the work of a run that ended: every ending reaches it, and one reader says what no remote has."""

import ast
from pathlib import Path

import pytest

import teatree

SRC = Path(teatree.__file__).parent
KEEPERS = ("started_tickets/interrupted_push.py", "started_tickets/push_job.py")
RESCUE_HOME = "forge_writer/rules/push_arguments.py"
#: The one tracking ref a keeper names: where it fetches a moved remote branch, read only after that fetch succeeded.
FETCHED_INTO = {"started_tickets/push_job.py": ["refs/remotes/origin/"]}


def _strings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_the_hand_over_is_reached_whatever_way_the_run_ended() -> None:
    tree = ast.parse((SRC / "agents/interrupted_work.py").read_text(encoding="utf-8"))
    [keeper] = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "keep_interrupted_work"
    ]
    gated = {
        call.func.id
        for branch in ast.walk(keeper)
        if isinstance(branch, ast.If)
        for call in ast.walk(branch)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    called = {
        call.func.id for call in ast.walk(keeper) if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    assert "hand_over_checkout_work" in called - gated


@pytest.mark.parametrize("relative", KEEPERS)
def test_no_keeper_reads_a_remote_tracking_ref_to_say_what_is_published(relative: str) -> None:
    assert [text for text in _strings(SRC / relative) if "refs/remotes/" in text] == FETCHED_INTO.get(relative, [])


def test_the_rescue_ref_family_is_spelled_in_the_writer_rule_only() -> None:
    spelled = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if any("factory/rescue" in text or "rescue/" in text for text in _strings(path))
    )
    assert spelled == [RESCUE_HOME]
    assert "wip_refs" in (SRC / KEEPERS[0]).read_text(encoding="utf-8")


def test_one_function_turns_a_working_tree_into_a_commit() -> None:
    builders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "commit-tree" in _strings(path) and "GIT_INDEX_FILE" in path.read_text(encoding="utf-8")
    )
    assert builders == ["core/stop_snapshot.py"]
