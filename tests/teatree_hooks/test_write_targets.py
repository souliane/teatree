"""The Bash write-target resolver shared by the plan gate and the main-clone guard.

Both gates keyed on the ``Edit``/``Write`` tool names, so every file written
through the shell reached neither. These tests pin what the shared resolver
classifies as a write — and, just as load-bearing, what it does NOT: a
read-only command contributes no target, and an unpinnable target is reported
as ``unresolved`` rather than guessed at, so each consumer can apply its own
posture (the main-clone guard allows, the plan gate warns).
"""

from pathlib import Path

import pytest

from teatree.hooks.write_targets import bash_write_targets


@pytest.mark.parametrize("operator", ["<<<", "<<< ", "0<<<"])
def test_an_interpreter_here_string_contributes_its_literal_write_target(operator: str) -> None:
    writes = bash_write_targets(f"sh {operator}'printf sample > notes.txt'")

    assert writes.writes_something
    assert writes.targets == ("notes.txt",)


@pytest.mark.parametrize("operator", ["<<<", "<<< "])
def test_an_expanding_interpreter_here_string_has_an_unresolved_target(operator: str) -> None:
    writes = bash_write_targets(f'python3 {operator}"$script"')

    assert writes.unresolved


def test_adjacent_redirects_contribute_separate_write_targets() -> None:
    writes = bash_write_targets("sh <<<'printf sample > notes.txt'>transcript.txt")

    assert set(writes.targets) == {"notes.txt", "transcript.txt"}
    assert not writes.unresolved


class TestRedirectTargets:
    def test_plain_redirect(self) -> None:
        assert bash_write_targets("echo hi > src/app/x.py").targets == ("src/app/x.py",)

    def test_append_and_unspaced_forms(self) -> None:
        assert bash_write_targets("echo hi >>src/x.py").targets == ("src/x.py",)

    def test_heredoc_to_file(self) -> None:
        command = "cat > src/app/models.py <<'EOF'\nclass A:\n    pass\nEOF\n"
        assert bash_write_targets(command).targets == ("src/app/models.py",)

    def test_fd_duplication_is_not_a_write_target(self) -> None:
        result = bash_write_targets("pytest -q tests/ 2>&1 | tail -20")
        assert result.targets == ()
        assert result.unresolved is False

    def test_substituted_target_is_unresolved_not_guessed(self) -> None:
        result = bash_write_targets("echo hi > $OUT/x.py")
        assert result.targets == ()
        assert result.unresolved is True


class TestInPlaceEditors:
    def test_sed_in_place(self) -> None:
        assert bash_write_targets("sed -i 's/old/new/' src/app/x.py").targets == ("src/app/x.py",)

    def test_sed_in_place_with_backup_suffix_and_expression_flag(self) -> None:
        command = "sed -i.bak -e 's/a/b/' src/a.py src/b.py"
        assert bash_write_targets(command).targets == ("src/a.py", "src/b.py")

    def test_sed_without_in_place_is_read_only(self) -> None:
        result = bash_write_targets("sed -n '1,20p' src/app/x.py")
        assert result.targets == ()
        assert result.unresolved is False

    def test_tee_operands_are_targets(self) -> None:
        assert bash_write_targets("printf 'x' | tee -a src/app/x.py").targets == ("src/app/x.py",)


class TestCopyMoveTargets:
    def test_cp_destination_only(self) -> None:
        assert bash_write_targets("cp /tmp/new.py src/app/x.py").targets == ("src/app/x.py",)

    def test_mv_destination_only(self) -> None:
        assert bash_write_targets("mv src/a.py src/b.py").targets == ("src/b.py",)

    def test_install_target_directory_flag(self) -> None:
        assert bash_write_targets("install -m 644 -t src/app /tmp/x.py").targets == ("src/app",)

    def test_git_mv_destination(self) -> None:
        assert bash_write_targets("git -C /repo mv src/a.py src/b.py").targets == ("src/b.py",)


class TestInterpreterHeredocs:
    def test_python_heredoc_literal_open_write(self) -> None:
        command = 'python3 - <<PY\nopen("src/app/x.py", "w").write("hi")\nPY\n'
        result = bash_write_targets(command)
        assert result.targets == ("src/app/x.py",)
        assert result.unresolved is False

    def test_python_heredoc_pathlib_write_text(self) -> None:
        command = "python3 - <<'PY'\nfrom pathlib import Path\nPath('src/app/y.py').write_text('hi')\nPY\n"
        assert bash_write_targets(command).targets == ("src/app/y.py",)

    def test_python_heredoc_write_through_a_variable_is_unresolved(self) -> None:
        command = 'python3 - <<PY\np = sys.argv[1]\nopen(p, "w").write("hi")\nPY\n'
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is True

    def test_python_heredoc_read_only_is_not_a_write(self) -> None:
        command = 'python3 - <<PY\nprint(open("src/app/x.py").read())\nPY\n'
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is False

    def test_python_dash_c_literal_write(self) -> None:
        command = 'python3 -c \'open("src/app/z.py", "w").write("hi")\''
        assert bash_write_targets(command).targets == ("src/app/z.py",)

    def test_shell_heredoc_body_is_classified_recursively(self) -> None:
        command = "bash <<SH\nsed -i 's/a/b/' src/app/x.py\nSH\n"
        assert bash_write_targets(command).targets == ("src/app/x.py",)


