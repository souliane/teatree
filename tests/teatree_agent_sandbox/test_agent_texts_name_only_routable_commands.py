"""Every `t3` command the factory tells an agent to run is one a slot can run: no refusal asks for a refused verb."""

import ast
import re
from pathlib import Path

import pytest

from teatree.agent_sandbox.t3_routes import Via, classify

AGENT_TEXT_ROOT = Path(__file__).parents[2] / "src" / "teatree" / "agents"

_BACKTICKED = re.compile(r"`t3 ([^`{]+)")
_COMMAND_WORD = re.compile(r"<overlay>|[a-z][a-z0-9-]*")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    firsts = (node.body[0] for node in ast.walk(tree) if isinstance(node, holders) and node.body)
    return {id(first.value) for first in firsts if isinstance(first, ast.Expr)}


def _command_words(text: str) -> list[list[str]]:
    spelled = [match.group(1) for match in _BACKTICKED.finditer(text)]
    if text.startswith("t3 "):
        spelled.append(text.removeprefix("t3 "))
    commands = []
    for raw in spelled:
        words = []
        for word in raw.split():
            if not _COMMAND_WORD.fullmatch(word):
                break
            words.append(word)
        if words:
            commands.append(words)
    return commands


def _named_commands() -> set[tuple[str, str]]:
    named = set()
    for path in sorted(AGENT_TEXT_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                named.update((path.name, " ".join(words)) for words in _command_words(node.value))
    return named


def test_no_text_an_agent_reads_asks_for_a_verb_the_slot_refuses() -> None:
    asked_in_vain = sorted(
        (file, command) for file, command in _named_commands() if classify(command.split()).via is Via.REFUSED
    )

    assert not asked_in_vain, (
        f"these texts name a command t3_routes.toml refuses in a slot, so the agent cannot run what it is told: "
        f"{asked_in_vain}"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("rerun `t3 tool revert-sweep --expect-sha abc`", [["tool", "revert-sweep"]]),
        ("t3 tool revert-sweep --expect-sha ", [["tool", "revert-sweep"]]),
        (
            "use `t3 <overlay> e2e run <id>` then `t3 review post-comment`",
            [["<overlay>", "e2e", "run"], ["review", "post-comment"]],
        ),
        ("the word t3 alone names nothing, and `ls -la` is no t3 command", []),
    ],
)
def test_the_reader_finds_the_commands_in_backticks_and_in_a_leading_command_string(
    text: str, expected: list[list[str]]
) -> None:
    assert _command_words(text) == expected
