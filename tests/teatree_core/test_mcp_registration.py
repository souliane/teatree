"""Teatree's own MCP server registration verification."""

import json
from pathlib import Path

from teatree.core.mcp_registration import (
    EXPECTED_ARGS,
    REMOTE_URL_TEMPLATE,
    TEATREE_MCP_SERVER_NAME,
    mcp_json_path,
    read_declared_mcp_servers,
    verify_teatree_mcp_registration,
)

_VALID_ENTRY = {"type": "http", "url": REMOTE_URL_TEMPLATE, "headersHelper": "sign-in-helper"}


class TestMcpJsonPath:
    def test_joins_the_repo_root(self, tmp_path: Path) -> None:
        assert mcp_json_path(tmp_path) == tmp_path / ".mcp.json"


class TestReadDeclaredMcpServers:
    def test_missing_file_reads_as_empty(self, tmp_path: Path) -> None:
        assert read_declared_mcp_servers(tmp_path / ".mcp.json") == {}

    def test_malformed_json_reads_as_empty(self, tmp_path: Path) -> None:
        path = tmp_path / ".mcp.json"
        path.write_text("not json")
        assert read_declared_mcp_servers(path) == {}

    def test_non_dict_json_reads_as_empty(self, tmp_path: Path) -> None:
        path = tmp_path / ".mcp.json"
        path.write_text(json.dumps(["not", "a", "dict"]))
        assert read_declared_mcp_servers(path) == {}

    def test_reads_the_flat_shape(self, tmp_path: Path) -> None:
        path = tmp_path / ".mcp.json"
        path.write_text(json.dumps({"teatree": _VALID_ENTRY}))
        assert read_declared_mcp_servers(path) == {"teatree": _VALID_ENTRY}

    def test_reads_the_mcp_servers_wrapped_shape(self, tmp_path: Path) -> None:
        path = tmp_path / ".mcp.json"
        path.write_text(json.dumps({"mcpServers": {"teatree": _VALID_ENTRY}}))
        assert read_declared_mcp_servers(path) == {"teatree": _VALID_ENTRY}

    def test_skips_non_dict_entries(self, tmp_path: Path) -> None:
        path = tmp_path / ".mcp.json"
        path.write_text(json.dumps({"teatree": _VALID_ENTRY, "bogus": "not-a-dict"}))
        assert read_declared_mcp_servers(path) == {"teatree": _VALID_ENTRY}


class TestVerifyTeatreeMcpRegistration:
    def test_the_worker_launch_stays_the_stdio_command(self) -> None:
        assert EXPECTED_ARGS == ("mcp", "serve")

    def test_ok_when_entry_is_the_remote_server(self, tmp_path: Path) -> None:
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {TEATREE_MCP_SERVER_NAME: _VALID_ENTRY}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is True
        assert TEATREE_MCP_SERVER_NAME in outcome.message

    def test_fails_when_mcp_json_is_missing(self, tmp_path: Path) -> None:
        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert "does not declare" in outcome.message

    def test_fails_when_teatree_entry_is_absent(self, tmp_path: Path) -> None:
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other-server": _VALID_ENTRY}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert "does not declare" in outcome.message

    def test_fails_when_the_entry_launches_a_command(self, tmp_path: Path) -> None:
        entry = {**_VALID_ENTRY, "command": "t3", "args": ["mcp", "serve", "--interactive"]}
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {TEATREE_MCP_SERVER_NAME: entry}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert "launches a command" in outcome.message

    def test_fails_when_the_server_is_not_http(self, tmp_path: Path) -> None:
        entry = {**_VALID_ENTRY, "type": "sse"}
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {TEATREE_MCP_SERVER_NAME: entry}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert "'sse'" in outcome.message

    def test_fails_when_the_url_is_not_the_plugin_option(self, tmp_path: Path) -> None:
        entry = {**_VALID_ENTRY, "url": "https://example.test/mcp"}
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {TEATREE_MCP_SERVER_NAME: entry}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert REMOTE_URL_TEMPLATE in outcome.message

    def test_fails_when_no_header_helper_signs_the_request(self, tmp_path: Path) -> None:
        entry = {"type": "http", "url": REMOTE_URL_TEMPLATE}
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {TEATREE_MCP_SERVER_NAME: entry}}))

        outcome = verify_teatree_mcp_registration(tmp_path)

        assert outcome.ok is False
        assert "headersHelper" in outcome.message


class TestShippedMcpJson:
    """The committed repo-root ``.mcp.json`` must declare the remote teatree server.

    Without it, every fresh install falls back to shelling out to the ``t3``
    CLI instead of the ``mcp__teatree__*`` tools, and ``t3 setup`` / ``t3
    doctor`` warn forever (the registrar is read-only and never writes it).
    """

    def test_repo_mcp_json_declares_teatree_server(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]

        outcome = verify_teatree_mcp_registration(repo_root)

        assert outcome.ok is True, outcome.message
