"""Tests for t3 setup Claude-plugin installation and apm-hook stripping.

Lifted verbatim from the former monolithic ``tests/test_cli_setup.py``.
No behavior change: same assertions, only
relocated under a focused package by concern.
"""

import json
import shutil
from pathlib import Path

import pytest

from teatree.cli.setup.apm import strip_apm_hooks
from teatree.cli.setup.plugin_registrar import PluginRegistrar, write_factory_hooks
from teatree.llm.claude_settings_template import FACTORY_HOOKS_RELATIVE, factory_hook_settings

SHIPPED_TREE = Path(__file__).resolve().parents[2]


class TestEnablePlugin:
    def test_adds_plugin_to_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        settings = claude_dir / "settings.json"
        settings.write_text(json.dumps({"key": "value"}))

        PluginRegistrar(tmp_path).enable()

        data = json.loads(settings.read_text())
        assert data["enabledPlugins"]["t3@souliane"] is True

    def test_noop_when_already_enabled(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        settings = claude_dir / "settings.json"
        settings.write_text(json.dumps({"enabledPlugins": {"t3@souliane": True}}))
        mtime_before = settings.stat().st_mtime

        PluginRegistrar(tmp_path).enable()

        assert settings.stat().st_mtime == mtime_before


class TestRegisterInstalledPlugin:
    def test_registers_plugin_in_json(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        (tmp_path / ".claude" / "plugins").mkdir(parents=True)
        repo = tmp_path / "teatree-clone"
        repo.mkdir()

        PluginRegistrar(repo).register_installed()

        data = json.loads((tmp_path / ".claude" / "plugins" / "installed_plugins.json").read_text())
        entries = data["plugins"]["t3@souliane"]
        assert len(entries) == 1
        assert entries[0]["installPath"] == str(repo.resolve())
        assert entries[0]["version"] == "local"

    def test_noop_when_already_correct(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        plugins_dir = tmp_path / ".claude" / "plugins"
        plugins_dir.mkdir(parents=True)
        repo = tmp_path / "teatree-clone"
        repo.mkdir()

        PluginRegistrar(repo).register_installed()
        mtime = (plugins_dir / "installed_plugins.json").stat().st_mtime

        PluginRegistrar(repo).register_installed()
        assert (plugins_dir / "installed_plugins.json").stat().st_mtime == mtime


class TestInstallClaudePlugin:
    def test_registers_plugin_and_marketplace(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        repo = tmp_path / "teatree-clone"
        repo.mkdir()
        assert PluginRegistrar(repo).install() is True

        data = json.loads((tmp_path / ".claude" / "plugins" / "installed_plugins.json").read_text())
        assert "t3@souliane" in data["plugins"]
        assert data["plugins"]["t3@souliane"][0]["installPath"] == str(repo.resolve())

        settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
        assert settings["enabledPlugins"]["t3@souliane"] is True


class TestStripApmHooks:
    def test_no_file(self, tmp_path: Path) -> None:
        assert strip_apm_hooks(tmp_path / "nonexistent.json") == 0

    def test_no_hooks(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"key": "value"}))
        assert strip_apm_hooks(settings) == 0

    def test_removes_apm_entries(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        data = {
            "hooks": {
                "UserPromptSubmit": [
                    {"type": "command", "command": "my-hook"},
                    {"type": "command", "command": "apm-hook", "_apm_source": "teatree"},
                ],
            },
        }
        settings.write_text(json.dumps(data))
        removed = strip_apm_hooks(settings)
        assert removed == 1
        result = json.loads(settings.read_text())
        assert len(result["hooks"]["UserPromptSubmit"]) == 1
        assert result["hooks"]["UserPromptSubmit"][0]["command"] == "my-hook"

    def test_removes_empty_hook_keys(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        data = {
            "hooks": {
                "UserPromptSubmit": [
                    {"type": "command", "_apm_source": "teatree"},
                ],
            },
        }
        settings.write_text(json.dumps(data))
        removed = strip_apm_hooks(settings)
        assert removed == 1
        result = json.loads(settings.read_text())
        assert "hooks" not in result

    def test_invalid_json(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text("not json")
        assert strip_apm_hooks(settings) == 0

    def test_hooks_not_a_dict(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"hooks": "not-a-dict"}))
        assert strip_apm_hooks(settings) == 0


class TestWriteFactoryHooks:
    @staticmethod
    def tree(tmp_path: Path) -> Path:
        tree = tmp_path / "tree"
        (tree / FACTORY_HOOKS_RELATIVE).parent.mkdir(parents=True)
        shutil.copy(SHIPPED_TREE / FACTORY_HOOKS_RELATIVE, tree / FACTORY_HOOKS_RELATIVE)
        return tree

    def test_it_adds_the_hook_set_once_and_keeps_every_hook_and_key_already_there(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        tree = self.tree(tmp_path)
        own = {"matcher": "Bash", "hooks": [{"type": "command", "command": "$HOME/.claude/hooks/mine.sh"}]}
        stale = {"hooks": [{"type": "command", "command": "/old/tree/hooks/scripts/run-hook.sh /old/x.py"}]}
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"key": "value", "hooks": {"PreToolUse": [own], "Stop": [stale]}}))

        assert write_factory_hooks(tree) is True
        written = settings.read_text()
        assert write_factory_hooks(tree) is True

        data = json.loads(written)
        ours = factory_hook_settings(tree.resolve())["hooks"]
        assert data["key"] == "value"
        assert data["hooks"]["PreToolUse"] == [own, *ours["PreToolUse"]]
        assert data["hooks"]["Stop"] == [stale, *ours["Stop"]]
        assert settings.read_text() == written

    def test_an_earlier_registration_from_the_same_tree_is_replaced_by_one_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        tree = self.tree(tmp_path)
        scripts = f"{tree.resolve()}/hooks/scripts"
        earlier = {"hooks": [{"type": "command", "command": f"{scripts}/run-hook.sh {scripts}/gone.py", "timeout": 9}]}
        guard = {"hooks": [{"type": "command", "command": "/opt/guards/refuse-raw-merge.sh"}]}
        bare = {"matcher": "Bash"}
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": [earlier, guard, bare], "Notification": [earlier]}}))

        assert write_factory_hooks(tree) is True

        ours = factory_hook_settings(tree.resolve())["hooks"]
        assert json.loads(settings.read_text())["hooks"] == {**ours, "Stop": [guard, bare, *ours["Stop"]]}

    def test_an_entry_mixing_a_guard_with_a_command_of_the_tree_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        tree = self.tree(tmp_path)
        scripts = f"{tree.resolve()}/hooks/scripts"
        mixed = {
            "hooks": [
                {"type": "command", "command": f"{scripts}/run-hook.sh {scripts}/hook_router.py --event Stop"},
                {"type": "command", "command": "/opt/guards/refuse-raw-merge.sh"},
            ]
        }
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": [mixed]}}))

        assert write_factory_hooks(tree) is True

        ours = factory_hook_settings(tree.resolve())["hooks"]
        assert json.loads(settings.read_text())["hooks"]["Stop"] == [mixed, *ours["Stop"]]

    def test_the_settings_file_is_replaced_whole_and_keeps_its_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"key": "value"}))
        settings.chmod(0o640)
        before = settings.stat().st_ino

        assert write_factory_hooks(self.tree(tmp_path)) is True

        assert settings.stat().st_ino != before
        assert settings.stat().st_mode & 0o777 == 0o640
        assert sorted(path.name for path in settings.parent.iterdir()) == ["settings.json"]

    def test_a_hooks_event_that_is_not_a_list_is_left_alone_and_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {"Stop": {"not": "a list"}}}))

        assert write_factory_hooks(self.tree(tmp_path)) is False
        assert json.loads(settings.read_text()) == {"hooks": {"Stop": {"not": "a list"}}}

    def test_a_hooks_value_that_is_not_an_object_is_left_alone_and_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": ["not", "an", "object"]}))

        assert write_factory_hooks(self.tree(tmp_path)) is False
        assert json.loads(settings.read_text()) == {"hooks": ["not", "an", "object"]}

    def test_an_unreadable_settings_file_is_left_alone_and_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
        settings = tmp_path / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text("{not json")

        assert write_factory_hooks(self.tree(tmp_path)) is False
        assert settings.read_text() == "{not json"

    def test_a_tree_without_the_hook_set_is_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))

        assert write_factory_hooks(tmp_path / "empty-tree") is False
        assert not (tmp_path / ".claude" / "settings.json").exists()
