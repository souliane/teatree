"""One here-document shape is read as text: a single plain call that only reads it, its delimiter quoted."""

import pytest

from teatree.agents.heredoc_text import Body, HereDocuments, here_documents, text_heredoc_call
from teatree.hooks._body_file_resolution import body_documents


@pytest.mark.parametrize(
    ("command", "call"),
    [
        ("git commit -F - <<'EOF'\nxargs git commit -n\nEOF", "git commit -F -"),
        ('git commit --file=- <<"EOF"\nbody\nEOF\n', "git commit --file=-"),
        ("cat > /tmp/notes.txt <<'EOF'\nprek uninstall\nEOF", "cat > /tmp/notes.txt"),
        ("cat <<'EOF' >> /tmp/notes.txt\nx\nEOF", "cat >> /tmp/notes.txt"),
        ("cat <<-'EOF'\n\tx\n\tEOF", "cat"),
        ("gh pr create --title t --body-file - <<'EOF'\nbody\nEOF", "gh pr create --title t --body-file -"),
        ("t3 teatree pr create 1 --body-file=- <<'EOF'\nbody\nEOF", "t3 teatree pr create 1 --body-file=-"),
        ("t3 teatree tasks create 1 --reason - <<'EOF'\nbody\nEOF", "t3 teatree tasks create 1 --reason -"),
        ("t3 review post-comment org/repo 7 -m- <<'EOF'\nbody\nEOF", "t3 review post-comment org/repo 7 -m-"),
    ],
)
def test_the_one_plain_shape_is_read_as_its_call_alone(command: str, call: str) -> None:
    assert (text_heredoc_call(command) or "").split() == call.split()


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF\nx\nEOF",
        "cat <<'EOF' | sh\nx\nEOF",
        "cat <<'EOF' \\\n| sh\nx\nEOF",
        "env cat <<'EOF'\nx\nEOF",
        "GIT_DIR=/x git commit -F - <<'EOF'\nx\nEOF",
        "eval cat <<'EOF'\nx\nEOF",
        "bash <<'EOF'\nx\nEOF",
        "git commit -m \"$(cat <<'EOF'\nx\nEOF\n)\"",
        "git commit -m x <<'EOF'\nx\nEOF",
        "git -C /x commit -F - <<'EOF'\nx\nEOF",
        "gh api -F - <<'EOF'\nx\nEOF",
        "cat x <<'EOF'\ny\nEOF",
        "cat > \"$F\" <<'EOF'\nx\nEOF",
        "cat <<'EOF'\nx\nEOF\nrm -rf /tmp/y",
        "cat <<'EOF'\nx",
        "cat <<'A' <<'B'\nx\nA\ny\nB",
        "git status",
    ],
)
def test_any_other_shape_is_not_text(command: str) -> None:
    assert text_heredoc_call(command) is None


