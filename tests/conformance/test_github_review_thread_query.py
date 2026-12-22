"""The approval counter and review discussion list share one GitHub query."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_one_query_requests_review_thread_resolution_and_page_completion() -> None:
    queries = [
        (path.name, node.value)
        for path in (SRC_DIR / "backends/github").glob("*.py")
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "reviewThreads(" in node.value
    ]
    assert [path for path, _ in queries] == ["review_threads.py"]
    assert all(field in queries[0][1] for field in ("isResolved", "hasNextPage", "endCursor", "username: login"))