class TestQuotedRedirectCharactersAreArguments:
    """A `>` inside quotes is an ARGUMENT, never a redirect operator.

    Redirection is shell SYNTAX, so it must be recognised on the verbatim source
    span (``Token.raw``), not on the quote-decoded value. Reading the decoded
    value turned `grep -rn '>' src/` into "writes src/" — the whole source tree —
    and both gates denied it. Everyday commands; the guards became unusable.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "grep -rn '>' src/",
            'rg -n ">>" src/teatree',
            'git commit -m "> blockquote note"',
            "grep '>>>' src/app/x.py",
            'gh pr comment 1 --body "> quoted reply"',
            'printf "%s" ">"',
            "grep -n '<' src/app/x.py",
        ],
    )
    def test_quoted_redirect_char_is_not_a_write(self, command: str) -> None:
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is False

    def test_a_real_redirect_alongside_a_quoted_one_still_counts(self) -> None:
        # The anti-vacuous companion: quoting disarms only the QUOTED `>`.
        assert bash_write_targets("grep -rn '>' src/ > /tmp/hits.txt").targets == ("/tmp/hits.txt",)


class TestProcessSubstitutionIsNotAnOutputRedirect:
    """A process substitution resolves to a file descriptor at runtime."""

    @pytest.mark.parametrize(
        "command",
        [
            "cat in.txt | tee >(gzip -c > /tmp/a.gz)",
            "make 2> >(tee /tmp/err.log)",
            "tee >(gzip)",
        ],
    )
    def test_output_substitution_is_unresolved_not_a_literal_path(self, command: str) -> None:
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is True

    def test_input_substitution_is_not_a_write_at_all(self) -> None:
        result = bash_write_targets("diff <(sort a) <(sort b)")
        assert result.targets == ()
        assert result.unresolved is False

    def test_a_real_redirect_sharing_the_line_is_still_resolved(self) -> None:
        # The anti-vacuous companion: reporting the substitution unresolved must
        # not blind the resolver to a genuine `> path` on the same line.
        result = bash_write_targets("make 2> >(tee /tmp/err.log) > src/app/out.txt")
        assert result.targets == ("src/app/out.txt",)
        assert result.unresolved is True


class TestLeaderPrefixesAreSkipped:
    """`command mv` is the shell-alias-safe spelling the house rules mandate."""

    @pytest.mark.parametrize("prefix", ["command", "env", "nohup", "time"])
    def test_prefixed_writer_is_still_a_write(self, prefix: str) -> None:
        assert bash_write_targets(f"{prefix} cp /tmp/new.py src/app/x.py").targets == ("src/app/x.py",)


class TestReadOnlyCommandsAreNeverWrites:
    def test_grep_and_cat_contribute_nothing(self) -> None:
        result = bash_write_targets("grep -rn 'needle' src/ && cat src/app/x.py")
        assert result.targets == ()
        assert result.unresolved is False

    def test_bsd_sed_empty_suffix_does_not_leak_the_script_as_a_target(self) -> None:
        assert bash_write_targets("sed -i '' 's/a/b/' src/app/x.py").targets == ("src/app/x.py",)

    def test_git_status_and_log_contribute_nothing(self) -> None:
        result = bash_write_targets("git status --short && git log --oneline -5")
        assert result.targets == ()
        assert result.unresolved is False


class TestResolvedPaths:
    def test_relative_target_is_anchored_to_the_base(self) -> None:
        result = bash_write_targets("echo hi > src/x.py")
        assert result.resolved_paths(Path("/repo")) == (Path("/repo/src/x.py"),)

    def test_absolute_target_ignores_the_base(self) -> None:
        result = bash_write_targets("echo hi > /tmp/scratch.py")
        assert result.resolved_paths(Path("/repo")) == (Path("/tmp/scratch.py"),)

    def test_relative_target_without_a_base_resolves_to_nothing(self) -> None:
        assert bash_write_targets("echo hi > src/x.py").resolved_paths(None) == ()


class TestInterpreterHeredocWithAPunctuatedDelimiter:
    r"""A heredoc delimiter is a shell WORD, not an identifier.

    The delimiter grammar was ``\\w+``, so ``<<'PY-1'`` paired with no body at
    all — and the segment then reported NO targets AND NO unresolved target,
    which both write gates read as "this command writes nothing". A write gate
    that cannot see a write is the failure; not being able to PIN the path is a
    different, honest answer the module already has a word for.
    """

    def test_a_punctuated_delimiter_still_yields_its_literal_target(self, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        command = f"python3 - <<'PY-1'\nopen({str(target)!r}, 'w').write('x')\nPY-1\n"
        result = bash_write_targets(command)
        assert str(target) in result.targets

    def test_an_unreadable_interpreter_heredoc_body_is_reported_unresolved(self) -> None:
        # The delimiter opens a body this module cannot pair (a mismatched
        # terminator). The command demonstrably feeds an interpreter a script,
        # so "writes nothing" is the one answer it must not give.
        command = "python3 - <<'PY_BODY'\nopen('/tmp/x', 'w').write('x')\nPY_OTHER\n"
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is True
        assert result.writes_something is True

    def test_a_plain_command_with_no_heredoc_is_untouched(self) -> None:
        assert bash_write_targets("git status").writes_something is False


class TestClobberOverrideRedirect:
    """`>|` is a redirect operator, not `>` followed by a pipe.

    The lexer split at the `|`, stranding the target in a segment of its own, so
    the resolver reported no targets AND no unresolved target — the answer both
    gates read as "this command writes nothing". `>|` is the spelling the house
    temp-file rule mandates against zsh `noclobber`, so the required form was the
    one that evaded both gates.
    """

    @pytest.mark.parametrize(
        ("command", "target"),
        [
            ("echo hi >| notes.txt", "notes.txt"),
            ("echo hi >|notes.txt", "notes.txt"),
            ("pytest -q 2>| src/app/err.log", "src/app/err.log"),
        ],
    )
    def test_clobber_override_target_is_resolved(self, command: str, target: str) -> None:
        assert bash_write_targets(command).targets == (target,)

    def test_a_substituted_clobber_target_is_unresolved(self) -> None:
        result = bash_write_targets("echo hi >| $OUT/x.py")
        assert result.targets == ()
        assert result.unresolved is True

    def test_a_genuine_pipe_is_still_a_separator(self) -> None:
        # The anti-vacuous companion: gluing `>|` must not turn every `|` into
        # redirect glue, or a piped read-only command would resolve its
        # right-hand side as a write target.
        result = bash_write_targets("grep -rn needle src/ | head -20")
        assert result.targets == ()
        assert result.unresolved is False


class TestBundledInPlaceFlags:
    """`-i` bundled into a short-option cluster still edits in place.

    getopt reads a cluster left to right, so `sed -ni` / `sed -Ei` name `-i`
    exactly as `sed -i` does (verified on GNU sed 4.9 and busybox sed). Keying
    on `startswith("-i")` missed every bundled spelling and reported the command
    as writing nothing at all.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "sed -ni 's/a/b/p' src/app/x.py",
            "sed -Ei 's/a/b/' src/app/x.py",
            "sed -rni 's/a/b/p' src/app/x.py",
            "sed -ni.bak 's/a/b/p' src/app/x.py",
        ],
    )
    def test_bundled_in_place_names_its_file(self, command: str) -> None:
        assert bash_write_targets(command).targets == ("src/app/x.py",)

    def test_an_argument_taking_flag_swallows_the_i(self) -> None:
        # The anti-vacuous companion: `-ei` is `-e` running the script `i`, not
        # an in-place edit — a scan that merely looks for an `i` anywhere in the
        # cluster would deny this read-only command.
        result = bash_write_targets("sed -ei 's/a/b/' src/app/x.py")
        assert result.targets == ()
        assert result.unresolved is False

    def test_a_bundled_script_flag_leaves_every_positional_a_file(self) -> None:
        command = "sed -i -ne 's/a/b/p' src/a.py src/b.py"
        assert bash_write_targets(command).targets == ("src/a.py", "src/b.py")


