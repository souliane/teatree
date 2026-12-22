r"""Bash-like shell tokenizer — token shape and the ``raw`` invariant.

The lexer feeds the quote-scanner, publish-surface, and
self-rescue gates. Beyond decoding, one property matters: every emitted
token carries a populated ``raw`` verbatim source span — the self-rescue
env-prefix strip relies on quote-accurate ``raw`` (``'A'=1`` is a command
literal, not an assignment).

The lexer does NOT special-case I/O redirects: it splits on the shell
metacharacters (``; | & && || \n``) and otherwise accumulates word tokens.
self-rescue matching rejects redirects by design (see ``self_rescue``), so
the lexer needs no redirect-operator merging — an ``&`` stays the command
separator the grammar makes it.

The ONE redirect form that DOES need special handling is the heredoc
(``<<``/``<<-``): its body's own newlines are literal data, not command
separators, so without heredoc consumption a ``cat > file << 'EOF'`` write
followed by a real ``gh pr create --body-file`` fragments into one bogus
"command segment" per body line -- each independently fed through the
all-segments destination classifier, which over-fires SCAN on
prose that merely resembles command words. See
:class:`TestHeredocBodyConsumption`.
"""

import pytest

from teatree.hooks._gh_glab_hiding import command_segments
from teatree.hooks._shell_lexer import HeredocBody, ShellWordError, TokenKind, split_commands, tokenize


def test_an_unfinished_parameter_substitution_is_unreadable() -> None:
    with pytest.raises(ShellWordError):
        tokenize('printf "%s" "${value"')


def test_a_joined_heredoc_delimiter_ends_the_body() -> None:
    bodies: list[HeredocBody] = []
    tokens = tokenize("cat <<END\ntext\nE\\\nND\nprintf done", heredoc_bodies=bodies)
    assert [t.value for t in tokens][-2:] == ["printf", "done"]
    assert bodies[0].body == "text\n"


def test_a_continued_unquoted_delimiter_keeps_body_expansions() -> None:
    bodies: list[HeredocBody] = []
    tokenize("cat <<EN\\\nD\n$(printf sample)\nEND", heredoc_bodies=bodies)
    assert not bodies[0].quoted
    assert bodies[0].substitutions == ("printf sample",)


class TestRawSpanInvariant:
    @pytest.mark.parametrize(
        "command",
        [
            "t3 gate disable",
            "a | b && c || d & e ; f",
            "first\nsecond\r\nthird",  # bare \n and \r\n operators
            "cmd 2>&1 > /tmp/out",  # redirect-ish words and operators
            "x 'quoted' \"dq\" $'ansi'",  # quoting forms
            "a > /tmp/o < in >> log",  # redirect words + targets
        ],
    )
    def test_every_token_kind_has_a_populated_raw(self, command: str) -> None:
        tokens = tokenize(command)
        assert tokens
        # The invariant the env-prefix strip relies on: EVERY token kind
        # (WORD and OP, including the newline operator) has a non-empty raw.
        assert all(tok.raw != "" for tok in tokens)

    def test_newline_operator_raw_is_the_verbatim_line_ending(self) -> None:
        tokens = tokenize("a\r\nb")
        newline_ops = [tok for tok in tokens if tok.kind is TokenKind.OP and tok.value == "\n"]
        assert newline_ops
        # value is normalised to "\n"; raw keeps the verbatim "\r\n".
        assert newline_ops[0].raw == "\r\n"


class TestAnsiCNul:
    @pytest.mark.parametrize("escape", [r"\x00", r"\0", r"\400", r"\u0000", r"\U00000000", r"\c@"])
    def test_a_nul_escape_ends_the_quoted_string_as_bash_does(self, escape: str) -> None:
        assert [tok.value for tok in tokenize(f"printf %s $'a{escape}b'c")] == ["printf", "%s", "ac"]


class TestAmpersandSeparator:
    def test_bare_background_ampersand_is_an_operator(self) -> None:
        # A free-standing ``&`` is the command-separator operator the grammar
        # makes it; only redirect-glued forms (``2>&1``) are word-merged.
        tokens = tokenize("cmd &")
        assert [(t.value, t.kind) for t in tokens] == [("cmd", TokenKind.WORD), ("&", TokenKind.OP)]

    @pytest.mark.parametrize("command", ["a & b", "a && b"])
    def test_chaining_ampersand_splits_commands(self, command: str) -> None:
        # ``&`` (background, then another command) and ``&&`` (logical-and)
        # split into separate command segments.
        assert len(split_commands(tokenize(command))) == 2


