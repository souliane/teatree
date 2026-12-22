"""Which admin answered a card, and so acts for it, is read in ``core/models/acting_admin.py`` only, overlay included."""

import ast

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/models/acting_admin.py"
AUDIT_REPR = "core/models/deferred_question.py"


def _reads_a_resolver(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "resolver_id" and isinstance(node.ctx, ast.Load)
        for node in ast.walk(tree)
    )


def test_no_module_but_the_home_reads_who_answered_a_card() -> None:
    readers = {
        str(path.relative_to(SRC_DIR))
        for path in python_files(SRC_DIR)
        if _reads_a_resolver(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert readers == {HOME, AUDIT_REPR}
