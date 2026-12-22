"""An admin's answer counts the same from chat and from the dashboard; only the chat transport asks which it was."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
CHAT_TRANSPORT = {
    "loop/question_binding.py::apply_bound_answer": "names the chat account that replied",
    "loop/question_binding_outcomes.py::via": "a reply the chat transport binds came from chat",
    "loop/question_binding_outcomes.py::verified_person": "names the chat account that replied",
    "ticket_intake/intake_refine_dispatch.py::_slack_answerer": "replies to the chat account that answered",
    "core/models/deferred_question.py::OWNER_CHANNELS": "the one home of the owner's answer channels",
    "core/models/deferred_question.py::ADMIN_ANSWER_CHANNELS": "the one home of an admin's answer channels",
    "core/models/deferred_question.py::answered_in_slack_between": "whether the owner is at the chat right now",
}


def _is_the_chat_channel(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "SLACK"
        and (
            (isinstance(node.value, ast.Attribute) and node.value.attr == "ResolvedVia")
            or (isinstance(node.value, ast.Name) and node.value.id == "ResolvedVia")
        )
    )


def _places_naming_the_chat_channel(tree: ast.AST) -> set[str]:
    """The function, or the module or class level name, each use of the chat channel sits in."""
    found: set[str] = set()

    def walk(node: ast.AST, place: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            place = node.name
        elif isinstance(node, ast.Assign | ast.AnnAssign) and not place:
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            place = target.id if isinstance(target, ast.Name) else ""
        if _is_the_chat_channel(node):
            found.add(place)
        for child in ast.iter_child_nodes(node):
            walk(child, place)

    walk(tree, "")
    return found


def _asking(root: Path) -> set[str]:
    return {
        f"{path}::{place}"
        for path, tree in relative_modules(root).items()
        for place in _places_naming_the_chat_channel(tree)
    }


def test_only_the_chat_transport_names_the_chat_answer_channel() -> None:
    assert _asking(SRC) == set(CHAT_TRANSPORT)


def test_the_scan_sees_a_comparison_and_a_filter_that_take_only_a_chat_answer(tmp_path: Path) -> None:
    (tmp_path / "gate.py").write_text("ok = row.resolved_via == DeferredQuestion.ResolvedVia.SLACK\n", encoding="utf-8")
    (tmp_path / "query.py").write_text(
        "def chat_answers(qs):\n    return qs.filter(resolved_via__in={ResolvedVia.SLACK})\n", encoding="utf-8"
    )

    assert _asking(tmp_path) == {"gate.py::ok", "query.py::chat_answers"}
