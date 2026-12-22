"""A banned commit trailer is defined in one list: the co-author and attribution lines, and the closing keywords."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

ROOT = Path(__file__).resolve().parents[2]
SIGNATURE_HOME = "src/teatree/hooks/ai_signature_scan.py"
CLOSING_HOME = "src/teatree/utils/close_keywords.py"
_ROOTS = ("src", "hooks", "scripts")
_REGEX_CALLS = frozenset({"compile", "search", "match", "fullmatch", "finditer", "findall", "sub", "subn", "split"})
_BANNED_SPELLINGS = (
    "co-authored-by",
    "generated with",
    "sent using claude",
    "drafted by claude",
    "via the assistant",
    "close[sd]?",
)

# Every other file whose regex spells one, and why it is not a second list.
NOT_A_SECOND_LIST: dict[str, str] = {}


def _module_constants(tree: ast.Module) -> dict[str, ast.expr]:
    return {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _text(node: ast.expr, constants: dict[str, ast.expr], seen: frozenset[str] = frozenset()) -> str:
    match node:
        case ast.Constant(value=str() as value):
            return value
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            return _text(left, constants, seen) + _text(right, constants, seen)
        case ast.JoinedStr(values=parts):
            return "".join(_text(part, constants, seen) for part in parts)
        case ast.FormattedValue(value=inner):
            return _text(inner, constants, seen)
        case ast.Name(id=name) if name in constants and name not in seen:
            return _text(constants[name], constants, seen | {name})
    return ""


def _regex_texts(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants = _module_constants(tree)
    return [
        _text(node.args[0], constants).casefold()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr in _REGEX_CALLS
        and node.args
    ]


def _files_spelling_a_banned_trailer_in_a_regex() -> set[str]:
    paths = (
        path
        for root in _ROOTS
        for path in python_files(ROOT / root)
        if "__pycache__" not in path.parts and ".venv" not in path.parts
    )
    return {
        str(path.relative_to(ROOT))
        for path in paths
        if any(spelling in text for text in _regex_texts(path) for spelling in _BANNED_SPELLINGS)
    }


def test_a_banned_trailer_is_spelled_in_a_regex_in_its_home_and_nowhere_else_but_the_listed_files() -> None:
    spelled = _files_spelling_a_banned_trailer_in_a_regex()

    assert {SIGNATURE_HOME, CLOSING_HOME} <= spelled, "the scan found nothing in the homes, so it proves nothing"
    assert spelled - {SIGNATURE_HOME, CLOSING_HOME, *NOT_A_SECOND_LIST} == set()


def test_every_listed_file_still_spells_one() -> None:
    spelled = _files_spelling_a_banned_trailer_in_a_regex()

    assert set(NOT_A_SECOND_LIST) - spelled == set()
