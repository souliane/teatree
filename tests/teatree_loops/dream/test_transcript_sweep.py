"""The transcript sweep deletes by census state only, records every deletion, and never dreams."""

import os
import time
from pathlib import Path

import pytest

import teatree.loops.dream.transcript_retention as retention_module
import teatree.loops.dream.transcript_sweep as sweep_module
from teatree.core.cleanup.deletion_ledger import ledger_path, read_ledger
from teatree.core.models import DreamTranscriptCursor
from teatree.loops.dream.replay import enumerate_members
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.loops.dream.transcript_retention import RECLAIM_DELETABLE, TranscriptCensus, TranscriptState
from teatree.loops.dream.transcript_sweep import RECLAIM_SWEEP, sweep_transcripts
from tests.teatree_loops.dream._transcript_tree import TranscriptTree, aged_file, session_id

pytestmark = pytest.mark.django_db

NOTHING: frozenset[str] = frozenset()


@pytest.fixture
def tree(tmp_path: Path) -> TranscriptTree:
    return TranscriptTree.build(tmp_path / "transcripts")


def _remaining(tree: TranscriptTree) -> set[Path]:
    return {path for path in tree.expected if path.exists()}


class TestOneClassifier:
    def test_the_sweep_states_come_from_the_shared_census(self) -> None:
        assert sweep_module.TranscriptCensus is retention_module.TranscriptCensus
        assert sweep_module.RECLAIM_SWEEP.deletable is retention_module.RECLAIM_DELETABLE

    def test_the_dream_and_the_sweep_agree_on_every_file(self, tree: TranscriptTree) -> None:
        census = TranscriptCensus.take(tree.roots)
        dreamable = {item.path for item in census.files if item.dreamable}
        roots = list(tree.roots.task_output_roots)
        read = {m.path for m in enumerate_members(projects_dir=tree.projects, task_output_roots=roots) if m.span}
        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)
        after_reclaim = _remaining(tree)

        for path, state in tree.expected.items():
            fully_read = path in tree.read_whole
            row = (path in read, path not in after_reclaim)
            expected = (
                path in dreamable and state is not TranscriptState.EXPIRED and not fully_read,
                state in RECLAIM_DELETABLE,
            )
            assert row == expected, (path.name, state)


