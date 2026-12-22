"""Only `nit_prefix` writes the `Nit:` label or recognises a review label."""

import ast
import re

import pytest

from teatree.core.review import nit_prefix
from teatree.core.review.severity_words import SEVERITY_WORDS
from tests.conformance._src_tree import SRC_DIR, parsed_modules

_HOME = SRC_DIR / "core" / "review" / "nit_prefix.py"
_LABEL_PATTERN = re.compile(r"(?<![a-z])nit(?:\\b|\|)", re.IGNORECASE)
_WORD = re.compile(r"[a-z]+[0-9]*")


def _constants(module: ast.Module) -> list[ast.Constant]:
    return [node for node in ast.walk(module) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_no_second_place_writes_a_nit_prefix() -> None:
    writers = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, module in parsed_modules(SRC_DIR)
        if path != _HOME
        for node in _constants(module)
        if node.value.startswith("Nit: ")
    ]
    assert writers == []
    assert nit_prefix.NIT_COMMENT_PREFIX == "Nit: "


def test_no_second_regex_recognises_a_nit_label() -> None:
    compiled = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, module in parsed_modules(SRC_DIR)
        if path != _HOME
        for node in ast.walk(module)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "compile"
        and any(
            _LABEL_PATTERN.search(arg.value)
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        )
    ]
    assert compiled == []


def test_no_review_writer_emits_a_blocker_label() -> None:
    owner_card = SRC_DIR / "agents" / "escalation_composing_phase_block.py"
    writers = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, module in parsed_modules(SRC_DIR)
        if path != owner_card
        for node in _constants(module)
        if node.value.lstrip().removeprefix("- ").casefold().startswith("blocker: ")
    ]
    removed_calls = [
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, module in parsed_modules(SRC_DIR)
        for node in ast.walk(module)
        if (isinstance(node, ast.Name) and node.id == "blocker_comment")
        or (isinstance(node, ast.Attribute) and node.attr == "blocker_comment")
    ]
    assert writers + removed_calls == []


def _severity_literals(module: ast.Module) -> list[int]:
    """Lines of string constants spelling a severity word; the `Nit: ` prefix and docstrings are prose, not a list."""
    prose = {
        id(node.value)
        for node in ast.walk(module)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.lineno
        for node in _constants(module)
        if id(node) not in prose
        and node.value != nit_prefix.NIT_COMMENT_PREFIX
        and set(_WORD.findall(node.value.casefold())) & SEVERITY_WORDS
    ]


@pytest.mark.parametrize("word", sorted(SEVERITY_WORDS))
def test_every_severity_word_reads_as_a_label(word: str) -> None:
    assert nit_prefix.label_of(f"{word.upper()}: the lock leaks") == word
    assert nit_prefix.said_words(f"**{word}**: the lock leaks") == "the lock leaks"


def test_the_label_module_spells_no_severity_word_of_its_own() -> None:
    assert _severity_literals(ast.parse(_HOME.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize("planted", ['WORDS = re.compile(r"(nit|blocker|p[0-4])")', 'KIND = {"note": "nit"}'])
def test_a_planted_severity_literal_is_flagged(planted: str) -> None:
    assert _severity_literals(ast.parse(planted))
