"""One decision compares a completed push with the ticket's later workflow transitions."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_only_the_push_job_compares_its_finish_with_ticket_progress() -> None:
    decisions = set()
    for path in python_files(SRC_DIR):
        source = path.read_text(encoding="utf-8")
        if "state_edges" not in source or "finished_at" not in source:
            continue
        for function in (node for node in ast.walk(parsed_file(path)) if isinstance(node, ast.FunctionDef)):
            attributes = {node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)}
            if {"state_edges", "finished_at"} <= attributes:
                decisions.add((path.relative_to(SRC_DIR).as_posix(), function.name))
    assert decisions == {("started_tickets/push_job.py", "owes_outcome")}
