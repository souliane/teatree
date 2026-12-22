"""Every rubric row passes through ``smoke_rubric.Entry``, which keeps guard-behaviour wording off every surface it reaches.

The rubric file is rewritten by every smoke run and its failed rows become forge issues, so the wording rule is one
constant read by one constructor, and a row is built nowhere but the rubric module and the follow-up that fills it.
"""

import ast
from pathlib import Path

import pytest

from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_rubric import GUARD_WORDING, WORDING_RULE, Entry, Header, Rubric
from teatree.smoke.smoke_ticket import CHECKS, smoke_ticket

pytestmark = pytest.mark.django_db

SRC = Path(__file__).resolve().parents[2] / "src"
_ROW_BUILDERS = {"smoke_rubric.py", "smoke_followup.py", "smoke_short_tier.py"}


def _fixture_rubric() -> str:
    rows = "\n".join(
        f"| {check.id} | {check.capability} | tested {check.id} | {smoke_rubric.FAILED} | "
        f"invented row with {GUARD_WORDING[index % len(GUARD_WORDING)]} | invented fix, {GUARD_WORDING[-1]} |"
        for index, check in enumerate(CHECKS)
    )
    return f"- Run: smoke-x-1\n- Date: d\n- Image: i\n- Instance: x\n\n| a | b | c | d | e | f |\n| --- |\n{rows}\n"


def _builds_a_row(path: Path) -> bool:
    tree = ast.parse(path.read_text("utf-8"))
    bare_name_is_the_row = path.name == "smoke_rubric.py" or any(
        isinstance(node, ast.ImportFrom)
        and node.module == smoke_rubric.__name__
        and any(alias.name == "Entry" for alias in node.names)
        for node in ast.walk(tree)
    )
    return any(
        isinstance(node, ast.Call)
        and (
            (bare_name_is_the_row and isinstance(node.func, ast.Name) and node.func.id == "Entry")
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "Entry"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "smoke_rubric"
            )
        )
        for node in ast.walk(tree)
    )


class TestSmokeRubric:
    def test_every_row_of_a_run_that_wrote_guard_wording_renders_and_files_none_of_it(self) -> None:
        rubric = smoke_rubric.parse(_fixture_rubric())
        rendered = smoke_rubric.render(rubric).casefold()

        assert len(rubric.entries) == len(CHECKS)
        assert [phrase for phrase in GUARD_WORDING if phrase in rendered] == []
        assert all(entry.evidence == entry.fix == smoke_rubric.WITHHELD for entry in rubric.entries)

    def test_a_row_naming_what_was_refused_and_how_to_fix_it_is_kept_word_for_word(self) -> None:
        neutral = Entry(
            "loops",
            "schedule",
            "tested",
            smoke_rubric.BLOCKED,
            "loop status refused in a slot",
            "Run it on the worker.",
        )

        assert (neutral.evidence, neutral.fix) == ("loop status refused in a slot", "Run it on the worker.")

    @pytest.mark.parametrize("phrase", GUARD_WORDING)
    def test_each_listed_phrase_is_withheld_whatever_its_case(self, phrase: str) -> None:
        assert Entry("x", "x", phrase.upper(), smoke_rubric.FAILED, phrase, "").tested == smoke_rubric.WITHHELD

    def test_the_smoke_ticket_states_the_wording_rule_once(self) -> None:
        rubric = Rubric(Header("r", "d", "i", "x"), ())

        assert smoke_ticket("smoke-x-1", "x").description.count(WORDING_RULE) == 1
        assert smoke_rubric.parse(smoke_rubric.render(rubric)) == rubric

    def test_a_rubric_row_is_built_only_by_the_rubric_module_the_follow_up_and_the_short_tier(self) -> None:
        builders = {path.name for path in SRC.rglob("*.py") if _builds_a_row(path)}

        assert builders == _ROW_BUILDERS

    def test_the_guard_wording_list_is_defined_once(self) -> None:
        holders = [path.name for path in SRC.rglob("*.py") if "GUARD_WORDING: " in path.read_text("utf-8")]

        assert holders == ["smoke_rubric.py"]
