"""Phase 1 of the dream pass — REPLAY the corpus and rank it into a bounded extract.

The half of the pipeline that decides WHAT the distiller is shown, split out of
:mod:`teatree.loops.dream.engine` (which keeps phases 2-3: distil, then write to the
ledger). Two jobs, and the vocabulary they produce:

*   :func:`enumerate_members` lists what exists — the curated memory files, re-read
    regardless of age, plus the part of every session / sub-agent / task-output
    transcript no pass has read yet (its cursor, :mod:`teatree.loops.dream.transcript_reads`),
    plus the non-filesystem sources registered in :data:`_EXTRA_MEMBER_SOURCES` (today:
    the Slack card conversations, then the Slack DMs). A transcript whose session has been inactive for the
    retention age is never read.
*   :func:`build_extract` reads them, weights each by the shared ladder, keeps only the
    newest high-signal transcript lines, and truncates to a bounded
    :class:`ConsolidationExtract` in rank order. Each transcript snippet carries the
    mark its cursor moves to once the snippet is distilled.

The ranking is the load-bearing part, because the truncation is what makes the budget
survivable: whatever the ceiling cuts is the LOWEST-signal material, and the doctrine
and the freshest user corrections are never what is dropped. The weight ladder is
KIND-AWARE, so a transcript that merely QUOTES a BINDING rule can never outrank the
curated memory that owns it.

No LLM runs here, and every filesystem root is resolved from an explicit argument or
``Path.home()``, so the glob half of the phase stays exercisable from a tmp fixture. The
registered non-filesystem sources DO read the DB; each is called behind its own guard, so
an unavailable DB costs that source's members and never the pass.
"""

import logging
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from teatree.loops.dream._shared import SLACK_CARD_KIND, is_binding_text
from teatree.loops.dream._shared import WEIGHT_BINDING as _WEIGHT_BINDING
from teatree.loops.dream._shared import WEIGHT_COLD_REVIEW as _WEIGHT_COLD_REVIEW
from teatree.loops.dream._shared import WEIGHT_CORRECTION as _WEIGHT_CORRECTION
from teatree.loops.dream._shared import WEIGHT_DENY_STREAK as _WEIGHT_DENY_STREAK
from teatree.loops.dream._shared import WEIGHT_FEEDBACK as _WEIGHT_FEEDBACK
from teatree.loops.dream._shared import WEIGHT_OTHER as _WEIGHT_OTHER
from teatree.loops.dream._shared import WEIGHT_RETRO as _WEIGHT_RETRO
from teatree.loops.dream.transcript_extract import decode_transcript_line, high_signal_lines, looks_like_user_correction
from teatree.loops.dream.transcript_files import TranscriptRoots, default_projects_dir
from teatree.loops.dream.transcript_reads import (
    ReadMark,
    TranscriptSpan,
    newest_lines,
    read_span,
    unread_span,
    whole_file_span,
)
from teatree.loops.dream.transcript_retention import TranscriptCensus, TranscriptState

logger = logging.getLogger(__name__)

# The member weight ladder (teatree.loops.dream._shared.WEIGHT_*, shared with the merge
# phase) is KIND-AWARE at _member_weight: the BINDING / feedback_ doctrine floors are
# reserved for CURATED MEMORY files, so a transcript that merely QUOTES a BINDING rule can
# never outrank the memory that owns it. A fresh user-correction turn in a transcript
# carries its own high floor (_WEIGHT_CORRECTION, just under feedback) — the day's
# highest-signal drift. Retro / cold-review / deny-streak markers rank below, then
# anything else — so the bounded extract keeps the highest-signal members when it truncates.

#: Per-memory text cap; combines with the extract ceiling to bound the prompt. A
#: curated memory file is dense doctrine, so a tight cap keeps any single memory
#: from crowding the prompt.
_PER_SNIPPET_CHARS = 4000

#: Per-transcript-session text cap on the high-signal lines kept from ONE session's new
#: part, so a single flooding session (a giant task output) can never dominate the extract
#: at the expense of the rest of the corpus. The NEWEST lines are kept.
_PER_SESSION_CHARS = 8_000


