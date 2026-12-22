"""Every inbox lists a person's cards through ``answerable_cards`` and answers one through ``answer_card_as_person``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import relative_modules

SRC = Path(__file__).resolve().parents[2] / "src"
#: Each inbox: the module that lists a person's cards and the one that takes the answer.
INBOXES = {
    "teatree/dash/waiting_cards.py": "teatree/dash/views/inbox.py",
    "teatree/mcp/question_answer_tool.py": "teatree/mcp/question_answer_tool.py",
}
HOME = "teatree/core/answering/card_authority.py"
_LISTING = {"pending", "card_answer_refusal"}


def _called(tree: ast.AST) -> set[str]:
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }


def _listing_a_persons_cards(root: Path) -> set[str]:
    return {
        path
        for path, tree in relative_modules(root).items()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and _called(node) >= _LISTING
    }


def test_both_inboxes_call_the_one_listing_and_the_one_answer() -> None:
    for lists, answers in INBOXES.items():
        assert "answerable_cards" in _called(ast.parse((SRC / lists).read_text(encoding="utf-8"))), lists
        assert "answer_card_as_person" in _called(ast.parse((SRC / answers).read_text(encoding="utf-8"))), answers


def test_only_the_dashboard_inbox_takes_a_card_button_as_a_person_s_own_choice() -> None:
    choosers = {path for path, tree in relative_modules(SRC).items() if "choose_card_option_as_person" in _called(tree)}

    assert choosers == {"teatree/dash/views/inbox.py"}


def test_only_the_card_authority_filters_the_pending_cards_a_person_may_answer() -> None:
    assert _listing_a_persons_cards(SRC) == {HOME}


def _identity_queries(root: Path) -> set[str]:
    return {
        path
        for path, tree in relative_modules(root).items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"filter", "get", "exclude"}
        and isinstance(manager := node.func.value, ast.Attribute)
        and manager.attr == "objects"
        and getattr(manager.value, "id", "") == "OperatorIdentity"
    }


def test_the_dashboard_finds_the_signed_in_person_through_the_identity_manager_alone() -> None:
    assert _identity_queries(SRC / "teatree/dash") == set()


def test_the_scan_sees_a_second_listing(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text(
        "def mine(who):\n    return [q for q in DeferredQuestion.pending() if not card_answer_refusal(q, who)]\n",
        encoding="utf-8",
    )

    assert _listing_a_persons_cards(tmp_path) == {"copy.py"}


def test_the_scan_sees_a_dashboard_identity_query(tmp_path: Path) -> None:
    (tmp_path / "view.py").write_text(
        "key = OperatorIdentity.objects.filter(user=request.user, platform='gitlab').first()\n", encoding="utf-8"
    )

    assert _identity_queries(tmp_path) == {"view.py"}
