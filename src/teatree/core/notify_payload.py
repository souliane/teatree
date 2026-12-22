"""What a notification says: the outgoing text and blocks, shaped before ``teatree.core.notify`` sends them."""

from teatree.core.notify_types import NotifyKind
from teatree.slack_mrkdwn import normalize_slack_message, slack_linkify
from teatree.types import RawAPIDict


def maybe_linkify(text: str) -> str:
    """Apply :func:`slack_linkify` using the active overlay's resolvers, if any.

    Failure to resolve the overlay or to query a resolver is non-fatal —
    notification routing must never crash a CLI turn. In that case the
    text is rewritten with no resolvers, which still converts
    ``[label](url)`` to ``<url|label>`` but leaves bare ``!N`` / ``#N``
    tokens as-is.
    """
    from teatree.core.overlay_loader import get_overlay

    try:
        overlay = get_overlay()
    except Exception:  # noqa: BLE001 — overlay resolution is best-effort; never crash a CLI turn
        return slack_linkify(text)
    return slack_linkify(
        text,
        mr_resolver=overlay.resolve_mr_token,
        issue_resolver=overlay.resolve_issue_token,
    )


def format_notification(text: str, kind: NotifyKind) -> str:
    """Prefix the DM with a kind marker for easy scan-reading on mobile; a question card is sent as rendered."""
    if kind is NotifyKind.QUESTION:
        return text
    prefix = {
        NotifyKind.ANSWER: ":speech_balloon: *answer*",
        NotifyKind.INFO: ":information_source: *info*",
    }[kind]
    return f"{prefix}\n{normalize_slack_message(text)}"


def mention_of(user_id: str) -> str:
    """The one explicit mention of a person; nothing when no person is known."""
    return f"<@{user_id}>" if user_id else ""


def owner_question_payload(
    text: str, blocks: list[RawAPIDict] | None, user_id: str
) -> tuple[str, list[RawAPIDict] | None]:
    """Put the admin's mention at the head of a question, in the text and in its first block."""
    if not user_id:
        return text, blocks
    mention = mention_of(user_id)
    if mention not in text:
        text = f"{mention} {text}"
    if not blocks or mention in repr(blocks):
        return text, blocks

    first = blocks[0]
    first_text = first.get("text")
    if (
        first.get("type") == "section"
        and isinstance(first_text, dict)
        and first_text.get("type") == "mrkdwn"
        and isinstance(first_text.get("text"), str)
    ):
        return text, [{**first, "text": {**first_text, "text": f"{mention} {first_text['text']}"}}, *blocks[1:]]
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": mention}}, *blocks]
