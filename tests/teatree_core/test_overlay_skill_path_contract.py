"""Every registered overlay's ``skill_path`` names one real skill, whichever helper reads it."""

from pathlib import Path

import pytest

from teatree.agents.skill_bundle import resolve_skill_bundle
from teatree.agents.skill_injection import _explicit_load_name
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.overlay_skills import overlay_skills_root
from teatree.seam_default.overlay import DefaultOverlay
from teatree.skill_support.index import bare_skill_name, harness_skills_dirs, resolve_skill_md
from teatree.skill_support.loading import _PHASE_TO_SKILL


def _checked_overlays() -> dict[str, OverlayBase]:
    # The suite registers its own overlay under the built-in name, so the shipped default joins by hand.
    return {**get_all_overlays(), "seam_default": DefaultOverlay()}


def _declared_skill_paths() -> dict[str, tuple[str, list[Path]]]:
    declared: dict[str, tuple[str, list[Path]]] = {}
    for name, overlay in _checked_overlays().items():
        metadata = overlay.get_skill_metadata()
        skill_path = str(metadata.get("skill_path", "")).strip()
        if not skill_path:
            continue
        root = overlay_skills_root(metadata, None)
        declared[name] = (skill_path, [*([root] if root is not None else []), *harness_skills_dirs()])
    return declared


def test_the_bundled_overlay_is_among_the_checked_overlays() -> None:
    assert "t3-teatree" in _declared_skill_paths()


def test_both_name_helpers_agree_on_every_overlay_skill_path() -> None:
    disagreements = {
        name: (bare_skill_name(path), _explicit_load_name(path))
        for name, (path, _dirs) in _declared_skill_paths().items()
        if bare_skill_name(path) != _explicit_load_name(path)
    }

    assert disagreements == {}


def test_every_overlay_skill_path_resolves_to_a_skill_md() -> None:
    unresolved = [
        name for name, (path, dirs) in _declared_skill_paths().items() if resolve_skill_md(path, dirs) is None
    ]

    assert unresolved == []


@pytest.mark.django_db
class TestTheDefaultInstanceDispatch:
    @pytest.mark.parametrize("phase", sorted(_PHASE_TO_SKILL))
    def test_every_skill_it_requires_resolves(self, phase: str, tmp_path: Path) -> None:
        # A stackless checkout, so the bundle is the instance's own demand and no installed ``ac-*`` skill.
        bundle = resolve_skill_bundle(
            phase=phase,
            overlay_skill_metadata=DefaultOverlay().get_skill_metadata(),
            detection_root=tmp_path,
            stage_skills=[],
        )
        dirs = harness_skills_dirs()

        assert bundle
        assert [skill for skill in bundle if resolve_skill_md(skill, dirs) is None] == []
