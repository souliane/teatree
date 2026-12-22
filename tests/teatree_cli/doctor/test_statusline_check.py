"""`t3 doctor` asks the status-line installer script whether a status line is set up and able to run."""

import io
import json
import shutil
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from teatree.cli.doctor.statusline import check_statusline

REPO_ROOT = Path(__file__).resolve().parents[3]
BASH = shutil.which("bash") or "/bin/bash"


def _run(repo: Path | None = None) -> tuple[bool, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        ok = check_statusline(repo)
    return ok, out.getvalue()


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", raising=False)
    return config


def _install_plugin_record(config: Path, root: Path | None) -> None:
    (config / "plugins").mkdir(exist_ok=True)
    plugins = {"t3@market": [{"installPath": str(root)}]} if root else {}
    (config / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": plugins}), encoding="utf-8")


class TestCheckStatusline:
    def test_a_status_line_the_installer_set_up_is_ok(self, config_dir: Path, tmp_path: Path) -> None:
        _install_plugin_record(config_dir, REPO_ROOT)
        subprocess.run([BASH, str(REPO_ROOT / "hooks/scripts/statusline_setup.sh")], check=True, capture_output=True)

        ok, message = _run()

        assert ok is True
        assert message.startswith("OK    t3 status line: ready")

    def test_no_status_line_warns_with_the_remedy(self, config_dir: Path) -> None:
        ok, message = _run()

        assert ok is True
        assert message.startswith("WARN  t3 status line: no status line set")
        assert "run `t3 setup` to (re)install it" in message

    def test_a_status_line_of_the_persons_own_is_ok(self, config_dir: Path) -> None:
        (config_dir / "settings.json").write_text('{"statusLine": {"type": "command", "command": "mine"}}')

        ok, message = _run()

        assert ok is True
        assert "your own status line is set: mine" in message

    def test_a_status_line_that_cannot_find_the_plugin_fails(self, config_dir: Path) -> None:
        _install_plugin_record(config_dir, REPO_ROOT)
        subprocess.run([BASH, str(REPO_ROOT / "hooks/scripts/statusline_setup.sh")], check=True, capture_output=True)
        _install_plugin_record(config_dir, None)

        ok, message = _run()

        assert ok is False
        assert message.startswith("FAIL  t3 status line: set, but the t3 plugin is not installed")

    def test_a_checkout_without_the_installer_warns_and_does_not_fail(self, tmp_path: Path) -> None:
        ok, message = _run(tmp_path)

        assert ok is True
        assert message.startswith("WARN  The status-line installer could not run")


class TestPluginSettingsHasNoStatusline:
    """The plugin (root) settings.json must NOT carry a statusLine: it would distribute one command to every user."""

    def test_root_settings_json_has_no_statusline(self) -> None:
        settings = REPO_ROOT / "settings.json"
        assert settings.is_file()
        data = json.loads(settings.read_text(encoding="utf-8"))
        assert "statusLine" not in data
