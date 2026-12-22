"""Where a scan stopped has one reader: ``ScanCursor.objects.last_read``; no module queries the cursor rows itself."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/scan_cursor.py"
_QUERIES = frozenset({"filter", "get", "exclude", "values_list", "values", "first", "all"})


def _queried_on(call: ast.Call) -> bool:
    """Whether *call* is ``ScanCursor.objects.<query>(...)``."""
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in _QUERIES
        and isinstance(manager := func.value, ast.Attribute)
        and manager.attr == "objects"
        and isinstance(manager.value, ast.Name)
        and manager.value.id == "ScanCursor"
    )


def _own_reads(root: Path) -> list[str]:
    found = sorted(
        (path.relative_to(root).as_posix(), node.lineno)
        for path in python_files(root)
        if path.relative_to(root).as_posix() != HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and _queried_on(node)
    )
    return [f"{path}:{line}" for path, line in found]


def test_no_module_reads_a_scan_cursor_row_but_its_manager() -> None:
    assert _own_reads(SRC) == []


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "a = ScanCursor.objects.filter(scope='x').values_list('last_read', flat=True).first()\n"
        "b = ScanCursor.objects.get(scope='x')\n"
        "c = ScanCursor.objects.last_read('x')\n"
        "d = ScanCursor.objects.read('x', '1')\n",
        encoding="utf-8",
    )

    assert _own_reads(tmp_path) == ["second.py:1", "second.py:2"]
