"""The owner-question button an interaction reports, the card those buttons belong to, and the option it names."""

from dataclasses import dataclass

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import recorded_options
from teatree.core.owner_question_message import OPTION_ACTION_PREFIX
from teatree.core.slack_read import SlackTarget, parse_target

#: Where an interaction reports a button that sits in a message's attachment: Slack's copy of a linked card.
_ATTACHMENT_CONTAINER = "message_attachment"


@dataclass(frozen=True, slots=True)
class Tap:
    user_id: str
    channel: str
    root_ts: str
    message_ts: str
    index: int
    label: str
    #: The card a copy of its buttons was tapped on, read from the copy; ``None`` for a tap on a card itself.
    copied_from: SlackTarget | None = None

    def card_keys(self) -> tuple[str, tuple[str, ...]]:
        """The channel and the message ids a card must be posted at to own this tap's buttons.

        A copy counts only in its card's own channel, so a card's link posted anywhere else answers nothing.
        """
        if self.copied_from is None:
            return self.channel, (self.message_ts, self.root_ts)
        return (self.channel, (self.copied_from.ts,)) if self.copied_from.channel == self.channel else ("", ())


def parse_tap(payload: dict) -> Tap | None:
    """The owner-question button *payload* reports, or ``None`` for any other interaction."""
    action = next(
        (a for a in payload.get("actions") or [] if str(a.get("action_id", "")).startswith(OPTION_ACTION_PREFIX)), None
    )
    message = payload.get("message") or {}
    value = str(action.get("value", "")) if action else ""
    if action is None or not value.isdigit():
        return None
    return Tap(
        user_id=str((payload.get("user") or {}).get("id", "")),
        channel=str((payload.get("channel") or {}).get("id", "")),
        root_ts=str(message.get("thread_ts") or message.get("ts") or ""),
        message_ts=str(message.get("ts") or ""),
        index=int(value),
        label=str((action.get("text") or {}).get("text", "")),
        copied_from=_copied_card(payload, message),
    )


def _copied_card(payload: dict, message: dict) -> SlackTarget | None:
    """The card a tapped attachment shows, by its link, else by the channel and id it names; ``None`` when unread."""
    container = payload.get("container") or {}
    if container.get("type") != _ATTACHMENT_CONTAINER:
        return None
    wanted = str(container.get("attachment_id", ""))
    attachments = [item for item in message.get("attachments") or [] if isinstance(item, dict)]
    shown = next((item for item in attachments if str(item.get("id", "")) == wanted), {})
    for link in (shown.get("from_url"), shown.get("original_url")):
        try:
            target = parse_target(str(link or ""))
        except ValueError:
            continue
        if target.ts:
            return target
    channel, ts = str(shown.get("channel_id") or ""), str(shown.get("ts") or "")
    return SlackTarget(channel=channel, ts=ts) if channel and ts else SlackTarget(channel="")


def tapped_label(question: DeferredQuestion, tap: Tap) -> str | None:
    """The label of the tapped option, or ``None`` when the card no longer offers it."""
    options = recorded_options(question.options_json)  # A producer may keep its own key in options_hash.
    if options is None or not (1 <= tap.index <= len(options)):
        return None
    label = str(options[tap.index - 1].get("label", ""))
    return label if label and label == tap.label else None
