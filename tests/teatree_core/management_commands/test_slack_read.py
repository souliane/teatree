"""Tests for ``t3 <overlay> slack read`` — the read-only Slack message reader.

The command maps a channel/DM id or a Slack permalink to its messages under the
overlay's user token. Only the messaging backend (the Slack HTTP boundary) is
faked: :class:`_FakeSlack` exposes the two attributes the reader may touch
(``user_token`` and ``get``) and fails the test on any other attribute access,
so a write method (``post_message``, ``react``, ``post_routed`` ...) is not even
reachable. Every channel id here is synthetic.
"""

import json
import logging
import zoneinfo
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from typer.testing import CliRunner

from teatree.cli.django_groups import DJANGO_GROUPS
from teatree.cli.overlay import OverlayAppBuilder
from teatree.core.management.commands.slack import Command as SlackCommand
from teatree.core.slack_read import READ_METHODS, SlackReadError, parse_target, read_only_getter

USER_TOKEN = "xoxp-SENTINEL-user-token"
BOT_TOKEN = "xoxb-SENTINEL-bot-token"
CHANNEL = "D0TESTDM01"

type Responder = Callable[[str, dict[str, str | int]], dict[str, object]]


class _FakeSlack:
    """A Slack backend exposing only the read seam; anything else fails the test."""

    is_noop = False

    def __init__(self, responder: Responder, *, user_token: str = USER_TOKEN) -> None:
        self.user_token = user_token
        self.bot_token = BOT_TOKEN
        self.calls: list[tuple[str, dict[str, str | int], str]] = []
        self._responder = responder

    def get(self, method: str, params: dict[str, str | int], *, token: str = "") -> dict[str, object]:
        self.calls.append((method, dict(params), token))
        return self._responder(method, params)

    def __getattr__(self, name: str) -> object:
        msg = f"slack read touched backend.{name}; only user_token and get are allowed"
        raise AssertionError(msg)


def _msg(ts: str, text: str, **extra: object) -> dict[str, object]:
    return {"ts": ts, "user": "U0ALICE01", "text": text, **extra}


class _History:
    """Simulates ``conversations.history`` paging: newest first, ``latest``/``oldest``/``inclusive``/cursor."""

    def __init__(self, messages: list[dict[str, object]], replies: dict[str, list[dict[str, object]]] | None = None):
        self.messages = sorted(messages, key=lambda m: float(str(m["ts"])))
        self.replies = replies or {}

    def __call__(self, method: str, params: dict[str, str | int]) -> dict[str, object]:
        if method == "users.info":
            return {"ok": True, "user": {"id": params["user"], "profile": {"display_name": "Alice"}}}
        if method == "conversations.replies":
            thread = self.replies.get(str(params["ts"]))
            if thread is None:
                return {"ok": False, "error": "thread_not_found"}
            return {"ok": True, "messages": thread, "has_more": False}
        assert method == "conversations.history", method
        inclusive = str(params.get("inclusive", "")) == "true"
        latest = float(str(params["latest"])) if "latest" in params else float("inf")
        oldest = float(str(params["oldest"])) if "oldest" in params else float("-inf")

        def inside(m: dict[str, object]) -> bool:
            ts = float(str(m["ts"]))
            if inclusive:
                return oldest <= ts <= latest
            return oldest < ts < latest

        selected = [m for m in reversed(self.messages) if inside(m)]
        start = int(str(params.get("cursor") or 0))
        limit = int(params.get("limit", 100))
        page = selected[start : start + limit]
        more = start + limit < len(selected)
        body: dict[str, object] = {"ok": True, "messages": page, "has_more": more}
        if more:
            body["response_metadata"] = {"next_cursor": str(start + limit)}
        return body


def _run(backend: _FakeSlack, *args: str) -> tuple[str, str, int]:
    out, err = StringIO(), StringIO()
    code = 0
    with (
        patch("teatree.core.management.commands.slack.messaging_from_overlay", return_value=backend),
        patch("teatree.core.management.commands.slack.owner_zone", return_value=zoneinfo.ZoneInfo("Asia/Tokyo")),
    ):
        try:
            call_command("slack", "read", *args, stdout=out, stderr=err)
        except SystemExit as exc:
            code = int(exc.code or 0)
    return out.getvalue(), err.getvalue(), code


# --- permalink parsing -------------------------------------------------------


def test_permalink_maps_to_channel_and_message_ts() -> None:
    target = parse_target("https://example.slack.com/archives/D0TESTDM01/p1793892000000100")
    assert (target.channel, target.ts, target.thread_ts) == ("D0TESTDM01", "1793892000.000100", "")


def test_permalink_with_thread_ts_keeps_the_thread_root() -> None:
    target = parse_target(
        "https://example.slack.com/archives/C0TESTCH01/p1793892000000100?thread_ts=1793892600.000100&cid=C0TESTCH01"
    )
    assert (target.channel, target.ts, target.thread_ts) == ("C0TESTCH01", "1793892000.000100", "1793892600.000100")


