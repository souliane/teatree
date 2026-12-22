import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from teatree.dash.skill_control import (
    SkillDashboardSource,
    build_skill_dashboard,
    filter_skill_dashboard,
    load_cached_receipt,
)
from teatree.harness_skills import SkillsHarness
from teatree.provisioning.declared import DeclaredDependency
from teatree.provisioning.skill_provenance import GitProbeState, GitProvenance, SkillInstallationFact, SkillInstallKind
from teatree.provisioning.skills_cli import (
    SKILLS_CLI_VERSION,
    SKILLS_RECEIPT_VERSION,
    HarnessSkillInventory,
    InstalledSkill,
    SkillsInventoryReceipt,
)
from teatree.skill_support.demands import SkillDemand
from teatree.skill_support.inventory import (
    EmbeddedSkillClosure,
    SkillDeclaration,
    SkillIdentity,
    SkillInventory,
    SkillInventoryDiagnostic,
    SkillInventoryDiagnosticCode,
)


def _identity(name: str) -> SkillIdentity:
    return SkillIdentity("t3", name)


def _inventory(tmp_path: Path) -> SkillInventory:
    code = _identity("code")
    test = _identity("test")
    declarations = (
        SkillDeclaration(code, tmp_path / "code" / "SKILL.md", ("test",), (test,), (test,)),
        SkillDeclaration(test, tmp_path / "test" / "SKILL.md", (), (), ()),
    )
    agent = EmbeddedSkillClosure("coder", (code,), (test,), (test, code), ())
    phase = EmbeddedSkillClosure("coding", (code,), (test,), (test, code), ())
    return SkillInventory(declarations, (), (), (agent,), (phase,))


def _installed(name: str, harness: SkillsHarness) -> InstalledSkill:
    return InstalledSkill(
        name=name,
        path=f"/manager/{name}",
        scope="global",
        agents=(harness.value,),
        source="acme/skills",
        source_url="https://example.invalid/acme/skills.git",
        source_type="github",
        installation=SkillInstallationFact(
            front_door_path=f"/home/operator/.claude/skills/{name}",
            kind=SkillInstallKind.COPY,
            link_target=None,
            git=None,
        ),
    )


def _receipt(*skills: tuple[SkillsHarness, InstalledSkill]) -> SkillsInventoryReceipt:
    by_harness = {harness: [] for harness in SkillsHarness}
    for harness, skill in skills:
        by_harness[harness].append(skill)
    return SkillsInventoryReceipt(
        schema_version=SKILLS_RECEIPT_VERSION,
        generated_at=datetime(2026, 9, 22, 8, 0, tzinfo=UTC),
        cli_version=SKILLS_CLI_VERSION,
        inventories=tuple(HarnessSkillInventory(harness, tuple(by_harness[harness])) for harness in SkillsHarness),
    )


def test_projection_keeps_canonical_identities_and_marks_both_collision_rows_red(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    optional_installation = SkillInstallationFact(
        "/home/.claude/skills/optional",
        SkillInstallKind.SYMLINK,
        "/src/optional",
        GitProvenance(
            state=GitProbeState.KNOWN,
            repo_path="/src",
            local_sha="1" * 40,
            branch="feature",
            detached=False,
            default_branch="main",
            default_sha="2" * 40,
            ahead=0,
            behind=2,
            newer_on_default=True,
            diagnostic=None,
        ),
    )
    receipt = _receipt(
        (SkillsHarness.CLAUDE_CODE, _installed("Code", SkillsHarness.CLAUDE_CODE)),
        (SkillsHarness.CLAUDE_CODE, _installed("writing-plans", SkillsHarness.CLAUDE_CODE)),
        (
            SkillsHarness.CLAUDE_CODE,
            replace(
                _installed("optional", SkillsHarness.CLAUDE_CODE),
                installation=optional_installation,
            ),
        ),
    )
    dependencies = (
        DeclaredDependency("skill", "writing-plans", "apm.yml", "install", "vendor/methodology/writing-plans#abc"),
    )

    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, dependencies, (SkillDemand("review_skill", "review"),)),
        receipt=receipt,
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )

    code = next(row for row in dashboard.teatree_skills if row.identity == "t3:code")
    collision = next(row for row in dashboard.harnesses[0].skills if row.name == "Code")
    required = next(row for row in dashboard.harnesses[0].skills if row.name == "writing-plans")
    optional = next(row for row in dashboard.harnesses[0].skills if row.name == "optional")
    assert code.source_path == str(tmp_path / "code" / "SKILL.md")
    assert code.direct_requires == ("t3:test",)
    assert code.transitive_requires == ("t3:test",)
    assert code.direct_agents == ("coder",)
    assert code.companion_agents == ()
    assert code.embedded_agents == ("coder",)
    assert code.embedded_phases == ("coding",)
    assert code.danger
    assert code.collisions == ("Claude Code skill Code from acme/skills has the same name",)
    assert collision.canonical_identity == "acme/skills:Code"
    assert collision.manager_path == "/manager/Code"
    assert collision.danger
    assert collision.collisions == ("t3:code",)
    assert required.required
    assert not optional.required
    assert dashboard.collision_count == 1
    assert [(row.name, row.sources) for row in dashboard.required_external] == [
        ("review", ("runtime:review_skill",)),
        ("writing-plans", ("apm.yml",)),
    ]

    collision_only = filter_skill_dashboard(dashboard, query="", status="collision")
    optional_only = filter_skill_dashboard(dashboard, query="optional", status="")
    required_only = filter_skill_dashboard(dashboard, query="", status="required")
    update_only = filter_skill_dashboard(dashboard, query="", status="update")
    assert [row.identity for row in collision_only.teatree_skills] == ["t3:code"]
    assert [row.name for row in collision_only.harnesses[0].skills] == ["Code"]
    assert optional_only.teatree_skills == ()
    assert [row.name for row in optional_only.harnesses[0].skills] == ["optional"]
    assert optional_only.collision_count == 0
    assert [row.name for row in required_only.harnesses[0].skills] == ["writing-plans"]
    assert [row.name for row in update_only.harnesses[0].skills] == ["optional"]
    assert update_only.teatree_skills == ()


