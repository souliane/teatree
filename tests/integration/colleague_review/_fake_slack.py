"""Slack's Web API at the HTTP seam of ``SlackBotBackend``: channel history and threads in, every write recorded."""

from dataclasses import dataclass, field

from teatree.types import RawAPIDict

OWNER_DM = "D0OWNERDM"
READ_METHODS = frozenset(
    {"conversations.history", "conversations.replies", "users.info", "chat.getPermalink", "reactions.get"}
)

type Params = dict[str, str | int]


@dataclass
class FakeSlack:
    bot_user_id: str
    owner_user_id: str
    history: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    replies: dict[tuple[str, str], list[RawAPIDict]] = field(default_factory=dict)
    writes: list[tuple[str, str, RawAPIDict]] = field(default_factory=list)
    reads: list[tuple[str, str, Params]] = field(default_factory=list)
    bots: set[str] = field(default_factory=set)

    def __call__(self, *_: object, **__: object) -> "FakeSlack":
        return self

    def post(self, method: str, *, token: str, json: RawAPIDict, idempotent: bool = True) -> RawAPIDict:
        del idempotent
        if method == "conversations.open":
            self.reads.append((method, token, {key: str(value) for key, value in json.items()}))
            return {"ok": True, "channel": {"id": OWNER_DM}}
        if method in READ_METHODS:
            return self.get(method, token=token, params={key: str(value) for key, value in json.items()})
        self.writes.append((method, token, json))
        return {"ok": True, "ts": f"1796000000.{len(self.writes):06d}", "channel": json.get("channel", "")}

    def post_with_header(self, method: str, *, token: str, json: RawAPIDict, header: str) -> tuple[RawAPIDict, str]:
        del method, json, header
        return {**self._whoami(token), "team_id": "T0TEAM"}, ""

    def get(self, method: str, *, token: str, params: Params) -> RawAPIDict:
        self.reads.append((method, token, params))
        channel = str(params.get("channel", ""))
        answers = {
            "conversations.history": lambda: self._messages(self._history(channel, str(params.get("latest") or ""))),
            "conversations.replies": lambda: self._messages(self._thread(channel, str(params.get("ts")))),
            "users.info": lambda: {"ok": True, "user": {"id": params.get("user"), "is_bot": self._is_bot(params)}},
            "auth.test": lambda: self._whoami(token),
            "chat.getPermalink": lambda: {"ok": True, "permalink": f"https://example.slack.com/archives/{channel}/p1"},
            "reactions.get": lambda: {"ok": True, "message": self._message(channel, str(params.get("timestamp")))},
        }
        answer = answers.get(method)
        return answer() if answer is not None else {"ok": False, "error": "unknown_method"}

    def _history(self, channel: str, latest: str) -> list[RawAPIDict]:
        """Newest first, as Slack answers; a ``latest`` read starts at that message."""
        messages = sorted(self.history.get(channel, []), key=lambda message: float(message["ts"]), reverse=True)
        return [message for message in messages if not latest or float(message["ts"]) <= float(latest)]

    def _thread(self, channel: str, ts: str) -> list[RawAPIDict]:
        """A thread's messages, its root first; a message nobody answered is a thread of itself, as Slack reads it."""
        if (channel, ts) in self.replies:
            return self.replies[channel, ts]
        root = next((message for message in self.history.get(channel, []) if message.get("ts") == ts), None)
        return [] if root is None else [{**root, "reply_count": 0}]

    def _message(self, channel: str, ts: str) -> RawAPIDict:
        found = next((message for message in self.history.get(channel, []) if message.get("ts") == ts), {})
        return {**found, "reactions": list(found.get("reactions", []))}

    def _is_bot(self, params: Params) -> bool:
        return str(params.get("user")) in {self.bot_user_id, *self.bots}

    @staticmethod
    def _messages(messages: list[RawAPIDict]) -> RawAPIDict:
        return {"ok": True, "messages": list(messages), "has_more": False}

    def _whoami(self, token: str) -> RawAPIDict:
        user = self.bot_user_id if token.startswith("xoxb-") else self.owner_user_id
        return {"ok": True, "user_id": user, "bot_id": "B0FACTORY"}

    def channel_writes(self, channel: str) -> list[tuple[str, RawAPIDict]]:
        return [(method, payload) for method, _token, payload in self.writes if payload.get("channel") == channel]
