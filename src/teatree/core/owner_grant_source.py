"""Whether a quote is in the factory's own record of its source."""

from teatree.core.models.pending_chat_injection import PendingChatInjection

SLACK_PREFIX = "slack:"
#: Who a grant the Slack listener records is recorded by, before the owner's Slack id.
LISTENER_PREFIX = "slack-listener:"


def slack_source(channel: str, ts: str) -> str:
    return f"{SLACK_PREFIX}{channel}:{ts}"


def quote_in_record(source: str, quote: str) -> bool:
    if not source.startswith(SLACK_PREFIX):
        return False
    channel, _, ts = source.removeprefix(SLACK_PREFIX).partition(":")
    wanted = " ".join(quote.split())
    texts = PendingChatInjection.objects.filter(channel=channel, slack_ts=ts).values_list("text", flat=True)
    return any(wanted in " ".join(text.split()) for text in texts)
