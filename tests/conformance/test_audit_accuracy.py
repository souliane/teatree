"""The conversation audit takes its accuracy from the confusion matrix."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_the_renderers_and_command_use_the_same_measured_accuracy() -> None:
    for module, name in (
        ("eval/confusion_matrix.py", "render_confusion_text"),
        ("eval/confusion_matrix.py", "render_confusion_json"),
        ("cli/eval/audit.py", "audit"),
    ):
        function = next(node for node in parsed_file(SRC_DIR / module).body if getattr(node, "name", "") == name)
        assert any(isinstance(node, ast.Attribute) and node.attr == "accuracy" for node in ast.walk(function)), name
        assert not any(isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) for node in ast.walk(function)), (
            name
        )
