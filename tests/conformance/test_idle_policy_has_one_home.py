"""How long a live session stays open and how many turns it takes is decided in one place: ``idle_policy_for``."""

import ast
import re
from pathlib import Path

import pytest

from teatree.agents import live_idle
from teatree.agents.live_idle import COORDINATOR_IDLE_SECONDS, idle_policy_for
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = Path(live_idle.__file__).resolve()
_WINDOW_OR_TURN_CAP = re.compile(r"^(default_|max_)?(idle_window|follow_up_turns)(_seconds)?$", re.IGNORECASE)
_SIZE_CAP = re.compile(r"(rotat\w*_tokens|resume_context_cap|resume_headroom|context_cap_tokens)", re.IGNORECASE)


def _named(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return node.id
    if isinstance(node, (ast.arg, ast.keyword)):
        return node.arg
    if isinstance(node, ast.alias):
        return node.asname or node.name
    return None


def _spellings_outside_the_home(root: Path, home: Path = HOME) -> list[str]:
    return [
        f"{path.relative_to(root)}:{getattr(node, 'lineno', 0)}: {name}"
        for path in python_files(root)
        if path.resolve() != home
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (name := _named(node)) and _WINDOW_OR_TURN_CAP.match(name)
    ]


def test_no_other_module_defines_an_idle_window_or_a_turn_cap() -> None:
    assert _spellings_outside_the_home(SRC) == []


@pytest.mark.parametrize(
    "source", ["IDLE_WINDOW_SECONDS = 60", "MAX_FOLLOW_UP_TURNS = 4", "def f(idle_window_seconds=1): ..."]
)
def test_the_scan_sees_a_second_definition(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source + "\n", encoding="utf-8")

    assert len(_spellings_outside_the_home(tmp_path)) == 1


@pytest.mark.parametrize("phase", ["planning", "coding", "reviewing", "answering"])
def test_a_phase_that_is_not_coordinating_keeps_sixty_seconds_and_four_turns(phase: str) -> None:
    policy = idle_policy_for(phase)

    assert (policy.window_seconds, policy.max_turns) == (60.0, 4)
    assert policy.idle_counts_against_runtime


def test_the_coordinating_phase_ends_when_idle_and_has_no_turn_cap() -> None:
    policy = idle_policy_for("coordinating")

    assert (policy.window_seconds, policy.max_turns) == (COORDINATOR_IDLE_SECONDS, None)
    assert not policy.idle_counts_against_runtime


def _size_caps(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{getattr(node, 'lineno', 0)}: {name}"
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (name := _named(node)) and _SIZE_CAP.search(name)
    ]


def test_no_module_sets_a_size_of_its_own_on_a_conversation() -> None:
    """The served model's window is the only bound (``fits_its_window``); a named cap is a second one."""
    assert _size_caps(SRC) == []


@pytest.mark.parametrize(
    "source",
    [
        "COORDINATOR_ROTATION_TOKENS = 150_000",
        "RESUME_CONTEXT_CAP_TOKENS = 200_000",
        "def f(rotate_above_tokens=1): ...",
    ],
)
def test_the_scan_sees_a_size_cap(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source + "\n", encoding="utf-8")

    assert len(_size_caps(tmp_path)) == 1
