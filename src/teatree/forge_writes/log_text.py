"""The one log line a forge write leaves in the log channel: its kind, repository, account, subject and run."""

import re
from dataclasses import dataclass

_FORGE_ITEM = re.compile(r"/(?P<path>[^/].*?)/-/(?P<kind>merge_requests|issues|work_items)/(?P<number>\d+)")
_MARK = {"merge_requests": "!", "issues": "#", "work_items": "#"}


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteLine:
    kind: str
    project: str
    run_id: str
    account: str = ""
    url: str = ""
    status: str = ""
    reason: str = ""


def _escaped(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _short(project: str) -> str:
    return project.rstrip("/").rsplit("/", 1)[-1] or "no project"


def _subject(url: str) -> str:
    """*url* as a Slack link named like ``widgets!12``; the url itself when it names no forge item."""
    if not url:
        return "no link"
    found = _FORGE_ITEM.search(url)
    if found is None:
        return f"<{url}>"
    return f"<{url}|{_short(found['path'])}{_MARK[found['kind']]}{found['number']}>"


def forge_write_line(write: WriteLine) -> str:
    who = f"{_escaped(write.kind)} {_escaped(_short(write.project))}"
    who += f" as {_escaped(write.account)}" if write.account else ""
    run_id, reason = _escaped(write.run_id), _escaped(write.reason)
    if write.status == "refused":
        return f"refused {who}: {reason} · run {run_id}"
    if write.status == "unconfirmed":
        return f"{who} · no answer came back ({reason}), it may have gone out · run {run_id}"
    if write.status == "reserved":
        return f"{who} · no outcome was recorded, it may have gone out · run {run_id}"
    line = f"{who} · {_subject(write.url)} · run {run_id}"
    return f"{line} · {reason}" if reason else line
