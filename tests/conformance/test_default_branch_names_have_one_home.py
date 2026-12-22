import ast

from hooks.scripts import managed_repo
from teatree.core.gates import main_clone_env
from teatree.utils import default_branches
from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import python_files

_NAMES = frozenset({"main", "master", "develop", "development", "trunk", "release"})
_TRUNK_NAMES = _NAMES - {"main", "master"}
_HOME = SRC_ROOT / "utils" / "default_branches.py"
#: The main-clone guard's own pair mirrors the plugin script's, which cannot import teatree; the two are pinned equal.
_PLUGIN_MIRROR = SRC_ROOT / "core" / "gates" / "main_clone_env.py"


def _spells_the_names(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Set | ast.Tuple | ast.List):
            words = {item.value for item in node.elts if isinstance(item, ast.Constant)}
            if {"main", "master"} <= words or (len(words & _NAMES) >= 2 and words & _TRUNK_NAMES):
                return True
    return False


def test_the_default_branch_names_are_spelled_in_one_module() -> None:
    spelling = [path for path in python_files(SRC_ROOT) if _spells_the_names(ast.parse(path.read_text()))]

    assert spelling == sorted([_HOME, _PLUGIN_MIRROR])


def test_the_home_holds_every_default_branch_name() -> None:
    assert default_branches.PROTECTED_BRANCHES == _NAMES


def test_the_main_clone_guard_mirrors_the_plugin_scripts_pair() -> None:
    assert frozenset(managed_repo.DEFAULT_PROTECTED_BRANCHES) == main_clone_env.DEFAULT_PROTECTED_BRANCHES