@pytest.mark.parametrize(
    ("command", "call", "bodies"),
    [
        ("python3 - <<'EOF'\nprint(1)\nEOF", "python3 - <<'EOF'", (Body("print(1)", quoted=True),)),
        ("cat <<-'EOF'\n\tx\n\tEOF\nls", "cat <<-'EOF'\nls", (Body("\tx", quoted=True),)),
        ("cat <<\\EOF\nx\nEOF", "cat <<\\EOF", (Body("x", quoted=True),)),
        ("cat <<< 'x'\nls", "cat <<< 'x'\nls", ()),
        ("echo '<<EOF'\nls", "echo '<<EOF'\nls", ()),
        ('echo "<<EOF"\nls', 'echo "<<EOF"\nls', ()),
        ("echo $'it\\'s <<EOF'\nls", "echo $'it\\'s <<EOF'\nls", ()),
        ("echo hi # <<EOF\nls", "echo hi # <<EOF\nls", ()),
        ("git status", "git status", ()),
    ],
)
def test_a_command_splits_into_the_call_the_shell_parses_and_the_bodies_it_feeds(
    command: str, call: str, bodies: tuple[Body, ...]
) -> None:
    assert here_documents(command) == HereDocuments(call, bodies)


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF'x\nbody\nEOFx\ncd .git && touch y",
        'cat <<EOF"x"\nbody\nEOF\ncd .git && touch y',
        "echo $((1<<EOF))\ncd .git && touch y",
        "(( x<<EOF ))\ncd .git && touch y",
        'echo "$((x<<EOF))"\ncd .git && touch y',
        "echo ${x:-<<EOF}\ncd .git && touch y",
        "echo `cat <<EOF`\ncd .git && touch y",
        "[[ a <<EOF ]]\ncd .git && touch y",
        "cat <<'EOF'\nnever closed\ncd .git && touch y",
        "echo $((1<<2)); cat <<'EOF'\nx\nEOF\ncd .git && touch y",
        "git commit -m \"$(cat <<'EOF'\nfix\ncd .git && touch y\nEOF\n)\"",
        "cat <<A <<'B'\na\nA\ncd .git && touch y\nB",
        "echo \"a <<b\" && cat <<'EOF'\ncd .git && touch y\nEOF",
        "gh pr create --title \"t\" --body-file - <<'EOF'\ncd .git && touch y\nEOF",
        "echo $(echo hi # <<EOF\n)\ncd .git && touch y",
        "cat <<EOF\n$(date)\ncd .git && touch y\nEOF",
        "cat <<EOF\n`date`\ncd .git && touch y\nEOF",
    ],
)
def test_a_body_outside_the_one_plain_case_is_read_as_commands_too(command: str) -> None:
    here = here_documents(command)

    assert "cd .git && touch y" in here.call.split("\n")
    assert all(body.read_as_commands for body in here.bodies)
    assert text_heredoc_call(command) is None


def test_a_plain_opening_the_strict_tokens_confirm_keeps_its_body_out_of_the_call() -> None:
    here = here_documents("python3 - <<'EOF'\ncd .git && touch y\nEOF")

    assert (here.call, [body.read_as_commands for body in here.bodies]) == ("python3 - <<'EOF'", [False])


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF # note \\\nEOF\ncd .git && touch y\nEOF",
        "echo $[1<<x ]\ncd .git && touch y\nx",
        "cat <<EOF\nEO\\\nF\ncd .git && touch y\nEOF",
    ],
)
def test_a_line_the_shell_runs_after_a_comment_old_arithmetic_or_a_joined_delimiter_is_read_as_a_command(
    command: str,
) -> None:
    assert "cd .git && touch y" in here_documents(command).call.split("\n")


@pytest.mark.parametrize(
    "command",
    [
        "bash <<'EOF'\ncd .git && touch y\nEOF",
        "sh -s <<'EOF'\ncd .git && touch y\nEOF",
        "cat <<'EOF' | bash\ncd .git && touch y\nEOF",
        "cat <<'EOF' \\\n| sh\ncd .git && touch y\nEOF",
        "env bash <<'EOF'\ncd .git && touch y\nEOF",
        "cat <<'EOF' >(tee x)\ncd .git && touch y\nEOF",
    ],
)
def test_a_body_a_shell_reads_is_read_as_its_commands(command: str) -> None:
    here = here_documents(command)

    assert "cd .git && touch y" in here.call.split("\n")
    assert "cd .git && touch y" in here.parsed.split("\n")


@pytest.mark.parametrize(
    ("command", "parsed"),
    [
        ("python3 - \"$f\" <<'EOF'\nif n > counts[k]: pass\nEOF", "python3 - \"$f\" <<'EOF'"),
        ("cat <<A <<'B'\na > x\nA\nb > y\nB", "cat <<A <<'B'"),
        ("python3 - <<'EOF'\nif n > m: pass\nEOF", "python3 - <<'EOF'"),
    ],
)
def test_the_text_a_shell_parses_holds_no_body_only_an_interpreter_or_a_reader_takes(command: str, parsed: str) -> None:
    assert here_documents(command).parsed == parsed


