from pathlib import Path

from teatree.provisioning.declared import skills_declared_in_apm_manifest
from teatree.skill_support.deps import resolve_requires
from teatree.skill_support.index import build_skill_index, harness_skills_dirs, resolve_skill_md, skill_tool_load_name
from teatree.skill_support.inventory import SkillInventory
from teatree.skill_support.schema import validate_skill_md

SKILLS = Path(__file__).resolve().parents[2] / "skills"
METHODOLOGY = {
    "verification-before-completion",
    "writing-plans",
    "test-driven-development",
    "systematic-debugging",
    "receiving-code-review",
    "finishing-a-development-branch",
    "requesting-code-review",
}


def test_owned_methodology_resolves_without_installed_skills() -> None:
    assert harness_skills_dirs()[0].resolve() == SKILLS.resolve()
    inventory = SkillInventory.load(
        namespace="t3", skills_dir=SKILLS, agents_dir=SKILLS.parent / "agents", phase_agents={}
    )
    index = build_skill_index([SKILLS])
    local = {str(entry["skill"]) for entry in index}
    declared = {dependency.name for dependency in skills_declared_in_apm_manifest(SKILLS.parent / "apm.yml")}

    assert local >= METHODOLOGY
    assert {declaration.identity.manifest_name for declaration in inventory.declarations} == local
    for entry in index:
        for dependency in resolve_requires([str(entry["skill"])], index):
            assert dependency in local | declared
    for name in ("ticket", "code", "debug", "review", "ship", "answerer", "review-request", "e2e-review"):
        assert local >= set(resolve_requires([name], index))
    for name in METHODOLOGY:
        path = SKILLS / name / "SKILL.md"
        assert resolve_skill_md(name, [SKILLS]) == path
        assert skill_tool_load_name(name) == f"t3:{name}"
        errors, warnings = validate_skill_md(path, known_skills=local)
        assert (errors, warnings) == ([], [])


def test_ticket_loads_planning_before_intake() -> None:
    resolved = resolve_requires(["ticket"], build_skill_index([SKILLS]))

    assert "writing-plans" in resolved
    assert resolved.index("writing-plans") < resolved.index("ticket")


def test_the_grilling_skill_is_pinned() -> None:
    dependencies = skills_declared_in_apm_manifest(SKILLS.parent / "apm.yml")

    assert next(dependency.source for dependency in dependencies if dependency.name == "grilling") == (
        "mattpocock/skills/skills/productivity/grilling#d1478fcb140db0b93c0c8df17bcfd311844749d0"
    )
