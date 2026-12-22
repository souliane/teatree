from collections.abc import Iterable
from typing import TYPE_CHECKING

from teatree.label_match import normalize_labels
from teatree.seam_default import overlay_settings

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayConfig

HUMAN_ONLY_LABELS: tuple[str, ...] = ("t3-human-only",)


def route_repos(labels: Iterable[str], routes: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    named = normalize_labels(labels)
    return tuple(dict.fromkeys(repo for label, repo in routes if normalize_labels((label,)) & named))


def foreign_loop_labels(labels: Iterable[str], config: "OverlayConfig") -> tuple[str, ...]:
    named = normalize_labels(labels)
    declared = getattr(config, "intake_foreign_loop_labels", overlay_settings.INTAKE_FOREIGN_LOOP_LABELS)
    return tuple(label for label in declared if normalize_labels((label,)) & named)


def human_only(labels: Iterable[str]) -> bool:
    return bool(normalize_labels(labels) & normalize_labels(HUMAN_ONLY_LABELS))
