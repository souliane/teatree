"""Read-only Slack message reads behind ``t3 <overlay> slack read``.

Maps a channel/DM id or a Slack permalink to its messages and renders them as
plain text. Everything here goes through one getter wrapped by
:func:`read_only_getter`, which admits only :data:`READ_METHODS`; a write method
raises before it reaches Slack. The caller binds the getter to the overlay's
user token, so a DM reads exactly what the user sees in Slack.

Window semantics:

* a permalink anchors the read on its message: ``limit`` messages before it,
  the message itself, and ``limit`` after it;
* ``--before`` / ``--after`` bound the read by timestamp instead;
* a permalink carrying ``thread_ts`` (any reply's permalink) reads that thread
  through ``conversations.replies``; a thread root in a channel read is followed
  by its newest replies, indented;
* a bare id reads the newest ``limit`` messages.

``conversations.history`` returns newest first and pages back from ``latest``,
so the messages right *after* a timestamp are found by paging the whole range
(bounded) and keeping the oldest ones.
"""

import datetime as dt
import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from teatree.types import RawAPIDict, ts_seconds
from teatree.utils.url_slug import SlackPermalink

READ_METHODS = frozenset({"conversations.history", "conversations.replies", "conversations.info", "users.info"})

_CHANNEL_ID = re.compile(r"[CDG][A-Z0-9]{8,}")
_MARKUP = re.compile(r"<([^<>]+)>")
_PAGE = 200
_MAX_AFTER_PAGES = 10
_MAX_EXPANDED_THREADS = 20
_INDENT = "    "

type Getter = Callable[[str, dict[str, str | int]], RawAPIDict]
SlackTarget = SlackPermalink


class SlackReadError(RuntimeError):
    """A read Slack refused (or a method this reader will not call)."""

    def __init__(self, method: str, error: str, *, channel: str = "", needed: str = "") -> None:
        self.method = method
        self.error = error
        self.needed = needed
        where = f" for {channel}" if channel else ""
        scope = f" (needed scope: {needed}; add it to the user token's app and re-authorise)" if needed else ""
        super().__init__(f"{method} failed{where}: {error}{scope}")


@dataclass(frozen=True, slots=True)
class ReadWindow:
    limit: int = 25
    before: str = ""
    after: str = ""


@dataclass(slots=True)
class ReadMessage:
    ts: str
    author: str
    user: str
    text: str
    depth: int = 0
    linked: bool = False
    thread_ts: str = ""
    files: list[str] = field(default_factory=list)


def parse_target(raw: str) -> SlackTarget:
    """A channel/DM id or a Slack archive permalink."""
    value = raw.strip()
    if _CHANNEL_ID.fullmatch(value):
        return SlackTarget(channel=value)
    if (link := SlackPermalink.parse(value, allow_channel=True)) and _CHANNEL_ID.fullmatch(link.channel):
        return link
    msg = f"not a channel id (C…, D…, G…) or a Slack archive permalink: {raw!r}"
    raise ValueError(msg)


def read_only_getter(get: Getter) -> Getter:
    """Wrap *get* so only :data:`READ_METHODS` reach Slack and a refused read raises."""

    def guarded(method: str, params: dict[str, str | int]) -> RawAPIDict:
        if method not in READ_METHODS:
            raise SlackReadError(method, "refused: slack read is read-only")
        body = get(method, params)
        if not body.get("ok"):
            raise SlackReadError(
                method,
                str(body.get("error") or "unknown_error"),
                channel=str(params.get("channel") or params.get("user") or ""),
                needed=str(body.get("needed") or ""),
            )
        return body

    return guarded


