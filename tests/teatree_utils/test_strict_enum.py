"""One reader turns a setting's text into a member of its enum; no enum parses its own value."""

import ast
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

import pytest

from teatree.config.agent_enums import AgentHarness, AgentHarnessProvider, DecisionModelMode
from teatree.quality.test_shape import Mode
from teatree.utils.strict_enum import parse_member

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
# Refusals of something other than an unknown enum value: a scale of strings, a provider its harness does not take.
_OTHER_REFUSALS = {"config/agent_spawn.py", "agents/_runner_env.py"}


class _Colour(StrEnum):
    RED = "red"
    BLUE = "blue"


def test_a_member_is_read_whatever_its_case_and_spacing() -> None:
    assert parse_member(_Colour, "  Blue ", "colour") is _Colour.BLUE


def test_anything_else_is_refused_naming_the_setting_and_every_valid_value() -> None:
    with pytest.raises(ValueError, match=r"^Invalid colour 'green'; valid values: red, blue$"):
        parse_member(_Colour, "green", "colour")


@pytest.mark.parametrize(
    ("parse", "setting"),
    [
        (AgentHarness.parse, "agent_harness"),
        (AgentHarnessProvider.parse, "agent_harness_provider"),
        (DecisionModelMode.parse, "decision_model"),
        (Mode.parse, "test_shape mode"),
    ],
)
def test_every_enum_setting_refuses_through_the_one_reader(parse: Callable[[str], StrEnum], setting: str) -> None:
    with pytest.raises(ValueError, match=rf"^Invalid {setting} 'nonsense'; valid values: "):
        parse("nonsense")


def test_no_other_module_words_the_refusal_of_an_enum_setting() -> None:
    worded = {
        path.relative_to(_SRC).as_posix()
        for path in sorted(_SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.JoinedStr)
        and any(isinstance(part, ast.Constant) and "; valid values: " in str(part.value) for part in node.values)
    }

    assert worded == {"utils/strict_enum.py", *_OTHER_REFUSALS}
