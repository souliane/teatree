"""Slack archive links and mention markup shared across component boundaries."""

import re
from dataclasses import dataclass
from typing import TypeGuard

SLACK_USER_ID_RE = re.compile(r"[UW][A-Z0-9]{6,}")
_LEADING_MENTION = re.compile(r"^\s*<@[A-Z0-9_]+(?:\|[^>]*)?>[\s,:;]*")


def is_slack_user_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and SLACK_USER_ID_RE.fullmatch(value) is not None


def without_bot_mention(message: str) -> str:
    """Strip the leading Slack address from a message before reading its words."""
    return _LEADING_MENTION.sub("", message, count=1)


def slack_permalink(channel_id: str, ts: str, thread_ts: str = "") -> str:
    if not channel_id or not ts:
        return ""
    link = f"https://slack.com/archives/{channel_id}/p{ts.replace('.', '')}"
    return f"{link}?thread_ts={thread_ts}&cid={channel_id}" if thread_ts and thread_ts != ts else link


@dataclass(frozen=True, slots=True)
class SlackMessage:
    channel: str
    ts: str
    thread_ts: str = ""
    permalink: str = ""

    @property
    def link(self) -> str:
        return self.permalink or slack_permalink(self.channel, self.ts, self.thread_ts)

    @property
    def mrkdwn(self) -> str:
        link = self.link
        return f"<{link}|message>" if link else f"message in {self.channel}: no link, Slack gave no timestamp"
