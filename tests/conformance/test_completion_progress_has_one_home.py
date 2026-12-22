"""The completion gate asks once whether the rows form an in-progress majority."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_the_progress_exception_has_a_single_decision_point() -> None:
    scanner = parsed_file(REPO_ROOT / "src/teatree/hooks/completion_claim_scanner.py")
    callers = [
        call
        for call in ast.walk(scanner)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_is_progress_report"
    ]
    assert len(callers) == 1
