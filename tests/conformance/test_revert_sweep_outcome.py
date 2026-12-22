"""Only the inner test run decides that a reverted hunk was killed."""

import ast

from tests.conformance._src_tree import SRC_DIR, calls, parsed_file


def test_pytest_report_consumers_share_the_junit_reader() -> None:
    for path in ("quality/revert_sweep.py", "core/management/commands/_e2e_run_result.py"):
        tree = parsed_file(SRC_DIR / path)
        assert calls(tree, "read_junit_cases")
        assert all(
            not (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("defusedxml"))
            for node in ast.walk(tree)
        )


def test_a_hunk_kill_has_one_decider() -> None:
    deciders = [
        (path, func.name)
        for path in ("quality/revert_sweep.py", "cli/revert_sweep_tools.py")
        for func in ast.walk(parsed_file(SRC_DIR / path))
        if isinstance(func, ast.FunctionDef)
        and any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "HunkStatus"
            and node.attr == "KILLED"
            for node in ast.walk(func)
        )
    ]
    assert deciders == [("quality/revert_sweep.py", "from_report")]
