"""Records every request that reaches the httpx transport, so a refusal is proved at the wire, not at a call site."""

from collections.abc import Callable

import httpx
import pytest

type Answer = Callable[[httpx.Request], httpx.Response]

FORGE_HOST = "gitlab.com"
OTHER_HOST_URL = "https://other-host.example/collect"

URL_NOT_ON_THE_FORGE = "https://gitlab.com.other-host.example/example-group/example-product/-/merge_requests/12"


def empty_object(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={}, request=request)


def redirecting_the_forge_to(location: str) -> Answer:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == FORGE_HOST:
            return httpx.Response(302, headers={"Location": location}, request=request)
        return empty_object(request)

    return answer


def tap_wire(monkeypatch: pytest.MonkeyPatch, answer: Answer = empty_object) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handle(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answer(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return sent
