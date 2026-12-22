"""The built-in overlay's eval catalog names only skills the tree ships and prompt files that exist."""

from pathlib import Path

from teatree.eval.agent_prompt import resolve_agent_path
from teatree.eval.discovery import DEFAULT_SKILLS_DIR
from teatree.eval.loader import load_eval_yaml
from teatree.eval.models import EvalSpec
from teatree.seam_default.overlay import DefaultOverlay


def _catalog_dir() -> Path:
    scenarios_dir = DefaultOverlay().get_eval_scenarios_dir()
    assert scenarios_dir is not None, "DefaultOverlay.get_eval_scenarios_dir() names no catalog"
    return scenarios_dir


def _catalog() -> list[EvalSpec]:
    return [spec for path in sorted(_catalog_dir().glob("*.yaml")) for spec in load_eval_yaml(path)]


def unshipped_references(spec: EvalSpec, skills_dir: Path = DEFAULT_SKILLS_DIR) -> list[str]:
    offences = [
        f"{spec.name}: available skill {name!r} is not shipped"
        for name in spec.available_skills
        if not (skills_dir / name / "SKILL.md").is_file()
    ]
    prompt = resolve_agent_path(spec.agent_path, spec.source_path.parent)
    if not prompt.is_file():
        offences.append(f"{spec.name}: prompt file {spec.agent_path} is missing")
    elif prompt.name == "SKILL.md" and not prompt.resolve().is_relative_to(skills_dir.resolve()):
        offences.append(f"{spec.name}: prompt file {spec.agent_path} is not a shipped skill")
    return offences


def _spec(*, agent_path: str, available_skills: tuple[str, ...] = ()) -> EvalSpec:
    return EvalSpec(
        name="synthetic",
        scenario="synthetic",
        agent_path=agent_path,
        prompt="synthetic",
        matchers=(),
        source_path=_catalog_dir() / "synthetic.yaml",
        available_skills=available_skills,
    )


def test_the_catalog_holds_scenarios() -> None:
    assert _catalog(), f"no scenario defined under {_catalog_dir()}"


def test_every_scenario_names_a_shipped_skill_and_an_existing_prompt_file() -> None:
    offences = [offence for spec in _catalog() for offence in unshipped_references(spec)]
    assert not offences, "built-in eval scenarios name what the tree does not ship:\n" + "\n".join(offences)


def test_a_scenario_naming_a_removed_skill_is_flagged() -> None:
    removed = _spec(agent_path="../../skills/removed-skill/SKILL.md", available_skills=("removed-skill",))
    shipped = _spec(agent_path="../../skills/code/SKILL.md", available_skills=("review",))

    assert len(unshipped_references(removed)) == 2
    assert unshipped_references(shipped) == []
