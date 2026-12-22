"""A forge label is compared through ``label_match.normalize_labels`` alone, whatever its case or spacing."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/label_match.py"
#: The modules that match intake labels: the exclude tier, the board order, the umbrella and standing start labels,
#: and the routing, foreign-loop and human-only labels.
LABEL_MATCHERS = frozenset(
    {
        "teatree/core/intake/label_admission.py",
        "teatree/core/intake/queue_order.py",
        "teatree/core/intake/factory_admission.py",
        "teatree/ticket_intake/standing_start.py",
        "teatree/ticket_intake/intake_routing.py",
        "teatree/core/intake/umbrella.py",
    }
)
NORMALIZER_NAMES = frozenset({"normalize_labels", "_label_key", "label_key", "normalize_label"})


def _casefolds_a_label(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Attribute)
        and child.attr == "casefold"
        and any(isinstance(name, ast.Name) and "label" in name.id.lower() for name in ast.walk(child.value))
        for child in ast.walk(node)
    )


def _hand_compares(tree: ast.Module) -> list[str]:
    return [
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) and _casefolds_a_label(function)
    ]


def test_no_label_matcher_casefolds_a_label_by_hand() -> None:
    modules = dict(every_src_module())

    assert {path: _hand_compares(modules[path]) for path in LABEL_MATCHERS if _hand_compares(modules[path])} == {}


def test_only_the_home_defines_a_label_normalization() -> None:
    found = sorted(
        (path, node.name)
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in NORMALIZER_NAMES
    )

    assert found == [(HOME, "normalize_labels")]


def test_the_scan_sees_a_hand_compared_label() -> None:
    planted = ast.parse("def on(issue, wanted):\n    return any(label.casefold() == wanted for label in issue)\n")

    assert _hand_compares(planted) == ["on"]
