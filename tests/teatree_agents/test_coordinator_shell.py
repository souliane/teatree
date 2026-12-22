"""Habit syntax is refused with a one-line hint on what to write instead; nothing is widened."""

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_command
from teatree.agents.coordinator_shell import (
    SHELL_READING_NAMES,
    Unresolvable,
    cd_target,
    may_set_cdpath,
    read_simple_commands,
    without_shell_reading_names,
)


@pytest.mark.parametrize(
    ("command", "hint"),
    [
        ('t3 worker status | grep -E "^\\s"', "use [[:space:]] instead of"),
        ("t3 worker status --json | tail -c 800; echo ${PIPESTATUS[0]}", "write the literal value"),
        ("cd /tmp; (t3 --help | head -20); t3 worker status", "chain the commands with && or a pipe, no parentheses"),
        ("grep -rIl webhook src --include=*.py", "quote --include='*.py'"),
    ],
)
def test_a_habit_syntax_refusal_tells_the_model_what_to_write_instead(command: str, hint: str) -> None:
    read = read_simple_commands(command)

    assert isinstance(read, Unresolvable)
    assert hint in read.why


@pytest.mark.parametrize(
    "command",
    [
        "t3 worker status --json | tail -c 800",
        "grep -E '[[:space:]]foo' notes.txt",
        "grep -E '^\\s' notes.txt",
        "grep -rIl webhook src --include='*.py'",
        "t3 worker status && t3 loop list",
    ],
)
def test_the_form_the_hint_asks_for_is_read(command: str) -> None:
    assert not isinstance(read_simple_commands(command), Unresolvable)


def test_awk_stays_off_the_allowlist() -> None:
    assert classify_command("t3 --help | awk '{print $2}'", CLAUDE_VOCABULARY) is not None
    assert classify_command("t3 --help | awk 'NR==1'", CLAUDE_VOCABULARY) is not None


@pytest.mark.parametrize(
    ("argv", "target"),
    [
        (("cd", "/srv/x"), "/srv/x"),
        (("cd", "-P", "/srv/x"), "/srv/x"),
        (("cd", "-Le", "/srv/x"), "/srv/x"),
        (("cd", "--", "/srv/x"), "/srv/x"),
        (("cd", "./x"), "./x"),
        (("cd", "../x"), "../x"),
        (("cd", "~/x"), "~/x"),
        (("cd",), "~"),
        (("pushd", "/srv/x"), "/srv/x"),
        (("cd", "repo"), "repo"),
        (("cd", ".git"), ".git"),
    ],
)
def test_a_cd_the_reader_can_place_names_its_directory(argv: tuple[str, ...], target: str) -> None:
    assert cd_target(argv) == target


@pytest.mark.parametrize(
    "argv",
    [("cd", "-"), ("cd", "-Q", "/x"), ("cd", "/a", "/b"), ("pushd",), ("pushd", "+1")],
)
def test_a_cd_that_depends_on_what_the_reader_cannot_see_is_unresolvable(argv: tuple[str, ...]) -> None:
    assert isinstance(cd_target(argv), Unresolvable)


@pytest.mark.parametrize("argv", [("cd", "repo"), ("cd", ".git"), ("pushd", "repo/sub")])
def test_a_cd_to_a_bare_name_is_unresolvable_where_the_command_names_cdpath(argv: tuple[str, ...]) -> None:
    assert isinstance(cd_target(argv, cdpath=True), Unresolvable)
    assert cd_target(("cd", "./repo"), cdpath=True) == "./repo"


@pytest.mark.parametrize(
    ("command", "may"),
    [
        ('"CD"PATH=/x cd sub && rm y', True),
        ("C\\DPATH=/x cd sub && rm y", True),
        ("export cdpath=/x; cd sub", True),
        ('eval "$X"; cd sub && rm y', True),
        ("source env.sh && cd sub && rm y", True),
        (". ./env.sh && cd sub && rm y", True),
        ("export X=1; cd sub && rm y", True),
        ("declare X; cd sub", True),
        ("printf -v X y; cd sub", True),
        ("read X; cd sub", True),
        ("env eval x; cd sub", True),
        ("cd sub && ls .", False),
        ("git add . && cd sub", False),
        ("echo read export && cd sub", False),
        ("printf '%s' x && cd sub", False),
        ("echo x > eval && cd sub", False),
        ("diff <(ls) x; cd sub", True),
    ],
)
def test_a_call_may_set_cdpath_by_naming_it_or_by_a_builtin_that_sets_a_name(command: str, *, may: bool) -> None:
    assert may_set_cdpath(command) is may


def test_a_run_environment_keeps_no_variable_that_moves_a_bare_cd() -> None:
    assert without_shell_reading_names({"CDPATH": "/srv", "LANG": "C"}) == {"LANG": "C"}
    assert frozenset({"CDPATH"}) <= SHELL_READING_NAMES
