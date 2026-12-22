"""The built-in default ships generic values: no repository, channel, person or customer until an instance sets one."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from teatree.config.registries import REGISTRY_SETTINGS
from teatree.config.repos_row import REPOS_SETTING, parse_row
from teatree.seam_default import overlay_settings, repos
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import pin_row

_SRC = Path(overlay_settings.__file__).resolve().parents[1]


def _assign_targets(node: ast.Assign | ast.AnnAssign) -> list[ast.expr]:
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _worktree() -> SimpleNamespace:
    return SimpleNamespace(repo_path="/nonexistent", branch="none", db_name="", extra={}, ticket=None)


class TestTheDefaultDeclaresNoRepository:
    def test_the_shipped_repos_setting_declares_nothing(self) -> None:
        table = repos.DeclaredRepos(row=parse_row(REGISTRY_SETTINGS[REPOS_SETTING].default))

        assert table.names == ()
        assert table.trackers == ()
        assert table.factory_repo == ""
        assert table.mandatory_e2e_project_paths == ()
        assert table.row.variant_aliases == {}
        assert table.owner_merge_project_paths == ()
        assert table.closed_projects == {}

    def test_get_repos_answers_no_repository(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None)

        assert DefaultOverlay().get_repos() == []

    def test_get_provision_steps_answers_no_step(self) -> None:
        assert DefaultOverlay().get_provision_steps(_worktree()) == []

    def test_the_default_registers_no_django_app_of_its_own(self) -> None:
        assert DefaultOverlay.django_app is None


class TestTheDefaultSettingsAreGeneric:
    def test_identity_is_empty(self) -> None:
        assert overlay_settings.KNOWN_VARIANTS == []
        assert overlay_settings.PR_AUTO_LABELS == []
        assert overlay_settings.PR_AUTO_REVIEWERS == []
        assert overlay_settings.FRONTEND_REPOS == []
        assert overlay_settings.OWNED_REPOS == {}
        assert overlay_settings.PRIVACY_TRUSTED_SLACK_CHANNELS == []
        assert overlay_settings.PARTNER_CHANNELS == []

    def test_the_brand_is_the_project_name(self) -> None:
        assert overlay_settings.BRAND_TITLE == "TeaTree"
        assert overlay_settings.BRAND_LOGO == "dash/mark.png"

    def test_no_skill_is_dispatched_beyond_the_lifecycle_skill(self) -> None:
        assert overlay_settings.STAGE_SKILLS == {}
        assert overlay_settings.SKILL_SOURCE_CLONES == []
        assert overlay_settings.SOURCE_PUBLISHED_SKILLS == []
        assert overlay_settings.REVIEW_SKILL == ""

    def test_no_third_party_service_is_required(self) -> None:
        assert overlay_settings.REQUIRED_THIRD_PARTY_SERVICES == []

    def test_the_label_allowlist_holds_only_the_factory_labels(self) -> None:
        assert overlay_settings.FORGE_WRITE_LABEL_ALLOWLIST == [
            "needs-triage",
            "needs-info",
            "nit",
            "enforcement-gap",
            "factory::*",
            "factory-smoke",
        ]

    def test_the_review_nag_names_no_group_as_shipped(self) -> None:
        assert overlay_settings.REVIEW_NAG_GROUP_HANDLE == ""
        assert overlay_settings.REVIEW_NAG_FALLBACK_MENTION == ""

    def test_the_nag_fallback_mention_has_one_home(self) -> None:
        home = Path(overlay_settings.__file__).resolve()
        definers = [
            path.relative_to(_SRC).as_posix()
            for path in _SRC.rglob("*.py")
            if path.resolve() != home
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Assign | ast.AnnAssign)
            and any("FALLBACK_MENTION" in ast.unparse(target) for target in _assign_targets(node))
        ]
        assert definers == []

    def test_the_scanners_and_the_smoke_name_the_default_overlay(self) -> None:
        assert overlay_settings.SCANNED_OVERLAYS == ["t3-teatree"]
        assert overlay_settings.DOGFOOD_SMOKE_TARGET == "t3-teatree"


class TestRevertedHooksAnswerTheCoreDefault:
    def test_metadata_hooks(self) -> None:
        overlay = DefaultOverlay()

        assert overlay.get_ci_project_path() == ""
        assert overlay.get_e2e_config() == {}
        assert overlay.get_tool_commands() == []
        assert overlay.config.get_review_broadcast_channels() == []

    def test_provisioning_clones_from_no_remote(self) -> None:
        assert DefaultOverlay().repo_clone_url("any-repo") == ""

    def test_no_deterministic_phase_result_is_offered(self) -> None:
        assert DefaultOverlay().deterministic_phase_result(MagicMock()) is None


class TestThePlannerGetsItsHeadlessInterviewBrief:
    def test_a_planning_run_is_told_how_to_ask_its_open_decisions(self) -> None:
        lines = DefaultOverlay().phase_brief_lines(SimpleNamespace(ticket_id=42), "planning")

        assert lines[0].startswith("HEADLESS GRILLING")
        assert any("--dedupe-marker planning:42:<stable-decision-name>" in line for line in lines)

    def test_any_other_phase_gets_no_planning_lines(self) -> None:
        assert DefaultOverlay().phase_brief_lines(SimpleNamespace(ticket_id=42), "coding") == ()
