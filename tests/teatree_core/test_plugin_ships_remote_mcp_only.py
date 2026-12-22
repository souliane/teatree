"""The plugin a laptop installs registers the remote MCP server only, names the box in one place and pins no version.

A pinned version freezes Claude Code's plugin cache, so a release a running session started on is replaced in place; with
none, each commit is its own cache copy and the previous one stays for a running session.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest

from teatree.core.mcp_registration import REMOTE_URL_TEMPLATE, read_declared_mcp_servers, remote_entry_fault

_ROOT = Path(__file__).resolve().parents[2]
_PLUGIN = _ROOT / ".claude-plugin" / "plugin.json"
_MARKETPLACE = _ROOT / ".claude-plugin" / "marketplace.json"
_SIGN_IN_HELPER = _ROOT / "hooks" / "scripts" / "mcp_sign_in_header.sh"

CLAUDE_CODE_HELPER_SCRUB = ("TOKEN", "KEY", "AUTH", "SECRET", "PASSWORD")
_SHELL_READ = re.compile(r"\$\{?([A-Za-z_]\w*)(?![\w.])")
_SHELL_ASSIGN = re.compile(r"^\s*([A-Za-z_]\w*)=", re.MULTILINE)


def withheld_by_claude_code(name: str) -> bool:
    return any(part in name.upper() for part in CLAUDE_CODE_HELPER_SCRUB)


def environment_names_read_by(script: str) -> set[str]:
    return set(_SHELL_READ.findall(script)) - set(_SHELL_ASSIGN.findall(script))


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _tracked_files_naming(literal: str, root: Path) -> list[str]:
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True, text=True
    ).stdout.split("\0")
    return sorted(
        name
        for name in filter(None, tracked)
        if (path := root / name).is_file() and literal in path.read_text(encoding="utf-8", errors="ignore")
    )


def test_marketplaces_keep_the_same_plugin_identity() -> None:
    marketplace, plugin = _json(_MARKETPLACE), _json(_PLUGIN)

    assert marketplace["name"] == "souliane"
    assert [entry["name"] for entry in marketplace["plugins"]] == [plugin["name"]] == ["t3"]


def test_the_shipped_mcp_config_declares_one_remote_server_and_launches_nothing() -> None:
    servers = read_declared_mcp_servers(_ROOT / ".mcp.json")

    assert list(servers) == ["teatree"]
    assert remote_entry_fault(servers["teatree"]) == ""


@pytest.mark.parametrize("launching", [{"command": "t3"}, {"args": ["mcp", "serve"]}, {"env": {"A": "b"}}])
def test_an_entry_that_launches_a_process_is_a_fault(launching: dict[str, object]) -> None:
    entry = {"type": "http", "url": REMOTE_URL_TEMPLATE, "headersHelper": "sign-in", **launching}

    assert "launches a command" in remote_entry_fault(entry)


def test_the_plugin_option_carries_the_deployed_instance_as_its_only_default() -> None:
    option = _json(_PLUGIN)["userConfig"]["mcp_url"]

    assert option["required"] is True
    assert option["default"].startswith("https://")
    assert _tracked_files_naming(option["default"], _ROOT) == [".claude-plugin/plugin.json"]


def test_a_second_copy_of_the_default_is_found(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    for name in ("plugin.json", "docs.md", "other.md"):
        (tmp_path / name).write_text("https://factory.example/mcp" if name != "other.md" else "no", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)

    assert _tracked_files_naming("https://factory.example/mcp", tmp_path) == ["docs.md", "plugin.json"]


def test_no_manifest_pins_a_version() -> None:
    marketplace = _json(_MARKETPLACE)

    assert "version" not in _json(_PLUGIN)
    assert all("version" not in plugin for plugin in marketplace["plugins"])


def _run_header_helper(
    tmp_path: Path, gcloud: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "gcloud"
    shim.write_text(gcloud, encoding="utf-8")
    shim.chmod(0o755)
    helper = read_declared_mcp_servers(_ROOT / ".mcp.json")["teatree"]["headersHelper"]
    given = {"PATH": f"{bin_dir}:/usr/bin:/bin", "CLAUDE_PLUGIN_ROOT": str(_ROOT), **(env or {})}
    return subprocess.run(
        ["/bin/sh", "-c", helper],
        env={name: value for name, value in given.items() if not withheld_by_claude_code(name)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def test_the_header_helper_sends_the_signed_in_accounts_identity_token(tmp_path: Path) -> None:
    result = _run_header_helper(tmp_path, "#!/bin/sh\n[ \"$*\" = 'auth print-identity-token' ] && echo eyJ.body.sig\n")

    assert result.returncode == 0
    assert json.loads(result.stdout) == {"Authorization": "Bearer eyJ.body.sig"}


def test_the_header_helper_sends_no_header_when_nobody_is_signed_in(tmp_path: Path) -> None:
    result = _run_header_helper(tmp_path, "#!/bin/sh\necho 'run: gcloud auth login' >&2\nexit 1\n")

    assert result.returncode != 0
    assert result.stdout == ""
    assert "gcloud auth login" in result.stderr


def test_the_header_helper_sends_the_token_the_instances_own_command_prints(tmp_path: Path) -> None:
    result = _run_header_helper(
        tmp_path,
        "#!/bin/sh\nexit 1\n",
        {"FACTORY_MCP_SIGN_IN_COMMAND": "printf '%s\\n' eyJ.provider.sig"},
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"Authorization": "Bearer eyJ.provider.sig"}


def test_the_header_helper_sends_no_header_when_the_instances_command_fails(tmp_path: Path) -> None:
    result = _run_header_helper(tmp_path, "#!/bin/sh\necho eyJ.body.sig\n", {"FACTORY_MCP_SIGN_IN_COMMAND": "false"})

    assert result.returncode != 0
    assert result.stdout == ""


def test_the_sign_in_command_runs_in_the_environment_claude_code_leaves_the_helper(tmp_path: Path) -> None:
    result = _run_header_helper(
        tmp_path,
        "#!/bin/sh\nexit 1\n",
        {"FACTORY_MCP_SIGN_IN_COMMAND": "printf '%s\\n' \"eyJ.${GH_TOKEN:-scrubbed}.sig\"", "GH_TOKEN": "leaked"},
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"Authorization": "Bearer eyJ.scrubbed.sig"}


def test_claude_code_withholds_no_variable_the_sign_in_helper_reads() -> None:
    command = read_declared_mcp_servers(_ROOT / ".mcp.json")["teatree"]["headersHelper"]
    read = environment_names_read_by(command) | environment_names_read_by(_SIGN_IN_HELPER.read_text(encoding="utf-8"))

    assert "CLAUDE_PLUGIN_ROOT" in read
    assert sorted(filter(withheld_by_claude_code, read)) == []


def test_the_scan_flags_a_withheld_variable_and_spares_the_scripts_own_locals() -> None:
    script = 'token=$(bash -c "${ACME_API_KEY:-}")\nprintf "%s" "$token" "$HOME" "${user_config.mcp_url}"\n'

    assert {name: withheld_by_claude_code(name) for name in environment_names_read_by(script)} == {
        "ACME_API_KEY": True,
        "HOME": False,
    }
