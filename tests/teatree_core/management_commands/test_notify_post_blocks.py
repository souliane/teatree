"""``notify post`` carries a checkbox list through the one Slack egress, gated like its text.

Driven through ``call_command`` and the real ``SlackBotBackend``; only Slack's HTTP boundary is faked.
"""

import json
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import ConfigSetting, OnBehalfApproval, OperatorIdentity, SendAudit, ThreadBinding, Ticket
from teatree.core.models.operator_identity import verified_identity
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture

if TYPE_CHECKING:
    from teatree.backends.slack.http import SlackHttpClient

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

CHANNEL = "C0CHECKLIST"
BOT_USER, BOT_ID = "U0FACTORYBOT", "B0FACTORYBOT"
TS = "1795447000.000100"
LINE = "*Docs*: <https://gitlab.com/example-group/example-repo/-/merge_requests/1|example-repo !1>: merge"


def _item(*, ticked: bool, line: str = LINE) -> dict:
    option = {"text": {"type": "mrkdwn", "text": "done"}, "value": "done"}
    accessory: dict = {"type": "checkboxes", "action_id": "checklist:s1-docs-1", "options": [option]}
    if ticked:
        accessory["initial_options"] = [option]
    return {"type": "section", "text": {"type": "mrkdwn", "text": line}, "accessory": accessory}


class _SlackWire:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.thread = [{"ts": TS, "text": "(1/4) old text", "user": BOT_USER, "bot_id": BOT_ID}]

    def post(self, method: str, *, token: str, json: dict, idempotent: bool = True) -> dict:
        self.calls.append((method, json))
        return {"ok": True, "ts": TS, "channel": json.get("channel")}

    def post_with_header(self, method: str, *, token: str, json: dict, header: str) -> tuple[dict, str]:
        return {"ok": True, "user_id": BOT_USER, "bot_id": BOT_ID}, ""

    def get(self, method: str, *, token: str, params: dict) -> dict:
        if method == "conversations.replies":
            return {"ok": True, "messages": self.thread, "has_more": False}
        return {"ok": True, "channel": {"id": params.get("channel"), "is_ext_shared": False}}

    def sent(self, method: str) -> list[dict]:
        return [payload for name, payload in self.calls if name == method]


@pytest.fixture
def wire() -> Iterator[_SlackWire]:
    seed_forbidding_posture()
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{CHANNEL}"])
    backend = SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0SELF")
    fake = _SlackWire()
    backend._http = cast("SlackHttpClient", fake)
    targets = (
        "teatree.core.management.commands.notify.messaging_from_overlay",
        "teatree.core.management.commands.post.messaging_from_overlay",
    )
    user = get_user_model().objects.create_user(username="checklist-requester")
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle="checklist-requester")
    OperatorIdentity.objects.create(user=user, platform="slack", handle="U0ADMIN")
    ticket = Ticket.objects.create(requested_by="slack:U0ADMIN")
    ThreadBinding.bind(ticket=ticket, channel=CHANNEL, thread_ts=TS)
    with (
        patch(targets[0], return_value=backend),
        patch(targets[1], return_value=backend),
        verified_identity("slack:U0ADMIN"),
    ):
        yield fake


def _blocks_file(tmp_path: Path, blocks: list) -> str:
    path = tmp_path / "blocks.json"
    path.write_text(json.dumps(blocks), encoding="utf-8")
    return str(path)


def _call(*args: str) -> tuple[str, str, int]:
    out, err = StringIO(), StringIO()
    try:
        call_command(*args, stdout=out, stderr=err)
    except SystemExit as exc:
        return out.getvalue(), err.getvalue(), int(exc.code or 0)
    return out.getvalue(), err.getvalue(), 0


class TestNotifyPostCarriesACheckboxList:
    def test_the_blocks_reach_slack_with_the_text_as_fallback(self, wire: _SlackWire, tmp_path: Path) -> None:
        OnBehalfApproval.record(CHANNEL, "cli_notify_post", "U-OWNER")
        blocks = [_item(ticked=True)]

        _out, err, code = _call(
            "notify",
            "post",
            "--channel",
            CHANNEL,
            "--text",
            "(1/4) Checklist",
            "--blocks-file",
            _blocks_file(tmp_path, blocks),
        )

        assert (code, err) == (0, "")
        [payload] = wire.sent("chat.postMessage")
        assert payload["blocks"] == blocks
        assert payload["text"] == "(1/4) Checklist"

    def test_the_send_proxy_reads_every_text_inside_the_blocks(self, wire: _SlackWire, tmp_path: Path) -> None:
        OnBehalfApproval.record(CHANNEL, "cli_notify_post", "U-OWNER")

        _call(
            "notify",
            "post",
            "--channel",
            CHANNEL,
            "--text",
            "fallback",
            "--blocks-file",
            _blocks_file(tmp_path, [_item(ticked=False)]),
        )

        audit = SendAudit.objects.filter(destination=CHANNEL).latest("pk")
        assert "example-repo !1" in audit.payload_summary

    def test_blocks_a_redaction_would_change_are_refused_before_the_wire(
        self, wire: _SlackWire, tmp_path: Path
    ) -> None:
        OnBehalfApproval.record(CHANNEL, "cli_notify_post", "U-OWNER")
        blocks = [_item(ticked=False, line="the codename Bluebird")]

        with patch("teatree.core.send_proxy._redact_terms", return_value=["Bluebird"]):
            _out, err, code = _call(
                "notify",
                "post",
                "--channel",
                CHANNEL,
                "--text",
                "fallback",
                "--blocks-file",
                _blocks_file(tmp_path, blocks),
            )

        assert code != 0
        assert "exactly" in err
        assert wire.sent("chat.postMessage") == []

    def test_a_block_outside_the_checklist_allowlist_is_refused_with_exit_2(
        self, wire: _SlackWire, tmp_path: Path
    ) -> None:
        button = {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Go"}}]}

        _out, err, code = _call(
            "notify",
            "post",
            "--channel",
            CHANNEL,
            "--text",
            "fallback",
            "--blocks-file",
            _blocks_file(tmp_path, [button]),
        )

        assert code == 2
        assert "'button'" in err
        assert wire.calls == []

    def test_without_a_recorded_approval_nothing_is_posted(self, wire: _SlackWire, tmp_path: Path) -> None:
        _out, _err, code = _call(
            "notify",
            "post",
            "--channel",
            CHANNEL,
            "--text",
            "fallback",
            "--blocks-file",
            _blocks_file(tmp_path, [_item(ticked=False)]),
        )

        assert code == 2
        assert wire.sent("chat.postMessage") == []


class TestPostEditWithoutBlocks:
    def test_without_blocks_the_edit_stays_one_mrkdwn_section(self, wire: _SlackWire) -> None:
        OnBehalfApproval.record(CHANNEL, "cli_post_edit", "U-OWNER")

        _out, err, code = _call("post", "edit", "--channel", CHANNEL, "--ts", TS, "--text", "plain")

        assert (code, err) == (0, "")
        [payload] = wire.sent("chat.update")
        assert payload["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "plain"}}]
