"""The audit action of a card settled with an admin's earlier answer is spelled in one module only."""

import ast

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/models/question_actions.py"


def test_only_the_home_spells_the_coordinated_action() -> None:
    spellers = {
        str(path.relative_to(SRC_DIR))
        for path in python_files(SRC_DIR)
        if any(
            isinstance(node, ast.Constant) and node.value == "coordinated"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }

    assert spellers == {HOME}