class TestPerlInPlace:
    """`perl -pi -e` rewrites its operands in place, the same class as `sed -i`."""

    @pytest.mark.parametrize(
        "command",
        [
            "perl -pi -e 's/a/b/' src/app/x.py",
            "perl -i -pe 's/a/b/' src/app/x.py",
            "perl -i.bak -pe 's/a/b/' src/app/x.py",
        ],
    )
    def test_in_place_perl_names_its_file(self, command: str) -> None:
        assert bash_write_targets(command).targets == ("src/app/x.py",)

    def test_a_program_file_operand_is_not_a_target(self) -> None:
        assert bash_write_targets("perl -i rewrite.pl src/app/x.py").targets == ("src/app/x.py",)

    @pytest.mark.parametrize(
        "command",
        [
            "perl -pe 's/a/b/' src/app/x.py",
            "perl -ne 'print if /needle/' src/app/x.py",
            "perl -e 'print 1'",
        ],
    )
    def test_perl_without_in_place_is_read_only(self, command: str) -> None:
        result = bash_write_targets(command)
        assert result.targets == ()
        assert result.unresolved is False


def test_each_interpreter_reads_its_own_document_with_a_reused_delimiter() -> None:
    command = "sh <<END\nprintf one > one.txt\nEND\nsh <<END\nprintf two > two.txt\nEND"
    assert bash_write_targets(command).targets == ("one.txt", "two.txt")
