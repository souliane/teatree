"""One claim comparison explains both refusals and the worker propagates it."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_the_task_claim_owns_the_reason_for_a_failed_renewal() -> None:
    owners = {
        file.relative_to(SRC_DIR).as_posix()
        for file in python_files(SRC_DIR)
        if "describe_lease_loss" in file.read_text(encoding="utf-8")
        for node in ast.walk(parsed_file(file))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "describe_lease_loss"
    }
    assert owners == {"core/models/task_claim.py"}
