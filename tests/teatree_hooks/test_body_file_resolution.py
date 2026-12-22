"""Unit tests for body-file / inline-body resolution (F7.4, F7.5, F7.6).

Direct coverage of the resolution primitives the leak-gate body extractor relies
on: the ``$VAR`` liveness rule (double/unquoted resolve, single-quoted inert),
the exact-line heredoc terminator anchor, and the stale-on-disk-vs-in-command
heredoc superset. Synthetic term ``acmecorp`` only.
"""

from pathlib import Path

import pytest

from teatree.hooks._body_file_resolution import (
    BodyFileContext,
    append_file_payload,
    heredoc_files_map,
    unredirected_heredoc_bodies,
    walk_body_file_flags,
)
from teatree.hooks._command_parser import extract_bash_payload
from teatree.hooks._parser_primitives import FAIL_CLOSED_SENTINEL
from teatree.hooks._shell_lexer import ShellWordError, tokenize


class TestHeredocTerminatorAnchor:
    """F7.5: the terminator must sit ALONE on its line (optionally trailing whitespace)."""

    def test_body_line_beginning_with_delim_word_is_kept(self) -> None:
        command = "cat <<EOF\nfirst\nEOF and the rest: acmecorp\nlast\nEOF\n"
        bodies = unredirected_heredoc_bodies(command)
        assert len(bodies) == 1
        assert "acmecorp" in bodies[0]
        assert "EOF and the rest" in bodies[0]

    def test_trailing_whitespace_keeps_the_document_open(self) -> None:
        command = "cat <<EOF\nbody text\nEOF   \n"
        with pytest.raises(ShellWordError):
            unredirected_heredoc_bodies(command)


class TestStaleFileVsHeredocSuperset:
    """F7.6: an in-command heredoc body is scanned even when a stale file shadows the path."""

    def test_both_stale_disk_and_heredoc_body_are_appended(self, tmp_path: Path) -> None:
        stale = tmp_path / "msg.txt"
        stale.write_text("old clean content\n", encoding="utf-8")
        command = f"cat > {stale} <<EOF\nnew body acmecorp\nEOF\n"
        ctx = BodyFileContext(heredoc_files=heredoc_files_map(command, tokenize(command)), fail_closed_body_file=True)
        payloads: list[str] = []
        append_file_payload(str(stale), payloads, ctx, fail_closed=True, leader="gh")
        joined = "\n".join(payloads)
        assert "acmecorp" in joined  # the real in-command body is scanned
        assert "old clean content" in joined  # the stale file is scanned too (superset)

    def test_no_body_anywhere_fails_closed(self, tmp_path: Path) -> None:
        missing = tmp_path / "absent" / "body.md"
        ctx = BodyFileContext(heredoc_files={}, fail_closed_body_file=True)
        payloads: list[str] = []
        append_file_payload(str(missing), payloads, ctx, fail_closed=True, leader="gh")
        assert payloads == [FAIL_CLOSED_SENTINEL]

    def test_clustered_file_read_requires_a_publishing_segment(self, tmp_path: Path) -> None:
        body = tmp_path / "body.md"
        body.write_text("acmecorp", encoding="utf-8")
        ctx = BodyFileContext(heredoc_files={}, fail_closed_body_file=True)
        read_payloads: list[str] = []
        walk_body_file_flags(["-nF", str(body)], read_payloads, leader="git", ctx=ctx)
        assert read_payloads == []

        publish_payloads: list[str] = []
        walk_body_file_flags(["-aF", str(body)], publish_payloads, leader="git", ctx=ctx, cluster_publishes=True)
        assert "acmecorp" in publish_payloads


class TestNonGitBodyFileBaseIsAnchoredOnTheHarnessCwd:
    """A relative leading ``cd`` resolves against the HARNESS cwd, not the hook's.

    ``cd <relative> && gh pr create --body-file <relpath>`` names its working dir
    relative to the dir the AGENT ran in. The cold PreToolUse hook's own cwd has
    usually reset elsewhere, so an unanchored ``Path("worktree")`` pointed at a
    different tree entirely — the body read as missing (fail-closed on a clean
    post) or, worse, read from a same-named file in the wrong repo.
    """

    def test_relative_cd_resolves_under_the_given_cwd(self, tmp_path: Path) -> None:
        worktree = tmp_path / "wt"
        worktree.mkdir()
        (worktree / "body.md").write_text("mentions acmecorp\n", encoding="utf-8")

        command = "cd wt && gh pr create --body-file body.md"
        payload = extract_bash_payload(command, fail_closed_body_file=True, cwd=tmp_path)

        assert "acmecorp" in payload
        assert FAIL_CLOSED_SENTINEL not in payload

    def test_absolute_cd_is_unaffected_by_the_cwd(self, tmp_path: Path) -> None:
        worktree = tmp_path / "wt"
        worktree.mkdir()
        (worktree / "body.md").write_text("mentions acmecorp\n", encoding="utf-8")

        command = f"cd {worktree} && gh pr create --body-file body.md"

        assert "acmecorp" in extract_bash_payload(command, fail_closed_body_file=True, cwd=tmp_path / "elsewhere")


def test_a_document_with_an_escaped_delimiter_quote_reaches_the_named_body_file() -> None:
    command = 'cat > notes <<"A\\"B"\nsample\nA"B\nprintf next'
    assert heredoc_files_map(command, tokenize(command))["notes"] == "sample"


class TestT3DashTextOnARepositoryWrite:
    def test_only_a_dash_text_read_from_an_unreadable_file_fails_closed(self) -> None:
        payloads = [
            extract_bash_payload(f"t3 teatree ticket comment 12 --body {text} < /nonexistent/evidence.md")
            for text in ("-", "'done in !34'")
        ]
        assert [FAIL_CLOSED_SENTINEL in payload for payload in payloads] == [True, False]

    def test_a_runner_prefix_still_reads_the_segments_own_stdin(self, tmp_path: Path) -> None:
        evidence = tmp_path / "evidence.md"
        evidence.write_text("ship it now\n", encoding="utf-8")
        payload = extract_bash_payload(f"timeout 60 t3 review post-comment org/repo 7 -m - < {evidence}")
        assert "ship it now" in payload
