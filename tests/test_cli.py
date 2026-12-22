"""Tests for teatree.cli — comprehensive CLI command coverage.

Uses typer.testing.CliRunner to invoke commands and mocks external
dependencies (subprocess, filesystem, network, Django).
"""

import json
import time
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import teatree.agents.skill_bundle as skill_bundle_mod
import teatree.claude_sessions as claude_sessions_mod
import teatree.cli.agent as cli_agent_mod
import teatree.cli.review.request as cli_review_request_mod
import teatree.config as config_mod
import teatree.core.intake.resolve as resolve_mod
import teatree.core.overlay_loader as overlay_loader_mod
import teatree.core.skill_cache as skill_cache_mod
from teatree.cli import _find_project_root, app
from teatree.cli import doctor as cli_doctor_mod
from teatree.cli.agent import _detect_agent_ticket_status
from teatree.skill_support.pin_shadow import SkillShadowsDeclaredPinError
from tests._overlay_answer import answering_overlays, overlay_entry_point
from tests._unreadable_apm_manifest import unreadable_running_manifest
from tests.teatree_core.gates._retired_core_registry import seeded_overlay_registry

runner = CliRunner()


# ── agent command ─────────────────────────────────────────────────────


class TestAgentCommand:
    def test_no_claude(self, tmp_path, monkeypatch):
        """Agent command fails if claude CLI not found."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch("shutil.which", return_value=None),
        ):
            result = runner.invoke(app, ["agent"])
            assert result.exit_code == 1
            assert "claude CLI not found" in result.output

    def test_with_active_overlay(self, tmp_path, monkeypatch):
        """Agent command launches claude with overlay context."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        from teatree.config import OverlayEntry
        from teatree.skill_support.loading import SkillLoadingPolicy, SkillSelectionResult

        mock_overlay = OverlayEntry(name="test-overlay", overlay_class="test.overlay.TestOverlay")
        overlay_obj = MagicMock()
        overlay_obj.get_skill_metadata.return_value = {"skill_path": "skills/test/SKILL.md"}

        with (
            patch.object(config_mod, "discover_active_overlay", return_value=mock_overlay),
            patch.object(overlay_loader_mod, "get_overlay", return_value=overlay_obj),
            patch("shutil.which", return_value="/usr/bin/claude"),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "editable_info", return_value=(False, "")),
            patch.object(cli_agent_mod, "_detect_agent_ticket_status", return_value="work_started"),
            patch.object(
                SkillLoadingPolicy,
                "select_for_agent_launch",
                return_value=SkillSelectionResult(skills=["code"]),
            ),
            patch.object(cli_agent_mod.os, "execvp") as mock_exec,
        ):
            runner.invoke(app, ["agent", "fix bug"])
            mock_exec.assert_called_once()
            cmd = mock_exec.call_args[0][1]
            assert cmd[0] == "/usr/bin/claude"
            assert "--append-system-prompt" in cmd

    def test_no_overlay(self, tmp_path, monkeypatch):
        """Agent command works without active overlay."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        from teatree.skill_support.loading import SkillLoadingPolicy, SkillSelectionResult

        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch("shutil.which", return_value="/usr/bin/claude"),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "editable_info", return_value=(False, "")),
            patch.object(
                SkillLoadingPolicy,
                "select_for_agent_launch",
                return_value=SkillSelectionResult(skills=["code"]),
            ),
            patch.object(cli_agent_mod.os, "execvp") as mock_exec,
        ):
            runner.invoke(app, ["agent"])
            mock_exec.assert_called_once()

    def test_rejects_phase_and_skill_together(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        result = runner.invoke(app, ["agent", "--phase", "coding", "--skill", "code"])

        assert result.exit_code == 1
        assert "--phase and --skill cannot be used together." in result.output

    def test_reports_policy_value_error(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        from teatree.skill_support.loading import SkillLoadingPolicy

        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch.object(
                SkillLoadingPolicy,
                "select_for_agent_launch",
                side_effect=ValueError("Unknown phase: bad-phase"),
            ),
        ):
            result = runner.invoke(app, ["agent", "--phase", "bad-phase"])

        assert result.exit_code == 1
        assert "Unknown phase: bad-phase" in result.output


# ── sessions command ──────────────────────────────────────────────────


class TestSessionsCommand:
    def test_no_results(self, monkeypatch):
        """Sessions command shows message when no sessions found."""
        with patch.object(claude_sessions_mod, "list_sessions", return_value=[]):
            result = runner.invoke(app, ["sessions", "--all"])
            assert result.exit_code == 0
            assert "No sessions found" in result.output

    def test_shows_results(self, monkeypatch):
        """Sessions command renders session list."""
        from teatree.claude_sessions import SessionInfo

        now = time.time()
        sessions = [
            SessionInfo(
                session_id="abc123",
                project="~/workspace/my-project",
                first_prompt="fix the bug",
                timestamp=now * 1000,  # ms format
                mtime=now,
                cwd="/home/user/workspace",
                status="interrupted",
            ),
            SessionInfo(
                session_id="def456",
                project="~/workspace/other",
                first_prompt="add feature",
                timestamp=now - 7200,  # seconds, <86400 ago
                mtime=now - 7200,
                cwd="",
                status="finished",
            ),
            SessionInfo(
                session_id="ghi789",
                project="~/workspace/old",
                first_prompt="x" * 100,
                timestamp=now - 100000,  # >1 day
                mtime=now - 100000,
                cwd="",
                status="finished",
            ),
            SessionInfo(
                session_id="jkl012",
                project="~/workspace/zero",
                first_prompt="",
                timestamp=0,
                mtime=now,
                cwd="",
                status="active",
            ),
            SessionInfo(
                session_id="str123",
                project="~/workspace/strtime",
                first_prompt="string ts",
                timestamp="invalid_ts",
                mtime=now,
                cwd="/some/path",
                status="interrupted",
            ),
        ]
        with patch.object(claude_sessions_mod, "list_sessions", return_value=sessions):
            result = runner.invoke(app, ["sessions", "--all"])
            assert result.exit_code == 0
            assert "fix the bug" in result.output
            assert "abc123" in result.output
            # finished sessions should show "done"
            assert "done" in result.output


# ── info command ──────────────────────────────────────────────────────


class TestInfoCommand:
    def test_info_command(self):
        """Info command shows installation details."""
        with (
            patch("shutil.which", return_value="/usr/local/bin/t3"),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "editable_info", return_value=(True, "file:///home/src")),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "print_package_info"),
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch.object(config_mod, "discover_overlays", return_value=[]),
        ):
            result = runner.invoke(app, ["info"])
            assert result.exit_code == 0

    def test_info_lists_overlays(self):
        """Info command includes installed overlays, replacing the removed top-level `overlays` command."""
        from teatree.config import OverlayEntry

        entries = [
            OverlayEntry(name="acme", overlay_class="acme.overlay.AcmeOverlay"),
            OverlayEntry(name="demo", overlay_class="demo.overlay.DemoOverlay"),
        ]
        active = OverlayEntry(name="acme", overlay_class="acme.overlay.AcmeOverlay")
        with (
            patch("shutil.which", return_value="/usr/local/bin/t3"),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "editable_info", return_value=(True, "file:///home/src")),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "print_package_info"),
            patch.object(config_mod, "discover_active_overlay", return_value=active),
            patch.object(config_mod, "discover_overlays", return_value=entries),
        ):
            result = runner.invoke(app, ["info"])
            assert result.exit_code == 0
            assert "acme" in result.output
            assert "demo" in result.output

    def test_info_artifacts_subcommand_is_registered(self):
        """``t3 info artifacts`` is reachable as a subcommand."""
        result = runner.invoke(app, ["info", "artifacts", "--help"])
        assert result.exit_code == 0
        assert "ticket" in result.output.lower()

    def test_info_artifacts_rejects_unknown_format(self):
        """The CLI wrapper rejects an unknown ``--format`` with exit 2."""
        result = runner.invoke(app, ["info", "artifacts", "1", "--format", "yaml"])
        assert result.exit_code == 2


# ── config subcommands ────────────────────────────────────────────────


class TestConfigCommands:
    def test_write_skill_cache_writes_json(self, tmp_path, monkeypatch):
        """write-skill-cache delegates to the canonical write_skill_metadata_cache helper."""
        import teatree.core.skill_cache as startup_mod
        from teatree.config import OverlayEntry

        active = OverlayEntry(name="test", overlay_class="test.overlay.TestOverlay")
        mock_overlay = MagicMock()
        mock_overlay.get_skill_metadata.return_value = {"skill_path": "skills/test/SKILL.md"}

        monkeypatch.setattr(startup_mod, "DATA_DIR", tmp_path)
        monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
        with (
            patch.object(config_mod, "discover_active_overlay", return_value=active),
            patch("django.setup"),
            patch.object(startup_mod, "get_overlay", return_value=mock_overlay),
            patch.object(startup_mod, "build_skill_index", return_value=[]),
            patch.object(startup_mod, "resolve_all", return_value={}),
            patch.object(startup_mod, "skill_mtimes", return_value={}),
        ):
            result = runner.invoke(app, ["config", "write-skill-cache"])
            assert result.exit_code == 0
            assert "Wrote skill metadata" in result.output
            cache = tmp_path / "skill-metadata.json"
            assert cache.is_file()
            data = json.loads(cache.read_text())
            assert data["skill_path"] == "skills/test/SKILL.md"
            assert data["skill_index"] == []
            assert "teatree_version" in data

    def test_write_skill_cache_exits_nonzero_naming_a_shadowed_pin(self, tmp_path, monkeypatch):
        shadow = tmp_path / "ac-django" / "SKILL.md"
        monkeypatch.setattr(skill_cache_mod, "DATA_DIR", tmp_path)
        monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch("django.setup"),
            patch.object(skill_cache_mod, "get_overlay", return_value=MagicMock()),
            patch.object(
                skill_cache_mod,
                "build_skill_index",
                side_effect=SkillShadowsDeclaredPinError("ac-django", "souliane/skills/ac-django#abc", shadow),
            ),
        ):
            result = runner.invoke(app, ["config", "write-skill-cache"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "souliane/skills/ac-django#abc" in result.output
        assert str(shadow) in result.output
        assert not (tmp_path / "skill-metadata.json").exists()

    def test_write_skill_cache_exits_nonzero_printing_an_unreadable_manifest_refusal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(skill_cache_mod, "DATA_DIR", tmp_path)
        monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch("django.setup"),
            patch.object(skill_cache_mod, "get_overlay", return_value=MagicMock()),
            unreadable_running_manifest(tmp_path) as manifest,
        ):
            result = runner.invoke(app, ["config", "write-skill-cache"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert str(manifest) in result.output
        assert not (tmp_path / "skill-metadata.json").exists()

    def test_write_skill_cache_no_active_overlay(self, tmp_path, monkeypatch):
        """write-skill-cache works when DJANGO_SETTINGS_MODULE is already set."""
        import teatree.core.skill_cache as startup_mod

        mock_overlay = MagicMock()
        mock_overlay.get_skill_metadata.return_value = {}

        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "tests.django_settings")
        monkeypatch.setattr(startup_mod, "DATA_DIR", tmp_path)
        with (
            patch.object(config_mod, "discover_active_overlay", return_value=None),
            patch("django.setup"),
            patch.object(startup_mod, "get_overlay", return_value=mock_overlay),
            patch.object(startup_mod, "build_skill_index", return_value=[]),
            patch.object(startup_mod, "resolve_all", return_value={}),
            patch.object(startup_mod, "skill_mtimes", return_value={}),
        ):
            result = runner.invoke(app, ["config", "write-skill-cache"])
            assert result.exit_code == 0

    def test_autoload_shows_context_match_files(self, tmp_path):
        """Config autoload lists context-match.yml rules from skill dirs."""
        skills_dir = tmp_path / "skills"
        skill = skills_dir / "code" / "hook-config"
        skill.mkdir(parents=True)
        (skill / "context-match.yml").write_text("keywords:\n  - code\n")

        # A skill without context-match.yml should be skipped
        (skills_dir / "t3-test").mkdir()

        with patch.object(skill_bundle_mod, "DEFAULT_SKILLS_DIR", skills_dir):
            result = runner.invoke(app, ["config", "autoload"])
            assert result.exit_code == 0
            assert "code" in result.output
            assert "keywords" in result.output

    def test_autoload_no_skills_dir(self, tmp_path):
        """Config autoload fails when skills dir doesn't exist."""
        with patch.object(skill_bundle_mod, "DEFAULT_SKILLS_DIR", tmp_path / "nonexistent"):
            result = runner.invoke(app, ["config", "autoload"])
            assert result.exit_code == 1
            assert "Skills directory not found" in result.output

    def test_autoload_no_context_match_files(self, tmp_path):
        """Config autoload shows message when no context-match.yml found."""
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        (skills_dir / "code").mkdir()
        # No hook-config/context-match.yml

        with patch.object(skill_bundle_mod, "DEFAULT_SKILLS_DIR", skills_dir):
            result = runner.invoke(app, ["config", "autoload"])
            assert result.exit_code == 0
            assert "No context-match.yml files found" in result.output

    def test_cache_shows_content(self, tmp_path, monkeypatch):
        """Config cache displays skill-metadata.json content."""
        monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)
        cache_path = tmp_path / "skill-metadata.json"
        cache_path.write_text('{"skill_path": "skills/test/SKILL.md"}\n')

        result = runner.invoke(app, ["config", "cache"])
        assert result.exit_code == 0
        assert "skill_path" in result.output

    def test_cache_no_file(self, tmp_path, monkeypatch):
        """Config cache fails when no cache file exists."""
        monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)

        result = runner.invoke(app, ["config", "cache"])
        assert result.exit_code == 1
        assert "No cache found" in result.output

    def test_deps_shows_chain(self, tmp_path, monkeypatch):
        """Config deps shows resolved dependency chain from cache."""
        monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)
        cache = tmp_path / "skill-metadata.json"
        cache.write_text(
            json.dumps(
                {
                    "skill_index": [
                        {"skill": "rules", "requires": []},
                        {"skill": "workspace", "requires": ["rules"]},
                        {"skill": "code", "requires": ["workspace"]},
                    ],
                    "resolved_requires": {
                        "rules": ["rules"],
                        "workspace": ["rules", "workspace"],
                        "code": ["rules", "workspace", "code"],
                    },
                },
            ),
        )
        result = runner.invoke(app, ["config", "deps", "code"])
        assert result.exit_code == 0
        assert "rules → workspace → code" in result.output

    def test_deps_no_cache(self, tmp_path, monkeypatch):
        """Config deps fails when no cache exists."""
        monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)
        result = runner.invoke(app, ["config", "deps", "test"])
        assert result.exit_code == 1
        assert "No cache found" in result.output

    def test_deps_computes_when_not_precomputed(self, tmp_path, monkeypatch):
        """Config deps computes deps on the fly if resolved_requires is missing."""
        monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path)
        cache = tmp_path / "skill-metadata.json"
        cache.write_text(
            json.dumps(
                {
                    "skill_index": [
                        {"skill": "rules", "requires": []},
                        {"skill": "workspace", "requires": ["rules"]},
                    ],
                },
            ),
        )
        result = runner.invoke(app, ["config", "deps", "workspace"])
        assert result.exit_code == 0
        assert "rules → workspace" in result.output