class TestRedirectGluedAmpersand:
    """``&`` glued to a redirect is a redirection, never a command separator.

    Bash lexes ``2>&1`` / ``>&2`` / ``1<&0`` (fd duplication) and ``&>file``
    (both-streams redirect) as single redirection operators. Emitting the ``&``
    as a separator split the duplication target into a PHANTOM one-word segment
    (``… 2>&1`` -> ``['1']``) whose unrecognised leader failed every
    ALL-SEGMENTS proof — the pre-publish leak gates then refused the
    provably-private skip for any command carrying the ubiquitous ``2>&1``
    tail.
    """

    def test_stderr_duplication_stays_one_word_and_one_segment(self) -> None:
        segments = split_commands(tokenize("glab issue create -R o/r -d body 2>&1"))
        assert len(segments) == 1
        assert [t.value for t in segments[0]][-1] == "2>&1"

    @pytest.mark.parametrize("redirect", [">&2", "1<&0", "2>&1", ">&-"])
    def test_fd_duplication_forms_do_not_split_segments(self, redirect: str) -> None:
        assert len(split_commands(tokenize(f"cmd {redirect}"))) == 1

    def test_both_streams_redirect_stays_one_segment(self) -> None:
        segments = split_commands(tokenize("cmd &>/dev/null"))
        assert len(segments) == 1
        assert [t.value for t in segments[0]] == ["cmd", "&>/dev/null"]

    def test_redirect_then_background_still_splits(self) -> None:
        # ``>out&`` is a redirect to the file ``out`` followed by a REAL
        # background ``&`` — the char before the ``&`` is not a redirect char,
        # so the separator stands.
        assert len(split_commands(tokenize("cmd >out& cmd2"))) == 2

    def test_quoted_redirect_char_before_ampersand_still_splits(self) -> None:
        # A QUOTED ``">"`` ends with its closing quote in the raw source, so a
        # following ``&`` is a genuine background separator, not fd glue.
        assert len(split_commands(tokenize('echo ">"& cmd2'))) == 2