class TestReclaimSweep:
    def test_it_deletes_exactly_the_expired_files(self, tree: TranscriptTree) -> None:
        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert _remaining(tree) == set(tree.expected) - tree.paths_in(RECLAIM_DELETABLE)
        assert result.deleted == len(tree.paths_in(RECLAIM_DELETABLE))
        assert not result.more

    def test_unread_files_younger_than_their_session_retention_are_kept(self, tree: TranscriptTree) -> None:
        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert tree.never_read_but_old.exists()
        assert tree.old_file_of_a_live_session.exists()
        assert tree.unread_tool_result_of_a_dreamed_session.exists()

    def test_a_second_sweep_deletes_nothing_more(self, tree: TranscriptTree) -> None:
        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)
        second = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert second.deleted == 0
        assert tree.unread_tool_result_of_a_dreamed_session.exists()

    def test_a_deleted_file_loses_its_cursor(self, tree: TranscriptTree) -> None:
        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        cursored = {path.name for path in tree.read_whole | tree.read_part}
        kept = {
            relative.rsplit("/", 1)[-1]
            for relative in DreamTranscriptCursor.objects.values_list("relative_path", flat=True)
        }
        assert kept == {name for name in cursored if any(p.name == name and p.exists() for p in tree.expected)}

    def test_every_deletion_writes_one_ledger_line_with_the_state_and_the_evidence(self, tree: TranscriptTree) -> None:
        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        rows = {Path(row.path): row for row in read_ledger()}
        assert set(rows) == tree.paths_in(RECLAIM_DELETABLE)
        for path, row in rows.items():
            assert row.verdict == tree.expected[path].value
            assert row.source == "disk-reclaim"
            assert "session last active" in row.evidence
            assert row.size_bytes > 0

    def test_memory_files_and_symlinks_are_never_listed_or_removed(self, tree: TranscriptTree, tmp_path: Path) -> None:
        memory = aged_file(tree.projects / "p" / "memory" / "old_rule.md", 400.0, "a rule\n")
        outside = aged_file(tmp_path / "outside" / "notes.jsonl", 400.0)
        link = tree.projects / "p" / "link.jsonl"
        link.symlink_to(outside)
        linked_dir = tree.projects / "linked-project"
        linked_dir.symlink_to(outside.parent, target_is_directory=True)

        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert memory.exists()
        assert outside.exists()
        assert link.is_symlink()

    def test_a_session_that_gains_a_new_file_after_the_census_keeps_its_old_ones(
        self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expired = tree.projects / "p" / f"{session_id(7)}.jsonl"
        real_take = sweep_module.TranscriptCensus.take

        def take_then_resume(*args: object, **kwargs: object) -> object:
            census = real_take(*args, **kwargs)
            fresh = tree.projects / "p" / session_id(7) / "subagents" / "agent-new.jsonl"
            fresh.parent.mkdir(parents=True, exist_ok=True)
            fresh.write_text("{}\n", encoding="utf-8")
            return census

        monkeypatch.setattr(sweep_module.TranscriptCensus, "take", take_then_resume)

        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert expired.exists()

    def test_a_session_resumed_after_the_census_keeps_its_files(
        self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_take = sweep_module.TranscriptCensus.take

        def take_then_resume(*args: object, **kwargs: object) -> object:
            census = real_take(*args, **kwargs)
            for item in census.files:
                os.utime(item.path)  # every session writes again after the census was taken
            return census

        monkeypatch.setattr(sweep_module.TranscriptCensus, "take", take_then_resume)

        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert result.deleted == 0
        assert _remaining(tree) == set(tree.expected)

    def test_a_path_whose_directory_became_a_symlink_after_the_census_is_left_alone(
        self, tree: TranscriptTree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_take = sweep_module.TranscriptCensus.take
        moved: list[Path] = []

        def take_then_swap(*args: object, **kwargs: object) -> object:
            census = real_take(*args, **kwargs)
            project = tree.projects / "p"
            parked = tmp_path / "parked-p"
            project.rename(parked)
            project.symlink_to(parked, target_is_directory=True)
            moved.append(parked)
            return census

        monkeypatch.setattr(sweep_module.TranscriptCensus, "take", take_then_swap)

        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        parked = moved[0]
        assert {path.name for path in parked.glob("*.jsonl")} == {
            path.name for path in tree.expected if path.parent == tree.projects / "p"
        }

    def test_a_dry_run_deletes_nothing_and_writes_no_ledger_line(self, tree: TranscriptTree) -> None:
        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots, dry_run=True)

        assert result.deleted == len(tree.paths_in(RECLAIM_DELETABLE))
        assert _remaining(tree) == set(tree.expected)
        assert read_ledger() == []

    def test_no_writable_ledger_means_no_deletion(self, tree: TranscriptTree) -> None:
        ledger_path().parent.mkdir(parents=True, exist_ok=True)
        ledger_path().mkdir()

        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert result.deleted == 0
        assert "ledger" in result.stopped
        assert _remaining(tree) == set(tree.expected)

    def test_a_ledger_write_that_fails_after_an_unlink_counts_that_file_and_stops_the_pass(
        self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def full_disk(*_args: object, **_kwargs: object) -> None:
            message = "No space left on device"
            raise OSError(message)

        monkeypatch.setattr(sweep_module, "record_deletion", full_disk)

        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert result.deleted == 1
        assert result.more
        assert "ledger" in result.stopped
        assert len(set(tree.expected) - _remaining(tree)) == 1

    def test_a_spent_budget_stops_the_sweep_and_the_next_pass_finishes_it(self, tree: TranscriptTree) -> None:
        first = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots, deadline=time.monotonic() - 1.0)
        second = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)

        assert first.more
        assert first.deleted == 0
        assert second.deleted == len(tree.paths_in(RECLAIM_DELETABLE))
        assert not second.more

    def test_the_item_cap_stops_the_sweep_and_the_next_pass_continues(
        self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sweep_module, "SWEEP_MAX_DELETIONS", 2)

        first = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots)
        while sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=tree.roots).more:
            pass

        assert first.deleted == 2
        assert first.more
        assert _remaining(tree) == set(tree.expected) - tree.paths_in(RECLAIM_DELETABLE)


