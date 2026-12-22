"""A temporary transcript tree with one file per classifier state, shared by the retention tests.

Every age is the idle time of the file itself; the state the table expects follows from the
idle time of the file's whole session and from the file's own dream cursor.
"""

import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from teatree.core.models import DreamTranscriptCursor
from teatree.core.models.dream_transcript_cursor import CursorPosition
from teatree.loops.dream.transcript_files import TranscriptRoots, transcript_files
from teatree.loops.dream.transcript_reads import read_span, whole_file_span
from teatree.loops.dream.transcript_retention import TranscriptCensus, TranscriptState

DAY = 86_400.0


def session_id(number: int) -> str:
    return f"{number:08d}-2222-3333-4444-555555555555"


def aged_file(path: Path, idle_days: float, text: str = "BLOCK a line\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - idle_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def record_full_read(path: Path, roots: TranscriptRoots) -> None:
    """Store the cursor a pass leaves after reading *path* to its end now."""
    census = TranscriptCensus.take(roots)
    (item,) = (listed for listed in census.files if listed.path == path)
    read = read_span(whole_file_span(census, item))
    assert read is not None
    DreamTranscriptCursor.objects.record_read(read.mark.position, dreamt_at=datetime.now(tz=UTC))


def record_partial_read(path: Path, roots: TranscriptRoots) -> None:
    (item,) = (listed for listed in transcript_files(roots) if listed.path == path)
    position = CursorPosition(
        root=item.root.value, relative_path=item.relative, inode=item.inode, size=item.size, offset=1, head_digest=""
    )
    DreamTranscriptCursor.objects.record_read(position, dreamt_at=datetime.now(tz=UTC))


@dataclass
class TranscriptTree:
    """Files of every state, under a fake projects dir, a fake task-output root."""

    root: Path
    expected: dict[Path, TranscriptState] = field(default_factory=dict)
    read_whole: set[Path] = field(default_factory=set)
    read_part: set[Path] = field(default_factory=set)

    @property
    def projects(self) -> Path:
        return self.root / "projects"

    @property
    def roots(self) -> TranscriptRoots:
        return TranscriptRoots(
            projects_dir=self.projects,
            task_output_roots=(self.root / "task-output",),
        )

    def add(self, relative: str, idle_days: float, state: TranscriptState, *, read: str = "") -> Path:
        path = aged_file(self.root / relative, idle_days)
        self.expected[path] = state
        {"whole": self.read_whole, "part": self.read_part}.get(read, set()).add(path)
        return path

    def record_reads(self) -> None:
        for path in self.read_whole:
            record_full_read(path, self.roots)
        for path in self.read_part:
            record_partial_read(path, self.roots)

    @classmethod
    def build(cls, root: Path) -> "TranscriptTree":
        tree = cls(root=root)
        dreamed, expired, live = session_id(4), session_id(7), session_id(9)
        tree.add(f"projects/p/{session_id(1)}.jsonl", 0.01, TranscriptState.ACTIVE)
        tree.add(f"projects/p/{session_id(2)}.jsonl", 1.0, TranscriptState.DREAM_PENDING)
        tree.add(f"projects/p/{session_id(3)}.jsonl", 3.0, TranscriptState.DREAMED, read="whole")
        tree.add(f"projects/p/{dreamed}.jsonl", 9.5, TranscriptState.DREAMED, read="whole")
        tree.add(f"projects/p/{dreamed}/subagents/agent-a1.jsonl", 12.0, TranscriptState.DREAMED, read="whole")
        tree.add(f"projects/p/{dreamed}/tool-results/ancient.txt", 45.0, TranscriptState.DREAM_PENDING)
        tree.add(f"task-output/p/{dreamed}/tasks/old.output", 10.0, TranscriptState.DREAMED, read="whole")
        tree.add(f"projects/p/{session_id(5)}.jsonl", 10.0, TranscriptState.DREAM_PENDING)
        tree.add(f"projects/p/{session_id(6)}.jsonl", 10.0, TranscriptState.DREAM_PENDING, read="part")
        tree.add(f"projects/p/{expired}.jsonl", 40.0, TranscriptState.EXPIRED, read="whole")
        tree.add(f"projects/p/{expired}/subagents/agent-a2.jsonl", 41.0, TranscriptState.EXPIRED, read="whole")
        tree.add(f"task-output/p/{expired}/tasks/older.output", 42.0, TranscriptState.EXPIRED)
        tree.add(f"task-output/p/{session_id(8)}/tasks/recent.output", 1.0, TranscriptState.DREAM_PENDING)
        tree.add(f"projects/p/{live}.jsonl", 0.01, TranscriptState.ACTIVE)
        tree.add(f"projects/p/{live}/subagents/agent-old.jsonl", 40.0, TranscriptState.ACTIVE, read="whole")
        tree.record_reads()
        return tree

    def paths_in(self, states: frozenset[TranscriptState]) -> set[Path]:
        return {path for path, state in self.expected.items() if state in states}

    @property
    def never_read_but_old(self) -> Path:
        return self.root / f"projects/p/{session_id(5)}.jsonl"

    @property
    def old_file_of_a_live_session(self) -> Path:
        return self.root / f"projects/p/{session_id(9)}/subagents/agent-old.jsonl"

    @property
    def unread_tool_result_of_a_dreamed_session(self) -> Path:
        return self.root / f"projects/p/{session_id(4)}/tool-results/ancient.txt"
