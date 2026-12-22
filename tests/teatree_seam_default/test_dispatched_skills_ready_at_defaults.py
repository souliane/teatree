"""At shipped defaults, setup's own readiness gate passes on what a fresh box provisions.

``t3 setup --strict-agent-skills`` (run by init) refuses the box when any skill a
registered overlay dispatches is not loadable, and the worker then refuses to start. A
default naming a skill nothing ships therefore blocks every deploy, and it is found only
there. This runs that gate, ``_assess_dispatched_skills``, over every registered overlay's
demands against what setup provisions:

* the plugin's own skills tree;
* the overlay's own skills tree (``skills``), which setup installs into the harness skill roots;
* each skill ``apm.yml`` mandates (setup installs it or fails, so it is staged by name);
* the skills the overlay declares its skill source publishes (``SOURCE_PUBLISHED_SKILLS``),
  which only the box can clone (``test_dispatched_skill_provisioning`` pins that install).

Nothing is inferred from the demands themselves, so a misspelt skill name fails here.
"""

import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase

from teatree.cli.setup.command import _assess_dispatched_skills
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.skill_sources import demanded_skill_names, skill_demands_by_overlay
from teatree.seam_default.overlay_settings import SOURCE_PUBLISHED_SKILLS

REPO_ROOT = Path(__file__).resolve().parents[2]
OVERLAY_SKILLS = REPO_ROOT / "skills"
_spec = importlib.util.spec_from_file_location(
    "deploy_init_skill_source", REPO_ROOT / "scripts" / "ci" / "deploy_init_skill_source.py"
)
assert _spec is not None
assert _spec.loader is not None
deploy_init_skill_source = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy_init_skill_source)


def _stage_installed(root: Path, names: set[str]) -> Path:
    for name in names:
        skill = root / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n\nprovisioned by setup\n", encoding="utf-8")
    return root


def _gate_passes(demands: tuple[str, ...], workdir: Path) -> tuple[bool, str]:
    installed = deploy_init_skill_source.apm_skill_names() | set(SOURCE_PUBLISHED_SKILLS)
    receipt = workdir / "setup-outcome"
    provisioned = _stage_installed(workdir / "installed", installed)
    with patch("teatree.skill_support.index.install_roots", return_value=[provisioned]):
        ready = _assess_dispatched_skills(
            demands,
            [],
            receipt=receipt,
            search_dirs=[deploy_init_skill_source.PLUGIN_SKILLS, OVERLAY_SKILLS, provisioned],
        )
    return ready, receipt.read_text(encoding="utf-8")


class TestEveryRegisteredOverlayIsDispatchReadyAtShippedDefaults(TestCase):
    def test_the_factory_overlay_is_the_only_one_registered(self) -> None:
        assert set(get_all_overlays()) == {"t3-teatree"}

    def test_setup_s_readiness_gate_passes(self) -> None:
        with TemporaryDirectory() as workdir:
            ready, receipt = _gate_passes(demanded_skill_names(), Path(workdir))

        assert ready, receipt

    def test_the_gate_refuses_a_demand_nothing_provides(self) -> None:
        with TemporaryDirectory() as workdir:
            ready, receipt = _gate_passes((*demanded_skill_names(), "shipped-by-nobody"), Path(workdir))

        assert not ready
        assert "shipped-by-nobody" in receipt.split("missing=", 1)[1]


class TestTheDeclaredSourceSkillsAreExact(TestCase):
    def test_a_misspelt_overlay_skill_fails_the_gate(self) -> None:
        config = get_all_overlays()["t3-teatree"].config
        typo = {**config.stage_skills, "planning": ["prd-agnet"]}
        with patch.object(config, "stage_skills", typo), TemporaryDirectory() as workdir:
            ready, receipt = _gate_passes(demanded_skill_names(), Path(workdir))

        assert not ready
        assert "prd-agnet" in receipt.split("missing=", 1)[1]

    def test_every_declared_source_skill_is_dispatched_and_shipped_nowhere_else(self) -> None:
        dispatched = {d.name.rsplit(":", 1)[-1] for ds in skill_demands_by_overlay().values() for d in ds}
        shipped = {p.parent.name for p in deploy_init_skill_source.PLUGIN_SKILLS.glob("*/SKILL.md")}

        assert set(SOURCE_PUBLISHED_SKILLS) <= dispatched
        assert not set(SOURCE_PUBLISHED_SKILLS) & (shipped | deploy_init_skill_source.apm_skill_names())
