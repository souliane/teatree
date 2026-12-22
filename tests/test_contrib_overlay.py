"""Tests for the bundled t3-teatree overlay."""

import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

import teatree.core.overlay_loader as overlay_loader_mod
import tests._core_test_overlay as overlay_mod
from teatree.config.discovery import overlay_entry_points
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.eval.discovery import FIXTURES_DIR, discover_core_specs
from teatree.skill_support.loading import SkillLoadingPolicy
from tests._control_store import ControlStore
from tests._core_test_overlay import TeatreeOverlay, _repo_root

OverlayRegistry = dict[str, dict[str, object]]


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch, control_store: ControlStore) -> Callable[[OverlayRegistry], None]:
    """Seed the DB-home ``overlays`` registry the discovery path reads, hermetic per test.

    ``discover_overlays`` / ``OverlayConfig.apply_toml_overrides`` read the
    ``overlays`` row from ``load_config().raw`` via the Django-free ``cold_reader``,
    resolved from the control database URL. Stage ``T3_WORKSPACE_DIR`` at the
    ``tmp_path / "workspace"`` root every test builds under.
    """
    monkeypatch.setenv("T3_WORKSPACE_DIR", str(tmp_path / "workspace"))

    def _seed(overlays: OverlayRegistry) -> None:
        control_store.set_setting("overlays", overlays)

    return _seed


class TestTeatreeOverlayIsValid:
    def test_subclasses_overlay_base(self) -> None:
        assert issubclass(TeatreeOverlay, OverlayBase)

    def test_loadable_via_overlay_loader(self) -> None:
        with patch.object(
            overlay_loader_mod,
            "_discover_overlays",
            return_value={"t3-teatree": TeatreeOverlay()},
        ):
            overlay = get_overlay()
            assert isinstance(overlay, TeatreeOverlay)


class TestCompanionSkills:
    def test_slack_formatting_is_declared_as_companion(self) -> None:
        overlay = TeatreeOverlay()
        assert "slack-formatting" in overlay.config.companion_skills

    def test_companion_resolves_to_a_real_skill(self) -> None:
        # The declared companion must name a skill that exists on disk, or the
        # skill-loading policy silently drops it.
        skill_md = _repo_root() / "skills" / "slack-formatting" / "SKILL.md"
        assert skill_md.is_file()

    def test_active_overlay_companion_skills_surfaces_it(self) -> None:
        from teatree.agents.skill_bundle import active_overlay_companion_skills

        with patch.object(
            overlay_loader_mod,
            "_discover_overlays",
            return_value={"t3-teatree": TeatreeOverlay()},
        ):
            assert "slack-formatting" in active_overlay_companion_skills()


class TestIdentityAliases:
    def test_toml_override_adds_private_handles(self) -> None:
        config = OverlayConfig()
        mock_config = MagicMock()
        mock_config.raw = {
            "overlays": {"t3-teatree": {"identity_aliases": [["souliane", "alt-login", "alt.handle"]]}},
        }
        with patch("teatree.config.load_config", return_value=mock_config):
            config.apply_toml_overrides("t3-teatree")
        assert config.identity_aliases == [["souliane", "alt-login", "alt.handle"]]


class TestGetRepos:
    def test_returns_teatree(self) -> None:
        overlay = TeatreeOverlay()
        assert overlay.get_repos() == ["teatree"]


class TestClassifyCustomerDisplayImpact:
    def test_dogfood_overlay_has_no_customer_surface(self) -> None:
        # Teatree is a developer harness — no change is customer-display-impacting,
        # so the mandatory-E2E gate is inert for this overlay.
        overlay = TeatreeOverlay()
        assert overlay.classify_customer_display_impact(["src/teatree/core/views/x.py"]) is False
        assert overlay.classify_customer_display_impact(["anything.py"]) is False


