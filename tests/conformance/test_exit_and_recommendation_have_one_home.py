import ast
from collections.abc import Callable

from teatree.core.modelkit.card_option import DELEGATION_REPLIES
from tests.conformance._src_tree import every_src_module

_EXIT_HOME = "teatree/utils/exit_status.py"
_OPTION_HOME = "teatree/core/modelkit/card_option.py"
# They show each option's own mark, or read an ask's advised answer; deciding which option is advised is the home's.
_MARKS_THE_RECOMMENDATION = frozenset(
    {
        ("teatree/core/modelkit/question_card.py", "option_row"),
        ("teatree/core/owner_question_message.py", "_option"),
        ("teatree/owner_asks/option_reading.py", "_described"),
        ("teatree/started_tickets/asks.py", "record_evidenced_ask"),
    }
)
_NOTES_HOME = "teatree/core/models/question_text.py"


type Finder = Callable[[ast.Module], list[ast.AST]]


def _offenders(home: str, find: Finder) -> list[str]:
    return [
        f"{path}:{getattr(node, 'lineno', 0)}"
        for path, tree in every_src_module()
        if path != home
        for node in find(tree)
    ]


def _recommendation_readers() -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in every_src_module()
        if path != _OPTION_HOME
        for node in _recommendation_reads(tree, path)
    ]


def _matching(offends: Callable[[ast.AST], bool]) -> Finder:
    return lambda tree: [node for node in ast.walk(tree) if offends(node)]


def _is_signal_offset(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == 128


def _named(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _signal_offsets(tree: ast.Module) -> list[ast.AST]:
    bound = {"SIGNAL_STATUS"} | {
        _named(target)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign) and _is_signal_offset(node.value)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    } - {""}

    def offset(side: ast.AST) -> bool:
        return _is_signal_offset(side) or _named(side) in bound

    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp)
        and (
            (isinstance(node.op, ast.Sub) and offset(node.left))
            or (isinstance(node.op, ast.Add) and _adds_a_signal(node.left, node.right, offset))
        )
    ]


def _adds_a_signal(left: ast.AST, right: ast.AST, offset: Callable[[ast.AST], bool]) -> bool:
    return (offset(left) and _names_a_signal(right)) or (offset(right) and _names_a_signal(left))


def _names_a_signal(node: ast.AST) -> bool:
    negated = isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
    return negated or any("sig" in _named(part).casefold() for part in ast.walk(node))


def _enclosing_function(tree: ast.Module) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            owner |= dict.fromkeys(ast.walk(function), function.name)
    return owner


def _recommendation_reads(tree: ast.Module, path: str) -> list[ast.AST]:
    owner = _enclosing_function(tree)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "recommended"
        and isinstance(node.ctx, ast.Load)
        and (path, owner.get(node, "")) not in _MARKS_THE_RECOMMENDATION
    ]


def _lists_delegation_replies(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return False
    text = " ".join(node.value.casefold().split())
    return text.strip(" .!'\"") in DELEGATION_REPLIES or sum(phrase in text for phrase in DELEGATION_REPLIES) > 1


def test_only_exit_status_turns_a_signal_into_a_shell_status() -> None:
    assert _offenders(_EXIT_HOME, _signal_offsets) == []


def test_only_card_option_decides_which_option_is_recommended() -> None:
    assert _recommendation_readers() == []


def test_only_card_option_spells_the_delegation_replies() -> None:
    assert _offenders(_OPTION_HOME, _matching(_lists_delegation_replies)) == []


def _compares_a_note_to_text(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    sides = [node.left, *node.comparators]
    return any(isinstance(side, ast.Attribute) and side.attr == "note" for side in sides) and any(
        isinstance(side, ast.Constant) and isinstance(side.value, str) for side in sides
    )


def test_answer_notes_are_compared_through_their_named_constants() -> None:
    assert _offenders(_NOTES_HOME, _matching(_compares_a_note_to_text)) == []


def test_the_pins_recognise_a_copy() -> None:
    copy = ast.parse(
        "status = 128 - code\n"
        "_OFFSET: int = 128\n"
        "status = _OFFSET - code\n"
        "status = exit_status.SIGNAL_STATUS + signum\n"
        "_BATCH = 128\n"
        "end = start + _BATCH\n"
        "def affirmative(chosen):\n    return chosen.recommended\n"
        "def option_row(option):\n    return option.recommended\n"
        "prompt = \"('you pick', 'your call')\"\n"
        "tapped = audit.note == 'button'\n"
    )
    nodes = list(ast.walk(copy))
    assert len(_signal_offsets(copy)) == 3
    assert len(_recommendation_reads(copy, "teatree/core/modelkit/question_card.py")) == 1
    assert sum(map(_lists_delegation_replies, nodes)) == 1
    assert sum(map(_compares_a_note_to_text, nodes)) == 1
