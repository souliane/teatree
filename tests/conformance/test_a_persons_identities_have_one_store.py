"""A person's accounts on each platform are stored once, as ``OperatorIdentity`` rows; no second list exists."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = ("teatree/core/models/operator_identity.py", "OperatorIdentity")


def _field_names(cls: ast.ClassDef) -> set[str]:
    return {
        target.id
        for statement in cls.body
        if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)
        for target in statement.targets
        if isinstance(target, ast.Name) and ast.unparse(statement.value.func).startswith("models.")
    }


def _account_stores(root: Path) -> set[tuple[str, str]]:
    return {
        (path.relative_to(root).as_posix(), cls.name)
        for path in python_files(root)
        if "migrations" not in path.parts
        for cls in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(cls, ast.ClassDef) and {"platform", "handle"} <= _field_names(cls)
    }


def test_only_the_person_identity_model_stores_an_account_by_platform_and_handle() -> None:
    assert _account_stores(SRC) == {HOME}


def test_the_scan_sees_a_second_store(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "class Listed(models.Model):\n"
        "    platform = models.CharField(max_length=16)\n"
        "    handle = models.CharField(max_length=128)\n",
        encoding="utf-8",
    )

    assert _account_stores(tmp_path) == {("second.py", "Listed")}
