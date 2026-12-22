"""The change-type set has one home, ``teatree.types.CONVENTIONAL_TYPES``: no other module spells it out."""

import ast
from pathlib import Path

from teatree.types import CONVENTIONAL_TYPES
from tests.conformance._src_tree import iter_all_parsed_modules

ROOT = Path(__file__).resolve().parents[2]
HOME = ROOT / "src" / "teatree" / "types.py"
SCANNED = (ROOT / "src" / "teatree", ROOT / "hooks", ROOT / "scripts")
ANCHORS = frozenset({"feat", "fix"})


def _spells_the_set(names: set[str]) -> bool:
    named = names & set(CONVENTIONAL_TYPES)
    return bool(named & ANCHORS) and (named >= ANCHORS or len(named) >= 4)


def _type_sets(tree: ast.Module) -> list[int]:
    lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and ("feat|fix" in node.value or "fix|feat" in node.value)
    ]
    lines += [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set))
        and _spells_the_set({element.value for element in node.elts if isinstance(element, ast.Constant)})
    ]
    return lines


def test_no_module_but_the_home_spells_the_type_set() -> None:
    found = [
        f"{path.relative_to(ROOT)}:{line}"
        for root in SCANNED
        for path, tree in iter_all_parsed_modules(root)
        if path != HOME
        for line in _type_sets(tree)
    ]

    assert found == []


def test_the_scan_sees_a_planted_type_set() -> None:
    planted = ast.parse(
        'TYPES = ("feat", "fix", "docs")\n'
        'PATTERN = r"^(feat|fix): .+"\n'
        'REVERSED = r"^(fix|feat): .+"\n'
        'NO_FEAT = ["fix", "docs", "chore", "test"]\n'
        'POLICY = {"feat", "perf", "build"}\n'
        'VERBS = ("fix", "refactor", "debug")\n'
    )

    assert sorted(_type_sets(planted)) == [1, 2, 3, 4]
