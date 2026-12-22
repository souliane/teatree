"""A bot pinned to its owner takes input only from its configured owner, in the owner's configured DM.

Under the pin a backend that is not pinned keeps nothing; without the pin every input is kept, a dm_only profile's too.
"""

import pytest

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.backends.slack.bot import SlackBotBackend
from teatree.loop.owner_identity import OwnerDmOnly, reaches_the_answer_cycle
from teatree.types import RawAPIDict

OWNER, OWNER_DM = "UOWNERSELF", "DOWNERSELF"
COLLEAGUE, COLLEAGUE_DM, CHANNEL = "UCOLLEAGUE", "DCOLLEAGUE", "CTEAMROOM"
BOT_ITSELF = "BFACTORYBOT"


def _message(user: str, channel: str, **extra: object) -> RawAPIDict:
    channel_type = "im" if channel.startswith("D") else "channel"
    return {"type": "message", "channel_type": channel_type, "user": user, "channel": channel, "ts": "1.0", **extra}


def _reaction(user: str, channel: str) -> RawAPIDict:
    return {"type": "reaction_added", "user": user, "reaction": "eyes", "item": {"channel": channel, "ts": "1.0"}}


def _tap(user: str, channel: str) -> RawAPIDict:
    return {"type": "block_actions", "user": {"id": user}, "channel": {"id": channel}}


#: Each input with whether a dm_only bot keeps it: only its owner, in its owner's own DM.
INPUTS: dict[str, tuple[RawAPIDict, bool]] = {
    "owner-dm-message": (_message(OWNER, OWNER_DM), True),
    "owner-dm-reaction": (_reaction(OWNER, OWNER_DM), True),
    "owner-dm-tap": (_tap(OWNER, OWNER_DM), True),
    "owner-message-in-a-channel": (_message(OWNER, CHANNEL), False),
    "owner-mention-in-a-channel": ({**_message(OWNER, CHANNEL), "type": "app_mention"}, False),
    "owner-reaction-in-a-channel": (_reaction(OWNER, CHANNEL), False),
    "owner-tap-in-a-channel": (_tap(OWNER, CHANNEL), False),
    "colleague-dm-message": (_message(COLLEAGUE, COLLEAGUE_DM), False),
    "colleague-in-the-owner-dm": (_message(COLLEAGUE, OWNER_DM), False),
    "colleague-reaction-in-the-owner-dm": (_reaction(COLLEAGUE, OWNER_DM), False),
    "colleague-tap": (_tap(COLLEAGUE, COLLEAGUE_DM), False),
    "bot-post-in-the-owner-dm": (_message(OWNER, OWNER_DM, bot_id=BOT_ITSELF), False),
    "no-type": ({"user": OWNER, "channel": OWNER_DM}, False),
}


def _bot(*, pinned: bool, dm_only: bool = True, user_id: str = OWNER, dm_channel_id: str = OWNER_DM) -> SlackBotBackend:
    return SlackBotBackend(
        bot_token="xoxb-test",
        user_id=user_id,
        dm_channel_id=dm_channel_id,
        owner_dm_only=dm_only,
        pinned_to_owner=pinned,
    )


BACKENDS = {
    "pinned": lambda: _bot(pinned=True),
    "pinned-without-owner-id": lambda: _bot(pinned=True, user_id=""),
    "pinned-without-dm-id": lambda: _bot(pinned=True, dm_channel_id=""),
    "dm-only-profile": lambda: _bot(pinned=False),
    "full": lambda: _bot(pinned=False, dm_only=False),
    "noop": NoopMessagingBackend,
    "none": lambda: None,
}


def _kept(backend: str, given: str, *, pinned: bool) -> bool:
    if backend == "pinned":
        return INPUTS[given][1]
    if backend.startswith("pinned"):
        return False
    return not pinned


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize("backend", sorted(BACKENDS))
@pytest.mark.parametrize("given", sorted(INPUTS))
def test_the_listener_keeps_an_input_only_when_the_owner_dm_rule_admits_it(
    given: str, backend: str, *, pinned: bool
) -> None:
    item, _ = INPUTS[given]

    assert OwnerDmOnly(BACKENDS[backend]()).admits_before_disk(item, pinned=pinned) is _kept(
        backend, given, pinned=pinned
    )


@pytest.mark.parametrize(
    ("item", "mention", "user", "channel", "taken"),
    [
        pytest.param(_message(OWNER, OWNER_DM), False, OWNER, OWNER_DM, True, id="owner-dm"),
        pytest.param(_message(OWNER, OWNER_DM), True, OWNER, OWNER_DM, False, id="owner-dm-as-a-mention"),
        pytest.param(_message(OWNER, CHANNEL), False, OWNER, CHANNEL, False, id="owner-in-a-channel"),
        pytest.param(_message(COLLEAGUE, COLLEAGUE_DM), False, COLLEAGUE, COLLEAGUE_DM, False, id="colleague-dm"),
        pytest.param(_reaction(OWNER, OWNER_DM), False, OWNER, OWNER_DM, False, id="a-reaction-is-no-message"),
    ],
)
def test_a_pinned_answer_cycle_serves_only_the_owner_in_the_owner_dm(
    item: RawAPIDict, user: str, channel: str, *, mention: bool, taken: bool
) -> None:
    backend = _bot(pinned=True)

    assert reaches_the_answer_cycle(item, backend, mention=mention) is taken
    assert OwnerDmOnly(backend).admits_unit(user, channel) is (user == OWNER and channel == OWNER_DM)
    assert OwnerDmOnly(_bot(pinned=False)).admits_unit(user, channel) is True
    assert OwnerDmOnly(_bot(pinned=False, dm_only=False)).admits_unit(user, channel) is True