@dataclass(frozen=True, slots=True)
class TranscriptMember:
    path: Path
    kind: str
    #: The file's mtime captured ONCE at enumeration. Re-stat'ing the path in the
    #: sort key would crash the whole pass if a transcript (a /tmp session .jsonl)
    #: is reaped between enumeration and sort; capturing it up front is race-safe.
    mtime: float = 0.0
    #: A RENDERED member's body, carried inline. Non-empty only for a member that has
    #: no file behind it (the Slack sources, whose rows live in the DB): its ``path``
    #: is a synthetic identity for the prompt header and the cluster key, never
    #: something to open. Rendering to a real file instead would put a second plaintext
    #: copy of the owner's DMs on disk for no gain, so the body rides on the member.
    text: str = ""
    #: The unread part of a transcript file; ``None`` reads the whole file and moves no cursor.
    span: TranscriptSpan | None = None
    #: Where a rendered Slack member's watermark moves once it is distilled.
    mark: ReadMark | None = None


@dataclass(frozen=True, slots=True)
class WeightedSnippet:
    path: Path
    kind: str
    weight: int
    text: str
    #: Where this snippet's source cursor moves once it is distilled.
    mark: ReadMark | None = None


@dataclass(frozen=True, slots=True)
class ConsolidationExtract:
    """The bounded, ranked input one dream pass feeds the distiller."""

    #: The per-PROMPT character budget. It bounds ONE distiller call, never the
    #: corpus: :func:`~teatree.loops.dream.distill.distill_in_batches` partitions the
    #: ranked members into batches of at most this size, so a corpus many times the
    #: budget is distilled across several calls instead of clipped down to one.
    CHAR_CEILING: ClassVar[int] = 60_000

    #: A guaranteed slice of the FIRST batch reserved for CURATED MEMORY members,
    #: placed FIRST so a flood of recent transcript members (a night of large task
    #: outputs) can never push the durable doctrine out of the batch that is always
    #: distilled. Complements :data:`TRANSCRIPT_FLOOR`: the two floors keep either
    #: side from displacing the other at the head of the ranking.
    MEMORY_FLOOR: ClassVar[int] = 16_000

    #: A guaranteed slice of the first batch reserved for recent transcript members,
    #: placed after the memory floor so high-weight curated-memory re-reads cannot
    #: push fresh drift out of it. Everything else follows highest-weight-first.
    TRANSCRIPT_FLOOR: ClassVar[int] = 24_000

    snippets: tuple[WeightedSnippet, ...]
    #: Marks of members that were read but held no signal: consumed, so their cursors move too.
    unsignalled: tuple[ReadMark, ...] = ()

    @property
    def carried_marks(self) -> tuple[ReadMark, ...]:
        return (*(snippet.mark for snippet in self.snippets if snippet.mark is not None), *self.unsignalled)


def _regular_file_mtime(path: Path) -> float | None:
    """The mtime of *path* if it is a regular file, else ``None`` (missing / not a file)."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime if stat.S_ISREG(st.st_mode) else None


def _slack_card_members(since: datetime | None) -> list[TranscriptMember]:
    from teatree.loops.dream.card_corpus import card_members

    return card_members(since=since)


def _slack_dm_members(since: datetime | None) -> list[TranscriptMember]:
    """The owner's Slack DMs past the watermark, or since *since*, rendered as USER-turn members."""
    from teatree.loops.dream.slack_corpus import owner_slack_members

    return owner_slack_members(since=since)


#: Member sources that are NOT a filesystem glob, as ``(name, source)`` — run after the
#: transcripts, with the manual ``since`` override or ``None``. The name is carried rather than read off
#: the callable so a skipped source logs a stable identity. Cards come first, then the owner's
#: Slack DMs, the channel the corpus was blind to for its whole existence — every
#: correction the owner typed there reached no detector, because ``~/.claude/projects``
#: was the only place this function looked. Registering a source here is all it takes;
#: everything downstream reads a :class:`TranscriptMember` and cannot tell where it came
#: from.
_EXTRA_MEMBER_SOURCES: tuple[tuple[str, Callable[[datetime | None], list[TranscriptMember]]], ...] = (
    ("slack_card", _slack_card_members),
    ("slack_dm", _slack_dm_members),
)


