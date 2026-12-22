"""The commits a need check saw have one home: ``core/intake/need_check_head.py`` writes and compares them."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

KEY = "need_check_default_heads"
HOME = "core/intake/need_check_head.py"
TYPED_KEYS = "core/models/types.py"


def _spellers(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if (isinstance(node, ast.Constant) and node.value == KEY)
        or (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == KEY)
    }


def _calls(function: str) -> set[str]:
    tree = ast.parse((SRC_DIR / "core/tasks.py").read_text(encoding="utf-8"))
    entry = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == function)
    return {node.func.id for node in ast.walk(entry) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}


def test_only_the_home_and_the_typed_keys_spell_the_key() -> None:
    assert _spellers(SRC_DIR) == {HOME, TYPED_KEYS}


def test_the_scan_sees_a_second_spelling(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("seen = ticket.extra.get('need_check_default_heads')\n", encoding="utf-8")

    assert _spellers(tmp_path) == {"second.py"}


def test_the_claim_reruns_the_check_and_provisioning_records_what_it_saw() -> None:
    assert "recheck_need_at_claim" in _calls("execute_task")
    assert "check_need" in _calls("execute_provision")