class TestHeredocBodyConsumption:
    """A heredoc body's own newlines/words are literal data, never separators.

    Regression for the bug where a ``cat > file << 'EOF' ... EOF`` write,
    followed on the same Bash tool call by the real posting command, split
    into one bogus command segment PER HEREDOC BODY LINE — each of which the
    all-segments classifier then evaluated as if it were an
    independent shell command, over-firing SCAN on ordinary prose words.
    """

    def test_body_with_multiple_lines_is_not_split_into_extra_segments(self) -> None:
        command = (
            "cat > /tmp/pr_body.md << 'BODYEOF'\n"
            "## Summary\n"
            "- removes the unauthorized feature\n"
            "- see acme/widgets#74 / TICKET-1665\n"
            "BODYEOF\n"
            "gh pr create --repo acme/private-repo --title x --body-file /tmp/pr_body.md"
        )
        segments = command_segments(command)
        # Exactly TWO real commands: the heredoc-carrying write, and the post.
        # Pre-fix, each heredoc body line became its own bogus extra segment.
        assert len(segments) == 2
        assert segments[0][:2] == ["cat", ">"]
        assert segments[1][:3] == ["gh", "pr", "create"]

    def test_body_lines_never_appear_as_their_own_words(self) -> None:
        command = "cat > /tmp/x << 'EOF'\nfirst line\nsecond line\nEOF\necho done"
        segments = command_segments(command)
        assert len(segments) == 2
        assert segments[1] == ["echo", "done"]
        # The body text is swallowed whole -- it never surfaces as WORD
        # tokens a downstream consumer could mis-tokenize as commands.
        flat_words = [w for seg in segments for w in seg]
        assert "first" not in flat_words
        assert "line" not in flat_words

    @pytest.mark.parametrize(
        "opener",
        [
            "<< 'EOF'",  # space-separated, quoted delimiter
            "<<EOF",  # glued, bare delimiter
            "<<'EOF'",  # glued, single-quoted delimiter
            '<<"EOF"',  # glued, double-quoted delimiter
        ],
    )
    def test_every_heredoc_opener_shape_consumes_its_body(self, opener: str) -> None:
        command = f"cat > /tmp/x {opener}\nbody line\nEOF\necho done"
        segments = command_segments(command)
        assert len(segments) == 2
        assert segments[1] == ["echo", "done"]

    def test_dash_variant_strips_leading_tabs_from_terminator(self) -> None:
        # ``<<-`` permits the closing delimiter line to be tab-indented.
        command = "cat > /tmp/x <<-EOF\nbody line\n\t\tEOF\necho done"
        segments = command_segments(command)
        assert len(segments) == 2
        assert segments[1] == ["echo", "done"]

    @pytest.mark.parametrize("command", ["echo 'text", "echo end\\", "echo $(date", "cat <<END", "cat <<END\ntext"])
    def test_tokenizing_an_incomplete_command_returns_a_read_error(self, command: str) -> None:
        with pytest.raises(ShellWordError):
            tokenize(command)

    @pytest.mark.parametrize(
        ("opener", "ending"),
        [("<< 'EOF'", "\nEOF"), ("<<EOF", "\nEOF"), ("<<-EOF", "\n\tEOF")],
    )
    def test_captured_body_keeps_execution_metadata(self, opener: str, ending: str) -> None:
        command = f"cat > run.sh {opener}\nuv run pytest{ending}"
        bodies: list[HeredocBody] = []
        tokenize(command, heredoc_bodies=bodies)
        assert len(bodies) == 1
        assert bodies[0].body == "uv run pytest" + ("\n" if ending else "")
        assert bodies[0].quoted is ("'" in opener)
        assert bodies[0].terminated is bool(ending)
        assert bodies[0].opener_line.startswith("cat > run.sh")

    def test_heredoc_body_text_resembling_a_publish_command_is_inert(self) -> None:
        # A heredoc body that happens to CONTAIN text resembling a gh/glab
        # invocation is file content, not a second command — it must never
        # surface as its own resolvable segment.
        command = "cat > /tmp/x << 'EOF'\ngh pr create --repo other/repo --title leak\nEOF\n"
        segments = command_segments(command)
        assert len(segments) == 1
        assert segments[0][:2] == ["cat", ">"]

    def test_non_heredoc_redirects_are_unaffected(self) -> None:
        # Plain redirects (no heredoc) keep their prior behaviour: no body
        # consumption is triggered, words stay as-is.
        command = "cmd > /tmp/out && echo done"
        segments = command_segments(command)
        assert len(segments) == 2
        assert segments[0] == ["cmd", ">", "/tmp/out"]
        assert segments[1] == ["echo", "done"]


class TestClobberOverrideRedirect:
    """``>|`` is one redirect operator, never ``>`` followed by a pipe.

    Splitting at the ``|`` stranded the redirect target in a segment of its own,
    led by the filename — so the shared write-target resolver saw a segment whose
    ``>`` names nothing and reported the command as writing nothing at all. The
    same shape as the ``2>&1`` phantom segment above, on the operator the house
    temp-file rule mandates against zsh ``noclobber``.
    """

    def test_clobber_override_stays_one_word_and_one_segment(self) -> None:
        segments = split_commands(tokenize("echo hi >| notes.txt"))
        assert len(segments) == 1
        assert [t.value for t in segments[0]] == ["echo", "hi", ">|", "notes.txt"]

    @pytest.mark.parametrize("redirect", [">|", "2>|", ">|out.txt"])
    def test_clobber_override_forms_do_not_split_segments(self, redirect: str) -> None:
        assert len(split_commands(tokenize(f"cmd {redirect}"))) == 1

    def test_a_genuine_pipe_still_splits(self) -> None:
        assert len(split_commands(tokenize("grep -rn needle src/ | head -20"))) == 2

    def test_a_redirect_to_a_file_then_a_pipe_still_splits(self) -> None:
        # The ``|`` is preceded by the filename, not by ``>`` — a real pipe.
        assert len(split_commands(tokenize("cmd > out.txt| cmd2"))) == 2

    def test_quoted_redirect_char_before_pipe_still_splits(self) -> None:
        assert len(split_commands(tokenize('echo ">"| cmd2'))) == 2

    def test_append_redirect_before_pipe_still_splits(self) -> None:
        # ``>>|`` is not a bash operator, so the ``|`` is not glue; gluing it
        # would emit the pipe's right-hand side as a literal write target.
        assert len(split_commands(tokenize("cmd >>out.txt| cmd2"))) == 2
