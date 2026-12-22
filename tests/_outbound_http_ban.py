"""Bans real outbound HTTP at the transport and counts every refused request.

A guarded read swallows the raise, so the counter is what a test asserts on.
"""

from dataclasses import dataclass, field

import httpx
import pytest


@dataclass
class OutboundHttpBan:
    refused: list[str] = field(default_factory=list)

    @property
    def attempts(self) -> int:
        return len(self.refused)


def ban_outbound_http(monkeypatch: pytest.MonkeyPatch) -> OutboundHttpBan:
    ban = OutboundHttpBan()

    def _refuse(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        ban.refused.append(f"{request.method} {request.url}")
        msg = f"outbound HTTP is banned: {request.method} {request.url}"
        raise AssertionError(msg)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    return ban
