"""Whether a cancel said stop has one home: ``task_cancel_source`` reads the kind it recorded, consumers ask it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/task_cancel_source.py"
_KIND_NAMES = frozenset({"cancel_kind", "CANCEL_KIND_KEY"})


def _readers_of_the_recorded_kind(root: Path) -> set[str]:
    found: set[str] = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            spelled = (
                (isinstance(node, ast.Name | ast.Attribute) and (getattr(node, "id", None) or node.attr) in _KIND_NAMES)
                or (isinstance(node, ast.alias) and node.name in _KIND_NAMES)
                or (isinstance(node, ast.Constant) and node.value == "cancel_kind")
            )
            if spelled:
                found.add(str(path.relative_to(root)))
    return found


def test_only_the_cancel_source_module_reads_the_kind_a_cancel_recorded() -> None:
    assert _readers_of_the_recorded_kind(SRC) == {HOME}


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("said = bool(cancel_kind(task))\n", encoding="utf-8")
    (tmp_path / "third.py").write_text("said = result.get('cancel_kind')\n", encoding="utf-8")

    assert _readers_of_the_recorded_kind(tmp_path) == {"second.py", "third.py"}


def _spellers_of_a_cancelled_row(root: Path) -> set[str]:
    found: set[str] = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            named = {keyword.arg: keyword.value for keyword in node.keywords} if isinstance(node, ast.Call) else {}
            kind = named.get("failure_kind")
            if "status" in named and isinstance(kind, ast.Attribute) and kind.attr == "CANCELLED":
                found.add(str(path.relative_to(root)))
    return found


def test_only_the_cancel_source_module_spells_the_row_a_cancel_settled() -> None:
    assert _spellers_of_a_cancelled_row(SRC) == {HOME}


def test_the_scan_sees_a_second_spelling_of_a_cancelled_row(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "rows = Task.objects.filter(pk=1, status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)\n",
        encoding="utf-8",
    )

    assert _spellers_of_a_cancelled_row(tmp_path) == {"second.py"}