def _dicts(value: object) -> list[RawAPIDict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _messages(body: RawAPIDict) -> list[RawAPIDict]:
    return _dicts(body.get("messages"))


def _cursor(body: RawAPIDict) -> str:
    meta = body.get("response_metadata")
    return str(meta.get("next_cursor") or "") if isinstance(meta, dict) else ""


def _ts(message: RawAPIDict) -> float:
    return ts_seconds(message.get("ts"))


def _history(get: Getter, channel: str, **params: str | int) -> list[RawAPIDict]:
    return _messages(get("conversations.history", {"channel": channel, **params}))


def _history_after(get: Getter, channel: str, span: tuple[str, str], limit: int, notes: list[str]) -> list[RawAPIDict]:
    """The *limit* messages right after ``span = (oldest, latest)`` (bounded paging over a newest-first API).

    When the page cap is hit, the pages read are the NEWEST ones, so the result is not
    the messages right after ``oldest``; a note says so instead of passing it off as such.
    """
    oldest, latest = span
    params: dict[str, str | int] = {"channel": channel, "oldest": oldest, "limit": _PAGE}
    if latest:
        params["latest"] = latest
    collected: list[RawAPIDict] = []
    for _ in range(_MAX_AFTER_PAGES):
        body = get("conversations.history", params)
        collected.extend(_messages(body))
        cursor = _cursor(body)
        if not body.get("has_more") or not cursor:
            break
        params = {**params, "cursor": cursor}
    else:
        notes.append(
            f"more than {_MAX_AFTER_PAGES * _PAGE} messages after {oldest}: the messages shown after it are not "
            "the ones right after it; pass a later --after ts"
        )
    return sorted(collected, key=_ts)[:limit]


def _thread(get: Getter, channel: str, thread_ts: str) -> list[RawAPIDict]:
    params: dict[str, str | int] = {"channel": channel, "ts": thread_ts, "limit": _PAGE}
    collected: list[RawAPIDict] = []
    for _ in range(_MAX_AFTER_PAGES):
        body = get("conversations.replies", params)
        collected.extend(_messages(body))
        cursor = _cursor(body)
        if not body.get("has_more") or not cursor:
            break
        params = {**params, "cursor": cursor}
    return sorted(collected, key=_ts)


def _around(messages: list[RawAPIDict], anchor: str, limit: int) -> list[RawAPIDict]:
    index = next((i for i, message in enumerate(messages) if message.get("ts") == anchor), None)
    if index is None:
        return messages[-limit:]
    return messages[max(0, index - limit) : index + limit + 1]


def _channel_roots(get: Getter, target: SlackTarget, window: ReadWindow, notes: list[str]) -> list[RawAPIDict]:
    n, channel = window.limit, target.channel
    if window.after:
        return _history_after(get, channel, (window.after, window.before), n, notes)
    if window.before:
        return sorted(_history(get, channel, latest=window.before, limit=n), key=_ts)
    if target.ts:
        before = _history(get, channel, latest=target.ts, inclusive="true", limit=n + 1)
        after = _history_after(get, channel, (target.ts, ""), n, notes)
        by_ts = {str(m.get("ts")): m for m in [*before, *after]}
        return sorted(by_ts.values(), key=_ts)
    return sorted(_history(get, channel, limit=n), key=_ts)


class _Renderer:
    """Turns raw Slack messages into :class:`ReadMessage` rows, resolving names once per call."""

    def __init__(self, get: Getter) -> None:
        self._get = get
        self._names: dict[str, str] = {}

    def name(self, user: str) -> str:
        if user not in self._names:
            try:
                info = self._get("users.info", {"user": user}).get("user")
            except SlackReadError:
                info = None
            profile = info.get("profile") if isinstance(info, dict) else None
            names = [
                profile.get("display_name") if isinstance(profile, dict) else "",
                profile.get("real_name") if isinstance(profile, dict) else "",
                info.get("name") if isinstance(info, dict) else "",
            ]
            self._names[user] = next((str(n) for n in names if n), user)
        return self._names[user]

    def _markup(self, match: re.Match[str]) -> str:
        inner = match.group(1)
        target, _, label = inner.partition("|")
        if target.startswith("@"):
            return f"@{self.name(target[1:])}"
        if target.startswith("#"):
            return f"#{label or target[1:]}"
        if target.startswith("!"):
            return label or f"@{target[1:].split('^')[0]}"
        return target

    def text(self, raw: str) -> str:
        return html.unescape(_MARKUP.sub(self._markup, raw))

    def row(self, message: RawAPIDict, *, depth: int, anchor: str) -> ReadMessage:
        user = str(message.get("user") or "")
        bot = message.get("bot_profile")
        author = (
            self.name(user)
            if user
            else str(message.get("username") or (bot.get("name") if isinstance(bot, dict) else "") or "unknown")
        )
        files = [f"file: {f.get('name') or f.get('title') or 'unnamed'}" for f in _dicts(message.get("files"))]
        files += [
            f"attachment: {a.get('title') or a.get('fallback') or 'untitled'}"
            for a in _dicts(message.get("attachments"))
        ]
        ts = str(message.get("ts") or "")
        return ReadMessage(
            ts=ts,
            author=author,
            user=user,
            text=self.text(str(message.get("text") or "")),
            depth=depth,
            linked=bool(anchor) and ts == anchor,
            thread_ts=str(message.get("thread_ts") or ""),
            files=files,
        )


def read_messages(
    get: Getter, target: SlackTarget, window: ReadWindow, notes: list[str] | None = None
) -> list[ReadMessage]:
    """The messages *target* and *window* select, oldest first, thread replies after their root.

    Anything the caller should know about the window (a truncated read) is appended to *notes*.
    """
    notes = [] if notes is None else notes
    render = _Renderer(get)
    thread_ts = target.thread_ts
    if thread_ts:
        thread = _thread(get, target.channel, thread_ts)
        root = [m for m in thread if m.get("ts") == thread_ts]
        replies = [m for m in thread if m.get("ts") != thread_ts]
        if target.ts and target.ts != thread_ts:
            replies = _around(replies, target.ts, window.limit)
        else:
            replies = replies[-window.limit :]
        return [render.row(m, depth=0, anchor=target.ts) for m in root] + [
            render.row(m, depth=1, anchor=target.ts) for m in replies
        ]
    rows: list[ReadMessage] = []
    expanded = 0
    for root in _channel_roots(get, target, window, notes):
        rows.append(render.row(root, depth=0, anchor=target.ts))
        root_ts = str(root.get("ts") or "")
        if not root.get("reply_count") or root.get("thread_ts", root_ts) != root_ts:
            continue
        if expanded >= _MAX_EXPANDED_THREADS:
            rows[-1].files.append(f"thread: {root.get('reply_count')} replies, read them through the thread permalink")
            continue
        expanded += 1
        try:
            thread = _thread(get, target.channel, root_ts)
        except SlackReadError as exc:
            rows[-1].files.append(f"thread unreadable: {exc.error}")
            continue
        replies = [m for m in thread if m.get("ts") != root_ts]
        rows.extend(render.row(m, depth=1, anchor=target.ts) for m in replies[-window.limit :])
    return rows


def stamps(ts: str, zone: dt.tzinfo) -> tuple[str, str]:
    """``(ISO UTC, ISO in *zone*)`` for a Slack ``ts``."""
    moment = dt.datetime.fromtimestamp(ts_seconds(ts, strict=True), tz=dt.UTC).replace(microsecond=0)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ"), moment.astimezone(zone).isoformat()


def render_text(rows: list[ReadMessage], zone: dt.tzinfo) -> str:
    """One block per message: ``<UTC> <local> <author>: <text>``, replies indented, files by name."""
    blocks: list[str] = []
    for row in rows:
        indent = _INDENT * row.depth
        utc, local = stamps(row.ts, zone)
        marker = " (linked)" if row.linked else ""
        lines = row.text.splitlines() or [""]
        block = [f"{indent}{utc} {local} {row.author}{marker}: {lines[0]}"]
        block += [f"{indent}{_INDENT}{line}" for line in lines[1:]]
        block += [f"{indent}{_INDENT}[{label}]" for label in row.files]
        blocks.append("\n".join(block))
    return "\n\n".join(blocks)


def render_json(rows: list[ReadMessage], zone: dt.tzinfo) -> list[dict[str, object]]:
    return [
        {
            "ts": row.ts,
            "utc": stamps(row.ts, zone)[0],
            "local": stamps(row.ts, zone)[1],
            "author": row.author,
            "user": row.user,
            "text": row.text,
            "depth": row.depth,
            "linked": row.linked,
            "thread_ts": row.thread_ts,
            "files": row.files,
        }
        for row in rows
    ]


__all__ = [
    "READ_METHODS",
    "ReadMessage",
    "ReadWindow",
    "SlackReadError",
    "SlackTarget",
    "parse_target",
    "read_messages",
    "read_only_getter",
    "render_json",
    "render_text",
]
