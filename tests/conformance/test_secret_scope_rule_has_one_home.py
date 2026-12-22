"""Which kind of machine keeps a secret has one home: ``secret_registry.belongs_on``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/secret_store/secret_registry.py"
_MACHINE_SCOPES = {"WORKSTATION", "DEPLOYED_VENUE"}


def _comparing_a_machine_scope(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Compare)
        and any(
            isinstance(inner, ast.Attribute) and inner.attr in _MACHINE_SCOPES
            for inner in (node.left, *node.comparators)
        )
    }


def test_only_the_registry_decides_where_a_secret_is_kept() -> None:
    assert _comparing_a_machine_scope(SRC) == {HOME}


def test_the_scan_sees_a_second_rule(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text("ok = scope is Scope.WORKSTATION and not store_on\n", encoding="utf-8")

    assert _comparing_a_machine_scope(tmp_path) == {"copied.py"}
