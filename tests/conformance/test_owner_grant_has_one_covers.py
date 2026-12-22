"""One covers, no wildcard grant for a named writer, and no card option that sends the owner to a terminal."""

import ast
from collections.abc import Iterator

from teatree.core.issue_writes.note_authority import ISSUE_NOTE_GATE
from teatree.core.modelkit.card_option import ALLOWABLE_GATES, OWNER_STEP
from teatree.core.modelkit.card_subject import SubjectKind
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE, REPLACE_BRANCH_GATE
from teatree.loop.owner_grant_recorder import _WRITER_CHECKS
from tests.conformance._src_tree import SRC_DIR, python_files, src_modules

HOME = "core/models/owner_grant.py"
SCOPE = "core/answering/owner_grant_scope.py"
TERMINAL_VERB = "core/management/commands/grant.py"
STANDING_ORDER = "core/answering/standing_order.py"
RECORDER = "loop/owner_grant_recorder.py"
GATE_TABLE = "hooks/gate_escape.py"

#: Each gate a writer names through ``OwnerGrantManager.naming``, and how a grant for it is recorded.
NAMED_WRITERS = {
    "ISSUE_NOTE_GATE": "an owner's answer to a card that declares it (card_option.ALLOWABLE_GATES)",
    "OWNER_QUESTION_GATE": "the standing order, recorded under its own kind-of-decision subject",
    "PRODUCT_APPROVAL_GATE": "a message ordering the merge (modelkit/merge_order), or a yes to a card declaring it",
    "REPLACE_BRANCH_GATE": "the owner's yes to a card declaring it on the ticket and the one pushed commit that goes",
    "SUBSTRATE_AUTO_MERGE_GATE": "a person's own terminal, `grant record`, naming the overlay",
    "ORDERED_TEXT_GATE": "the owner's own order in their own chat naming the merge request, recorded by the recorder",
}


def _walk() -> Iterator[tuple[str, ast.AST]]:
    for path, tree in src_modules():
        relative = str(path.relative_to(SRC_DIR))
        for node in ast.walk(tree):
            yield relative, node


def _calls(name: str) -> Iterator[tuple[str, ast.Call]]:
    for relative, node in _walk():
        if isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        ):
            yield relative, node


def _records_an_owner_grant(call: ast.Call) -> bool:
    manager = call.func.value if isinstance(call.func, ast.Attribute) else None
    return (
        isinstance(manager, ast.Attribute)
        and manager.attr == "objects"
        and isinstance(manager.value, ast.Name)
        and manager.value.id == "OwnerGrant"
    )


def test_the_wildcard_gate_is_named_in_the_home_the_one_scope_function_and_the_terminal_verb_only() -> None:
    users = {relative for relative, node in _walk() if isinstance(node, ast.Name) and node.id == "ALL_GATES"}

    assert users == {HOME, SCOPE, TERMINAL_VERB}


def test_a_gate_is_matched_against_a_grant_inside_covers_and_nowhere_else() -> None:
    [(relative, call)] = [(r, c) for r, c in _calls("covered_names") if r != GATE_TABLE]
    [covers] = [
        node for found, node in _walk() if found == HOME and isinstance(node, ast.FunctionDef) and node.name == "covers"
    ]

    assert relative == HOME
    assert covers.lineno < call.lineno <= (covers.end_lineno or 0)


def test_a_grant_is_recorded_from_the_terminal_the_recorder_the_standing_order_and_nowhere_else() -> None:
    recorders = {relative for relative, call in _calls("record") if _records_an_owner_grant(call)}

    assert recorders == {TERMINAL_VERB, RECORDER, STANDING_ORDER}


def test_every_writer_that_names_its_gate_has_a_declared_way_to_record_its_grant() -> None:
    named = {call.args[0].id for _, call in _calls("naming") if call.args and isinstance(call.args[0], ast.Name)}

    assert named == set(NAMED_WRITERS)


def _option_texts(call: ast.Call) -> list[str]:
    named = [keyword.value for keyword in call.keywords if keyword.arg in {"label", "description"}]
    return [
        part.value
        for part in [*call.args[:2], *named]
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    ]


def test_no_card_option_the_factory_words_tells_the_owner_to_use_a_terminal_or_do_a_step() -> None:
    offenders = []
    for path in python_files(SRC_DIR):
        source = path.read_text(encoding="utf-8")
        if "CardOption(" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "CardOption":
                offenders += [
                    f"{path.relative_to(SRC_DIR)}:{node.lineno}: {text}"
                    for text in _option_texts(node)
                    if OWNER_STEP.search(text)
                ]

    assert offenders == []


def test_a_card_may_allow_only_a_gate_whose_writer_the_recorder_reads_back() -> None:
    assert {gate: allowed.kind for gate, allowed in ALLOWABLE_GATES.items()} == {
        ISSUE_NOTE_GATE: SubjectKind.ISSUE,
        PRODUCT_APPROVAL_GATE: SubjectKind.MERGE_REQUEST,
        REPLACE_BRANCH_GATE: SubjectKind.ISSUE,
    }
    assert set(_WRITER_CHECKS) == set(ALLOWABLE_GATES)
