"""Settings fields no operator stores: the active overlay derives them from data the factory already holds.

``teatree.core`` sits above ``teatree.config``, so the overlay registers its provider here at load time, exactly as
:mod:`teatree.config.overlay_code_defaults` does. Where no provider is registered (cold hooks, no Django) nothing is
derived and each field keeps its declared default. The handles admitted as independent reviewers are no settings field
and are registered the same way.
"""

from collections.abc import Callable
from typing import Any

DerivedFieldsProvider = Callable[[str], dict[str, Any]]


def _unregistered_provider(overlay_name: str) -> dict[str, Any]:
    del overlay_name
    return {}


_provider: DerivedFieldsProvider = _unregistered_provider


def register_derived_fields_provider(provider: DerivedFieldsProvider) -> None:
    global _provider  # noqa: PLW0603 — the single registration seam for the inverted dependency
    _provider = provider


def derived_fields(overlay_name: str) -> dict[str, Any]:
    return _provider(overlay_name)


ReviewerHandlesProvider = Callable[[str], list[str]]


def _unregistered_reviewer_handles(overlay_name: str) -> list[str]:
    del overlay_name
    return []


_reviewer_handles_provider: ReviewerHandlesProvider = _unregistered_reviewer_handles


def register_reviewer_handles_provider(provider: ReviewerHandlesProvider) -> None:
    global _reviewer_handles_provider  # noqa: PLW0603 — the single registration seam for the inverted dependency
    _reviewer_handles_provider = provider


def registered_reviewer_handles(overlay_name: str) -> list[str]:
    return _reviewer_handles_provider(overlay_name)
