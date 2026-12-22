"""What the server did on a merge request is recorded by one builder, and each state it records is an enum member."""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/review/mr_outcome.py"
RECORD_KEYS = frozenset({"state", "reason", "recorded_at"})


def _keys(node: ast.Dict) -> set[object]:
    return {key.value for key in node.keys if isinstance(key, ast.Constant)}


def _builds_a_record(node: ast.AST) -> bool:
    return isinstance(node, ast.Dict) and {"state", "reason"} <= _keys(node) <= RECORD_KEYS


def _state_argument(call: ast.Call) -> ast.expr | None:
    if call.args:
        return call.args[0]
    return next((keyword.value for keyword in call.keywords if keyword.arg == "state"), None)


def _is_text(node: ast.AST) -> bool:
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


def _spells_a_state(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
    state = _state_argument(node) if called == "outcome_record" else None
    return state is not None and any(map(_is_text, ast.walk(state)))


def _second_builders(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == HOME:
            continue
        found += [
            f"{relative}:{node.lineno}"
            for node in ast.walk(parsed_file(path))
            if _builds_a_record(node) or _spells_a_state(node)
        ]
    return found


def test_no_module_but_the_home_builds_an_outcome_record_or_spells_its_state() -> None:
    assert _second_builders(SRC) == []


def test_the_scan_sees_a_record_built_by_hand_and_every_state_spelled_out(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'a = {"state": state, "reason": reason}\n'
        'b = outcome_record("failed", "it broke")\n'
        'c = outcome_record("posted")\n'
        'd = outcome_record("not_posted", note)\n'
        'e = outcome_record("posted" if published else "not_posted", note)\n'
        'f = mr_outcome.outcome_record(state="none", reason="no nit")\n'
        'g = outcome_record(f"{kind}")\n'
        "h = outcome_record(PublicationState.POSTED)\n"
        "i = outcome_record(outcome.state, outcome.reason)\n"
        'j = {"state": "x", "reason": "y", "head": "z"}\n',
        encoding="utf-8",
    )

    assert _second_builders(tmp_path) == [f"second.py:{line}" for line in range(1, 8)]


def test_the_home_may_spell_a_state(tmp_path: Path) -> None:
    home = tmp_path / HOME
    home.parent.mkdir(parents=True)
    home.write_text('record = outcome_record("posted")\n', encoding="utf-8")

    assert _second_builders(tmp_path) == []
