"""A coordinator's shell command is read as every simple command it holds and every command one of them runs."""

import pytest

from teatree.agents.coordinator_commands import Redirects, commands, read_texts, redirect_targets, strict_commands
from teatree.agents.coordinator_shell import Unresolvable


@pytest.mark.parametrize(
    ("command", "inner"),
    [
        ("bash -lc 'git commit -n -m x'", ("git", "commit", "-n", "-m", "x")),
        ("sh -ec 'git status'", ("git", "status")),
        ("sudo -u u sh -c 'git status'", ("git", "status")),
        ("eval 'git commit -n -m x'", ("git", "commit", "-n", "-m", "x")),
        ("timeout 5 git status", ("git", "status")),
        ("nice -n 5 git status", ("git", "status")),
    ],
)
def test_what_a_command_runs_is_read_as_a_command_of_its_own(command: str, inner: tuple[str, ...]) -> None:
    found = strict_commands(command)

    assert not isinstance(found, Unresolvable)
    assert inner in found


def test_quotes_are_removed_before_a_word_is_read() -> None:
    assert strict_commands("git config --get core.hooks'Path'") == [("git", "config", "--get", "core.hooksPath")]


def test_a_pipeline_a_chain_and_a_sequence_are_each_split() -> None:
    found = strict_commands("ls | grep x && echo done; pwd")

    assert not isinstance(found, Unresolvable)
    assert [argv[0] for argv in found] == ["ls", "grep", "echo", "pwd"]


@pytest.mark.parametrize(
    "command",
    ["bash -c", "bash -lc 'echo $(id)'", "echo x > /tmp/f", "(ls)", 'eval "$(echo aGk= | base64 -d)"'],
)
def test_a_command_or_a_script_the_reader_cannot_resolve_is_unreadable(command: str) -> None:
    assert isinstance(strict_commands(command), Unresolvable)


def test_shells_nested_past_the_limit_are_unreadable() -> None:
    assert isinstance(strict_commands("bash -c ls", depth=3), Unresolvable)


def test_a_command_the_strict_reader_refuses_is_still_split_so_its_limits_can_be_named() -> None:
    found = commands("git push --force origin main; echo $(id)")

    assert ("git", "push", "--force", "origin", "main") in found
    assert ("id",) in found


def test_a_readable_command_is_read_by_the_strict_reader() -> None:
    assert commands("git status 2>/dev/null") == [("git", "status")]


@pytest.mark.parametrize(
    ("command", "parts"),
    [
        ("env -C /srv/x git status", [("cd", "/srv/x"), ("git", "status")]),
        ("sudo -D /srv/x git status", [("cd", "/srv/x"), ("git", "status")]),
        ("uv run --directory repo pytest", [("cd", "./repo"), ("pytest",)]),
    ],
)
def test_a_wrapper_that_runs_its_command_elsewhere_reads_as_a_cd_there_first(
    command: str, parts: list[tuple[str, ...]]
) -> None:
    assert strict_commands(command) == parts


@pytest.mark.parametrize(
    "command",
    [
        "cd - && ls",
        "CDPATH=/x cd repo && ls",
        "cd -Q /x",
        "pushd",
        "pushd +1",
        "popd && ls",
        "dirs",
        "bash",
        "bash -s",
        "sh /dev/stdin",
        "bash script.sh",
        "echo 'git status' | sh",
        "xargs git status",
        "parallel git ::: status",
        "env --frobnicate git status",
        "git --frob status",
        "find . -name x -exec rm '{}' ';'",
        "find . -name '*.pyc' -delete",
        "GIT_SSH_COMMAND='ssh -i k' git fetch",
        "GIT_COMMON_DIR=/tmp/x git commit -m x",
        "export GIT_DIR=/tmp/r",
        "PATH=/tmp/bin git status",
        "strace -f git status",
        "poetry run git status",
        "docker compose exec web ls",
    ],
)
def test_a_part_not_every_word_of_which_is_understood_makes_the_command_unreadable(command: str) -> None:
    assert isinstance(strict_commands(command), Unresolvable)


def test_pushd_moves_like_cd() -> None:
    assert strict_commands("pushd /srv/x && ls") == [("pushd", "/srv/x"), ("ls",)]


@pytest.mark.parametrize(
    "command",
    [
        "GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x@example.net git commit -m y",
        "LANG=C NO_COLOR=1 pytest -q",
        "git --no-pager -c user.name=x log -1",
        "find . -name '*.py' -newer x",
        "grep -rn git src",
        "which git",
        "echo git",
    ],
)
def test_ordinary_words_are_understood(command: str) -> None:
    assert not isinstance(strict_commands(command), Unresolvable)


