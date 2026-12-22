"""Block-level diff with word-level detail inside each changed block.

Emits *segments*, not markup: a renderer decides whether a changed run becomes a
green ``<ins>``, a ``+`` marker, or a JSON field. Keeping the marking out of the
diff is what lets the text output stay legible with no colour at all.
"""

import difflib
import re
from dataclasses import dataclass
from operator import itemgetter
from typing import Literal

from teatree.notion_snapshot.blocks import Block

type ChangeKind = Literal["added", "removed", "changed"]

#: Two blocks inside one ``replace`` opcode are the same block edited, rather
#: than one deleted and one added, above this similarity. Below it the pair
#: renders as an unrelated add and remove, which reads better than a "change"
#: whose two sides share nothing.
PAIR_THRESHOLD = 0.45

_TOKEN = re.compile(r"(\s+)")


@dataclass(frozen=True, slots=True)
class Segment:
    """A run of text inside a changed block, marked as changed or unchanged."""

    changed: bool
    text: str


@dataclass(frozen=True, slots=True)
class DiffLine:
    """One line of a changed code block, with its unified-diff marker."""

    marker: Literal[" ", "+", "-"]
    text: str


@dataclass(frozen=True, slots=True)
class ChangedBlock:
    """One block-level change. ``anchor`` is whichever side exists."""

    change: ChangeKind
    anchor: Block
    before: Block | None
    after: Block | None

    @classmethod
    def added(cls, after: Block) -> "ChangedBlock":
        return cls(change="added", anchor=after, before=None, after=after)

    @classmethod
    def removed(cls, before: Block) -> "ChangedBlock":
        return cls(change="removed", anchor=before, before=before, after=None)

    @classmethod
    def edited(cls, before: Block, after: Block) -> "ChangedBlock":
        return cls(change="changed", anchor=after, before=before, after=after)


def diff_blocks(before: list[Block], after: list[Block]) -> list[ChangedBlock]:
    """Every changed, added and removed block, in the order they read after."""
    matcher = difflib.SequenceMatcher(None, [b.key for b in before], [a.key for a in after], autojunk=False)
    changes: list[ChangedBlock] = []
    for tag, before_start, before_end, after_start, after_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            changes.extend(ChangedBlock.removed(block) for block in before[before_start:before_end])
        elif tag == "insert":
            changes.extend(ChangedBlock.added(block) for block in after[after_start:after_end])
        else:
            changes.extend(_diff_replacement(before[before_start:before_end], after[after_start:after_end]))
    return changes


def _diff_replacement(before: list[Block], after: list[Block]) -> list[ChangedBlock]:
    """Pair up the edited blocks inside one ``replace`` opcode, greediest first."""
    pairs = _pair_by_similarity(before, after)
    paired_before = {before_index for before_index, _ in pairs}
    paired_after = {after_index for _, after_index in pairs}
    placed: list[tuple[float, ChangedBlock]] = [
        (float(after_index), ChangedBlock.edited(before[before_index], after[after_index]))
        for before_index, after_index in pairs
    ]
    placed.extend(
        (float(index), ChangedBlock.added(block)) for index, block in enumerate(after) if index not in paired_after
    )
    placed.extend(
        (_removal_position(index, pairs, len(after)), ChangedBlock.removed(block))
        for index, block in enumerate(before)
        if index not in paired_before
    )
    placed.sort(key=itemgetter(0))
    return [change for _, change in placed]


def _pair_by_similarity(before: list[Block], after: list[Block]) -> list[tuple[int, int]]:
    scored = sorted(
        (
            (difflib.SequenceMatcher(None, old.key, new.key, autojunk=False).ratio(), before_index, after_index)
            for before_index, old in enumerate(before)
            for after_index, new in enumerate(after)
            if _comparable(old, new)
        ),
        reverse=True,
    )
    taken_before: set[int] = set()
    taken_after: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for ratio, before_index, after_index in scored:
        if ratio < PAIR_THRESHOLD or before_index in taken_before or after_index in taken_after:
            continue
        taken_before.add(before_index)
        taken_after.add(after_index)
        pairs.append((before_index, after_index))
    return sorted(pairs, key=itemgetter(1))


def _comparable(old: Block, new: Block) -> bool:
    """A bullet reworded into a paragraph is still the same block; a table row is not."""
    return old.kind == new.kind or {old.kind, new.kind} == {"para", "bullet"}


def _removal_position(index: int, pairs: list[tuple[int, int]], after_length: int) -> float:
    """Place a removed block just before the next surviving block it preceded."""
    following = [after_index for before_index, after_index in pairs if before_index >= index]
    return min(following) - 0.5 if following else after_length + index


def word_segments(before: str, after: str) -> tuple[list[Segment], list[Segment]]:
    """Word-level marking for both sides of one changed block."""
    before_tokens = [token for token in _TOKEN.split(before) if token]
    after_tokens = [token for token in _TOKEN.split(after) if token]
    matcher = difflib.SequenceMatcher(None, before_tokens, after_tokens, autojunk=False)
    left: list[Segment] = []
    right: list[Segment] = []
    for tag, before_start, before_end, after_start, after_end in matcher.get_opcodes():
        old = "".join(before_tokens[before_start:before_end])
        new = "".join(after_tokens[after_start:after_end])
        if tag != "insert":
            left.append(Segment(changed=tag != "equal", text=old))
        if tag != "delete":
            right.append(Segment(changed=tag != "equal", text=new))
    return _coalesce(left), _coalesce(right)


def _coalesce(segments: list[Segment]) -> list[Segment]:
    """Absorb whitespace-only gaps between two changes, then merge neighbours.

    Without this, "a **b c** d" renders as two highlights split by a bare space,
    which reads as two separate edits.
    """
    absorbed = [
        Segment(changed=True, text=segment.text) if _is_absorbable_gap(segments, index, segment) else segment
        for index, segment in enumerate(segments)
    ]
    merged: list[Segment] = []
    for segment in absorbed:
        if merged and merged[-1].changed == segment.changed:
            merged[-1] = Segment(changed=segment.changed, text=merged[-1].text + segment.text)
        else:
            merged.append(segment)
    return [segment for segment in merged if segment.text]


def _is_absorbable_gap(segments: list[Segment], index: int, segment: Segment) -> bool:
    if segment.changed or segment.text.strip() or index == 0 or index == len(segments) - 1:
        return False
    return segments[index - 1].changed and segments[index + 1].changed


def line_diff(before: str, after: str) -> tuple[list[DiffLine], list[DiffLine]]:
    """Line-level marking for a changed code block."""
    before_lines = before.split("\n")
    after_lines = after.split("\n")
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    left: list[DiffLine] = []
    right: list[DiffLine] = []
    for tag, before_start, before_end, after_start, after_end in matcher.get_opcodes():
        if tag != "insert":
            left.extend(
                DiffLine(marker=" " if tag == "equal" else "-", text=line)
                for line in before_lines[before_start:before_end]
            )
        if tag != "delete":
            right.extend(
                DiffLine(marker=" " if tag == "equal" else "+", text=line)
                for line in after_lines[after_start:after_end]
            )
    return left, right
