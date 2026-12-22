"""A checkout is handed back in one place: ``core/models/worktree_occupancy.py`` is the only writer of an empty holder."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/models/worktree_occupancy.py"
FIELD = "occupied_by"


def _empty(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == ""


def _releases(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update":
        return any(keyword.arg == FIELD and _empty(keyword.value) for keyword in node.keywords)
    if isinstance(node, ast.Dict):
        return any(_empty(value) for key, value in zip(node.keys, node.values, strict=True) if _named(key))
    if isinstance(node, ast.Assign):
        return _empty(node.value) and any(isinstance(t, ast.Attribute) and t.attr == FIELD for t in node.targets)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr":
        match node.args:
            case [_, name, value]:
                return _named(name) and _empty(value)
    return False


def _named(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == FIELD


def _writers(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path, tree in parsed_modules(root) if any(map(_releases, ast.walk(tree)))}


def test_only_the_occupancy_model_hands_a_checkout_back() -> None:
    assert _writers(SRC_DIR) == {HOME}


def test_the_scan_sees_every_spelling_of_a_second_release(tmp_path: Path) -> None:
    spellings = {
        "by_update.py": "Worktree.objects.filter(pk=1).update(occupied_by='')\n",
        "by_dict.py": "FREE = {'occupied_by': '', 'occupied_at': None}\n",
        "by_attribute.py": "row.occupied_by = ''\n",
        "by_setattr.py": "setattr(row, 'occupied_by', '')\n",
        "reads_only.py": "Worktree.objects.filter(occupied_by='').exclude(occupied_by='')\n",
    }
    for name, source in spellings.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    assert _writers(tmp_path) == set(spellings) - {"reads_only.py"}
