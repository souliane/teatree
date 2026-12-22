"""A tap names the card its buttons belong to: the card it sits on, or the card a copy of its buttons shows."""

from typing import Any

import pytest

from teatree.core.owner_question_message import OPTION_ACTION_PREFIX
from teatree.core.slack_read import SlackTarget
from teatree.loop.question_tap import parse_tap

CARD_CHANNEL = "C0ADMINCARDS"
CARD_TS = "1800000000.000100"
REMINDER_TS = "1800000000.000700"


def _payload(**extra: Any) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": "U0DEMOOWNER"},
        "channel": {"id": CARD_CHANNEL},
        "message": {"ts": REMINDER_TS},
        "actions": [{"action_id": f"{OPTION_ACTION_PREFIX}1", "value": "1", "text": {"text": "Yes"}}],
        **extra,
    }


def _copy(attachment: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(container={"type": "message_attachment", "message_ts": REMINDER_TS, "attachment_id": 1})
    payload["message"]["attachments"] = [
        {"id": 2, "from_url": "https://acme.slack.com/archives/C0OTHERCHAN/p1"},
        attachment,
    ]
    return payload


def test_a_tap_on_a_card_itself_is_matched_at_its_own_message_then_its_root() -> None:
    tap = parse_tap(_payload())

    assert tap is not None
    assert tap.copied_from is None
    assert tap.card_keys() == (CARD_CHANNEL, (REMINDER_TS, REMINDER_TS))


@pytest.mark.parametrize(
    "attachment",
    [
        {"id": 1, "from_url": f"https://acme.slack.com/archives/{CARD_CHANNEL}/p{CARD_TS.replace('.', '')}"},
        {"id": 1, "channel_id": CARD_CHANNEL, "ts": CARD_TS},
    ],
    ids=["by its link", "by its channel and id"],
)
def test_a_tap_on_a_copy_is_matched_at_the_card_the_copy_shows(attachment: dict[str, Any]) -> None:
    tap = parse_tap(_copy(attachment))

    assert tap is not None
    assert tap.copied_from == SlackTarget(channel=CARD_CHANNEL, ts=CARD_TS)
    assert tap.card_keys() == (CARD_CHANNEL, (CARD_TS,))


def test_a_copy_in_another_channel_than_its_card_matches_nothing() -> None:
    tap = parse_tap(_copy({"id": 1, "channel_id": "C0OTHERCHAN", "ts": CARD_TS}))

    assert tap is not None
    assert tap.card_keys() == ("", ())


def test_a_copy_that_names_no_card_matches_nothing_rather_than_the_message_it_sits_in() -> None:
    tap = parse_tap(_copy({"id": 1, "from_url": "https://example.com/elsewhere"}))

    assert tap is not None
    assert tap.copied_from == SlackTarget(channel="")
    assert tap.card_keys() == ("", ())
