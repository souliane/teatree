"""Overlay-scope Q-builders — the single source of truth for overlay filtering.

``overlay_scope_q`` is the Task-overlay clause of ``TaskQuerySet.for_overlay``;
``for_overlay`` is the plain single-column scope of the overlay-carrying QuerySets.
"""

from django.db import models
from django.db.models import Q

__all__ = ["overlay_scope_q"]


def overlay_scope_q(overlay: str | None) -> Q:
    """The Task-overlay scope clause as a reusable ``Q``.

    A ``Task`` has no overlay column of its own: its overlay is its ticket's or
    its session's, so the clause spans both relations. An empty/``None`` overlay
    yields a bare ``Q()`` that matches everything (``filter(Q())`` == ``all()``).
    """
    if not overlay:
        return Q()
    return Q(ticket__overlay=overlay) | Q(session__overlay=overlay)


def for_overlay[Query: models.QuerySet](qs: Query, overlay: str | None) -> Query:
    """Scope *qs* to *overlay*.

    A module function rather than a mixin (composition over inheritance): the
    three overlay-scoped QuerySets call it from their own ``for_overlay`` method,
    so there is no mixin diamond and no ``# type: ignore[attr-defined]`` on
    ``self.filter`` / ``self.all``.
    """
    if overlay:
        return qs.filter(overlay=overlay)
    return qs.all()
