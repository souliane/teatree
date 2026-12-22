"""The declared-dependency enumeration reads real configuration surfaces."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.provisioning.declared import (
    TEATREE_REPOSITORY,
    DeclarationMalformedError,
    DeclarationUnreadableError,
    DeclaredDependency,
    apm_entries,
    binaries_declared_in_pyproject,
    declared_dependencies,
    integrations_declared_in_claude_settings,
    skills_declared_in_apm_manifest,
    unpinned_apm_entries,
)
from teatree.skill_support.loading import FRAMEWORK_SKILL_NAMES
from tests._overlay_hooks import stub_overlay

_DEFAULT_SPECS = (
    "vendor/bundle#1f20bef",
    "souliane/skills/ac-python#d0008a3",
    "souliane/skills/ac-django#d0008a3",
    "souliane/teatree",
)

_SHA = "1f20bef3f59b85ad7b52718f822e37c4478a3ff5"
_METHODOLOGY_SKILLS = {
    "finishing-a-development-branch",
    "receiving-code-review",
    "requesting-code-review",
    "systematic-debugging",
    "test-driven-development",
    "verification-before-completion",
    "writing-plans",
}


def _manifest_body(*specs: str) -> str:
    entries = "".join(f"    - {spec}\n" for spec in specs or _DEFAULT_SPECS)
    return f"name: souliane/teatree\ndependencies:\n    apm:\n{entries}"


def _write_manifest(tmp_path: Path, body: str | None = None) -> Path:
    manifest = tmp_path / "apm.yml"
    manifest.write_text(_manifest_body() if body is None else body, encoding="utf-8")
    return manifest


class TestSkillsDeclaredInApmManifest:
    def test_repository_manifest_leaves_owned_methodology_in_the_local_skills_tree(self) -> None:
        manifest = Path(__file__).resolve().parents[2] / "apm.yml"
        declared = skills_declared_in_apm_manifest(manifest)

        assert _METHODOLOGY_SKILLS.isdisjoint(dependency.name for dependency in declared)
        assert not any(dependency.source.startswith("souliane/teatree/skills/") for dependency in declared)

    def test_repository_manifest_declares_every_framework_skill_the_loader_can_mandate(self) -> None:
        manifest = Path(__file__).resolve().parents[2] / "apm.yml"
        declared = {dependency.name for dependency in skills_declared_in_apm_manifest(manifest)}

        assert FRAMEWORK_SKILL_NAMES - declared == set()

    def test_named_skill_dependencies_are_enumerated(self, tmp_path: Path) -> None:
        declared = skills_declared_in_apm_manifest(_write_manifest(tmp_path))

        assert [dep.name for dep in declared] == ["ac-python", "ac-django"]
        assert all(dep.kind == "skill" for dep in declared)
        assert all("apm.yml" in dep.declared_in for dep in declared)

    def test_a_newly_declared_skill_is_enumerated_with_no_code_change(self, tmp_path: Path) -> None:
        manifest = _write_manifest(tmp_path, _manifest_body(*_DEFAULT_SPECS, "souliane/skills/ac-rust#abc1234"))

        assert "ac-rust" in {dep.name for dep in skills_declared_in_apm_manifest(manifest)}

    def test_the_fetch_source_round_trips_repo_ref_and_subpath(self, tmp_path: Path) -> None:
        declared = skills_declared_in_apm_manifest(_write_manifest(tmp_path))

        assert declared[0].source == "souliane/skills/ac-python#d0008a3"

    def test_remediation_is_the_runnable_install_line_for_the_declared_spec(self, tmp_path: Path) -> None:
        declared = skills_declared_in_apm_manifest(_write_manifest(tmp_path))

        assert declared[0].remediation == (
            "run `t3 setup`; it installs `souliane/skills/ac-python#d0008a3` "
            "through the pinned skills CLI for Claude Code"
        )
        assert "apm install" not in declared[0].remediation

    def test_an_absent_manifest_raises_rather_than_reporting_zero_dependencies(self, tmp_path: Path) -> None:
        with pytest.raises(DeclarationUnreadableError):
            skills_declared_in_apm_manifest(tmp_path / "nope.yml")

    def test_unparsable_manifest_raises_rather_than_reporting_zero_dependencies(self, tmp_path: Path) -> None:
        with pytest.raises(DeclarationUnreadableError):
            skills_declared_in_apm_manifest(_write_manifest(tmp_path, "dependencies: [oh: no\n"))

    @pytest.mark.parametrize(
        "body",
        ["dependencies: [oh: no\n", "- just\n- a list\n", "dependencies:\n  pip: []\n"],
        ids=["unparsable", "not-a-mapping", "no-apm-list"],
    )
    def test_a_manifest_that_exists_in_the_wrong_shape_is_malformed(self, tmp_path: Path, body: str) -> None:
        with pytest.raises(DeclarationMalformedError):
            apm_entries(_write_manifest(tmp_path, body))

    def test_an_absent_manifest_is_unreadable_not_malformed(self, tmp_path: Path) -> None:
        with pytest.raises(DeclarationUnreadableError) as excinfo:
            apm_entries(tmp_path / "apm.yml")

        assert not isinstance(excinfo.value, DeclarationMalformedError)


class TestBinariesDeclaredInPyproject:
    def test_required_binaries_are_read_from_the_declared_table(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[tool.teatree.provisioning]\nrequired_binaries = ["direnv", "jq"]\n',
            encoding="utf-8",
        )

        declared = binaries_declared_in_pyproject(pyproject)

        assert [dep.name for dep in declared] == ["direnv", "jq"]
        assert all(dep.kind == "binary" for dep in declared)

    def test_a_missing_table_raises_rather_than_reporting_zero_dependencies(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n", encoding="utf-8")

        with pytest.raises(DeclarationUnreadableError):
            binaries_declared_in_pyproject(pyproject)


class TestIntegrationsDeclaredInClaudeSettings:
    def test_enabled_plugins_are_enumerated_and_disabled_ones_are_not(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text(
            json.dumps({"enabledPlugins": {"t3@souliane": True, "off@vendorless": False}}),
            encoding="utf-8",
        )

        declared = integrations_declared_in_claude_settings(settings)

        assert [dep.name for dep in declared] == ["t3@souliane"]
        assert declared[0].kind == "integration"

    def test_absent_settings_declares_nothing_rather_than_raising(self, tmp_path: Path) -> None:
        assert integrations_declared_in_claude_settings(tmp_path / "settings.json") == []


class TestDeclaredDependencies:
    @pytest.fixture
    def home(self, tmp_path: Path) -> Path:
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"t3@souliane": True}}), encoding="utf-8"
        )
        return home

    def test_every_configuration_surface_contributes_to_one_enumeration(self, tmp_path: Path, home: Path) -> None:
        _write_manifest(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.teatree.provisioning]\nrequired_binaries = ["jq"]\n', encoding="utf-8"
        )

        enumeration = declared_dependencies(project_root=tmp_path, home=home)

        assert {dep.kind for dep in enumeration.dependencies} == {"skill", "binary", "integration"}
        assert enumeration.unreadable == []

    def test_one_unreadable_surface_neither_hides_the_others_nor_passes_as_empty(
        self, tmp_path: Path, home: Path
    ) -> None:
        _write_manifest(tmp_path)

        enumeration = declared_dependencies(project_root=tmp_path, home=home)

        assert "ac-python" in {dep.name for dep in enumeration.dependencies}
        assert any("pyproject.toml" in reason for reason in enumeration.unreadable)

    def test_a_malformed_manifest_is_reported_apart_from_an_unreadable_surface(
        self, tmp_path: Path, home: Path
    ) -> None:
        _write_manifest(tmp_path, "- just\n- a list\n")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.teatree.provisioning]\nrequired_binaries = ["jq"]\n', encoding="utf-8"
        )

        enumeration = declared_dependencies(project_root=tmp_path, home=home)

        assert [reason for reason in enumeration.malformed if str(tmp_path / "apm.yml") in reason]
        assert enumeration.unreadable == []
        assert {dep.kind for dep in enumeration.dependencies} == {"binary", "integration"}


class TestUnpinnedApmEntries:
    def test_every_entry_without_a_full_commit_is_returned_whole_repo_bundles_included(self, tmp_path: Path) -> None:
        manifest = _write_manifest(
            tmp_path,
            _manifest_body(
                f"vendor/methodology#{_SHA}",
                f"owner/repo/skills/upper#{_SHA.upper()}",
                "vendor/methodology",
                "owner/repo/skills/floating#main",
                "owner/repo/skills/short#1f20bef",
                "souliane/teatree/skills/in-repo",
            ),
        )

        assert unpinned_apm_entries(manifest) == [
            "vendor/methodology",
            "owner/repo/skills/floating#main",
            "owner/repo/skills/short#1f20bef",
        ]

    def test_an_unreadable_manifest_raises_instead_of_reporting_nothing_unpinned(self, tmp_path: Path) -> None:
        with pytest.raises(DeclarationUnreadableError):
            unpinned_apm_entries(tmp_path / "nope.yml")

    def test_the_shipped_manifest_pins_every_entry_and_does_not_list_its_own_repository(self) -> None:
        manifest = Path(__file__).resolve().parents[2] / "apm.yml"

        assert unpinned_apm_entries(manifest) == []
        assert TEATREE_REPOSITORY not in apm_entries(manifest)


def test_registered_overlay_binaries_join_the_core_declarations(tmp_path: Path) -> None:
    core = tmp_path / "core"
    overlay = tmp_path / "overlay"
    core.mkdir()
    overlay.mkdir()
    (core / "pyproject.toml").write_text('[tool.teatree.provisioning]\nrequired_binaries = ["jq"]\n')
    (overlay / "pyproject.toml").write_text('[tool.teatree.provisioning]\nrequired_binaries = ["overlay-build"]\n')

    enumeration = declared_dependencies(project_root=core, home=tmp_path / "home", overlay_projects={"demo": overlay})

    binaries = {dep.name: dep for dep in enumeration.dependencies if dep.kind == "binary"}
    assert set(binaries) == {"jq", "overlay-build"}
    assert "demo" in binaries["overlay-build"].declared_in
    assert "pyproject.toml" in binaries["overlay-build"].declared_in


def test_binaries_an_overlay_hook_declares_join_the_core_declarations(tmp_path: Path) -> None:
    core = tmp_path / "core"
    core.mkdir()
    (core / "pyproject.toml").write_text('[tool.teatree.provisioning]\nrequired_binaries = ["jq"]\n')

    def from_the_overlay() -> list[DeclaredDependency]:
        return [DeclaredDependency("binary", "overlay-build", "overlay hook", "install overlay-build")]

    overlays = {
        "hooked": stub_overlay(declared_binaries=from_the_overlay),
        "plain": stub_overlay(),
    }
    with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
        enumeration = declared_dependencies(project_root=core, home=tmp_path / "home")

    assert {dep.name for dep in enumeration.dependencies if dep.kind == "binary"} == {"jq", "overlay-build"}
