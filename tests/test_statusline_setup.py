# test-path: cross-cutting — pins hooks/scripts/statusline_setup.sh against the settings.json Claude Code reads.
"""One bash installer turns the status line on without ``t3``, ``python`` or ``jq`` and keeps a person's own.

The scripts run as subprocesses on ``PATH=/usr/bin:/bin`` with a throwaway config dir, as on a colleague's laptop.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SETUP = REPO_ROOT / "hooks" / "scripts" / "statusline_setup.sh"
INTERACTIVE_SKILL_DIR = REPO_ROOT / "skills" / "interactive"
BASH = shutil.which("bash") or "/bin/bash"
SESSION = "colleague-session"
SKILL_LOAD_INJECTION = re.compile(r"^!`(?P<command>[^`\n]+)`$", re.MULTILINE)
ALLOWED_BASH_RULE = re.compile(r"Bash\((?P<pattern>[^)]*)\)")


class Machine:
    def __init__(self, root: Path) -> None:
        self.config = root / "config"
        self.state = root / "state"
        self.plugins = self.config / "plugins"
        self.settings = self.config / "settings.json"
        self.plugins.mkdir(parents=True)
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root / "home"),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(self.state),
        }

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(SETUP), *args], capture_output=True, text=True, env=self.env, timeout=30, check=False
        )

    def install_plugin(self, root: Path, *, key: str = "t3@some-marketplace", version: str = "1.0.0") -> Path:
        scripts = root / "hooks" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "statusline.sh").write_text(f"#!/bin/sh\necho 'rendered by {root.name}'\n")
        record = {"version": 2, "plugins": {key: [{"scope": "user", "installPath": str(root), "version": version}]}}
        (self.plugins / "installed_plugins.json").write_text(json.dumps(record, indent=2))
        return root

    def status_line_command(self) -> str:
        return json.loads(self.settings.read_text())["statusLine"]["command"]

    def render(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", self.status_line_command()],
            input=json.dumps({"session_id": SESSION}),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
            check=False,
        )


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


@pytest.mark.parametrize(
    ("before", "kept_keys"),
    [
        pytest.param(None, [], id="absent"),
        pytest.param("", [], id="empty"),
        pytest.param("{}", [], id="empty object"),
        pytest.param('{\n  "theme": "dark",\n  "env": {"A": "1"}\n}\n', ["theme", "env"], id="other keys"),
    ],
)
def test_it_writes_a_valid_status_line_and_keeps_every_other_key(
    machine: Machine, before: str | None, kept_keys: list[str]
) -> None:
    if before is not None:
        machine.settings.write_text(before)

    result = machine.run(SESSION)

    assert result.returncode == 0, result.stderr
    written = json.loads(machine.settings.read_text())
    assert written["statusLine"]["type"] == "command"
    assert written["statusLine"]["refreshInterval"] == 60
    assert {key: written[key] for key in kept_keys} == (json.loads(before) if before else {})
    assert "installed" in result.stdout


def test_the_stored_command_is_the_same_in_bash_3_2_compatibility_mode(machine: Machine, tmp_path: Path) -> None:
    machine.install_plugin(tmp_path / "root-a")
    machine.run(SESSION)
    command_on_current_bash = machine.status_line_command()
    machine.settings.unlink()
    machine.env["BASH_COMPAT"] = "32"

    result = machine.run(SESSION)

    assert result.returncode == 0, result.stderr
    assert machine.status_line_command() == command_on_current_bash
    assert machine.render().stdout.strip() == "rendered by root-a"


def test_a_status_line_that_is_the_person_s_own_is_left_byte_identical_and_named_in_one_line(machine: Machine) -> None:
    own = '{\n"statusLine": {"type": "command", "command": "~/bin/my-status"},\n  "theme": "dark"\n}'
    machine.settings.write_text(own)

    result = machine.run(SESSION)

    assert result.returncode == 0
    assert machine.settings.read_bytes() == own.encode()
    assert result.stdout.splitlines() == ["t3 status line: kept your own status line: ~/bin/my-status"]


def test_running_it_again_leaves_its_own_status_line_alone_and_says_nothing_to_relay(machine: Machine) -> None:
    machine.run(SESSION)
    first = machine.settings.read_bytes()

    again = machine.run(SESSION)

    assert machine.settings.read_bytes() == first
    assert again.returncode == 0
    assert "kept" not in again.stdout


def test_a_settings_file_that_is_not_json_is_left_alone_with_one_line(machine: Machine) -> None:
    machine.settings.write_text("theme = dark\n")

    result = machine.run(SESSION)

    assert result.returncode == 0
    assert machine.settings.read_text() == "theme = dark\n"
    assert result.stdout.count("\n") == 1
    assert str(machine.settings) in result.stdout


def test_an_unwritable_settings_target_produces_a_warning_and_setup_continues(machine: Machine) -> None:
    blocker = machine.config / "file-in-place-of-directory"
    blocker.write_text("existing file")
    target = blocker / "settings.json"
    machine.settings.symlink_to(target)

    result = machine.run(SESSION)

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        f"t3 status line: cannot write {machine.settings}; the status line was not added"
    ]
    assert machine.settings.readlink() == target
    assert blocker.read_text() == "existing file"


@pytest.mark.parametrize(
    ("target_content", "through_relative_hop"),
    [
        pytest.param('{"theme": "dark"}\n', False, id="absolute link"),
        pytest.param('{"theme": "dark"}\n', True, id="relative link chain"),
        pytest.param(None, False, id="dangling link"),
    ],
)
def test_a_symlinked_settings_file_stays_a_link_and_its_target_gets_the_status_line(
    machine: Machine, tmp_path: Path, target_content: str | None, *, through_relative_hop: bool
) -> None:
    target = tmp_path / "dotfiles" / "claude-settings.json"
    target.parent.mkdir()
    if target_content is not None:
        target.write_text(target_content)
    if through_relative_hop:
        (machine.config / "hop.json").symlink_to(os.path.relpath(target, machine.config))
        machine.settings.symlink_to("hop.json")
    else:
        machine.settings.symlink_to(target)

    result = machine.run(SESSION)

    assert result.returncode == 0, result.stderr
    assert machine.settings.is_symlink()
    written = json.loads(target.read_text())
    assert written["statusLine"]["type"] == "command"
    assert written.get("theme") == ("dark" if target_content else None)


def test_a_settings_symlink_loop_does_not_hang_the_installer(machine: Machine) -> None:
    machine.settings.symlink_to(machine.settings.name)

    result = machine.run(SESSION)

    assert result.returncode == 0
    assert "statusLine" in json.loads(machine.settings.read_text())


def test_it_marks_the_session_as_opted_in_and_creates_the_shared_state_dir_for_everyone(machine: Machine) -> None:
    machine.run(SESSION)

    assert (machine.state / f"{SESSION}.teatree-active").is_file()
    assert machine.state.stat().st_mode & 0o1777 == 0o1777


def test_a_state_dir_it_cannot_write_is_named_in_one_line_and_the_status_line_is_still_set_up(
    machine: Machine,
) -> None:
    machine.state.write_text("a file where the directory should be")

    result = machine.run(SESSION)

    assert result.returncode == 0
    assert str(machine.state) in result.stdout
    assert "statusLine" in json.loads(machine.settings.read_text())


def test_without_a_session_id_it_writes_no_marker(machine: Machine) -> None:
    result = machine.run()

    assert result.returncode == 0
    assert not machine.state.exists()
    assert "statusLine" in json.loads(machine.settings.read_text())


def test_after_an_update_and_a_marketplace_rename_the_same_command_runs_the_new_root(
    machine: Machine, tmp_path: Path
) -> None:
    machine.install_plugin(tmp_path / "root-a", key="t3@souliane", version="1.0.0")
    machine.run(SESSION)
    command_before = machine.status_line_command()
    assert machine.render().stdout.strip() == "rendered by root-a"

    machine.install_plugin(tmp_path / "root-b", key="t3@renamed-marketplace", version="1.1.0")

    assert machine.status_line_command() == command_before
    assert machine.render().stdout.strip() == "rendered by root-b"


def test_the_command_says_the_plugin_is_missing_when_the_record_has_no_t3_entry(machine: Machine) -> None:
    machine.run(SESSION)
    (machine.plugins / "installed_plugins.json").write_text('{"plugins": {"other@market": [{"installPath": "/x"}]}}')

    rendered = machine.render()

    assert rendered.returncode == 0
    assert "not installed" in rendered.stdout


def test_a_missing_plugin_record_is_said_in_one_line_with_nothing_on_stderr(machine: Machine) -> None:
    machine.run(SESSION)

    rendered = machine.render()
    checked = machine.run("--check")

    assert "not installed" in rendered.stdout
    assert checked.returncode == 2
    assert (rendered.stderr, checked.stderr) == ("", "")


def test_the_plugin_cache_dir_override_decides_where_the_record_is_read(machine: Machine, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    machine.install_plugin(tmp_path / "root-a")
    machine.run(SESSION)
    (other / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"t3@m": [{"installPath": str(machine.install_plugin(tmp_path / "root-c"))}]}})
    )
    machine.env["CLAUDE_CODE_PLUGIN_CACHE_DIR"] = str(other)

    assert machine.render().stdout.strip() == "rendered by root-c"


@pytest.mark.parametrize(
    ("setup", "expected_exit", "expected_word"),
    [
        pytest.param("ours", 0, "ready", id="ours"),
        pytest.param("none", 1, "no status line", id="none"),
        pytest.param("own", 0, "your own", id="the person's own"),
        pytest.param("not-installed", 2, "not installed", id="ours but the plugin record has no t3"),
        pytest.param("broken", 2, "not valid", id="settings that are not json"),
    ],
)
def test_check_reports_whether_the_status_line_is_ours_with_one_line(
    machine: Machine, tmp_path: Path, setup: str, expected_exit: int, expected_word: str
) -> None:
    if setup in {"ours", "not-installed"}:
        machine.install_plugin(tmp_path / "root-a")
        machine.run(SESSION)
    if setup == "not-installed":
        (machine.plugins / "installed_plugins.json").write_text('{"plugins": {}}')
    if setup == "own":
        machine.settings.write_text('{"statusLine": {"type": "command", "command": "mine"}}')
    if setup == "broken":
        machine.settings.write_text("theme = dark")

    result = machine.run("--check")

    assert result.returncode == expected_exit, result.stdout
    assert result.stdout.count("\n") == 1
    assert expected_word in result.stdout


def _legacy_script(root: Path) -> Path:
    script = root / "clone" / "hooks" / "scripts" / "statusline.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    return script


def test_the_command_the_removed_installer_wrote_is_ours_and_is_left_alone_without_a_word_about_kept(
    machine: Machine, tmp_path: Path
) -> None:
    script = _legacy_script(tmp_path)
    own = json.dumps({"statusLine": {"type": "command", "command": str(script)}})
    machine.settings.write_text(own)

    result = machine.run(SESSION)

    assert machine.settings.read_text() == own
    assert result.stdout.splitlines() == ["t3 status line: ready"]


def test_a_script_named_statusline_outside_a_hooks_scripts_directory_is_still_the_person_s_own(
    machine: Machine,
) -> None:
    machine.settings.write_text('{"statusLine": {"type": "command", "command": "/home/me/bin/statusline.sh"}}')

    result = machine.run(SESSION)

    assert result.stdout.splitlines() == ["t3 status line: kept your own status line: /home/me/bin/statusline.sh"]


@pytest.mark.parametrize(
    ("command", "expected_exit", "expected_word"),
    [
        pytest.param("{script}", 0, "ready", id="the absolute path the removed installer wrote"),
        pytest.param("{script} --loop", 0, "ready", id="that path with an argument"),
        pytest.param("~/clone/hooks/scripts/statusline.sh", 0, "ready", id="anchored at the home directory"),
        pytest.param("/gone/hooks/scripts/statusline.sh", 2, "/gone/hooks/scripts/statusline.sh is not", id="no file"),
        pytest.param("./hooks/scripts/statusline.sh", 2, "is not an absolute path", id="a relative path"),
    ],
)
def test_check_judges_the_command_the_removed_installer_wrote_by_whether_its_file_can_run(
    machine: Machine, command: str, expected_exit: int, expected_word: str
) -> None:
    script = _legacy_script(Path(machine.env["HOME"]))
    machine.settings.write_text(
        json.dumps({"statusLine": {"type": "command", "command": command.format(script=script)}})
    )

    result = machine.run("--check")
    install = machine.run(SESSION)

    assert result.returncode == expected_exit, result.stdout
    assert result.stdout.count("\n") == 1
    assert expected_word in result.stdout
    assert install.stdout.count("\n") == 1
    assert expected_word in install.stdout


def test_check_refuses_an_existing_legacy_statusline_file_without_execute_permission(machine: Machine) -> None:
    script = _legacy_script(Path(machine.env["HOME"]))
    script.chmod(0o644)
    machine.settings.write_text(json.dumps({"statusLine": {"type": "command", "command": str(script)}}))

    checked = machine.run("--check")
    installed = machine.run(SESSION)

    assert checked.returncode == 2
    assert installed.returncode == 0
    assert checked.stdout == installed.stdout
    assert f"{script} is not an absolute path to an executable file" in checked.stdout


def _skill_load_command() -> str:
    text = (INTERACTIVE_SKILL_DIR / "SKILL.md").read_text()
    commands = [m["command"] for m in SKILL_LOAD_INJECTION.finditer(text) if "statusline_setup.sh" in m["command"]]
    assert len(commands) == 1, commands
    return (
        commands[0].replace("${CLAUDE_SKILL_DIR}", str(INTERACTIVE_SKILL_DIR)).replace("${CLAUDE_SESSION_ID}", SESSION)
    )


def _allowed_bash_patterns() -> list[str]:
    text = (INTERACTIVE_SKILL_DIR / "SKILL.md").read_text()
    frontmatter = yaml.safe_load(text.split("---\n")[1])
    return [m["pattern"] for m in ALLOWED_BASH_RULE.finditer(frontmatter["allowed-tools"])]


def _rule_permits(pattern: str, command: str) -> bool:
    return re.fullmatch(".*".join(re.escape(part) for part in pattern.split("*")), command) is not None


def test_loading_the_interactive_skill_runs_the_installer_that_opts_the_session_in(machine: Machine) -> None:
    command = _skill_load_command()

    result = subprocess.run(
        [BASH, "-c", command], capture_output=True, text=True, env=machine.env, timeout=30, check=False
    )

    assert "${" not in command
    assert result.returncode == 0, result.stderr
    assert (machine.state / f"{SESSION}.teatree-active").is_file()
    assert json.loads(machine.settings.read_text())["statusLine"]["type"] == "command"


def test_the_interactive_skill_allows_the_exact_command_its_load_runs() -> None:
    command = _skill_load_command()

    assert [p for p in _allowed_bash_patterns() if _rule_permits(p, command)] != []