def _transcript_spans(census: TranscriptCensus, since: datetime | None) -> list[TranscriptSpan]:
    """Every unread part (the scheduled pass), or every file written since *since*, read whole (the manual override)."""
    if since is None:
        return [unread_span(census, item) for item in census.unread()]
    cutoff_ts = (since if since.tzinfo is not None else since.replace(tzinfo=UTC)).timestamp()
    return [
        whole_file_span(census, item)
        for item in census.files
        if item.dreamable and item.mtime >= cutoff_ts and census.state(item) is not TranscriptState.EXPIRED
    ]


def enumerate_members(
    *,
    since: datetime | None = None,
    projects_dir: Path | None = None,
    task_output_roots: list[Path] | None = None,
) -> list[TranscriptMember]:
    """Curated memory, the unread transcript parts, and the extra sources; *since* replays whole files instead."""
    roots = TranscriptRoots.default()
    roots = replace(
        roots,
        projects_dir=projects_dir or roots.projects_dir,
        task_output_roots=tuple(task_output_roots) if task_output_roots is not None else roots.task_output_roots,
    )
    root = roots.projects_dir

    members: list[TranscriptMember] = []

    if root.is_dir():
        members.extend(
            TranscriptMember(path=p, kind="memory", mtime=mt)
            for p in root.glob("*/memory/*.md")
            if (mt := _regular_file_mtime(p)) is not None
        )

    census = TranscriptCensus.take(roots)
    members.extend(
        TranscriptMember(path=span.file.path, kind=span.file.kind.value, mtime=span.file.mtime, span=span)
        for span in _transcript_spans(census, since)
    )

    for name, source in _EXTRA_MEMBER_SOURCES:
        try:
            members.extend(source(since))
        except Exception:
            # One source must never take the whole pass down: an unreachable DB costs
            # that source's members, and the pass still distils everything else.
            logger.warning("dream replay: member source %r failed; skipping it", name, exc_info=True)

    return sorted(members, key=lambda m: m.mtime, reverse=True)


def _member_weight(member: TranscriptMember, text: str) -> int:
    """Rank a member by KIND-AWARE signal so a transcript never impersonates doctrine.

    The ``BINDING`` / ``feedback_`` doctrine floors are reserved for CURATED MEMORY
    members: a session/task transcript that merely QUOTES a BINDING rule is drift
    ABOUT the rule, not the rule itself, so it must not tie or outrank the memory that
    owns it. A transcript's own high floor is a fresh USER-CORRECTION turn
    (``_WEIGHT_CORRECTION``) — the day's richest drift. Retro / cold-review /
    deny-streak markers apply to either kind; everything else is baseline.
    """
    name = member.path.name.lower()
    body = text.lower()
    if member.kind == "memory":
        if is_binding_text(text):
            return _WEIGHT_BINDING
        if name.startswith("feedback_"):
            return _WEIGHT_FEEDBACK
    elif member.kind == SLACK_CARD_KIND or _has_user_correction(text):
        return _WEIGHT_CORRECTION
    return _shared_marker_weight(name, body)


def _shared_marker_weight(name: str, body: str) -> int:
    """The kind-agnostic tail of the weight ladder shared by memory and transcript members."""
    if "retro" in name or "retro finding" in body:
        return _WEIGHT_RETRO
    if "cold review" in body or "cold-review" in name:
        return _WEIGHT_COLD_REVIEW
    if "denied" in body or "deny-streak" in body:
        return _WEIGHT_DENY_STREAK
    return _WEIGHT_OTHER


def _has_user_correction(text: str) -> bool:
    """True when any line of *text* reads like a raw user-correction turn.

    Reuses :func:`looks_like_user_correction` (the keyword-blind ground-truth signal)
    per line so a transcript carrying a fresh correction earns the correction floor.
    """
    return any(looks_like_user_correction(line) for line in text.splitlines())


def _newest_signal(member: TranscriptMember, raw: str) -> str:
    kept, dropped = newest_lines(high_signal_lines(raw), _PER_SESSION_CHARS)
    if dropped:
        logger.info(
            "dream replay: %s kept its newest signal; %d older signal character(s) left out", member.path, dropped
        )
    return kept


def _whole_conversation(text: str) -> str:
    decoded = "\n".join(decode_transcript_line(line) for line in text.splitlines())
    return newest_lines(decoded, _PER_SESSION_CHARS)[0]


