"""How a forge label is matched: one normalization for the configured labels and the issue's alike."""

from collections.abc import Iterable


def normalize_labels(labels: Iterable[str]) -> frozenset[str]:
    """Casefold every label and drop its whitespace — the ONE normalization both sides of a label match use.

    Applied to the configured set and the payload's labels alike, so ``Status::In review`` on the issue
    matches ``status::in  review`` in the setting, whatever the case or spacing of either.
    """
    return frozenset("".join(label.casefold().split()) for label in labels if label.strip())