WORKER_JOB = "agent-run-0123abcd"


def _run_conversation(store: Path, name: str, idle_days: float, *, newest_days: float | None = None) -> list[Path]:
    project = store / name / "-home-factory-workspace"
    return [
        aged_file(project / f"{name}.jsonl", idle_days if newest_days is None else newest_days),
        aged_file(project / name / "subagents" / "agent-a1.jsonl", idle_days),
        aged_file(project / "memory" / "notes.md", idle_days, "a run's own note\n"),
    ]


class TestTheRunStore:
    @pytest.fixture
    def roots(self, tmp_path: Path) -> TranscriptRoots:
        return TranscriptRoots(projects_dir=tmp_path / "projects", run_sessions_dir=tmp_path / "run-sessions")

    @staticmethod
    def _store(roots: TranscriptRoots) -> Path:
        assert roots.run_sessions_dir is not None
        return roots.run_sessions_dir

    def test_a_quiet_conversation_goes_whole_and_a_recent_or_resumable_one_stays(self, roots: TranscriptRoots) -> None:
        store = self._store(roots)
        quiet = _run_conversation(store, session_id(21), 40.0) + _run_conversation(store, WORKER_JOB, 40.0)
        resumable = _run_conversation(store, session_id(22), 40.0)
        kept = [
            *resumable,
            *_run_conversation(store, "agent-run-4567cdef", 10.0),
            *_run_conversation(store, session_id(23), 40.0, newest_days=1.0),
        ]

        result = sweep_transcripts(RECLAIM_SWEEP, resumable=frozenset({session_id(22)}), roots=roots)

        assert [path for path in quiet if path.exists()] == []
        assert [path for path in kept if not path.exists()] == []
        assert {Path(row.path) for row in read_ledger()} == set(quiet)
        assert result.kept_by_state[TranscriptState.RESUMABLE.value] == len(resumable)

    def test_a_symlink_into_or_inside_the_store_is_never_followed(self, roots: TranscriptRoots, tmp_path: Path) -> None:
        store = self._store(roots)
        outside = _run_conversation(tmp_path / "elsewhere", session_id(24), 400.0)
        store.mkdir(parents=True)
        (store / session_id(24)).symlink_to(outside[0].parents[1], target_is_directory=True)
        inside = _run_conversation(store, session_id(25), 400.0)[0].parent / "linked.jsonl"
        inside.symlink_to(outside[0])

        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=roots)

        assert all(path.exists() for path in outside)
        assert inside.is_symlink()

    def test_a_store_not_mounted_here_has_nothing_to_sweep(self, roots: TranscriptRoots) -> None:
        result = sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=roots)

        assert (result.deleted, result.stopped) == (0, "")

    def test_a_conversation_resumed_after_the_census_keeps_its_files(
        self, roots: TranscriptRoots, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = self._store(roots)
        files = _run_conversation(store, session_id(26), 40.0)
        real_take = sweep_module.TranscriptCensus.take

        def take_then_resume(*args: object, **kwargs: object) -> object:
            census = real_take(*args, **kwargs)
            aged_file(files[0].parent / session_id(26) / "subagents" / "agent-new.jsonl", 0.0)
            return census

        monkeypatch.setattr(sweep_module.TranscriptCensus, "take", take_then_resume)

        sweep_transcripts(RECLAIM_SWEEP, resumable=NOTHING, roots=roots)

        assert all(path.exists() for path in files)

    def test_the_dream_pass_never_reads_a_run_conversation(self, roots: TranscriptRoots) -> None:
        _run_conversation(self._store(roots), session_id(27), 2.0)

        census = TranscriptCensus.take(roots)

        assert census.files
        assert census.unread() == []
