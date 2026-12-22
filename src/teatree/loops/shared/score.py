"""The ``read_score()`` seam directive verification reads.

One function over the recipe-weighted :func:`teatree.core.factory.factory_score.score`
so every baseline snapshot, post-horizon measure, and no-regression predicate
consumes the SAME honest aggregate. Isolating the read here means a future
metric change is a one-function swap, not a scatter of call sites.
"""

from datetime import datetime

from teatree.core.factory.factory_score import FactoryScore, score


def read_score(*, overlay: str = "", now: datetime | None = None) -> FactoryScore:
    """The recipe-weighted factory score for *overlay*."""
    return score(overlay=overlay, now=now)