class TestGetWorkspaceRepos:
    def test_falls_back_to_get_repos_when_discovery_empty(
        self,
        tmp_path: Path,
        monkeypatch,
        isolated_config: Callable[[OverlayRegistry], None],
    ) -> None:
        """Discovery empty → final fallback is ``get_repos()``."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        isolated_config({})
        monkeypatch.setattr(overlay_mod, "_repo_root", lambda: tmp_path / "elsewhere")

        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = []
        assert overlay.get_workspace_repos() == ["teatree"]

    def test_returns_configured_workspace_repos(self) -> None:
        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = ["souliane/teatree"]
        assert overlay.get_workspace_repos() == ["souliane/teatree"]

    def test_skips_overlays_outside_workspace_dir(
        self, tmp_path: Path, monkeypatch, isolated_config: Callable[[OverlayRegistry], None]
    ) -> None:
        """Overlays whose path sits outside ``workspace_dir`` are silently skipped."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside = tmp_path / "elsewhere" / "rogue"
        outside.mkdir(parents=True)

        isolated_config({"rogue": {"path": str(outside), "class": "rogue:Overlay"}})

        monkeypatch.setattr(overlay_mod, "_repo_root", lambda: outside)

        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = []
        assert overlay.get_workspace_repos() == ["teatree"]