def _read_member(member: TranscriptMember) -> tuple[str, ReadMark | None]:
    """The text a member contributes, and the mark that consumes what was read."""
    if member.text:
        if member.kind == SLACK_CARD_KIND:
            return _whole_conversation(member.text), member.mark
        # A rendered member is transcript JSONL by construction, so it takes the SAME
        # high-signal filter and the same per-session cap as a file-backed transcript.
        return _newest_signal(member, member.text), member.mark
    if member.span is not None:
        read = read_span(member.span)
        return ("", None) if read is None else (_newest_signal(member, read.text), read.mark)
    try:
        raw = member.path.read_text(errors="replace")
    except OSError:
        return "", None
    if member.kind == "memory" or member.path.suffix == ".md":
        return raw[:_PER_SNIPPET_CHARS], None
    return _newest_signal(member, raw), None


def _is_transcript(snippet: WeightedSnippet) -> bool:
    return snippet.kind != "memory"


def build_extract(members: Sequence[TranscriptMember]) -> ConsolidationExtract:
    """Read and RANK every member into the distiller input — discarding none.

    Each member is read once; transcript members keep only high-signal lines
    (gate BLOCKs, user-corrections, retro markers) so raw chatter never reaches
    the LLM, and :data:`_PER_SNIPPET_CHARS` / :data:`_PER_SESSION_CHARS` bound what
    any single member contributes. What this function does NOT do is bound the
    corpus: the prompt budget belongs to one distiller call, so applying it here
    discarded whatever did not fit the first prompt — on a real machine 20 of 419
    members, permanently, every pass. Batching
    (:func:`~teatree.loops.dream.distill.distill_in_batches`) owns that budget now,
    and every ranked member reaches a call.

    The ORDER is the whole contract this leaves behind. Members sort by a WEIGHT-ONLY
    stable sort (equal weights keep input/recency order), then the two floors lead:
    a ``MEMORY_FLOOR`` slice of curated memory first so a night of large task outputs
    cannot displace durable doctrine, then a ``TRANSCRIPT_FLOOR`` slice of transcripts
    so high-weight memory re-reads cannot displace fresh drift. Everything else
    follows highest-weight-first. Since the head of the ranking becomes the batch that
    is always distilled, that ordering is what guarantees doctrine and fresh drift are
    seen on every pass.
    """
    weighted: list[WeightedSnippet] = []
    unsignalled: list[ReadMark] = []
    for member in members:
        text, mark = _read_member(member)
        if not text.strip():
            if mark is not None:
                unsignalled.append(mark)
            continue
        weighted.append(
            WeightedSnippet(
                path=member.path, kind=member.kind, weight=_member_weight(member, text), text=text, mark=mark
            ),
        )
    weighted.sort(key=lambda s: s.weight, reverse=True)

    ordered: list[WeightedSnippet] = []
    placed: set[int] = set()
    used = _lead_with(
        [s for s in weighted if not _is_transcript(s)], ordered, placed, 0, ceiling=ConsolidationExtract.MEMORY_FLOOR
    )
    _lead_with(
        [s for s in weighted if _is_transcript(s)],
        ordered,
        placed,
        used,
        ceiling=ConsolidationExtract.MEMORY_FLOOR + ConsolidationExtract.TRANSCRIPT_FLOOR,
    )
    ordered.extend(snippet for snippet in weighted if id(snippet) not in placed)
    return ConsolidationExtract(snippets=tuple(ordered), unsignalled=tuple(unsignalled))


def _lead_with(
    candidates: Sequence[WeightedSnippet],
    ordered: list[WeightedSnippet],
    placed: set[int],
    used: int,
    *,
    ceiling: int,
) -> int:
    """Move *candidates* to the head of *ordered* until *ceiling* chars are spoken for.

    Stops at the first candidate that would cross the ceiling rather than clipping it —
    an unplaced member is not dropped, it simply falls back to its weight-ranked
    position among the remainder.
    """
    for snippet in candidates:
        if id(snippet) in placed:
            continue
        if used + len(snippet.text) > ceiling:
            break
        ordered.append(snippet)
        placed.add(id(snippet))
        used += len(snippet.text)
    return used


__all__ = [
    "ConsolidationExtract",
    "TranscriptMember",
    "WeightedSnippet",
    "build_extract",
    "default_projects_dir",
    "enumerate_members",
    "looks_like_user_correction",
]