def test_bare_channel_id_is_a_target_without_anchor() -> None:
    target = parse_target("G0TESTGRP1")
    assert (target.channel, target.ts, target.thread_ts) == ("G0TESTGRP1", "", "")


@pytest.mark.parametrize(
    "raw",
    [
        "https://slack.com.evil.example/archives/C0TESTCH01/p1793892000000100",
        "https://evilslack.com/archives/C0TESTCH01/p1793892000000100",
        "http://example.slack.com/archives/C0TESTCH01/p1793892000000100",
        "https://example.slack.com/messages/C0TESTCH01/p1793892000000100",
        "https://example.slack.com/archives/not-an-id/p1793892000000100",
        "https://example.slack.com/archives/C0TESTCH01/pxyz",
        "general",
        "U0ALICE01",
    ],
)
def test_bad_targets_are_refused(raw: str) -> None:
    with pytest.raises(ValueError, match=r"\S"):
        parse_target(raw)


def test_bad_host_is_refused_before_any_slack_call() -> None:
    backend = _FakeSlack(_History([]))
    _out, err, code = _run(backend, "https://evilslack.com/archives/C0TESTCH01/p1793892000000100")
    assert code == 1
    assert "slack.com" in err
    assert backend.calls == []


# --- reading -----------------------------------------------------------------


def test_permalink_reads_n_before_and_n_after_the_anchor_newest_last() -> None:
    history = _History([_msg(f"1793892600.00000{i}", f"message {i}") for i in range(9)])
    backend = _FakeSlack(history)

    out, err, code = _run(backend, "https://example.slack.com/archives/D0TESTDM01/p1793892600000004", "--limit", "2")

    assert code == 0, err
    texts = [line.split(": ", 1)[1] for line in out.splitlines() if ": message" in line]
    assert texts == ["message 2", "message 3", "message 4", "message 5", "message 6"]
    anchor_line = next(line for line in out.splitlines() if line.endswith("message 4"))
    assert "(linked)" in anchor_line
    assert "Alice" in anchor_line


def test_after_window_pages_forward_and_keeps_the_messages_right_after_the_anchor() -> None:
    history = _History([_msg(f"1793892600.{i:06d}", f"message {i}") for i in range(450)])
    backend = _FakeSlack(history)

    out, err, code = _run(backend, CHANNEL, "--after", "1793892600.000010", "--limit", "3")

    assert code == 0, err
    texts = [line.split(": ", 1)[1] for line in out.splitlines() if ": message" in line]
    assert texts == ["message 11", "message 12", "message 13"]


def test_plain_channel_read_returns_the_newest_messages_oldest_first() -> None:
    history = _History([_msg(f"1793892600.00000{i}", f"message {i}") for i in range(6)])
    out, err, code = _run(_FakeSlack(history), CHANNEL, "--limit", "3")
    assert code == 0, err
    texts = [line.split(": ", 1)[1] for line in out.splitlines() if ": message" in line]
    assert texts == ["message 3", "message 4", "message 5"]


def test_thread_read_indents_replies_under_the_root() -> None:
    root = _msg("1793892600.000100", "root question", reply_count=2)
    replies = [root, _msg("1793892601.000100", "first reply"), _msg("1793892602.000100", "second reply")]
    backend = _FakeSlack(_History([root], {"1793892600.000100": replies}))

    out, err, code = _run(
        backend,
        "https://example.slack.com/archives/D0TESTDM01/p1793892600000100?thread_ts=1793892600.000100",
    )

    assert code == 0, err
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines[0].endswith("root question")
    assert not lines[0].startswith(" ")
    assert lines[1].startswith("    ")
    assert lines[1].endswith("first reply")
    assert lines[2].startswith("    ")
    assert lines[2].endswith("second reply")
    assert {call[0] for call in backend.calls} <= {"conversations.replies", "users.info"}


def test_text_markup_becomes_plain_text_and_files_are_listed_by_name() -> None:
    message = _msg(
        "1793892600.000100",
        "see <https://gitlab.example/mr/1|the MR> and <https://example.org> &amp; <@U0ALICE01>\nsecond line",
        files=[{"name": "report.pdf", "url_private": "https://files.example/secret"}],
    )
    out, err, code = _run(_FakeSlack(_History([message])), CHANNEL)
    assert code == 0, err
    assert "see https://gitlab.example/mr/1 and https://example.org & @Alice" in out
    assert "second line" in out
    assert "[file: report.pdf]" in out
    assert "files.example" not in out


def test_json_output_carries_utc_and_local_times() -> None:
    out, err, code = _run(_FakeSlack(_History([_msg("1793892600.000100", "hello")])), CHANNEL, "--json")
    assert code == 0, err
    [row] = json.loads(out)
    assert row["text"] == "hello"
    assert row["author"] == "Alice"
    assert row["utc"].endswith("Z")
    assert row["local"][-6:] == "+09:00"


def test_an_unreadable_thread_is_noted_without_failing_the_channel_read() -> None:
    root = _msg("1793892600.000100", "root", reply_count=3)
    out, err, code = _run(_FakeSlack(_History([root])), CHANNEL)
    assert code == 0, err
    assert "[thread unreadable: thread_not_found]" in out


