"""A dream pass reads only what no pass has read yet, and a file's cursor moves only once its read is distilled."""

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from teatree.core.models import DreamRunMarker, DreamTranscriptCursor
from teatree.loops.dream.engine import DistilledCluster, DistillPolicy, run_consolidation
from teatree.loops.dream.replay import ConsolidationExtract
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.loops.dream.transcript_reads import contiguous_watermark, newest_lines

pytestmark = pytest.mark.django_db

SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "22222222-3333-4444-5555-666666666666"
HOUR = 3_600.0
DAY = 86_400.0


class Recorder:
    """A distiller that keeps every snippet text it was shown and consolidates nothing."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, extract: ConsolidationExtract) -> list[DistilledCluster]:
        self.seen.extend(snippet.text for snippet in extract.snippets)
        return []


class Raising:
    def __call__(self, extract: ConsolidationExtract) -> list[DistilledCluster]:
        msg = "the distiller is down"
        raise RuntimeError(msg)


def _write(path: Path, text: str, *, mode: str = "a", idle_hours: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as handle:
        handle.write(text)
    stamp = time.time() - idle_hours * HOUR
    os.utime(path, (stamp, stamp))
    return path


def _lines(*names: str) -> str:
    return "".join(f"BLOCK {name}\n" for name in names)


def _dream(distiller: object | None = None, *, dry_run: bool = False) -> list[str]:
    recorder = distiller if distiller is not None else Recorder()
    run_consolidation(overlay="", since=None, dry_run=dry_run, distill=DistillPolicy(recorder))
    return recorder.seen if isinstance(recorder, Recorder) else []


def _seen(texts: list[str]) -> str:
    return "\n".join(texts)


@pytest.fixture
def session_file(transcript_roots: TranscriptRoots) -> Path:
    return transcript_roots.projects_dir / "proj" / f"{SESSION}.jsonl"


class TestALongSessionIsDreamtOnlyOnItsNewPart:
    def test_the_second_pass_sees_only_the_appended_lines(self, session_file: Path) -> None:
        _write(session_file, _lines("first-1", "first-2", "first-3"))
        first = _seen(_dream())
        _write(session_file, _lines("second-1", "second-2"))

        second = _seen(_dream())

        assert {"first-1", "first-3"} <= {word for word in first.split() if word.startswith("first")}
        assert "second-1" in second
        assert "second-2" in second
        assert "first-" not in second

    def test_a_pass_with_nothing_new_reads_nothing(self, session_file: Path) -> None:
        _write(session_file, _lines("only-1"))
        _dream()

        assert _dream() == []

    def test_a_session_whose_transcript_started_forty_days_ago_and_still_grows_is_dreamt(
        self, session_file: Path
    ) -> None:
        _write(session_file, _lines("old-part"))
        _dream()
        DreamTranscriptCursor.objects.update(last_dreamed_at=datetime.now(tz=UTC) - timedelta(days=40))
        _write(session_file, _lines("new-part"))

        seen = _seen(_dream())

        assert "new-part" in seen
        assert "old-part" not in seen

    def test_an_old_sub_agent_file_of_a_session_still_written_is_dreamt(
        self, transcript_roots: TranscriptRoots, session_file: Path
    ) -> None:
        sub_agent = transcript_roots.projects_dir / "proj" / SESSION / "subagents" / "agent-a1.jsonl"
        _write(sub_agent, _lines("sub-agent-from-forty-days-ago"), idle_hours=40 * 24)
        _write(session_file, _lines("today"))

        seen = _seen(_dream())

        assert "sub-agent-from-forty-days-ago" in seen

    def test_a_session_inactive_for_thirty_days_is_not_read(self, transcript_roots: TranscriptRoots) -> None:
        idle = transcript_roots.projects_dir / "proj" / f"{OTHER}.jsonl"
        _write(idle, _lines("inactive-session"), idle_hours=31 * 24)

        assert "inactive-session" not in _seen(_dream())

    def test_an_outage_longer_than_the_old_48_hour_window_loses_nothing(self, session_file: Path) -> None:
        _write(session_file, _lines("written-before-the-outage"), idle_hours=5 * 24)

        assert "written-before-the-outage" in _seen(_dream())


class TestAReplacedFileIsReadFromItsStart:
    def test_a_truncated_file_starts_over(self, session_file: Path) -> None:
        _write(session_file, _lines("long-1", "long-2", "long-3"))
        _dream()
        _write(session_file, _lines("short"), mode="w")

        assert "short" in _seen(_dream())

    def test_a_file_rewritten_in_place_starts_over(self, session_file: Path) -> None:
        _write(session_file, _lines("aaaa-1"))
        _dream()
        _write(session_file, _lines("bbbb-1"), mode="w")
        _write(session_file, _lines("bbbb-2"))

        seen = _seen(_dream())

        assert "bbbb-1" in seen
        assert "bbbb-2" in seen


class TestAHalfWrittenLine:
    def test_a_half_written_last_line_waits_for_the_next_pass(self, session_file: Path) -> None:
        _write(session_file, "BLOCK complete\nBLOCK half", idle_hours=0.0)
        first = _seen(_dream())
        _write(session_file, "-done\n", idle_hours=0.0)

        second = _seen(_dream())

        assert "complete" in first
        assert "half" not in first
        assert "BLOCK half-done" in second

    def test_an_idle_file_without_a_final_newline_is_read_to_its_end(self, session_file: Path) -> None:
        _write(session_file, "BLOCK finished-without-newline", idle_hours=2.0)

        assert "finished-without-newline" in _seen(_dream())
        assert _dream() == []


class TestTheNewestPartIsKept:
    def test_a_large_new_part_keeps_its_newest_lines(self, session_file: Path) -> None:
        _write(session_file, _lines(*(f"line-{index:05d}-{'x' * 80}" for index in range(400))))

        seen = _seen(_dream())

        assert "line-00399" in seen
        assert "line-00000" not in seen

    def test_the_left_out_older_lines_are_counted(self) -> None:
        kept, dropped = newest_lines("aaaa\nbbbb\ncccc", 10)

        assert kept == "bbbb\ncccc"
        assert dropped == len("aaaa\n")


class TestOnlyADistilledReadMovesItsCursor:
    def test_a_failed_pass_moves_no_cursor_and_the_next_pass_reads_it_again(self, session_file: Path) -> None:
        _write(session_file, _lines("survives-a-failure"))

        _dream(Raising())

        assert not DreamTranscriptCursor.objects.exists()
        assert "survives-a-failure" in _seen(_dream())

    def test_a_rejected_batch_is_read_again_without_replaying_the_successful_batch(
        self, transcript_roots: TranscriptRoots, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DREAM_MAX_DISTILL_MEMBERS", "1")
        monkeypatch.setenv("T3_DREAM_MAX_DISTILL_BATCHES", "2")
        project = transcript_roots.projects_dir / "proj"
        rejected = _write(project / f"{SESSION}.jsonl", _lines("retry-me"), idle_hours=1)
        accepted = _write(project / f"{OTHER}.jsonl", _lines("already-read"), idle_hours=2)
        _write(project / f"3{OTHER[1:]}.jsonl", _lines("remaining"), idle_hours=3)

        def propose(extract: ConsolidationExtract) -> list[DistilledCluster]:
            if extract.snippets[0].path != rejected:
                return []
            return [
                DistilledCluster("replay", "Check the outcome", [str(rejected)], False, "invented citation", "core")
            ]

        result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(propose))
        assert result.clusters_rejected == 1
        assert set(DreamTranscriptCursor.objects.values_list("relative_path", flat=True)) == {f"proj/{accepted.name}"}
        assert not DreamRunMarker.objects.exclude(distill_cursor=0).exists()

        replayed = _seen(_dream())
        assert "retry-me" in replayed
        assert "already-read" not in replayed
        assert "remaining" in replayed

    def test_a_dry_run_moves_no_cursor(self, session_file: Path) -> None:
        _write(session_file, _lines("previewed"))

        _dream(dry_run=True)

        assert not DreamTranscriptCursor.objects.exists()

    def test_the_batch_limit_leaves_the_deferred_files_for_the_next_pass(
        self, transcript_roots: TranscriptRoots, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DREAM_MAX_DISTILL_MEMBERS", "1")
        monkeypatch.setenv("T3_DREAM_MAX_DISTILL_BATCHES", "2")
        files = {
            f"file-{index}": _write(
                transcript_roots.projects_dir / "proj" / f"{index}{SESSION[1:]}.jsonl", _lines(f"file-{index}")
            )
            for index in range(4)
        }

        first = _seen(_dream())
        cursored = set(DreamTranscriptCursor.objects.values_list("relative_path", flat=True))
        second = _seen(_dream())

        first_names = {name for name in files if name in first}
        assert len(first_names) == 2
        assert cursored == {f"proj/{files[name].name}" for name in first_names}
        assert {name for name in files if name in second} == set(files) - first_names


class TestTheSlackWatermark:
    @pytest.mark.parametrize(
        ("consolidated", "carried", "expected"),
        [
            ([1, 2, 3], [1, 2, 3], 3),
            ([1, 3], [1, 2, 3], 1),
            ([2, 3], [1, 2, 3], None),
            ([], [], None),
        ],
    )
    def test_it_stops_below_the_oldest_message_not_distilled(
        self, consolidated: list[int], carried: list[int], expected: int | None
    ) -> None:
        assert contiguous_watermark(consolidated, carried) == expected

    def test_it_never_moves_back(self) -> None:
        DreamRunMarker.objects.advance_slack_dm_watermark(10)
        DreamRunMarker.objects.advance_slack_dm_watermark(4)

        assert DreamRunMarker.objects.slack_dm_watermark() == 10


class TestTheCardWatermark:
    def test_it_stops_below_the_oldest_card_activity_not_distilled(self) -> None:
        moments = [datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=hour) for hour in range(3)]

        assert contiguous_watermark([moments[0], moments[2]], moments) == moments[0]

    def test_it_never_moves_back(self) -> None:
        later = datetime(2026, 11, 1, 10, tzinfo=UTC)
        DreamRunMarker.objects.advance_card_watermark(later)
        DreamRunMarker.objects.advance_card_watermark(later - timedelta(hours=6))

        assert DreamRunMarker.objects.card_watermark() == later
