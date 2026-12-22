import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.loop.scanners.provision_smoke import ProvisionSmokeScanner
from teatree.skill_support.demands import LOOP_SKILLS, SkillDemand, enumerate_skill_demands, skill_demand_names

SHIPPED_SKILLS = Path(__file__).resolve().parents[2] / "skills"


def test_every_dispatching_overlay_and_runtime_field_is_enumerated() -> None:
    config = SimpleNamespace(
        stage_skills={"planning": ["spec-writer"], "testing": ["qa"]},
        companion_skills=["domain-primer"],
        pr_review_companion="code-review",
    )
    settings = SimpleNamespace(
        review_skill="python-review",
        review_skill_alternates=["codex-review"],
    )

    assert enumerate_skill_demands(config, settings) == (
        SkillDemand("stage_skills[planning]", "spec-writer"),
        SkillDemand("stage_skills[testing]", "qa"),
        SkillDemand("companion_skills", "domain-primer"),
        SkillDemand("pr_review_companion", "code-review"),
        SkillDemand("review_skill", "python-review"),
        SkillDemand("review_skill_alternates", "codex-review"),
        SkillDemand("architectural_review_skill", "architectural-review"),
        SkillDemand("scanning_news_skill", "scanning-news"),
        SkillDemand("backlog_sweep_skill", "sweeping-tickets"),
        SkillDemand("dogfood_smoke_skill", "dogfooding"),
        SkillDemand("docs_refresh_skill", "writing-docs"),
    )


def test_review_alternates_do_not_dispatch_without_a_primary_review_skill() -> None:
    config = SimpleNamespace(stage_skills={}, companion_skills=[], pr_review_companion="")
    settings = SimpleNamespace(review_skill="", review_skill_alternates=["codex-review"])

    demands = enumerate_skill_demands(config, settings)

    assert {demand.source for demand in demands} == set(LOOP_SKILLS)


def test_demand_names_are_normalized_deduped_and_sorted() -> None:
    demands = (
        SkillDemand("first", "t3:qa"),
        SkillDemand("second", " qa "),
        SkillDemand("third", "python-review"),
        SkillDemand("empty", " "),
    )

    assert skill_demand_names(demands) == ("python-review", "qa")


@pytest.mark.parametrize(("field", "skill"), LOOP_SKILLS.items())
def test_every_loop_skill_names_a_shipped_skill(field: str, skill: str) -> None:
    # Setup refuses a headless box whose demanded skills are not loadable, so a
    # constant naming no shipped skill blocks every deploy.
    assert (SHIPPED_SKILLS / skill / "SKILL.md").is_file(), f"{field} names no shipped skill: {skill}"


@pytest.mark.parametrize("scanner", [ProvisionSmokeScanner])
def test_loop_scanners_take_their_skill_from_the_wiring_not_a_literal_of_their_own(scanner: type) -> None:
    skill = next(f for f in dataclasses.fields(scanner) if f.name == "skill")

    assert skill.default is dataclasses.MISSING