def test_a_capped_after_window_says_it_is_not_the_messages_right_after() -> None:
    history = _History([_msg(f"1793892600.{i:06d}", f"message {i}") for i in range(30)])
    with patch("teatree.core.slack_read._PAGE", 5), patch("teatree.core.slack_read._MAX_AFTER_PAGES", 2):
        out, err, code = _run(_FakeSlack(history), CHANNEL, "--after", "1793892600.000001", "--limit", "3")
    assert code == 0, err
    assert "not the ones right after it" in err
    texts = [line.split(": ", 1)[1] for line in out.splitlines() if ": message" in line]
    assert texts == ["message 20", "message 21", "message 22"]


# --- refusals ----------------------------------------------------------------


def test_no_user_token_refuses_without_falling_back_to_the_bot() -> None:
    backend = _FakeSlack(_History([_msg("1793892600.000100", "hello")]), user_token="")

    out, err, code = _run(backend, CHANNEL)

    assert code == 1
    assert "user token" in err
    assert backend.calls == []
    assert out == ""


def test_channel_not_found_prints_the_exact_slack_error() -> None:
    backend = _FakeSlack(lambda _method, _params: {"ok": False, "error": "channel_not_found"})
    _out, err, code = _run(backend, CHANNEL)
    assert code == 1
    assert "conversations.history" in err
    assert "channel_not_found" in err
    assert CHANNEL in err


def test_missing_scope_names_the_scope_slack_asked_for() -> None:
    backend = _FakeSlack(lambda _method, _params: {"ok": False, "error": "missing_scope", "needed": "im:history"})
    _out, err, code = _run(backend, CHANNEL)
    assert code == 1
    assert "missing_scope" in err
    assert "im:history" in err


def test_limit_outside_one_to_hundred_is_refused() -> None:
    backend = _FakeSlack(_History([]))
    for bad in ("0", "101"):
        _out, err, code = _run(backend, CHANNEL, "--limit", bad)
        assert code == 1
        assert "--limit" in err
    assert backend.calls == []


# --- read-only and secrecy ---------------------------------------------------


def test_only_read_methods_are_called_and_always_with_the_user_token() -> None:
    root = _msg("1793892600.000100", "root", reply_count=1)
    replies = {"1793892600.000100": [root, _msg("1793892601.000100", "reply")]}
    history = _History([root, _msg("1793892602.000100", "later")], replies)
    backend = _FakeSlack(history)

    _out, err, code = _run(backend, "https://example.slack.com/archives/D0TESTDM01/p1793892600000100")

    assert code == 0, err
    assert backend.calls
    assert {method for method, _params, _token in backend.calls} <= READ_METHODS
    assert {token for _method, _params, token in backend.calls} == {USER_TOKEN}


def test_the_read_only_getter_refuses_a_write_method_before_it_reaches_slack() -> None:
    reached: list[str] = []

    def get(method: str, _params: dict[str, str | int]) -> dict[str, object]:
        reached.append(method)
        return {"ok": True}

    guarded = read_only_getter(get)
    for method in ("chat.postMessage", "reactions.add", "chat.update", "conversations.join"):
        with pytest.raises(SlackReadError, match="read-only"):
            guarded(method, {"channel": CHANNEL})
    assert reached == []
    assert (
        frozenset({"conversations.history", "conversations.replies", "conversations.info", "users.info"})
        == READ_METHODS
    )


def test_no_token_and_no_message_text_reach_output_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    ok = _FakeSlack(_History([_msg("1793892600.000100", "private words")]))
    refused = _FakeSlack(lambda _m, _p: {"ok": False, "error": "invalid_auth"})

    outputs = [_run(ok, CHANNEL), _run(refused, CHANNEL)]

    for out, err, _code in outputs:
        assert "SENTINEL" not in out
        assert "SENTINEL" not in err
    assert "SENTINEL" not in caplog.text
    assert "private words" not in caplog.text
    audit = [r.getMessage() for r in caplog.records if r.name == "teatree.core.management.commands.slack"]
    assert any(CHANNEL in line and "limit=25" in line and "caller=" in line for line in audit)


# --- CLI wiring --------------------------------------------------------------


def test_slack_group_lists_every_registered_subcommand() -> None:
    registered = {
        (item.name or (item.callback.__name__ if item.callback else "")).replace("_", "-")
        for item in SlackCommand.typer_app.registered_commands
        if item.name or item.callback
    }
    assert {name for name, _ in DJANGO_GROUPS["slack"].subcommands} == registered == {"read"}


def test_overlay_cli_forwards_slack_read_to_the_management_command(tmp_path: Path) -> None:
    app = OverlayAppBuilder(overlay_name="example", project_path=tmp_path).build()
    with patch("teatree.cli.overlay.managepy") as bridge:
        result = CliRunner().invoke(app, ["slack", "read", CHANNEL, "--limit", "5"])
    assert result.exit_code == 0, result.output
    assert bridge.call_args.args[1:] == ("slack", "read", CHANNEL, "--limit", "5")
