"""The bridge journal matches tokens, selects directory hints and drops entries older than a day."""

import json
from pathlib import Path

import pytest

from teatree.agent_sandbox import refusals
from teatree.agent_sandbox.refusals import RefusalJournal


def _record(journal: RefusalJournal, *, run: str = "", cwd: str = "/work/a") -> None:
    journal.record(token_hash=run, kind="mcp", cwd=cwd, reason="no grant")


def test_a_runs_refusals_are_those_under_its_token_hash_since_it_began(tmp_path: Path) -> None:
    now = [100.0]
    journal = RefusalJournal(tmp_path, clock=lambda: now[0])
    _record(journal, run="mine")
    now[0] = 200.0
    _record(journal, run="mine")
    _record(journal, run="another")

    assert [entry.at for entry in journal.for_token("mine", since=150.0)] == [200.0]


def test_tokenless_directory_hints_include_only_entries_under_the_checkout(tmp_path: Path) -> None:
    journal = RefusalJournal(tmp_path)
    _record(journal, cwd=str(tmp_path / "ticket" / "repo" / "src"))
    _record(journal, cwd=str(tmp_path / "other"))
    _record(journal, run="a-token", cwd=str(tmp_path / "ticket" / "repo"))

    found = journal.without_token_under([tmp_path / "ticket" / "repo"], since=0)

    assert [entry.cwd for entry in found] == [str(tmp_path / "ticket" / "repo" / "src")]


def test_a_refusal_naming_a_main_clone_nested_in_the_checkout_is_not_a_hint(tmp_path: Path) -> None:
    worktree = tmp_path / "ticket" / "repo"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /elsewhere\n")
    nested = worktree / "clone"
    (nested / ".git").mkdir(parents=True)
    journal = RefusalJournal(tmp_path)
    _record(journal, cwd=str(nested / "src"))
    _record(journal, cwd=str(worktree / "src"))

    found = journal.without_token_under([worktree], since=0)

    assert [entry.cwd for entry in found] == [str(worktree / "src")]


def test_an_unreadable_line_is_skipped_and_the_rest_are_kept(tmp_path: Path) -> None:
    journal = RefusalJournal(tmp_path)
    _record(journal, run="mine")
    with (tmp_path / refusals.JOURNAL_NAME).open("a", encoding="utf-8") as raw:
        raw.write("{not json\n" + json.dumps({"unexpected": 1}) + "\n")

    assert len(journal.for_token("mine", since=0)) == 1


def test_a_journal_past_its_size_limit_drops_entries_older_than_a_day_and_keeps_the_recent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    journal = RefusalJournal(tmp_path, clock=lambda: now[0])
    _record(journal, run="old")
    now[0] = refusals.KEEP_SECONDS + 10
    monkeypatch.setattr(refusals, "PRUNE_BYTES", 10)

    _record(journal, run="new")

    assert journal.for_token("old", since=0) == []
    assert len(journal.for_token("new", since=0)) == 1
