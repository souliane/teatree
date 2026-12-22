"""Board reconciliation keys forge evidence by overlay and issue in one place."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_board_issue_read_keys_have_one_owner() -> None:
    owners = []
    for path in (SRC_DIR / "loop/scanners").glob("board_reconcile*.py"):
        for node in ast.walk(parsed_file(path)):
            if not isinstance(node, ast.Tuple) or len(node.elts) != 2:
                continue
            scope, url = node.elts
            if isinstance(scope, ast.Attribute) and scope.attr == "overlay" and isinstance(url, ast.Call):
                owners.append(path.name)

    assert owners == ["board_reconcile_reads.py"]