# ── Review-request discover ──────────────────────────────────────────


class TestReviewRequestDiscover:
    def test_review_request_discover(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        from teatree.config import OverlayEntry

        active = OverlayEntry(name="t3-test", overlay_class="test.Overlay", project_path=tmp_path)
        with (
            patch.object(config_mod, "_active_overlay_entry", return_value=active),
            patch.object(cli_review_request_mod, "managepy_core") as mock_manage,
        ):
            result = runner.invoke(app, ["review-request", "discover"])
            assert result.exit_code == 0
            mock_manage.assert_called_once_with("followup", "discover-mrs", overlay_name="t3-test")

    def test_review_request_check(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        from teatree.config import OverlayEntry

        active = OverlayEntry(name="t3-test", overlay_class="test.Overlay", project_path=tmp_path)
        mr = "https://gitlab.com/org/repo/-/merge_requests/385"
        with (
            patch.object(config_mod, "_active_overlay_entry", return_value=active),
            patch.object(cli_review_request_mod, "managepy_core") as mock_manage,
        ):
            result = runner.invoke(app, ["review-request", "check", "--mr-url", mr])
            assert result.exit_code == 0
            mock_manage.assert_called_once_with(
                "review_request_check",
                "--mr-url",
                mr,
                overlay_name="t3-test",
            )


# ── Internal helpers ─────────────────────────────────────────────────


class TestFindProjectRoot:
    def test_walks_up(self, tmp_path, monkeypatch):
        nested = tmp_path / "a" / "b" / "c"
        nested.mkdir(parents=True)
        (tmp_path / "a" / "pyproject.toml").write_text("[project]\n")
        monkeypatch.chdir(nested)
        result = _find_project_root()
        assert result == tmp_path / "a"

    def test_falls_back_to_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = _find_project_root()
        assert result == tmp_path


# ── _launch_claude editable info branch ───────────────────────────────


class TestLaunchClaude:
    def test_with_editable_teatree(self, tmp_path, monkeypatch):
        """_launch_claude includes editable source path when available."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        with (
            patch("shutil.which", return_value="/usr/bin/claude"),
            patch.object(
                cli_doctor_mod.IntrospectionHelpers,
                "editable_info",
                return_value=(True, "file:///src/teatree"),
            ),
            patch.object(cli_agent_mod.os, "execvp") as mock_exec,
        ):
            from teatree.cli.agent import _launch_claude

            _launch_claude(
                task="test",
                project_root=tmp_path,
                context_lines=["test"],
                skills=["code"],
                ask_user_which_skill=False,
            )
            cmd = mock_exec.call_args[0][1]
            context_arg = cmd[cmd.index("--append-system-prompt") + 1]
            assert "/src/teatree" in context_arg

    def test_asks_user_when_skill_is_unknown(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")

        with (
            patch("shutil.which", return_value="/usr/bin/claude"),
            patch.object(cli_doctor_mod.IntrospectionHelpers, "editable_info", return_value=(False, "")),
            patch.object(cli_agent_mod.os, "execvp") as mock_exec,
        ):
            from teatree.cli.agent import _launch_claude

            _launch_claude(
                task="",
                project_root=tmp_path,
                context_lines=["test"],
                skills=[],
                ask_user_which_skill=True,
            )
            cmd = mock_exec.call_args[0][1]
            context_arg = cmd[cmd.index("--append-system-prompt") + 1]
            assert "ask the user which lifecycle skill to load" in context_arg


# ── _detect_agent_ticket_status ──────────────────────────────────────


class TestDetectAgentTicketStatus:
    def test_returns_empty_without_manage_py(self, tmp_path):
        assert _detect_agent_ticket_status(tmp_path) == ""

    def test_returns_error_on_exception(self, tmp_path):
        (tmp_path / "manage.py").write_text("# stub\n", encoding="utf-8")

        with patch("django.setup", side_effect=Exception("boom")):
            assert _detect_agent_ticket_status(tmp_path) == "(error)"

    def test_returns_ticket_state(self, tmp_path):
        (tmp_path / "manage.py").write_text("# stub\n", encoding="utf-8")
        mock_wt = MagicMock()
        mock_wt.ticket.state = "work_started"

        with (
            patch("django.setup"),
            patch.object(resolve_mod, "resolve_worktree", return_value=mock_wt),
        ):
            assert _detect_agent_ticket_status(tmp_path) == "work_started"


# The seeded registry is cloned from the worker's migrated test database, which must exist first.
@pytest.mark.usefixtures("django_db_setup")
class TestRegisterOverlayCommands:
    """One group per installed overlay, whatever the registry rows hold."""

    def _registered_names(self, mock_add) -> list[str]:
        return [call.kwargs.get("name") or call.args[1] for call in mock_add.call_args_list]

    def test_a_stale_registry_row_neither_adds_nor_breaks_a_group(self) -> None:
        from teatree.cli import register_overlay_commands

        stale = {"t3-teatree": {"class": "tests._core_test_overlay:TeatreeOverlay", "path": "~/old-core"}}
        acme = overlay_entry_point("t3-acme", "acme_pkg.overlay:AcmeOverlay")
        with (
            seeded_overlay_registry(stale),
            answering_overlays(acme),
            patch("teatree.config.discovery._resolve_ep_project_path", return_value=None),
            patch("teatree.cli.OverlayAppBuilder"),
            patch.object(app, "registered_groups", []),
            patch("teatree.cli.app.add_typer") as mock_add,
        ):
            register_overlay_commands()

        assert self._registered_names(mock_add) == ["acme"]

    def test_allowlist_still_registers_entry_point_subapp(self) -> None:
        from teatree.cli import register_overlay_commands
        from teatree.config import OverlayEntry

        beta = OverlayEntry(name="t3-beta", overlay_class="beta_pkg.overlay:BetaOverlay")
        other = OverlayEntry(name="t3-other-fake", overlay_class="")

        with (
            patch("teatree.config.discover_overlays", return_value=[beta, other]),
            patch("teatree.cli.OverlayAppBuilder") as mock_builder,
            patch("teatree.cli.app.add_typer") as mock_add,
        ):
            register_overlay_commands(allowlist={"t3-beta"})

        assert self._registered_names(mock_add) == ["beta"]
        assert mock_builder.call_count == 1
