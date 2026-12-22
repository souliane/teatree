"""Cleanup tests that exercise git or files share a single default database-drop stub."""

import ast
from pathlib import Path

import pytest

from tests.conformance._src_tree import REPO_ROOT

CLEANUP = REPO_ROOT / "tests" / "teatree_core" / "cleanup"


def _automatic_drop_fixtures(path: Path) -> list[str]:
    return [
        node.name
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef)
        and any("autouse=True" in ast.unparse(decorator) for decorator in node.decorator_list)
        and any(
            isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value.split(".")[-1] == "drop_db"
            for child in ast.walk(node)
        )
    ]


def test_cleanup_has_one_default_database_drop_stub(request: pytest.FixtureRequest) -> None:
    assert "_no_database_server" in request.fixturenames
    fixtures = [(p.name, name) for p in CLEANUP.glob("*.py") for name in _automatic_drop_fixtures(p)]
    assert fixtures == [("db_fixture.py", "_no_database_server")], fixtures
