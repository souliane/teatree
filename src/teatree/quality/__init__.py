"""Architectural anti-pattern catalog — the single source of truth.

``antipatterns.yaml`` is the structured source; :mod:`teatree.quality.catalog`
loads and validates it into frozen :class:`AntiPatternEntry` dataclasses. Three
review tiers consume the SAME catalog rather than re-encoding the rules:

1.  Design-time — ``skills/architecture-design`` points at the catalog.
2.  Per-PR deterministic — ``scripts/hooks/check_antipatterns.py`` runs each
    ``grep_hint`` over the staged diff (manual stage; gate promotion deferred).
3.  Periodic holistic — ``architectural-review`` reads the same catalog.
"""
