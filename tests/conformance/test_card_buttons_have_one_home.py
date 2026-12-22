"""A card's option buttons are built in one module, and a tap on them is matched to its card in one module."""

import ast
from pathlib import Path

from teatree.core import owner_question_message
from teatree.loop import question_click
from tests.conformance._src_tree import iter_all_parsed_modules

SRC = Path(__file__).resolve().parents[2] / "src"
BUTTONS = Path(owner_question_message.__file__).resolve()
TAPS = Path(question_click.__file__).resolve()
_PREFIX = owner_question_message.OPTION_ACTION_PREFIX
_TAP_MATCHING = frozenset({"parse_tap", "card_keys"})


def _modules(root: Path) -> list[tuple[Path, ast.Module]]:
    return [(path.resolve(), tree) for path, tree in iter_all_parsed_modules(root)]


def _spelled_prefix(root: Path) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _PREFIX in node.value
    ]


def _tap_matching_calls(root: Path) -> list[str]:
    calls = []
    for path, tree in _modules(root):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in _TAP_MATCHING:
                calls.append(f"{path}:{node.lineno}: {name}")
    return calls


def test_the_option_button_prefix_is_spelled_only_where_the_buttons_are_built() -> None:
    assert [hit for hit in _spelled_prefix(SRC) if not hit.startswith(f"{BUTTONS}:")] == []


def test_only_the_tap_module_reads_a_tap_and_the_card_it_belongs_to() -> None:
    assert [hit for hit in _tap_matching_calls(SRC) if not hit.startswith(f"{TAPS}:")] == []


def test_a_planted_second_spelling_and_a_second_matcher_are_found(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(f'ACTION = "{_PREFIX}1"\ncard = tap.card_keys()\nseen = parse_tap(payload)\n', encoding="utf-8")

    assert len(_spelled_prefix(tmp_path)) == 1
    assert [hit.rsplit(": ", 1)[1] for hit in _tap_matching_calls(tmp_path)] == ["card_keys", "parse_tap"]