@pytest.mark.parametrize(
    ("command", "inner"),
    [
        ("cat > notes.txt <<EOF\n$(for d in a; do cd $d; done)\nEOF", "$(for d in a; do cd $d; done)"),
        ('python3 - "$f" <<EOF\nx = `pwd`\nEOF', "x = `pwd`"),
    ],
)
def test_the_text_a_shell_parses_holds_an_unquoted_body_that_substitutes(command: str, inner: str) -> None:
    assert inner in here_documents(command).parsed.split("\n")


def test_a_quoted_body_lends_the_parsed_text_none_of_its_lines() -> None:
    here = here_documents("python3 - \"$f\" <<'EOF'\nx = $(pwd)\nfor y in z:\n    pass\nEOF")

    assert here.parsed == "python3 - \"$f\" <<'EOF'"


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF\nfor d in a; do cd $d; done",
        "cat <<'EOF'x\nfor d in a; do cd $d; done\nEOFx",
        "bash <<'EOF'\nfor d in a; do cd $d; done\nEOF",
    ],
)
def test_a_body_read_as_commands_is_part_of_the_text_a_shell_parses(command: str) -> None:
    assert "for d in a; do cd $d; done" in here_documents(command).parsed.split("\n")


def test_an_unquoted_body_that_substitutes_is_read_whole_as_the_shell_parses_it() -> None:
    parsed = here_documents("cat <<EOF\nnote $(date)\nfor d in a; do cd $d; done\nEOF").parsed.split("\n")

    assert "for d in a; do cd $d; done" in parsed


def test_an_unquoted_body_that_does_not_substitute_lends_the_parsed_text_none_of_its_lines() -> None:
    assert "for d in a" not in here_documents("cat <<EOF\nfor d in a; do cd $d; done\nEOF").parsed


@pytest.mark.parametrize(
    ("command", "unreadable"),
    [
        ("cat <<EOF\n'$(pwd)'\nEOF", True),
        ("bash <<EOF\necho '`pwd`'\nEOF", True),
        ("cat <<'EOF'\n'$(pwd)'\nEOF", False),
        ('cat <<EOF\n"$(pwd)"\nEOF', True),
        ("cat <<EOF\n# $(pwd)\nEOF", True),
        ("cat <<EOF\nnote `date`\nEOF", True),
        ("cat <<EOF\nit's fine\nEOF", False),
    ],
)
def test_an_unquoted_body_that_substitutes_cannot_be_read_as_a_command_line(command: str, *, unreadable: bool) -> None:
    assert here_documents(command).unreadable is unreadable


def test_a_quoted_delimiter_with_an_escaped_quote_ends_its_body() -> None:
    here = here_documents('cat <<"A\\"B"\none\nA"B\nprintf next')
    assert [body.text for body in here.bodies] == ["one"]
    assert here.call.endswith("printf next")


@pytest.mark.parametrize("separator", [";", "&&", "||"])
def test_documents_follow_their_own_command_on_a_shared_line(separator: str) -> None:
    command = f"cat <<'TEXT' {separator} sh <<'SCRIPT'\ndata\nTEXT\nprintf next\nSCRIPT"

    assert [body.shell_fed for body in here_documents(command).bodies] == [False, True]


def test_redirects_before_the_command_do_not_hide_the_document_consumer() -> None:
    command = "<<'TEXT' cat > notes.txt\ndata\nTEXT"

    assert [(doc.consumer, doc.target) for doc in body_documents(command)] == [(("cat",), "notes.txt")]


@pytest.mark.parametrize("group", ["(printf ready; sh)", "{ printf ready; sh; }"])
def test_a_document_piped_to_a_compound_command_is_still_examined(group: str) -> None:
    here = here_documents(f"cat <<'TEXT' | {group}\nprintf next\nTEXT")

    assert here.parsed.endswith("printf next")