class TestGetFollowupRepos:
    def test_names_no_repo_when_no_slug_workspace_repos(
        self,
        tmp_path: Path,
        monkeypatch,
        isolated_config: Callable[[OverlayRegistry], None],
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        isolated_config({})
        monkeypatch.setattr(overlay_mod, "_repo_root", lambda: tmp_path / "elsewhere")

        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = []
        assert overlay.get_followup_repos() == []

    def test_governs_every_configured_workspace_repo(self) -> None:
        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = [
            "souliane/teatree",
            "acme/sibling-overlay",
            "acme/sibling-overlay-e2e",
        ]
        assert overlay.get_followup_repos() == [
            "souliane/teatree",
            "acme/sibling-overlay",
            "acme/sibling-overlay-e2e",
        ]

    def test_keeps_a_nested_group_project_path(self) -> None:
        """A nested GitLab path is a repo the sweep must reach, not a malformed slug.

        Requiring exactly two segments dropped every declared GitLab project, so the
        list fell back to the public default and the fork's own MRs were never swept.
        """
        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = ["souliane/teatree", "acme-eng/platform/widget-api"]
        assert overlay.get_followup_repos() == ["souliane/teatree", "acme-eng/platform/widget-api"]

    def test_excludes_a_bare_directory_name(self) -> None:
        overlay = TeatreeOverlay()
        overlay.config.workspace_repos = ["teatree", "souliane/teatree"]
        assert overlay.get_followup_repos() == ["souliane/teatree"]


class TestGetSkillMetadata:
    def test_returns_skill_path_and_patterns(self) -> None:
        overlay = TeatreeOverlay()
        metadata = overlay.get_skill_metadata()

        assert "skill_path" in metadata
        assert "remote_patterns" in metadata
        assert metadata["remote_patterns"] == ["souliane/teatree"]

    def test_skill_root_points_to_existing_directory(self) -> None:
        overlay = TeatreeOverlay()
        metadata = overlay.get_skill_metadata()
        skill_root = Path(str(metadata["skill_root"]))
        assert skill_root.is_dir()

    def test_primary_skill_names_the_internals_body(self) -> None:
        metadata = TeatreeOverlay().get_skill_metadata()
        skill_name = str(metadata["skill_path"])
        skill_path = Path(str(metadata["skill_root"])) / skill_name / "SKILL.md"

        assert skill_name == "internals"
        assert skill_path.name == "SKILL.md"
        assert skill_path.parent.name == "internals"
        assert skill_path.is_file()

    def test_architectural_review_selects_internals_once(self) -> None:
        metadata = TeatreeOverlay().get_skill_metadata()
        repo_root = Path(str(metadata["skill_root"])).parent

        selected = SkillLoadingPolicy().select_for_runtime_phase(
            cwd=repo_root,
            phase="architectural_review",
            overlay_skill_metadata=metadata,
            skill_index=[{"skill": "internals", "requires": []}, {"skill": "architectural-review", "requires": []}],
            stage_skills=["architectural-review"],
            agent_declared_skills=[],
        )

        assert sum(skill == "internals" or skill.endswith("/internals/SKILL.md") for skill in selected.skills) == 1


class TestEvalScenarios:
    def test_the_self_development_scenario_is_in_the_core_catalog(self) -> None:
        assert "teatree_skill_edit_in_git_repo" in {spec.name for spec in discover_core_specs()}
        assert (FIXTURES_DIR / "teatree_skill_edit_in_git_repo_pass.stream.jsonl").is_file()
        assert (FIXTURES_DIR / "teatree_skill_edit_in_git_repo_fail.stream.jsonl").is_file()

    def test_the_test_overlay_contributes_no_scenario_of_its_own(self) -> None:
        assert TeatreeOverlay().get_eval_scenarios_dir() is None


class TestGetProvisionSteps(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = Ticket.objects.create(overlay="t3-teatree")
        # Mirror production: ``repo_path`` is the repo identifier (e.g. ``teatree``),
        # NOT a filesystem path. The on-disk path lives in ``extra['worktree_path']``.
        cls.worktree = Worktree.objects.create(
            ticket=cls.ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="main",
            extra={"worktree_path": "/tmp/teatree-941-wt"},
        )

    def test_returns_sync_and_install_overlays_steps(self) -> None:
        overlay = TeatreeOverlay()
        steps = overlay.get_provision_steps(self.worktree)

        assert [step.name for step in steps] == ["sync-dependencies"]

    def test_both_steps_are_subprocess_only_so_they_are_time_boxed(self) -> None:
        """Both steps are pure subprocess shellouts → ``subprocess_only`` so a stall aborts loud.

        The teatree overlay declares NO ``db_import`` strategy, so these are the
        ONLY provision steps it runs. Without the flag the dogfooding path would
        have no ceiling/heartbeat/alert — a network stall on ``uv sync`` would
        hang silently.
        """
        overlay = TeatreeOverlay()
        steps = overlay.get_provision_steps(self.worktree)

        assert all(step.subprocess_only for step in steps)

    def test_sync_step_runs_uv_sync_in_on_disk_worktree(self) -> None:
        """`uv sync` must run in the on-disk worktree path, not in the repo identifier."""
        overlay = TeatreeOverlay()
        steps = overlay.get_provision_steps(self.worktree)

        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run:
            steps[0].callable()
            mock_run.assert_called_once()
            assert mock_run.call_args.args[0] == ["uv", "sync"]
            assert mock_run.call_args.kwargs["cwd"] == str(Path("/tmp/teatree-941-wt"))

    def test_returns_no_steps_when_worktree_not_materialised(self) -> None:
        """Row without ``extra['worktree_path']`` → no steps (cannot ``uv sync`` an unknown path)."""
        ticket = Ticket.objects.create(overlay="t3-teatree")
        bare_worktree = Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="main",
            # No ``extra`` → ``worktree_path`` returns ''.
        )
        overlay = TeatreeOverlay()
        assert overlay.get_provision_steps(bare_worktree) == []


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestGetTestCommand(TestCase):
    def test_returns_pytest_command(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        worktree = Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path="/tmp/teatree", branch="main")
        overlay = TeatreeOverlay()
        assert overlay.test_command(worktree) == ["uv", "run", "pytest"]


class TestTestsPreRunSteps(TestCase):
    """A checkout with no environment is synced by a NAMED step before pytest is spawned.

    ``t3 review checkout`` materialises a bare worktree — no ``uv sync``, no
    ``.venv`` — so the test runner's only environment was whatever the spawn
    implicitly built, and a checkout where that could not happen reported uv's
    bare ``Failed to spawn: pytest``.
    """

    def _worktree(self, path: Path | str) -> Worktree:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        return Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="main",
            extra={"worktree_path": str(path)},
        )

    def test_syncs_dependencies_when_the_checkout_has_no_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = self._worktree(tmp)
            steps = TeatreeOverlay().pre_run_steps(worktree, "tests")

            assert [step.name for step in steps] == ["sync-dependencies"]
            assert all(step.subprocess_only for step in steps)

            with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")) as mock_run:
                steps[0].callable()

            assert mock_run.call_args.args[0] == ["uv", "sync"]
            assert mock_run.call_args.kwargs["cwd"] == str(Path(tmp))

    def test_no_step_when_the_checkout_already_has_a_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            worktree = self._worktree(tmp)

            assert TeatreeOverlay().pre_run_steps(worktree, "tests") == []

    def test_no_step_for_a_service_that_is_not_the_test_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = self._worktree(tmp)

            assert TeatreeOverlay().pre_run_steps(worktree, "backend") == []

    def test_no_step_when_the_worktree_is_not_materialised(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        bare = Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="souliane/teatree",
            branch="main",
        )

        assert TeatreeOverlay().pre_run_steps(bare, "tests") == []


