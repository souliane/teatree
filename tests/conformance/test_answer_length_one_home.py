"""Only the answer contract decides how long a coordinator reply may be: no other module binds or compares its limit."""

import ast
from pathlib import Path

from teatree.agents.coordinator_answer_contract import MAX_CHARS
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = "agents/coordinator_answer_contract.py"


def _is_limit(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == MAX_CHARS and not isinstance(node.value, bool)


def length_deciders(root: Path) -> set[str]:
    """Every module under *root* that binds the reply's character limit or compares a length with it."""
    found: set[str] = set()
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            binds = isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None and _is_limit(node.value)
            compares = isinstance(node, ast.Compare) and any(_is_limit(side) for side in [node.left, *node.comparators])
            if binds or compares:
                found.add(path.relative_to(root).as_posix())
    return found


def test_the_contract_module_alone_decides_the_reply_length() -> None:
    assert length_deciders(SRC) == {HOME}


def test_a_second_length_check_planted_elsewhere_is_found(tmp_path: Path) -> None:
    (tmp_path / "bound.py").write_text(f"REPLY_LIMIT = {MAX_CHARS}\n", encoding="utf-8")
    (tmp_path / "compared.py").write_text(f"def short(text):\n    return len(text) <= {MAX_CHARS}\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("LIMIT = 280\n", encoding="utf-8")

    assert length_deciders(tmp_path) == {"bound.py", "compared.py"}
