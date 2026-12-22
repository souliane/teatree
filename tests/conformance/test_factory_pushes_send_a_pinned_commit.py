"""A factory push sends the commit its caller judged: every ``push_branch`` call hands it a pinned ``BranchRef``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

#: Callers that run no check of their own before the push, so the commit ``push_branch`` judges is the one it sends.
JUDGED_BY_THE_PUSH = {"cli/push.py", "core/cleanup/cleanup_salvage.py"}


def _pinned(call: ast.Call) -> bool:
    branch = next((keyword.value for keyword in call.keywords if keyword.arg == "branch"), None)
    return isinstance(branch, ast.Call) and isinstance(branch.func, ast.Attribute) and branch.func.attr == "pinned"


def _unpinned_callers(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "push_branch"
        and not _pinned(node)
    }


def test_only_the_callers_the_push_itself_judges_send_a_bare_branch_name() -> None:
    assert _unpinned_callers(SRC_DIR) == JUDGED_BY_THE_PUSH


def test_the_scan_sees_a_caller_that_pushes_by_name(tmp_path: Path) -> None:
    (tmp_path / "by_name.py").write_text("push_branch(repo='.', branch='feat')\n", encoding="utf-8")
    (tmp_path / "pinned.py").write_text(
        "push_branch(repo='.', branch=BranchRef('feat').pinned(tip))\n", encoding="utf-8"
    )

    assert _unpinned_callers(tmp_path) == {"by_name.py"}
