"""An operational park's internal card is written by one function, so a park and its re-recorded card read the same."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = ("teatree/started_tickets/parks.py", "record_park_card")


#: Every card writer takes its marker as one of these keywords; a query passes it too, and only reads.
_MARKER_KEYWORDS = frozenset({"dedupe_marker", "marker"})
_QUERIES = frozenset({"filter", "exclude", "get"})


def _is_park_marker(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", "") == "park_marker"


def _park_marker_names(nodes: tuple[ast.AST, ...]) -> set[str]:
    return {
        target.id
        for node in nodes
        if isinstance(node, ast.Assign) and _is_park_marker(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _writes_a_park_card(call: ast.Call, marker_names: set[str]) -> bool:
    if getattr(call.func, "attr", None) in _QUERIES:
        return False
    return any(
        keyword.arg in _MARKER_KEYWORDS
        and (
            _is_park_marker(keyword.value) or (isinstance(keyword.value, ast.Name) and keyword.value.id in marker_names)
        )
        for keyword in call.keywords
    )


def _function_writes_card(function: ast.FunctionDef) -> bool:
    nodes = tuple(ast.walk(function))
    markers = _park_marker_names(nodes)
    return any(isinstance(node, ast.Call) and _writes_a_park_card(node, markers) for node in nodes)


def _writers(trees: dict[str, ast.Module]) -> list[tuple[str, str]]:
    return sorted(
        {
            (name, function.name)
            for name, tree in trees.items()
            for function in walk_nodes(tree)
            if isinstance(function, ast.FunctionDef) and _function_writes_card(function)
        }
    )


def test_one_function_writes_the_park_card() -> None:
    assert _writers(relative_modules(SRC)) == [HOME]


def test_the_scan_sees_a_second_writer(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def park_again(ticket):\n    DeferredQuestion.record('x', dedupe_marker=park_marker(ticket.pk, 'gate'))\n"
    )

    assert _writers(relative_modules(tmp_path)) == [("second.py", "park_again")]


def test_the_scan_sees_a_second_writer_through_a_bound_marker(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def park_again(ticket):\n"
        "    marker = park_marker(ticket.pk, 'gate')\n"
        "    DeferredQuestion.record('x', dedupe_marker=marker)\n"
    )

    assert _writers(relative_modules(tmp_path)) == [("second.py", "park_again")]


def test_the_scan_sees_a_second_writer_through_the_asking_ladder(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def ask_again(ticket, card):\n    ask('x', card=card, marker=park_marker(ticket.pk, 'gate'))\n"
    )

    assert _writers(relative_modules(tmp_path)) == [("second.py", "ask_again")]


def test_the_scan_sees_a_second_writer_through_any_card_writer(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def settle_again(ticket, rule):\n"
        "    marker = park_marker(ticket.pk, 'gate')\n"
        "    apply_rule('x', marker=marker, rule=rule, about={})\n"
        "    record_internal('x', dedupe_marker=marker)\n"
    )

    assert _writers(relative_modules(tmp_path)) == [("second.py", "settle_again")]


def test_a_read_of_the_park_marker_is_not_a_write(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        "def is_open(ticket):\n"
        "    marker = park_marker(ticket.pk, 'gate')\n"
        "    return DeferredQuestion.pending().filter(dedupe_marker=marker).exists()\n"
    )

    assert _writers(relative_modules(tmp_path)) == []
