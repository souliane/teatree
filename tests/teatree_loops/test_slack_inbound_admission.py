"""The listener asks the owner-DM rule before it keeps an input; a company listener keeps hearing Slack.

A dropped input leaves no queue line, no dedup memo, no wake and no drop report. Without the pin every input is
kept and no backend is built to judge it; under the pin a rule that cannot judge keeps nothing.
"""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.receiver import DeliveredEvents, DeliveryContext, QueuePaths, deliver_event
from teatree.deployment_mode import MODE_SETTING, SLACK_OWNER_DM_ONLY_SETTING
from teatree.loops import slack_inbound
from tests.test_deployment_mode import deployed

OWNER, OWNER_DM, COLLEAGUE, COLLEAGUE_DM = "UOWNERSELF", "DOWNERSELF", "UCOLLEAGUE", "DCOLLEAGUE"
OWNER_SAYS = {"type": "message", "channel_type": "im", "user": OWNER, "channel": OWNER_DM, "ts": "1.0"}
COLLEAGUE_SAYS = {"type": "message", "channel_type": "im", "user": COLLEAGUE, "channel": COLLEAGUE_DM, "ts": "2.0"}


def _refuse(_overlay: str, _item: dict) -> bool:
    msg = "the rule cannot judge"
    raise RuntimeError(msg)


RULES: dict[str, Callable[[str, dict], bool] | None] = {
    "no-rule": None,
    "keeps": lambda _overlay, _item: True,
    "drops": lambda _overlay, _item: False,
    "raises": _refuse,
}


@pytest.mark.parametrize(("rule", "kept"), [("no-rule", True), ("keeps", True), ("drops", False), ("raises", False)])
def test_an_input_the_rule_drops_leaves_no_trace_before_the_disk(rule: str, *, kept: bool, tmp_path: Path) -> None:
    queues = QueuePaths(events=tmp_path / "events.jsonl", reactions=tmp_path / "reactions.jsonl")
    seen, on_event, on_dropped = DeliveredEvents(), MagicMock(), MagicMock()
    context = DeliveryContext(
        queues=queues, identity=None, on_event=on_event, seen=seen, on_dropped=on_dropped, admits=RULES[rule]
    )

    delivered = deliver_event("example", dict(OWNER_SAYS), context=context)

    assert (delivered, queues.events.is_file(), bool(seen.events), on_event.called) == (kept, kept, kept, kept)
    on_dropped.assert_not_called()


def _pinned_bot() -> SlackBotBackend:
    return SlackBotBackend(bot_token="xoxb-test", user_id=OWNER, dm_channel_id=OWNER_DM, pinned_to_owner=True)


def _dm_only_bot() -> SlackBotBackend:
    return SlackBotBackend(bot_token="xoxb-test", user_id=OWNER, dm_channel_id=OWNER_DM, owner_dm_only=True)


def _full_bot() -> SlackBotBackend:
    return SlackBotBackend(bot_token="xoxb-test", user_id=OWNER, dm_channel_id=OWNER_DM)


def _no_backend() -> None:
    msg = "the credential store is unreadable"
    raise RuntimeError(msg)


@pytest.mark.parametrize(
    ("env", "backend", "item", "verdict"),
    [
        pytest.param({}, _full_bot, COLLEAGUE_SAYS, True, id="company-full-bot-keeps-a-colleague"),
        pytest.param({}, lambda: None, COLLEAGUE_SAYS, True, id="company-no-backend-keeps"),
        pytest.param({}, _no_backend, COLLEAGUE_SAYS, True, id="company-unbuildable-backend-keeps"),
        pytest.param({}, _dm_only_bot, COLLEAGUE_SAYS, True, id="company-dm-only-bot-keeps-a-colleague"),
        pytest.param({SLACK_OWNER_DM_ONLY_SETTING: "0"}, _full_bot, OWNER_SAYS, False, id="pinned-full-bot-drops"),
        pytest.param({SLACK_OWNER_DM_ONLY_SETTING: "on"}, lambda: None, OWNER_SAYS, False, id="pinned-no-backend"),
        pytest.param({SLACK_OWNER_DM_ONLY_SETTING: " "}, _full_bot, COLLEAGUE_SAYS, True, id="blank-is-no-pin"),
        pytest.param({MODE_SETTING: "personal"}, _pinned_bot, OWNER_SAYS, True, id="personal-keeps-the-owner"),
        pytest.param({MODE_SETTING: "personal"}, _pinned_bot, COLLEAGUE_SAYS, False, id="personal-drops-a-colleague"),
        pytest.param({MODE_SETTING: "personal"}, _dm_only_bot, OWNER_SAYS, False, id="personal-unpinned-bot-drops"),
        pytest.param({MODE_SETTING: "personal"}, _full_bot, OWNER_SAYS, False, id="personal-full-bot-drops"),
        pytest.param({MODE_SETTING: "personl"}, _full_bot, OWNER_SAYS, False, id="unreadable-mode-pins"),
        pytest.param({MODE_SETTING: "personal"}, _no_backend, OWNER_SAYS, None, id="personal-unbuildable-raises"),
    ],
)
def test_the_listener_rule_keeps_company_slack_and_only_the_owner_under_the_pin(
    env: dict[str, str], backend: Callable[[], SlackBotBackend | None], item: dict, *, verdict: bool | None
) -> None:
    with deployed(env), patch.object(slack_inbound, "messaging_from_overlay", side_effect=lambda _name: backend()):
        if verdict is None:
            with pytest.raises(RuntimeError):
                slack_inbound.admits_slack_input("example", dict(item))
        else:
            assert slack_inbound.admits_slack_input("example", dict(item)) is verdict
