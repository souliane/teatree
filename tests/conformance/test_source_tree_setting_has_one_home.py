"""The factory's source tree has one setting, read through ``teatree.paths`` alone, and its former name is gone."""

import ast
import re
from pathlib import Path

from teatree.deploy_layout import DEPLOY_DIR
from teatree.paths import SourceTree
from tests.conformance._src_tree import iter_all_parsed_modules

ROOT = Path(__file__).resolve().parents[2]
HOME = "src/teatree/paths.py"
#: The bootstrap that chooses which teatree runs cannot import teatree, so it spells the setting itself.
BOOTSTRAP = "src/t3_bootstrap/_main.py"
_CODE_ROOTS = ("src", "hooks", "scripts")
_TEXT_ROOTS = ("src", "hooks", "scripts", "deploy", "skills", "docs", "dev")
_TEXT_SUFFIXES = frozenset({".py", ".md", ".sh", ".yaml", ".yml", ".toml", ".json", ".txt"})
FORMER_NAME = re.compile(r"\b" + "T3_" + r"REPO\b")


def _spellings(tree: ast.Module) -> list[int]:
    return [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == SourceTree.SETTING
    ]


def _modules_spelling_the_setting(modules: dict[str, ast.Module]) -> set[str]:
    return {relative for relative, tree in modules.items() if _spellings(tree)}


def _code() -> dict[str, ast.Module]:
    return {
        path.relative_to(ROOT).as_posix(): tree
        for root in _CODE_ROOTS
        for path, tree in iter_all_parsed_modules(ROOT / root)
    }


def _text_files() -> list[Path]:
    files = [path for root in _TEXT_ROOTS for path in (ROOT / root).rglob("*") if path.suffix in _TEXT_SUFFIXES]
    return [*files, *ROOT.glob("*.md"), *(ROOT / DEPLOY_DIR).rglob("Dockerfile*")]


def test_only_the_home_and_the_bootstrap_spell_the_source_tree_setting() -> None:
    assert _modules_spelling_the_setting(_code()) == {HOME, BOOTSTRAP}


def test_the_rule_sees_a_second_reader_spelling_the_setting() -> None:
    planted = ast.parse(f'tree = os.environ.get("{SourceTree.SETTING}", "")\n')

    assert _modules_spelling_the_setting({"example/planted.py": planted}) == {"example/planted.py"}


def test_the_former_name_of_the_source_tree_setting_is_named_nowhere() -> None:
    named = sorted(
        path.relative_to(ROOT).as_posix()
        for path in _text_files()
        if path.is_file() and FORMER_NAME.search(path.read_text(encoding="utf-8", errors="replace"))
    )

    assert named == []