class TestGetLintCommand(TestCase):
    def test_returns_prek_command(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        worktree = Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path="/tmp/teatree", branch="main")
        overlay = TeatreeOverlay()
        assert overlay.lint_command(worktree) == ["prek", "run", "--all-files"]


class TestRepoRoot:
    def test_finds_repo_root(self) -> None:
        root = _repo_root()
        assert (root / "pyproject.toml").is_file()
        assert (root / "skills").is_dir()

    def test_raises_when_no_markers(self, tmp_path, monkeypatch) -> None:
        """When no parent has pyproject.toml + skills/, raises FileNotFoundError."""
        fake = tmp_path / "a" / "b" / "overlay.py"
        fake.parent.mkdir(parents=True)
        fake.touch()
        monkeypatch.setattr(overlay_mod, "__file__", str(fake))
        with pytest.raises(FileNotFoundError, match="Cannot find teatree repo root"):
            overlay_mod._repo_root()


class TestEntryPointDiscovery:
    def test_registered_as_entry_point(self) -> None:
        assert [ep.name for ep in overlay_entry_points()] == ["t3-teatree"]

    def test_entry_point_resolves_to_overlay_class(self) -> None:
        (ep,) = overlay_entry_points()
        assert ep.value == "tests._core_test_overlay:TeatreeOverlay"


class TestNoAppOfItsOwn:
    def test_the_test_overlay_registers_no_django_app(self) -> None:
        assert TeatreeOverlay.django_app is None


class TestE2eConfig:
    def test_the_dash_pack_is_the_project_suite(self) -> None:
        assert TeatreeOverlay().get_e2e_config() == {
            "runner": "project",
            "test_dir": "e2e/dash",
            "settings_module": "e2e.dash.settings",
            "pytest_args": "-n0 -p no:randomly -p no:cacheprovider",
        }


class TestOverlayDefaults(TestCase):
    """Verify optional hooks that the teatree overlay doesn't override return defaults."""

    def test_optional_hooks_return_defaults(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        worktree = Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path="/tmp/teatree", branch="main")
        overlay = TeatreeOverlay()

        assert overlay.env_extra(worktree) == {}
        assert overlay.db_import_strategy(worktree) is None
        assert overlay.post_db_steps(worktree) == []
        assert overlay.symlinks(worktree) == []
        assert overlay.services_config(worktree) == {}
        # The default gate is inherited by the teatree overlay —
        # a conforming title, a conventional-commit description first line, and
        # a What/Why body passes with no errors.
        assert overlay.validate_pr(
            "feat(ship): add the gate (#1540)",
            "feat(ship): add the gate (#1540)\n\n## What\nx\n\n## Why\ny",
        ) == {"errors": [], "warnings": []}
        assert overlay.get_ci_project_path() == ""
        assert overlay.detect_variant() == ""
        assert overlay.get_tool_commands() == []
