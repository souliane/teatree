# test-path: cross-cutting — harness policy composes config, inventory, and removal authorization.
from dataclasses import dataclass
from pathlib import Path

import pytest

from teatree.harness_skills import (
    HarnessSkillRequiredError,
    HarnessSkillTarget,
    SkillsHarness,
    authorize_harness_skill_removal,
)
from teatree.skill_support.inventory import (
    SkillDeclaration,
    SkillIdentity,
    SkillInventory,
    SkillInventoryDiagnostic,
    SkillInventoryDiagnosticCode,
)


@dataclass(frozen=True)
class NamedDependency:
    name: str


def _inventory(
    *,
    diagnostics: tuple[SkillInventoryDiagnostic, ...] = (),
    declarations: tuple[SkillDeclaration, ...] = (),
) -> SkillInventory:
    return SkillInventory(
        declarations=declarations,
        missing_references=diagnostics,
        cycles=(),
        agent_closures=(),
        phase_closures=(),
    )


def test_removal_refusals_combine_inventory_apm_and_runtime_demands() -> None:
    diagnostics = (
        SkillInventoryDiagnostic(
            code=SkillInventoryDiagnosticCode.MISSING_DEPENDENCY,
            subject="t3:code",
            reference="vendor:External",
        ),
        SkillInventoryDiagnostic(
            code=SkillInventoryDiagnosticCode.MISSING_AGENT_SKILL,
            subject="coder",
            reference="Review-Helper",
        ),
        SkillInventoryDiagnostic(
            code=SkillInventoryDiagnosticCode.MISSING_AGENT_COMPANION,
            subject="coder",
            reference="vendor:review-helper",
        ),
        SkillInventoryDiagnostic(
            code=SkillInventoryDiagnosticCode.DUPLICATE_CANONICAL_IDENTITY,
            subject="t3:duplicate",
            reference="ignored",
        ),
    )

    expected_sources = {
        "apm-one": ("apm.yml",),
        "external": ("apm.yml", "missing_dependency"),
        "review-helper": ("missing_agent_companion", "missing_agent_skill", "runtime"),
        "runtime-one": ("runtime",),
    }
    for skill, required_by in expected_sources.items():
        with pytest.raises(HarnessSkillRequiredError) as error:
            authorize_harness_skill_removal(
                SkillsHarness.CLAUDE_CODE,
                skill,
                inventory=_inventory(diagnostics=diagnostics),
                apm_dependencies=(NamedDependency("apm-one"), NamedDependency("External")),
                runtime_demands=("runtime-one", "vendor:review-helper"),
            )
        assert error.value.target == HarnessSkillTarget(SkillsHarness.CLAUDE_CODE, skill)
        assert error.value.required_by == required_by


def test_required_skill_is_refused_before_removal() -> None:
    with pytest.raises(HarnessSkillRequiredError) as error:
        authorize_harness_skill_removal(
            SkillsHarness.CLAUDE_CODE,
            "review",
            inventory=_inventory(),
            apm_dependencies=(NamedDependency("review"),),
            runtime_demands=(),
        )

    assert error.value.target == HarnessSkillTarget(SkillsHarness.CLAUDE_CODE, "review")
    assert error.value.required_by == ("apm.yml",)


def test_same_name_teatree_skill_is_a_removable_harness_duplicate() -> None:
    declaration = SkillDeclaration(
        identity=SkillIdentity(namespace="t3", manifest_name="review"),
        source_path=Path("/teatree/skills/review/SKILL.md"),
        declared_requires=(),
        direct_requires=(),
        transitive_requires=(),
    )

    target = authorize_harness_skill_removal(
        SkillsHarness.CLAUDE_CODE,
        "Review",
        inventory=_inventory(declarations=(declaration,)),
        apm_dependencies=(),
        runtime_demands=(),
    )

    assert target == HarnessSkillTarget(SkillsHarness.CLAUDE_CODE, "review")
