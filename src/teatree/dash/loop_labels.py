"""The labels every dashboard surface shows next to a loop's name, from one source.

The reach and AI tags come from the ``MiniLoop`` registry (the code), and
``colleague-facing`` from the ``Loop`` row's away-gate policy, so the loops table and the
preset matrix can never disagree about what a loop is.
"""

from collections.abc import Iterable

from teatree.core.models.loop import Loop
from teatree.loops.base import LoopDeterminism
from teatree.loops.registry import iter_loops

COLLEAGUE_FACING_LABEL = "colleague-facing"

#: How a loop's model use reads in the matrix: ``yes`` can spend tokens, ``no`` never does.
TOKEN_USE: dict[LoopDeterminism | None, str] = {
    LoopDeterminism.AI: "yes",
    LoopDeterminism.DETERMINISTIC: "no",
    None: "unknown",
}


def loop_labels(loops: Iterable[Loop]) -> dict[str, tuple[str, ...]]:
    """Every loop's labels by name: its registry tags, then ``colleague-facing`` when its row says so."""
    tags = {mini_loop.name: mini_loop.tags for mini_loop in iter_loops()}
    facing = {loop.name for loop in loops if loop.colleague_facing}
    return {
        name: (*tags.get(name, ()), *((COLLEAGUE_FACING_LABEL,) if name in facing else ()))
        for name in sorted(tags.keys() | facing)
    }


def loop_token_use() -> dict[str, str]:
    """Whether each registered loop can call a model: ``yes``, ``no`` or ``unknown``."""
    return {mini_loop.name: TOKEN_USE[mini_loop.determinism] for mini_loop in iter_loops()}


__all__ = ["COLLEAGUE_FACING_LABEL", "loop_labels", "loop_token_use"]
