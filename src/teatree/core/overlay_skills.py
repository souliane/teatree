"""Resolve an overlay's skills root through the ``skill_root`` seam.

Two discovery sites share this resolver: the sub-agent skill-preamble builder
(:func:`teatree.cli.overlay._overlay_skills_dir`) and the doctor's skill-symlink
collector (:meth:`teatree.cli.doctor.service.DoctorService.collect_overlay_skills`).
An overlay declares its skills root via ``SkillMetadata['skill_root']``
(:meth:`teatree.core.overlays.metadata.MetadataHooks.get_skill_metadata`); the
resolver falls back to ``<project>/skills`` when it is unset.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from django.core.exceptions import AppRegistryNotReady, ImproperlyConfigured

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase
    from teatree.types import SkillMetadata

logger = logging.getLogger(__name__)


def overlay_skills_root(skill_metadata: "SkillMetadata", project_path: Path | None) -> Path | None:
    """The directory an overlay's skills are discovered under.

    Prefers the overlay-declared ``skill_root``; otherwise ``<project>/skills``
    (the conventional layout). Returns ``None`` only when
    neither is available. Existence is the caller's concern — the resolver names
    the intended root even when it is empty so the caller can warn on it.
    """
    root = str(skill_metadata.get("skill_root", "")).strip()
    if root:
        return Path(root).expanduser()
    if project_path is not None:
        return project_path / "skills"
    return None


def _overlay_or_none(overlay_name: str) -> "OverlayBase | None":
    """The registered overlay for *overlay_name*, or ``None`` when unavailable.

    The single guarded load both resolvers below share. It is guarded because
    they run at CLI-BUILD time — before Django is configured — where
    :func:`teatree.core.overlay_loader.get_overlay` raises
    :class:`~django.core.exceptions.ImproperlyConfigured` (settings not configured
    yet) or :class:`~django.core.exceptions.AppRegistryNotReady` (settings
    configured, but ``django.setup()`` has not populated the app registry yet —
    the two are siblings, not sub/superclass, so both must be named). Each caller
    then answers with its neutral default, so a build-time caller never regresses.
    """
    from teatree.core.overlay_loader import get_overlay

    try:
        return get_overlay(overlay_name or None)
    except (ImproperlyConfigured, AppRegistryNotReady):
        logger.debug("overlay %r unavailable; answering with the neutral default", overlay_name)
        return None


def overlay_skill_metadata(overlay_name: str) -> "SkillMetadata":
    """Best-effort :class:`SkillMetadata` for *overlay_name*; ``{}`` when unavailable.

    Unavailable is the CLI-BUILD-time case (see :func:`_overlay_or_none`), where
    ``{}`` falls the root back to ``<project>/skills``, so a build-time caller
    never regresses; a caller that runs with Django up (doctor, skill-preamble)
    gets the overlay's declared root.
    """
    overlay = _overlay_or_none(overlay_name)
    return overlay.get_skill_metadata() if overlay is not None else {}


__all__ = ["overlay_skill_metadata", "overlay_skills_root"]
