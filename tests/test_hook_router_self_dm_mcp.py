# test-path: cross-cutting — the gate spans hooks/scripts/hook_router.py and hooks/scripts/self_dm_destinations.py.
"""Self-DM-token gate: refuse third-party Slack MCP writes to a bot↔user DM channel.

A Slack MCP server other than teatree's (``slack_send_message``,
``slack_add_reaction``, ``slack_schedule_message``, ``slack_send_message_draft``, …)
publishes under the USER's token. A post/react to the operator's own bot↔user
DM renders as user-authored and lets the loop's scanners react to the agent's own
message. The on-behalf egress class governs colleague surfaces but never sees an
MCP tool call.

The self-DM destination has two forms, mirroring the canonical
``SlackBotBackend._is_self_dm``: the configured ``D…`` DM channel id AND the
``U…`` user id (Slack accepts a user id as a ``chat.postMessage`` target that
opens the self-IM). Both are collected from config (per-overlay
``slack_dm_channel_id`` + ``slack_user_id``, and the global ``[teatree]
slack_user_id``) — never hardcoded.

This gate denies an MCP write whose destination is one of those ids and points
the caller at the bot-token path (``t3 teatree notify send -``). Posts to any
other channel pass through untouched.

Fail direction (user decision): FAIL-CLOSED. The hook cannot self-identify the
author config-free (no token/network, schema text not in the input), so an
unreadable config store DENIES with an error naming the config-store problem and
the fix. A readable store with no ids stays ALLOW (genuinely-empty is a real
state, not an error). A process that names no control database cannot read the ids,
so it denies too.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts import self_dm_destinations
from teatree.config.control_database import URL_SETTING
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._control_store import ControlStore
from tests._gate_escape_audit import write_recording_t3

_ROWS_WITH_DM_CHANNELS: dict[str, object] = {
    "overlays": {
        "t3-acme": {
            "messaging_backend": "slack",
            "slack_user_id": "U0AAAAAAAAA",
            "slack_dm_channel_id": "D0BFIRSTDM01",
        },
        "t3-widget": {
            "messaging_backend": "slack",
            "slack_user_id": "U0AAAAAAAAA",
            "slack_dm_channel_id": "D0BSECONDDM2",
        },
    },
}

_ROWS_NO_DM_CHANNELS: dict[str, object] = {"overlays": {"t3-acme": {"messaging_backend": "slack"}}}

_USER_ID = "U0AAAAAAAAA"
_DM_CHANNEL = "D0BFIRSTDM01"

_SEND = "mcp__slack__slack_send_message"
_REACT = "mcp__slack__slack_add_reaction"
_SCHEDULE = "mcp__slack__slack_schedule_message"
_DRAFT = "mcp__slack__slack_send_message_draft"


def _event(tool_name: str, tool_input: dict, *, session_id: str) -> dict:
    return {"session_id": session_id, "tool_name": tool_name, "tool_input": tool_input}


def _parse_deny(capsys: pytest.CaptureFixture[str]) -> dict | None:
    output = capsys.readouterr().out.strip()
    return json.loads(output) if output else None


class TestDeniesSelfDmWrites:
    @pytest.fixture(autouse=True)
    def _config(self, control_store: ControlStore) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)

    @pytest.mark.parametrize(
        ("tool_name", "tool_input"),
        [
            # ── D… DM channel id form ──
            (_SEND, {"channel": "D0BFIRSTDM01", "text": "Full-day review report"}),
            (_SEND, {"channel": "D0BSECONDDM2", "text": "status"}),
            (_REACT, {"channel": "D0BFIRSTDM01", "name": "eyes", "timestamp": "1.2"}),
            # Defensive: some MCP shapes use ``channel_id`` for the destination.
            (_SEND, {"channel_id": "D0BSECONDDM2", "text": "status"}),
            # SCOPE ADD: scheduled + draft writes reproduce the incident too.
            (_SCHEDULE, {"channel": "D0BFIRSTDM01", "text": "delayed report", "post_at": "1"}),
            (_DRAFT, {"channel": "D0BSECONDDM2", "text": "draft body"}),
            # ── U… user id form (Slack opens the self-IM) — the BLOCKER ──
            (_SEND, {"channel": _USER_ID, "text": "Full-day review report"}),
            (_SEND, {"channel_id": _USER_ID, "text": "status"}),
            (_REACT, {"channel": _USER_ID, "name": "eyes", "timestamp": "1.2"}),
            (_SCHEDULE, {"channel": _USER_ID, "text": "delayed report", "post_at": "1"}),
            (_DRAFT, {"channel": _USER_ID, "text": "draft body"}),
        ],
    )
    def test_self_dm_write_is_denied(
        self, tool_name: str, tool_input: dict, capsys: pytest.CaptureFixture[str]
    ) -> None:
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(_event(tool_name, tool_input, session_id="s1"))
        assert verdict is True
        deny = _parse_deny(capsys)
        assert deny is not None
        assert deny["permissionDecision"] == "deny"
        assert "notify send" in deny["permissionDecisionReason"]


class TestPassesThroughColleagueAndUnrelated:
    @pytest.fixture(autouse=True)
    def _config(self, control_store: ControlStore) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)

    @pytest.mark.parametrize(
        ("tool_name", "tool_input"),
        [
            # Colleague channel — governed by the on-behalf gate, not this one.
            (_SEND, {"channel": "C0COLLEAGUE1", "text": "review note"}),
            (_REACT, {"channel": "C0COLLEAGUE1", "name": "white_check_mark", "timestamp": "1.2"}),
            # A different DM-shaped id that is NOT configured stays untouched.
            (_SEND, {"channel": "D0BUNKNOWN99", "text": "hi"}),
        ],
    )
    def test_non_dm_channel_passes_through(
        self, tool_name: str, tool_input: dict, capsys: pytest.CaptureFixture[str]
    ) -> None:
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(_event(tool_name, tool_input, session_id="s2"))
        assert verdict is False
        assert capsys.readouterr().out.strip() == ""

    @pytest.mark.parametrize(
        "tool_name",
        [
            "Bash",
            "Edit",
            "mcp__slack__slack_read_channel",
        ],
    )
    def test_non_target_tool_passes_through(self, tool_name: str, capsys: pytest.CaptureFixture[str]) -> None:
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(tool_name, {"channel": "D0BFIRSTDM01", "text": "x"}, session_id="s3")
        )
        assert verdict is False
        assert capsys.readouterr().out.strip() == ""


class TestFailsClosedOnUnresolvableConfig:
    @pytest.mark.parametrize("url", [None, UNREACHABLE_CONTROL_DB_URL], ids=["unset", "unreachable"])
    def test_no_reachable_control_database_is_denied(
        self, url: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        if url is not None:
            monkeypatch.setenv(URL_SETTING, url)

        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(_SEND, {"channel": "D0BFIRSTDM01", "text": "report"}, session_id="s4")
        )

        assert verdict is True
        deny = _parse_deny(capsys)
        assert deny is not None
        assert "slack_dm_channel_id" in deny["permissionDecisionReason"]

    @pytest.mark.parametrize(
        "rows",
        [
            _ROWS_NO_DM_CHANNELS,
            {"mode": "auto"},
            {"overlays": {"broken": "not-a-table"}},
        ],
    )
    def test_readable_config_without_ids_allows_silently(
        self, rows: dict[str, object], control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        control_store.set_settings(rows)

        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(_SEND, {"channel": "D0BFIRSTDM01", "text": "report"}, session_id="s5")
        )

        assert verdict is False
        assert capsys.readouterr().out.strip() == ""


class TestMalformedToolInputPassesThrough:
    @pytest.fixture(autouse=True)
    def _config(self, control_store: ControlStore) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)

    @pytest.mark.parametrize("tool_input", ["not-a-dict", None, ["channel", "D0BFIRSTDM01"]])
    def test_non_dict_tool_input_passes_through(self, tool_input: object, capsys: pytest.CaptureFixture[str]) -> None:
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            {"session_id": "s7", "tool_name": _SEND, "tool_input": tool_input}
        )
        assert verdict is False
        assert capsys.readouterr().out.strip() == ""


class TestNoSwitch:
    def test_a_stored_false_switch_row_does_not_allow_a_self_dm(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        control_store.set_settings({**_ROWS_WITH_DM_CHANNELS, "self_dm_gate_enabled": False})
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(_SEND, {"channel": _DM_CHANNEL, "text": "report"}, session_id="sk1")
        )
        assert verdict is True
        assert _parse_deny(capsys) is not None

    def test_self_dm_write_is_denied_by_default(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(_SEND, {"channel": _DM_CHANNEL, "text": "report"}, session_id="sk2")
        )
        assert verdict is True
        assert _parse_deny(capsys) is not None


class TestRegisteredInPreToolUseChain:
    def test_handler_is_registered(self) -> None:
        assert self_dm_destinations.handle_block_self_dm_via_mcp in router._HANDLERS["PreToolUse"]


_HOOK_ROUTER = Path(router.__file__).resolve()


def _run_router(
    payload: dict,
    settings: dict[str, object],
    tmp_path: Path,
    control_store: ControlStore,
    *,
    grant_covers: bool = True,
) -> subprocess.CompletedProcess[str]:
    control_store.set_settings(settings)
    env = dict(os.environ)
    write_recording_t3(tmp_path / "bin", allowed=grant_covers)
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    return subprocess.run(
        [sys.executable, str(_HOOK_ROUTER), "--event", "PreToolUse"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**env, "HOME": str(tmp_path), URL_SETTING: control_store.url},
    )


_LIFTS_THE_WRITE_GUARD: dict[str, tuple[dict[str, object], str]] = {
    "per-action tokens an agent can add": (
        {},
        (
            "status [gate-escape:mcp_slack_write: vetted one-off] "
            "[gate-escape:foreign_mcp: vetted one-off] [gate-escape:self_dm: vetted one-off]"
        ),
    ),
}


class TestNothingOnTheCallLiftsTheSelfDmRefusal:
    """Through the whole PreToolUse chain: what lifts the Slack write guard never lifts this gate."""

    @pytest.mark.parametrize("lift", list(_LIFTS_THE_WRITE_GUARD))
    def test_a_self_dm_write_is_still_refused(self, lift: str, tmp_path: Path, control_store: ControlStore) -> None:
        settings, text = _LIFTS_THE_WRITE_GUARD[lift]
        payload = {
            "session_id": "chain",
            "cwd": str(tmp_path),
            "tool_name": _SEND,
            "tool_input": {"channel": _DM_CHANNEL, "text": text},
        }

        result = _run_router(payload, {**_ROWS_WITH_DM_CHANNELS, **settings}, tmp_path, control_store)

        assert result.returncode == 2, result.stdout + result.stderr
        assert "SELF-DM REFUSED" in json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def test_a_stored_false_row_of_either_switch_changes_neither_refusal(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        rows = {**_ROWS_WITH_DM_CHANNELS, "self_dm_gate_enabled": False, "mcp_slack_write_gate_enabled": False}
        payload = {
            "session_id": "chain",
            "cwd": str(tmp_path),
            "tool_name": _SEND,
            "tool_input": {"channel": _DM_CHANNEL, "text": "status"},
        }
        colleague = {**payload, "tool_input": {"channel": "C0COLLEAGUE1", "text": "status"}}

        own_dm = _run_router(payload, rows, tmp_path, control_store, grant_covers=False)
        colleague_channel = _run_router(colleague, rows, tmp_path, control_store, grant_covers=False)

        assert own_dm.returncode == 2, own_dm.stdout + own_dm.stderr
        assert "SELF-DM REFUSED" in json.loads(own_dm.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        assert colleague_channel.returncode == 2, colleague_channel.stdout + colleague_channel.stderr
        assert json.loads(colleague_channel.stdout)["gate_id"] == "mcp_slack_write"

    @pytest.mark.parametrize("lift", list(_LIFTS_THE_WRITE_GUARD))
    def test_the_same_write_to_a_colleague_channel_goes_through(
        self, lift: str, tmp_path: Path, control_store: ControlStore
    ) -> None:
        settings, text = _LIFTS_THE_WRITE_GUARD[lift]
        payload = {
            "session_id": "chain",
            "cwd": str(tmp_path),
            "tool_name": _SEND,
            "tool_input": {"channel": "C0COLLEAGUE1", "text": text},
        }

        result = _run_router(payload, {**_ROWS_WITH_DM_CHANNELS, **settings}, tmp_path, control_store)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "SELF-DM REFUSED" not in result.stdout


class TestTeatreesOwnServerIsNotThirdParty:
    def test_its_slack_write_to_the_self_dm_is_left_to_its_own_bot_token_gates(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)

        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event("mcp__teatree__slack_react", {"channel": _DM_CHANNEL, "name": "eyes"}, session_id="own")
        )

        assert verdict is False
        assert capsys.readouterr().out.strip() == ""


class TestAnyThirdPartySlackWriteShape:
    @pytest.fixture(autouse=True)
    def _config(self, control_store: ControlStore) -> None:
        control_store.set_settings(_ROWS_WITH_DM_CHANNELS)

    @pytest.mark.parametrize("tool_name", ["mcp__workspace_slack__chat_postMessage", "mcp__slack__conversations_add"])
    def test_a_write_the_old_roster_never_named_is_refused(
        self, tool_name: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        verdict = self_dm_destinations.handle_block_self_dm_via_mcp(
            _event(tool_name, {"channel": _DM_CHANNEL, "text": "x"}, session_id="shape")
        )

        assert verdict is True
        assert _parse_deny(capsys) is not None
