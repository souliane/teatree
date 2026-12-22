"""Which account the factory's own reaction takes: the bot, unless the person's token stands in for a dm_only bot."""

import pytest

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.publishing.own_reactions import reacts_as_bot

CHANNEL = "C0REVIEWS01"


def _slack(*, owner_dm_only: bool, owners_token: bool) -> SlackBotBackend:
    return SlackBotBackend(
        bot_token="xoxb-bot",
        user_token="xoxp-user" if owners_token else "",
        user_id="U0ADMIN",
        dm_channel_id="D0SELF",
        owner_dm_only=owner_dm_only,
    )


@pytest.mark.parametrize(
    ("owner_dm_only", "owners_token", "channel", "as_bot"),
    [
        (False, True, CHANNEL, True),
        (True, True, CHANNEL, False),
        (True, True, "D0SELF", True),
        (True, False, CHANNEL, True),
    ],
)
def test_the_slack_backend_names_the_account(
    *, owner_dm_only: bool, owners_token: bool, channel: str, as_bot: bool
) -> None:
    assert reacts_as_bot(_slack(owner_dm_only=owner_dm_only, owners_token=owners_token), channel) is as_bot


def test_a_backend_that_cannot_tell_its_own_reactions_apart_keeps_the_bot() -> None:
    assert reacts_as_bot(NoopMessagingBackend(), CHANNEL) is True
