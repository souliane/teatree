"""The factory quality read tools: the derived-on-read signals report and the recipe-weighted score.

Split from :mod:`teatree.mcp.search` by concern: both delegate to :mod:`teatree.core.factory` and answer
"how healthy is the factory", where ``search`` answers questions about the work itself.
Same contract as ``search``: synchronous, JSON-safe, never mutates.
"""

from teatree.core.factory.factory_score import FactoryScoreDict
from teatree.core.factory.factory_score import score as factory_score_compute
from teatree.core.factory.factory_signals import DEFAULT_WINDOW_DAYS, FactorySignalsReportDict, compute_factory_signals


def factory_signals(*, overlay: str | None = None, window_days: int = DEFAULT_WINDOW_DAYS) -> FactorySignalsReportDict:
    """The derived-on-read factory quality/velocity signals report (read-only).

    Delegates to :func:`teatree.core.factory.factory_signals.compute_factory_signals` —
    the same computation path ``t3 <overlay> signals`` uses. Returns the report's
    ``to_dict()``: the ``overlay`` scope, the trailing window's signals
    (first-try-green, defect-escape, review-catch, merge-latency, PR start-to-merged, repair-burn)
    with their fail-loud statuses, red-floor trips, and the top-level verdict the
    self-improvement loops key on.

    Scope: an omitted ``overlay`` means the whole-factory GLOBAL view (``""``) —
    where the CLI reads ``T3_OVERLAY_NAME`` and scopes to the active overlay,
    this MCP tool defaults global unless the caller passes one. Both surfaces now
    stamp the resolved scope in the payload's ``overlay`` field so a global
    reading is distinguishable from a scoped one from the output alone. The
    two surfaces are held schema-identical by the named
    ``tests/conformance/test_signals_scope_parity.py`` lane — the parity guard
    that replaced the earlier unenforced "can never drift" docstring claim.
    """
    report = compute_factory_signals(window_days=window_days, overlay=overlay or "")
    return report.to_dict()


def factory_score(*, overlay: str | None = None, window_days: int = DEFAULT_WINDOW_DAYS) -> FactoryScoreDict:
    """The recipe-weighted factory score over the trailing window (read-only).

    Delegates to :func:`teatree.core.factory.factory_score.score` — the same recipe fold
    ``t3 <overlay> recipe score`` uses. Returns the score payload: the aggregate
    (``None`` when untrustworthy), the ``ok`` / ``regressing`` / ``red`` verdict,
    coverage vs floor, the recipe provenance (``recipe_sha`` + ``recipe_approved``),
    the snapshot deltas, and the per-signal contributions.
    """
    return factory_score_compute(window_days=window_days, overlay=overlay or "").to_dict()