def test_projection_distinguishes_declared_companion_and_transitively_embedded(tmp_path: Path) -> None:
    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(_inventory(tmp_path), (), ()),
        receipt=_receipt(),
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )

    code, test = dashboard.teatree_skills
    assert code.direct_agents == ("coder",)
    assert code.companion_agents == ()
    assert test.direct_agents == ()
    assert test.companion_agents == ("coder",)
    assert test.embedded_agents == ("coder",)
    assert test.embedded_phases == ("coding",)


def test_cached_receipt_missing_or_malformed_is_actionable_and_never_raises(tmp_path: Path) -> None:
    path = tmp_path / "inventory.json"

    missing = load_cached_receipt(path)
    path.write_text(json.dumps({"schemaVersion": 999}))
    malformed = load_cached_receipt(path)

    assert missing.receipt is None
    assert missing.stale
    assert "Look again" in missing.error
    assert malformed.receipt is None
    assert malformed.stale
    assert "invalid" in malformed.error.lower()


def test_projection_marks_old_receipt_stale(tmp_path: Path) -> None:
    receipt = _receipt()
    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(_inventory(tmp_path), (), ()),
        receipt=receipt,
        receipt_error=None,
        now=receipt.generated_at + timedelta(hours=25),
    )

    assert dashboard.receipt.stale
    assert dashboard.receipt.generated_at == receipt.generated_at


def test_projection_without_receipt_includes_unresolved_requirements(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    inventory = SkillInventory(
        inventory.declarations,
        (
            SkillInventoryDiagnostic(
                SkillInventoryDiagnosticCode.MISSING_AGENT_COMPANION,
                "agent:coder",
                "external:review-helper",
            ),
        ),
        inventory.cycles,
        inventory.agent_closures,
        inventory.phase_closures,
    )

    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, (), ()),
        receipt=None,
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )

    assert dashboard.receipt.stale
    assert "Look again" in dashboard.receipt.error
    assert dashboard.harnesses[0].skills == ()
    assert dashboard.required_external[0].name == "review-helper"
    assert dashboard.diagnostics == ("missing_agent_companion: agent:coder -> external:review-helper",)


def test_a_reference_apm_yml_declares_is_a_declared_external_not_a_diagnostic(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    missing = (
        SkillInventoryDiagnostic(
            SkillInventoryDiagnosticCode.MISSING_DEPENDENCY, "t3:code", "verification-before-completion"
        ),
        SkillInventoryDiagnostic(SkillInventoryDiagnosticCode.MISSING_AGENT_SKILL, "agent:coder", "obra:writing-plans"),
        SkillInventoryDiagnostic(SkillInventoryDiagnosticCode.MISSING_DEPENDENCY, "t3:test", "nowhere-declared"),
    )
    inventory = replace(inventory, missing_references=missing)
    dependencies = tuple(
        DeclaredDependency("skill", name, "apm.yml", "install", f"vendor/methodology/{name}#abc")
        for name in ("verification-before-completion", "writing-plans")
    )

    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, dependencies, ()),
        receipt=None,
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )

    assert dashboard.diagnostics == ("missing_dependency: t3:test -> nowhere-declared",)
    assert dashboard.declared_externals == (
        "t3:code -> verification-before-completion",
        "agent:coder -> obra:writing-plans",
    )
    assert inventory.missing_references == missing
    assert {row.name: row.sources for row in dashboard.required_external} == {
        "nowhere-declared": ("missing_dependency",),
        "verification-before-completion": ("apm.yml", "missing_dependency"),
        "writing-plans": ("apm.yml", "missing_agent_skill"),
    }


def test_a_harness_skill_with_no_recorded_source_collides_under_a_readable_label(tmp_path: Path) -> None:
    review = SkillIdentity("t3", "e2e-review")
    inventory = SkillInventory(
        (SkillDeclaration(review, tmp_path / "e2e-review" / "SKILL.md", (), (), ()),), (), (), (), ()
    )
    unsourced = replace(_installed("e2e-review", SkillsHarness.CLAUDE_CODE), source=None, source_url=None)

    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, (), ()),
        receipt=_receipt((SkillsHarness.CLAUDE_CODE, unsourced)),
        receipt_error=None,
        now=datetime(2026, 9, 22, 9, 0, tzinfo=UTC),
    )

    [teatree_row] = dashboard.teatree_skills
    [harness_row] = dashboard.harnesses[0].skills
    assert dashboard.collision_count == 1
    assert teatree_row.collisions == ("Claude Code skill e2e-review (no recorded source) has the same name",)
    assert harness_row.canonical_identity == "unknown-source:e2e-review"
    assert harness_row.collisions == ("t3:e2e-review",)
    assert harness_row.danger
