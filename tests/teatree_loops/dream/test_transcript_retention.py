"""The shared transcript classifier: one state per file, from its session's idle time and its own dream cursor."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from teatree.core.models import DreamRunMarker
from teatree.loops.dream.replay import enumerate_members
from teatree.loops.dream.transcript_files import TranscriptFile, TranscriptKind, TranscriptRoot
from teatree.loops.dream.transcript_retention import (
    RECLAIM_DELETABLE,
    TRANSCRIPT_RETENTION_DAYS,
    TranscriptCensus,
    TranscriptState,
    classify,
)
from tests.teatree_loops.dream._transcript_tree import TranscriptTree, aged_file, session_id

DAY = 86_400.0


def _file(kind: TranscriptKind = TranscriptKind.MAIN) -> TranscriptFile:
    return TranscriptFile(
        path=Path("/x.jsonl"),
        kind=kind,
        root=TranscriptRoot.PROJECTS,
        relative="p/x.jsonl",
        session="p/x",
        mtime=0.0,
        size=1,
        inode=1,
    )


class TestClassify:
    @pytest.mark.parametrize(
        ("idle_days", "dreamed", "kind", "expected"),
        [
            (0.01, True, TranscriptKind.MAIN, TranscriptState.ACTIVE),
            (1.0, False, TranscriptKind.MAIN, TranscriptState.DREAM_PENDING),
            (3.0, True, TranscriptKind.MAIN, TranscriptState.DREAMED),
            (10.0, True, TranscriptKind.SUBAGENT, TranscriptState.DREAMED),
            (10.0, False, TranscriptKind.MAIN, TranscriptState.DREAM_PENDING),
            (29.9, False, TranscriptKind.TASK_OUTPUT, TranscriptState.DREAM_PENDING),
            (30.0, False, TranscriptKind.MAIN, TranscriptState.EXPIRED),
            (40.0, True, TranscriptKind.MAIN, TranscriptState.EXPIRED),
            (10.0, True, TranscriptKind.SESSION_FILE, TranscriptState.DREAM_PENDING),
        ],
    )
    def test_the_state_follows_the_session_idle_time_and_the_file_cursor(
        self, idle_days: float, *, dreamed: bool, kind: TranscriptKind, expected: TranscriptState
    ) -> None:
        assert classify(_file(kind), idle=idle_days * DAY, dreamed=dreamed) is expected

    @pytest.mark.parametrize(
        ("idle_days", "dreamed", "expected"),
        [
            (10.0, True, TranscriptState.DREAMED),
            (29.9, True, TranscriptState.DREAMED),
            (29.9, False, TranscriptState.DREAM_PENDING),
            (30.0, False, TranscriptState.EXPIRED),
            (30.0, True, TranscriptState.EXPIRED),
        ],
    )
    def test_the_shipped_policy_deletes_at_thirty_days_dreamed_or_not_and_never_before(
        self, idle_days: float, *, dreamed: bool, expected: TranscriptState
    ) -> None:
        """Transcripts expire at thirty idle days, dreamed or not, and never sooner."""
        assert pytest.approx(30.0) == TRANSCRIPT_RETENTION_DAYS
        assert classify(_file(), idle=idle_days * DAY, dreamed=dreamed) is expected

    def test_only_expired_files_are_deletable_and_never_pending_work(self) -> None:
        assert {TranscriptState.EXPIRED} == RECLAIM_DELETABLE


@pytest.mark.django_db
class TestTheCensus:
    @pytest.fixture
    def tree(self, tmp_path: Path) -> TranscriptTree:
        return TranscriptTree.build(tmp_path / "transcripts")

    def test_every_file_gets_the_state_the_table_states(self, tree: TranscriptTree) -> None:
        census = TranscriptCensus.take(tree.roots)

        assert {item.path: census.state(item) for item in census.files} == tree.expected

    def test_a_file_no_pass_read_is_never_dreamed_whatever_the_last_successful_pass(self, tree: TranscriptTree) -> None:
        DreamRunMarker.objects.mark_succeeded(datetime.now(tz=UTC) - timedelta(minutes=5))
        census = TranscriptCensus.take(tree.roots)

        (never_read,) = (item for item in census.files if item.path == tree.never_read_but_old)
        assert census.state(never_read) is TranscriptState.DREAM_PENDING

    def test_an_old_file_of_a_session_still_written_is_never_expired(self, tree: TranscriptTree) -> None:
        census = TranscriptCensus.take(tree.roots)

        states = {item.path: census.state(item) for item in census.files}
        assert states[tree.old_file_of_a_live_session] is TranscriptState.ACTIVE
        assert states[tree.unread_tool_result_of_a_dreamed_session] is TranscriptState.DREAM_PENDING

    def test_the_dream_reads_exactly_the_dreamable_files_not_expired_and_not_read_to_their_end(
        self, tree: TranscriptTree
    ) -> None:
        census = TranscriptCensus.take(tree.roots)
        expected = {
            item.path
            for item in census.files
            if item.dreamable and not census.dreamed(item) and tree.expected[item.path] is not TranscriptState.EXPIRED
        }

        members = enumerate_members(projects_dir=tree.projects, task_output_roots=list(tree.roots.task_output_roots))

        assert {member.path for member in members if member.span is not None} == expected
        assert tree.paths_in(frozenset({TranscriptState.EXPIRED})).isdisjoint(member.path for member in members)

    def test_curated_memory_is_never_listed_and_always_read(self, tree: TranscriptTree) -> None:
        memory = aged_file(tree.projects / "p" / "memory" / "old_rule.md", 400.0, "a rule\n")

        census = TranscriptCensus.take(tree.roots)
        members = enumerate_members(projects_dir=tree.projects, task_output_roots=[])

        assert memory not in {item.path for item in census.files}
        assert memory in {member.path for member in members if member.kind == "memory"}

    def test_an_unreadable_cursor_table_means_nothing_is_dreamed(
        self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _broken() -> None:
            msg = "no database"
            raise RuntimeError(msg)

        monkeypatch.setattr(
            "teatree.core.models.dream_transcript_cursor.DreamTranscriptCursorManager.by_key", lambda _self: _broken()
        )

        census = TranscriptCensus.take(tree.roots)

        states = {census.state(item) for item in census.files}
        assert TranscriptState.DREAMED not in states

    def test_a_session_key_joins_main_sub_agent_and_task_output_files(self, tree: TranscriptTree) -> None:
        census = TranscriptCensus.take(tree.roots)

        sessions = {item.session for item in census.files if session_id(4) in str(item.path)}
        assert sessions == {f"p/{session_id(4)}"}
