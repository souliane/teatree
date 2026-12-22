"""Pure Fibonacci backoff schedule, in steps.

:func:`fibonacci_step` is the unitless sequence ``1, 1, 2, 3, 5, 8, 13…``; a
caller multiplies it by whatever base its own cadence is measured in:

- the review-channel cadence (``core/review/review_channel.reask_gap``) waits
    ``fibonacci_step(n + 1)`` DAYS before the next reminder: 1, 2, 3, 5, 8, 13, 21.

Kept pure (no DB, no clock) so it is exhaustively unit-testable and so each
caller can compute its next-attempt moment from an attempt count
deterministically.
"""


def fibonacci_step(attempt: int) -> int:
    """Return the Fibonacci multiplier for a zero-based *attempt* index.

    ``fibonacci_step(0) == 1``, ``fibonacci_step(1) == 1``,
    ``fibonacci_step(2) == 2`` … A negative *attempt* clamps to the first step
    so a malformed caller never produces a zero or negative multiplier, which
    would collapse its interval to nothing and busy-loop whatever consumes it.
    """
    if attempt <= 0:
        return 1
    prev, current = 1, 1
    for _ in range(attempt):
        prev, current = current, prev + current
    return prev


def fibonacci_bump_index(elapsed: float) -> int:
    """How many whole backoff gaps *elapsed* base units cover — the bump now due.

    The schedule read from the OTHER end: instead of "when is attempt N due", this asks
    "which attempt is due at time T", so a caller with only a timestamp computes its own
    position without storing a counter. Uncapped by construction — the gaps keep widening
    (1, 1, 2, 3, 5 …) rather than repeating, which is what stops a long-unanswered item
    nagging at a fixed rate forever.
    """
    index, spent = 0, 0
    while spent + fibonacci_step(index) <= elapsed:
        spent += fibonacci_step(index)
        index += 1
    return index


__all__ = ["fibonacci_bump_index", "fibonacci_step"]
