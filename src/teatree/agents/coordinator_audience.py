"""The audience rule: each coordinator turn states who reads its reply, and the reply is written for them only."""

AUDIENCE_RULE = (
    "Bring nothing into this reply from a conversation with a different audience (another person's direct "
    "messages, another channel or its threads); write only what this audience may read."
)


def is_direct_message_channel(channel: str) -> bool:
    return channel.startswith("D")


def audience_lines(channel: str) -> tuple[str, ...]:
    """Who reads the reply posted in *channel*; nothing when the turn answers no message."""
    if not channel:
        return ()
    if is_direct_message_channel(channel):
        readers = f"the direct message {channel}: only the person who wrote it and the bot read it"
    else:
        readers = f"the shared channel {channel}: everyone who can read that channel reads it"
    return (f"AUDIENCE. Your reply goes to {readers}.", AUDIENCE_RULE)
