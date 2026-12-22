"""A grant recorded from an answer passes one gate, ``AnswerGrants.allowed``: an admin typed it in chat or the inbox."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/loop/owner_grant_recorder.py"
#: ``_record`` is the home's own private writer; the name means other things elsewhere.
_WRITERS = {HOME: {"_record", "record_standing_order"}}
_ANYWHERE = {"record_standing_order"}
#: A person's own terminal (``t3 grant record``) and the standing-order store are the writers no answer reaches.
_GRANT_WRITING_MODULES = {
    HOME,
    "teatree/loop/slack_answer/card_discussion.py",
    "teatree/core/answering/standing_order.py",
    "teatree/core/management/commands/grant.py",
}


def _writes_a_grant(path: str, node: ast.AST) -> bool:
    writers = _WRITERS.get(path, _ANYWHERE)
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Name) and func.id in writers:
            return True
        if isinstance(func, ast.Attribute) and (
            func.attr in writers or (func.attr == "record" and ast.unparse(func.value) == "OwnerGrant.objects")
        ):
            return True
    return False


def _gated(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Attribute) and ast.unparse(n) == "AnswerGrants.allowed" for n in ast.walk(node))


def _names_an_answer(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "BoundAnswer" for n in ast.walk(node))


def _ungated_answer_writers(root: Path) -> set[str]:
    return {
        f"{path}:{fn.name}"
        for path, tree in relative_modules(root).items()
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
        and _names_an_answer(fn)
        and _writes_a_grant(path, fn)
        and not _gated(fn)
    }


def test_every_grant_written_from_an_answer_passes_the_one_gate() -> None:
    assert _ungated_answer_writers(SRC) == set()


def test_no_other_module_writes_a_grant() -> None:
    assert {
        path for path, tree in relative_modules(SRC).items() if _writes_a_grant(path, tree)
    } == _GRANT_WRITING_MODULES


def test_only_the_gate_reads_where_an_answer_was_typed() -> None:
    readers = {
        path
        for path, tree in relative_modules(SRC).items()
        if any(isinstance(n, ast.Attribute) and n.attr == "typed_in" for n in ast.walk(tree))
    }

    assert readers == {HOME}


def test_the_scan_sees_an_ungated_writer(tmp_path: Path) -> None:
    (tmp_path / "kept.py").write_text(
        "def hold(bound: BoundAnswer) -> None:\n"
        "    if AnswerGrants.allowed(bound, None):\n"
        "        record_standing_order(bound)\n",
        encoding="utf-8",
    )
    (tmp_path / "loose.py").write_text(
        "def hand(bound: BoundAnswer) -> None:\n    record_standing_order(bound.question, quote=bound.answer)\n",
        encoding="utf-8",
    )

    assert _ungated_answer_writers(tmp_path) == {"loose.py:hand"}