@pytest.mark.parametrize(
    ("command", "relayed"),
    [
        ("xargs git commit -n", ("git", "commit", "-n")),
        ("xargs -0 -I {} git commit -n", ("git", "commit", "-n")),
        ("parallel git ::: status", ("git", ":::", "status")),
        ("find . -name x -exec git commit -n ';'", ("git", "commit", "-n")),
        ("find . -execdir rm hooks/x +", ("rm", "hooks/x")),
        ("echo x | xargs sh -c 'git commit -n'", ("git", "commit", "-n")),
    ],
)
def test_the_command_a_relay_starts_is_read_as_a_part_of_its_own(command: str, relayed: tuple[str, ...]) -> None:
    assert isinstance(strict_commands(command), Unresolvable)
    assert relayed in commands(command)


@pytest.mark.parametrize(
    ("command", "part"),
    [
        ("git status # look\nrm -rf build", ("rm", "-rf", "build")),
        ("echo a#b; rm -rf build", ("rm", "-rf", "build")),
        ("echo '#x' && rm -rf build", ("rm", "-rf", "build")),
    ],
)
def test_a_comment_ends_at_its_line_and_starts_only_where_the_shell_starts_one(
    command: str, part: tuple[str, ...]
) -> None:
    assert part in commands(command)


def test_a_comment_is_not_read_as_a_command() -> None:
    assert ("rm", "-rf", "build") not in commands("git status # rm -rf build")


@pytest.mark.parametrize(
    ("command", "targets"),
    [
        ("make test > /tmp/out.txt 2>&1", ["/tmp/out.txt"]),
        ("echo x >> a.txt", ["a.txt"]),
        ('echo x > "a b.txt"', ["a b.txt"]),
        ("echo x &> a.txt", ["a.txt"]),
        ("echo x &>> a.txt", ["a.txt"]),
        ("echo x >& a.txt", ["a.txt"]),
        ("echo x 2> a.txt", ["a.txt"]),
        ("echo x >| a.txt", ["a.txt"]),
        ("echo a#b > a.txt", ["a.txt"]),
        ("pytest -q 2>/dev/null", ["/dev/null"]),
        ("echo x 2>&1 >&-", []),
        ('git commit -m "Map A -> B"', []),
        ("python3 -c 'print(1>0)'", []),
        ("git status", []),
    ],
)
def test_every_redirect_operator_writes_its_target(command: str, targets: list[str]) -> None:
    found = redirect_targets(command)

    assert isinstance(found, Redirects)
    assert (found.targets, found.unread) == (tuple(targets), ())


@pytest.mark.parametrize(
    ("command", "emptied"),
    [
        ("echo x > a.txt", ("a.txt",)),
        ("echo x >| a.txt", ("a.txt",)),
        ("echo x &> a.txt", ("a.txt",)),
        ("echo x >> a.txt", ()),
        ("echo x &>> a.txt", ()),
        ("echo x >> a.txt && : > b.txt", ("b.txt",)),
    ],
)
def test_a_redirect_that_does_not_append_empties_its_target_first(command: str, emptied: tuple[str, ...]) -> None:
    found = redirect_targets(command)

    assert isinstance(found, Redirects)
    assert found.overwritten == emptied


@pytest.mark.parametrize(
    ("command", "targets", "unread"),
    [
        ('echo x > "$F"', (), ("$F",)),
        ('echo x > "$tmp/out.txt" && echo y > /tmp/b', ("/tmp/b",), ("$tmp/out.txt",)),
        ("echo x > `pwd`/a", (), ("`pwd`/a",)),
        ("echo x > *.txt", (), ("*.txt",)),
        ("echo x >", (), ("",)),
    ],
)
def test_a_redirect_named_only_at_run_time_is_unread_as_written_beside_the_literal_ones(
    command: str, targets: tuple[str, ...], unread: tuple[str, ...]
) -> None:
    found = redirect_targets(command)

    assert isinstance(found, Redirects)
    assert (found.targets, found.unread) == (targets, unread)


def test_a_redirect_into_a_process_substitution_is_unresolvable() -> None:
    assert isinstance(redirect_targets("echo x > >(cat)"), Unresolvable)


@pytest.mark.parametrize(
    ("command", "texts"),
    [
        ("git status", ["git status"]),
        ("bash -c 'cd x && ls'", ["bash -c 'cd x && ls'", "cd x && ls"]),
        (
            'x="$(for f in a; do echo $f; done)"',
            ['x="$(for f in a; do echo $f; done)"', "for f in a; do echo $f; done"],
        ),
        ("eval 'while x; do y; done'", ["eval 'while x; do y; done'", "while x; do y; done"]),
    ],
)
def test_every_text_the_readers_read_is_named_once_in_reading_order(command: str, texts: list[str]) -> None:
    assert read_texts(command) == texts


def test_an_incomplete_redirect_command_reports_its_read_error() -> None:
    found = redirect_targets("echo 'x > ")
    assert isinstance(found, Unresolvable)
    assert "unterminated quote" in found.why
