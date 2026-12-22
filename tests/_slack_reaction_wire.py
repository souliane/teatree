"""The Slack HTTP boundary for reaction tests: one message, answered per token the way Slack answers it."""

import copy
from dataclasses import dataclass, field
from typing import cast

import httpx

from teatree.types import RawAPIDict

IDENTITIES = {"Bearer xoxb-bot": "U0FACTORYBOT", "Bearer xoxp-user": "U0ADMIN"}


@dataclass
class FakeSlackWire:
    ts: str
    message: RawAPIDict = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    reads: int = 0
    refuse_add: str = ""

    def __post_init__(self) -> None:
        self.message = {"type": "message", "user": "U0ADMIN", "ts": self.ts, **self.message}

    def __call__(self, url: str, **kwargs: object) -> httpx.Response:
        method = url.rsplit("/", 1)[-1]
        caller = IDENTITIES[cast("dict[str, str]", kwargs["headers"])["Authorization"]]
        sent = cast("dict[str, str]", kwargs.get("json") or {})
        body: RawAPIDict = {"ok": True}
        if method == "auth.test":
            body = {"ok": True, "user_id": caller}
        elif method == "conversations.history":
            body = {"ok": True, "messages": [copy.deepcopy(self.message)]}
        elif method == "reactions.get":
            self.reads += 1
            body = {"ok": True, "message": copy.deepcopy(self.message)}
        elif method == "reactions.add":
            self.calls.append((method, caller))
            if self.refuse_add:
                body = {"ok": False, "error": self.refuse_add}
            else:
                self.message.setdefault("reactions", []).append({"name": sent["name"], "users": [caller]})
        elif method == "reactions.remove":
            self.calls.append((method, caller))
            before = self.message.get("reactions", [])
            kept = [r for r in before if not (r["name"] == sent["name"] and caller in r["users"])]
            body = {"ok": len(kept) < len(before)}
            self.message["reactions"] = kept
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    def reactors(self, emoji: str | None = None) -> list[str]:
        return [user for r in self.message.get("reactions", []) if emoji in {None, r["name"]} for user in r["users"]]

    def scanned(self) -> RawAPIDict:
        return copy.deepcopy(self.message)
