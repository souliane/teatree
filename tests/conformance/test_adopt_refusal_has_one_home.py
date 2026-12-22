"""What may be registered as a ticket's checkout has one definition each, which every adoption path asks."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
ADOPTION = "teatree/core/provision/worktree_adopt.py"
CHECKOUT_KINDS = "teatree/core/worktree/checkout_gitdir.py"
DEFAULT_BRANCHES_HOME = "teatree/utils/default_branches.py"
_DEFAULT_BRANCHES = "NON_FEATURE_BRANCHES"
_REFUSING = ("assert_ticket_checkout", "never_a_ticket_checkout")
_ASKS = ("assert_adoptable", *_REFUSING)


def _defined_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.AnnAssign):
            names.add(getattr(node.target, "id", ""))
        elif isinstance(node, ast.Assign):
            names.update(getattr(target, "id", "") for target in node.targets)
    return names & {_DEFAULT_BRANCHES, *_REFUSING}


def _defining(root: Path) -> dict[str, set[str]]:
    found = {
        str(path.relative_to(root)): _defined_names(ast.parse(path.read_text(encoding="utf-8")))
        for path in python_files(root)
    }
    return {module: names for module, names in found.items() if names}


def _asking(path: Path) -> set[str]:
    return {
        getattr(node.func, "id", getattr(node.func, "attr", ""))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
    } & set(_ASKS)


def test_the_default_branches_and_the_two_refusals_each_have_one_definition() -> None:
    assert _defining(SRC) == {
        ADOPTION: {"assert_ticket_checkout"},
        CHECKOUT_KINDS: {"never_a_ticket_checkout"},
        DEFAULT_BRANCHES_HOME: {_DEFAULT_BRANCHES},
    }


def test_the_ticket_command_the_row_release_and_the_drift_report_ask_the_home() -> None:
    commands = SRC / "teatree/core/management/commands/_workspace/ticket_intake.py"
    assert _asking(commands) == {"assert_adoptable", "assert_ticket_checkout"}
    assert _asking(SRC / "teatree/core/worktree/dead_row_release.py") == {"never_a_ticket_checkout"}
    assert _asking(SRC / "teatree/core/worktree/reconcile.py") == {"never_a_ticket_checkout"}


def test_the_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def assert_ticket_checkout(path, branch):\n    return None\n", encoding="utf-8"
    )

    assert _defining(tmp_path) == {"second.py": {"assert_ticket_checkout"}}
