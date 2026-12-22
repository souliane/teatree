"""How an absent secret is reported has one home: ``teatree.secret_store.pass_store``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/secret_store/pass_store.py"
MESSAGE = "not found in the secret store"


def _spelling_the_message(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and MESSAGE in node.value
    ]


def test_only_the_pass_store_says_a_secret_was_not_found() -> None:
    assert _spelling_the_message(SRC) == [HOME]


def test_the_scan_sees_a_second_spelling(tmp_path: Path) -> None:
    (tmp_path / "kept.py").write_text(f'log("secret %r {MESSAGE}", name)\n', encoding="utf-8")
    (tmp_path / "copied.py").write_text(f'raise RuntimeError(f"{{name}} {MESSAGE}")\n', encoding="utf-8")

    assert _spelling_the_message(tmp_path) == ["copied.py", "kept.py"]
