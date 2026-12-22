"""Where each part of a command runs: every move is to a literal path; a move it cannot place marks every later part."""

from pathlib import Path

import pytest

from teatree.agents.command_walk import MOST_MOVES, Part, held_quote, walk
from teatree.agents.coordinator_path_rules import ProtectedPaths

PLACES = ProtectedPaths(workdir=Path("/srv/work"), home=Path("/home/u"))
START = (Path("/srv/work"),)


def _walked(command: str) -> list[Part]:
    return walk(command, START, PLACES)


@pytest.mark.parametrize(
    ("command", "last"),
    [
        ("cd ./repo && mv hooks x", Path("/srv/work/repo")),
        ("cd /srv/repo/.git && mv hooks x", Path("/srv/repo/.git")),
        ("pushd ~/repo && mv hooks x", Path("/home/u/repo")),
        ("env -C /srv/repo mv hooks x", Path("/srv/repo")),
    ],
)
def test_a_part_after_a_move_to_a_literal_path_runs_where_the_move_leads(command: str, last: Path) -> None:
    assert _walked(command)[-1] == Part(("mv", "hooks", "x"), (*START, last))


@pytest.mark.parametrize(
    ("command", "last"),
    [
        ("cd repo && mv hooks x", Path("/srv/work/repo")),
        ("cd repo/.git && mv hooks x", Path("/srv/work/repo/.git")),
        ("cd repo && cd ./.git && mv hooks x", Path("/srv/work/repo/.git")),
    ],
)
def test_a_move_to_a_bare_name_is_read_as_a_move_below_where_it_runs(command: str, last: Path) -> None:
    part = _walked(command)[-1]

    assert (part.bases[-1], part.unplaced) == (last, "")


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("CDPATH=/x cd repo && mv hooks x", "write cd ./repo or the absolute path"),
        ("export cdpath=/x; cd repo && mv hooks x", "write cd ./repo or the absolute path"),
        ("CDPATH=/x cd repo && cd /srv/other && mv hooks x", "write cd ./repo or the absolute path"),
        ('cd "$X" && mv hooks x', "cd to the literal path"),
        ("cd - && mv hooks x", "cd to the path itself"),
        ("popd && mv hooks x", "cd to the literal path"),
        ("pushd +1 && mv hooks x", "cd to the path itself"),
        ("cd /a /b && mv hooks x", "cd takes one directory"),
    ],
)
def test_a_move_it_cannot_place_leaves_every_later_part_unplaced_with_how_to_write_it(command: str, names: str) -> None:
    assert _walked(command)[-1].unplaced.endswith(names)


def test_a_part_before_a_lost_move_keeps_its_place() -> None:
    assert _walked('ls && cd "$X" && ls')[0] == Part(("ls",), START)


def test_a_part_that_only_names_a_word_is_no_move() -> None:
    assert [part.unplaced for part in _walked("cat EOFx && touch y")] == ["", ""]


def test_a_relayed_command_is_a_part_of_its_own() -> None:
    assert ("git", "commit", "-n") in [part.argv for part in _walked("xargs -0 git commit -n")]


def test_a_held_line_quotes_a_part_of_the_call_but_never_a_credential_or_a_long_run_of_it() -> None:
    token = "glpat-" + "Q" * 24

    assert held_quote("cd sub") == "`cd sub`"
    assert token not in held_quote(f"cd /tmp/{token}")
    assert len(held_quote("cd " + "a" * 300)) < 100


def test_a_lost_move_that_carries_a_credential_is_named_without_it() -> None:
    token = "glpat-" + "Q" * 24

    assert token not in _walked(f"cd {token} && touch y")[-1].unplaced


def test_a_call_with_more_moves_than_the_walk_follows_keeps_a_bounded_set_of_places() -> None:
    moves = " && ".join(f"cd ./d{index}" for index in range(MOST_MOVES + 3))
    walked = _walked(f"{moves} && rm -r hooks")

    assert max(len(part.bases) for part in walked) <= 2**MOST_MOVES
    assert walked[-1].unplaced.endswith(f"it moves more than {MOST_MOVES} times in one call; split it")


def test_a_call_with_as_many_moves_as_the_walk_follows_is_placed() -> None:
    moves = " && ".join(f"cd ./d{index}" for index in range(MOST_MOVES))

    assert _walked(f"{moves} && rm -r hooks")[-1].unplaced == ""


@pytest.mark.parametrize("command", ["{ cd ./.git; rm -r hooks; }", "cd ./repo && for f in a b; do touch $f; done"])
def test_a_move_in_a_group_or_before_a_loop_is_followed_in_order(command: str) -> None:
    assert _walked(command)[-1].unplaced == ""


def test_a_part_behind_a_control_flow_word_is_read_as_its_program() -> None:
    argvs = [part.argv for part in _walked("if true; then rm -r x; else ! touch y; fi")]

    assert ("rm", "-r", "x") in argvs
    assert ("touch", "y") in argvs
