"""The default overlay never names or loads ``interactive``: it is the layer above the factory, never below it."""

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.instance_packages import INSTANCE_DIRS
from teatree.seam_default.credentials import factory_config
from teatree.seam_default.overlay import DefaultOverlay
from teatree.skill_support.index import build_skill_index
from teatree.skill_support.loading import _PHASE_TO_SKILL, INTERNALS_SKILL_NAME, SkillLoadingPolicy

REPO_ROOT = Path(__file__).resolve().parents[2]
_FACTORY_REMOTE = "git@gitlab.com:example-group/example-product.git"
_NAMES_THE_TOP_SKILL = re.compile(r"t3:interactive\b|interactive/SKILL\.md|\.\./interactive/")


def _is_top(name: str) -> bool:
    return name.removesuffix("/SKILL.md").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1] == "interactive"


def test_no_overlay_setting_names_interactive() -> None:
    config = factory_config()
    declared = [
        *config.companion_skills,
        *config.get_review_companion_skills(),
        *(skill for skills in config.stage_skills.values() for skill in skills),
    ]
    # Skill names are instance data: the built-in default names none, so it cannot name ``interactive``.
    assert declared == []


@pytest.mark.parametrize("phase", sorted(_PHASE_TO_SKILL))
def test_no_factory_dispatch_bundle_carries_interactive(phase: str) -> None:
    config = factory_config()
    with patch("teatree.skill_support.loading._git_remote_urls", return_value=[_FACTORY_REMOTE]):
        result = SkillLoadingPolicy().select_for_runtime_phase(
            cwd=REPO_ROOT,
            phase=phase,
            overlay_skill_metadata=DefaultOverlay().get_skill_metadata(),
            companion_skills=config.companion_skills,
            review_skills=config.get_review_companion_skills(),
            stage_skills=config.stage_skills.get(phase, []),
            skill_index=build_skill_index([REPO_ROOT / "skills", REPO_ROOT / "skills"]),
        )
    assert INTERNALS_SKILL_NAME in result.skills
    assert not [name for name in result.skills if _is_top(name)]


@pytest.mark.parametrize(
    "root",
    ["skills/client-e2e-review", "skills/sample-convert", *INSTANCE_DIRS],
)
def test_no_overlay_skill_agent_or_code_names_interactive(root: str) -> None:
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for path in sorted((REPO_ROOT / root).rglob("*"))
        if path.suffix in {".md", ".py", ".yaml", ".toml"}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _NAMES_THE_TOP_SKILL.search(line)
    ]
    assert not offenders


def test_the_factory_playbook_carries_the_stranded_work_rule_interactive_used_to_point_at() -> None:
    coordinating = REPO_ROOT / "skills" / "coordinating"
    playbook = (coordinating / "SKILL.md").read_text(encoding="utf-8")
    rule = (coordinating / "references" / "stranded-work.md").read_text(encoding="utf-8")

    assert "## Drain stranded work" in playbook
    assert "Every state either advances or leaves a durable record" in rule
