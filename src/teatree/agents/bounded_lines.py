"""Trim a list of lines to a byte budget while keeping both ends."""

from bisect import bisect_right
from itertools import accumulate


def bounded_head_tail(entries: list[str], *, max_bytes: int, pointer: str) -> list[str]:
    """Keep whole lines from both ends within *max_bytes* and mark the elided middle.

    The tail survives because a dream batch ends on its delivery contract and
    ``append_context`` adds the newest note last.
    """
    sizes = [len(entry.encode()) + 1 for entry in entries]
    if sum(sizes) <= max_bytes:
        return entries
    half = max_bytes // 2
    head = bisect_right(list(accumulate(sizes)), half)
    tail = bisect_right(list(accumulate(reversed(sizes[head:]))), half)
    dropped = sizes[head : len(sizes) - tail]
    marker = f"[…truncated {len(dropped)} line(s), {sum(dropped)} bytes; see {pointer}]"
    return [*entries[:head], marker, *entries[len(entries) - tail :]]
