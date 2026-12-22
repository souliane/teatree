"""The strict tokens of a command: words with quotes removed, operators apart, comments dropped, newlines as ``;``."""

import pytest

from teatree.agents.shell_tokens import (
    compound_tails,
    shell_tokens,
    substitutions,
    without_comments,
    without_reserved_words,
)


@pytest.mark.parametrize(
    ("command", "tokens"),
    [
        ("cat <<'EOF' > out.txt\nEOF", ["cat", "<<", "EOF", ">", "out.txt", ";"]),
        ('echo "a b" && ls', ["echo", "a b", "&&", "ls"]),
        ("git status\ngit log", ["git", "status", ";", "git", "log"]),
        ("cat <<< 'x'", ["cat", "<<<", "x"]),
        ("echo 'a\nb'\nls", ["echo", "a\nb", ";", "ls"]),
    ],
)
def test_a_command_splits_into_words_and_operators(command: str, tokens: list[str]) -> None:
    assert shell_tokens(command) == tokens


@pytest.mark.parametrize(
    ("command", "tokens"),
    [
        ("git push \\\n  origin main", ["git", "push", "origin", "main"]),
        ('ec\\\nho "x\\\ny"', ["echo", "xy"]),
        ("echo 'a\\\nb'", ["echo", "a\\\nb"]),
    ],
)
def test_an_escaped_newline_joins_its_lines_as_bash_does_unless_single_quoted(command: str, tokens: list[str]) -> None:
    assert shell_tokens(command) == tokens


def test_a_command_with_an_unclosed_quote_has_no_tokens() -> None:
    assert shell_tokens("echo 'x") is None


@pytest.mark.parametrize(
    ("command", "kept"),
    [
        ("git status # rm -rf build", "git status "),
        ("echo a#b", "echo a#b"),
        ("echo '# not a comment'", "echo '# not a comment'"),
        ("echo \\# x", "echo \\# x"),
        ("ls # one\nls", "ls \nls"),
    ],
)
def test_a_comment_is_dropped_only_where_it_starts_a_word(command: str, kept: str) -> None:
    assert without_comments(command) == kept


@pytest.mark.parametrize(
    ("words", "kept"),
    [
        (["{", "rm", "-r", "x"], ["rm", "-r", "x"]),
        (["then", "rm", "x"], ["rm", "x"]),
        (["!", "rm", "x"], ["rm", "x"]),
        (["else", "do", "rm", "x"], ["rm", "x"]),
        (["while", "true"], ["true"]),
        (["fi"], []),
        (["}"], []),
        (["for", "f", "in", "a", "b"], ["f="]),
        (["for", "d", "do", "cd", "x"], ["cd", "x"]),
        (["for", "d", "in", "a", "do", "rm", "x"], ["rm", "x"]),
        (["select", "d", "do", "then", "rm", "x"], ["rm", "x"]),
        (["case", "x", "in"], []),
        (["function", "f"], []),
        (["rm", "then"], ["rm", "then"]),
    ],
)
def test_the_words_the_shell_reads_as_its_grammar_are_not_the_program(words: list[str], kept: list[str]) -> None:
    assert without_reserved_words(words) == kept


@pytest.mark.parametrize(
    ("command", "kinds"),
    [
        ("cd /repo && for f in a; do x; done", [False]),
        ("f() { x; }", [True]),
        ("f ( )\n{ x; }", [True]),
        ("f()(x)", [True]),
        ("function f { x; }", [True]),
        ("case $x in a) y;; esac", [False]),
        ("x; do cd ./y", [False]),
        ("while x; do y; done; until z; do w; done", [False]),
        ("for f in a; do g() { x; }; done", [False, True]),
        ("echo for case function && cd ./x", []),
        ('echo "f()"', []),
        ("echo $() && cd ./x", []),
        ("{ cd ./x; touch y; }", []),
    ],
)
def test_the_first_loop_or_case_and_the_first_function_are_found_where_a_command_starts(
    command: str, kinds: list[bool]
) -> None:
    assert [compound.defines for compound in compound_tails(command)] == kinds


def test_a_compound_tail_starts_at_its_first_keyword_and_a_function_at_its_name() -> None:
    [loop] = compound_tails("cd /repo && for f in a; do cd ./x; done")
    [function] = compound_tails("cd /repo; f() { touch y; }")

    assert loop.tail.split()[:3] == ["for", "f", "in"]
    assert function.tail.split()[:3] == ["f", "(", ")"]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("x $(for d in a; do (cd $d); done) y", ["for d in a; do (cd $d); done"]),
        ("$(echo $(pwd))", ["echo $(pwd)"]),
        ('$(echo "a)")', ['echo "a)"']),
        ("echo '$(' x", []),
        ("a `pwd` b $(ls)", ["pwd", "ls"]),
        ("echo $(ls", None),
        ("echo `pwd", None),
        ('echo "it\'s $(cd a)"', ["cd a"]),
        ("echo \"$(pwd)\" '$(no)'", ["pwd"]),
        ("echo 'abc", None),
        ('echo "abc', None),
        ("echo hi # it's $(", []),
        ("echo `pwd` # don't", ["pwd"]),
    ],
)
def test_each_outermost_substitution_is_read_whole_and_an_unclosed_one_is_named(
    text: str, found: list[str] | None
) -> None:
    assert substitutions(text) == found


def test_a_quoted_newline_stays_in_its_word() -> None:
    assert shell_tokens("printf 'one\ntwo'\npwd") == ["printf", "one\ntwo", ";", "pwd"]
