"""The overlay suite's refusal to reach a real service, and the record that fails a test whose code swallowed one."""

from dataclasses import dataclass, field
from typing import NoReturn

import httpx
import pytest

from teatree.backends.slack.http import SlackHttpClient

NOTIFIER_REFUSAL = "overlay tests never reach Slack: mock the notifier the test is about"
SLACK_REFUSAL = "overlay tests never reach Slack: inject a fake poster"
SECRET_REFUSAL = "overlay tests never read a real secret: inject the fetch the test is about"

type Refusal = tuple[str, bool]

REFUSED_HOSTS: dict[str, Refusal] = {
    "slack.com": (SLACK_REFUSAL, True),
}


class RealServiceRefusedError(RuntimeError):
    pass


@dataclass
class Refusals:
    seen: list[str] = field(default_factory=list)

    def refuse(self, message: str, *, recorded: bool) -> NoReturn:
        if recorded:
            self.seen.append(message)
        raise RealServiceRefusedError(message)

    def assert_none_left(self) -> None:
        if self.seen:
            msg = "code under test swallowed a refused real-service call: " + "; ".join(self.seen)
            raise AssertionError(msg)


def install_real_service_guard(monkeypatch: pytest.MonkeyPatch, *, guard_slack_client: bool = True) -> Refusals:
    refusals = Refusals()

    def refuse_notifier(*_args: object, **_kwargs: object) -> NoReturn:
        refusals.refuse(NOTIFIER_REFUSAL, recorded=False)

    def refuse_secret(*_args: object, **_kwargs: object) -> NoReturn:
        refusals.refuse(SECRET_REFUSAL, recorded=True)

    def refuse_host(request: httpx.Request) -> None:
        for suffix, (message, recorded) in REFUSED_HOSTS.items():
            if request.url.host.endswith(suffix):
                refusals.refuse(message, recorded=recorded)

    real_sync = httpx.HTTPTransport.handle_request
    real_async = httpx.AsyncHTTPTransport.handle_async_request

    def guarded_sync(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        refuse_host(request)
        return real_sync(self, request)

    async def guarded_async(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        refuse_host(request)
        return await real_async(self, request)

    for method in ("_post_response", "get") if guard_slack_client else ():
        monkeypatch.setattr(SlackHttpClient, method, refuse_notifier)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async)
    monkeypatch.setattr("teatree.forge_writer.secret_fetch.run_bounded_group", refuse_secret)
    return refusals
