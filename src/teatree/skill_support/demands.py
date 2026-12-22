from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import starmap
from typing import Protocol


class OverlaySkillConfig(Protocol):
    stage_skills: Mapping[str, list[str]]
    companion_skills: list[str]
    pr_review_companion: str


class RuntimeSkillSettings(Protocol):
    review_skill: str
    review_skill_alternates: list[str]


ARCHITECTURAL_REVIEW_SKILL = "architectural-review"
SCANNING_NEWS_SKILL = "scanning-news"
BACKLOG_SWEEP_SKILL = "sweeping-tickets"
DOGFOOD_SMOKE_SKILL = "dogfooding"
DOCS_REFRESH_SKILL = "writing-docs"

LOOP_SKILLS: dict[str, str] = {
    "architectural_review_skill": ARCHITECTURAL_REVIEW_SKILL,
    "scanning_news_skill": SCANNING_NEWS_SKILL,
    "backlog_sweep_skill": BACKLOG_SWEEP_SKILL,
    "dogfood_smoke_skill": DOGFOOD_SMOKE_SKILL,
    "docs_refresh_skill": DOCS_REFRESH_SKILL,
}


@dataclass(frozen=True, slots=True)
class SkillDemand:
    source: str
    name: str


def _field_demands(source: str, values: Iterable[str]) -> list[SkillDemand]:
    return [SkillDemand(source, value) for value in values if value.strip()]


def enumerate_skill_demands(
    config: OverlaySkillConfig,
    settings: RuntimeSkillSettings,
) -> tuple[SkillDemand, ...]:
    demands = [
        SkillDemand(f"stage_skills[{phase}]", skill)
        for phase, skills in getattr(config, "stage_skills", {}).items()
        for skill in skills
        if skill.strip()
    ]
    demands.extend(_field_demands("companion_skills", getattr(config, "companion_skills", [])))
    if companion := getattr(config, "pr_review_companion", "").strip():
        demands.append(SkillDemand("pr_review_companion", companion))
    if review_skill := getattr(settings, "review_skill", "").strip():
        demands.append(SkillDemand("review_skill", review_skill))
        demands.extend(_field_demands("review_skill_alternates", getattr(settings, "review_skill_alternates", [])))
    demands.extend(starmap(SkillDemand, LOOP_SKILLS.items()))
    return tuple(demands)


def skill_demand_names(demands: Iterable[SkillDemand]) -> tuple[str, ...]:
    return tuple(sorted({demand.name.rsplit(":", 1)[-1].strip() for demand in demands if demand.name.strip()}))
