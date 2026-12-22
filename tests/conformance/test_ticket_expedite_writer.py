"""A ticket is expedited only through the due date written on its forge issue, the one audited write path."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

WRITER = "core/issue_writes/due_date_write.py"


def _priority_writes() -> list[str]:
    writes = []
    for path, tree in parsed_modules(SRC_DIR):
        where = path.relative_to(SRC_DIR).as_posix()
        for node in ast.walk(tree):
            stored = isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr == "expedited"
            keyword = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"update", "create", "get_or_create", "update_or_create"}
                and any(kw.arg == "expedited" for kw in node.keywords)
            )
            if stored or keyword:
                writes.append(where)
    return writes


def test_only_the_due_date_write_changes_whether_a_ticket_is_expedited() -> None:
    assert _priority_writes() == [WRITER]
