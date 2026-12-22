"""The label gate every issue-intake path runs before it creates work.

Two intakes answer to the same overlay label policy: the GitLab sync path
(``backends/gitlab/sync.py``, via :meth:`LabelPolicy.admits`) and the
``issue_intake`` scanner's exclude tier (via :func:`excluded`). The
predicate lives here rather than in either caller — an intake that carries its
own copy, or none at all, silently picks up issues the operator never
nominated.

An empty ``ready_labels`` admits everything, so an overlay that has not opted
into an allowlist keeps its pre-allowlist intake behaviour.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast

from teatree.label_match import normalize_labels
from teatree.types import RawAPIDict


def excluded(labels: Iterable[str], exclude_labels: Iterable[str]) -> bool:
    """Whether the overlay's denylist HOLDS an item carrying *labels*, whatever the case or spacing of either.

    Named and shared so the two intakes cannot drift on what "excluded" means: the
    GitLab sync path reaches it through :meth:`LabelPolicy.admits`, the issue
    intake through the ``decide_intake`` exclude tier.
    """
    return bool(normalize_labels(labels) & normalize_labels(exclude_labels))


def intake_admits(
    labels: Iterable[str],
    ready_labels: Iterable[str],
    exclude_labels: Iterable[str],
) -> bool:
    present = set(labels)
    allowlist = set(ready_labels)
    if allowlist and not present & allowlist:
        return False
    return not excluded(present, exclude_labels)


@dataclass(frozen=True, slots=True)
class LabelPolicy:
    """An overlay's allowlist/denylist as one value, for threading through intake layers.

    The scanner already holds the two lists as its own fields; the sync path
    crosses several call layers, where one policy argument beats two parallel
    ones that can drift apart.
    """

    ready_labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()

    def admits(self, labels: Iterable[str]) -> bool:
        return intake_admits(labels, self.ready_labels, self.exclude_labels)


def payload_labels(payload: RawAPIDict) -> frozenset[str]:
    """Label names off a forge payload, across the string, ``{"name": ...}`` and webhook ``{"title": ...}`` shapes."""
    raw = payload.get("labels")
    if not isinstance(raw, list):
        return frozenset()
    names: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            names.add(item)
        elif isinstance(item, dict):
            label = cast("RawAPIDict", item)
            name = label.get("name") or label.get("title")
            if isinstance(name, str):
                names.add(name)
    return frozenset(names)
