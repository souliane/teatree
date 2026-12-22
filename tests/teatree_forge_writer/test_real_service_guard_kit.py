"""A test on this host reaches no real Slack, GitLab or secret, and a refusal that code under test swallowed fails the test."""

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from teatree.backends.http_retry import SimpleRetryTransport
from teatree.backends.slack.http import SlackHttpClient
from teatree.forge_writer.ledger import Caller, Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.secret_fetch import fetch_secret
from teatree.forge_writer.slack_log import SlackLog, fetch_slack_token
from tests._real_service_guard_kit import RealServiceRefusedError, Refusals
from tests._session_resource_guard import ForgeReachedError

SLACK_URL = "https://slack.com/api/chat.postMessage"
GITLAB_URL = "https://gitlab.com/api/v4/user"
NEVER_SLACK = "never reach Slack"
NEVER_SECRET = "never read a real secret"
MARKER_GCLOUD = '#!/bin/sh\necho "$@" >> "$MARKER_GCLOUD_LOG"\necho marker-secret\n'


@pytest.fixture
def marker_gcloud_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "bin" / "gcloud"
    script.parent.mkdir()
    script.write_text(MARKER_GCLOUD, encoding="utf-8")
    script.chmod(0o755)
    log = tmp_path / "gcloud.log"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("MARKER_GCLOUD_LOG", str(log))
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    return log


def _async_post(url: str) -> httpx.Response:
    async def post() -> httpx.Response:
        async with httpx.AsyncClient() as client:
            return await client.post(url, json={})

    return asyncio.run(post())


REFUSED_CALLS = {
    "a raw post to slack": (lambda: httpx.post(SLACK_URL, json={}), NEVER_SLACK, True),
    "an async post to slack": (lambda: _async_post(SLACK_URL), NEVER_SLACK, True),
    "the slack client": (
        lambda: SlackHttpClient().post("chat.postMessage", token=uuid4().hex, json={}, idempotent=False),
        NEVER_SLACK,
        False,
    ),
    "the writer's slack token": (fetch_slack_token, NEVER_SECRET, True),
    "any secret": (lambda: fetch_secret("any-secret"), NEVER_SECRET, True),
}

FORGE_CALLS = {
    "a gitlab request": lambda: httpx.get(GITLAB_URL),
    "an async gitlab request": lambda: _async_post(GITLAB_URL),
}


@pytest.mark.parametrize(("call", "message", "recorded"), REFUSED_CALLS.values(), ids=REFUSED_CALLS)
def test_a_call_to_a_real_service_is_refused_before_it_leaves(
    call: Callable[[], object], message: str, *, recorded: bool, marker_gcloud_log: Path, no_real_services: Refusals
) -> None:
    with pytest.raises(RealServiceRefusedError, match=message):
        call()

    assert marker_gcloud_log.read_text(encoding="utf-8") == ""
    assert len(no_real_services.seen) == int(recorded)
    no_real_services.seen.clear()


@pytest.mark.parametrize("call", FORGE_CALLS.values(), ids=FORGE_CALLS)
def test_a_forge_request_is_refused_by_the_session_forge_guard_and_recorded_for_its_test(
    call: Callable[[], object], request: pytest.FixtureRequest
) -> None:
    attempts: list[str] = request.getfixturevalue("_forge_attempts")

    with pytest.raises(ForgeReachedError, match=r"gitlab\.com"):
        call()

    assert attempts == ["a connection to gitlab.com"]
    attempts.clear()


def test_a_retry_back_off_on_the_real_clock_is_refused_in_this_session_too(request: pytest.FixtureRequest) -> None:
    attempts: list[str] = request.getfixturevalue("_forge_attempts")

    def overloaded() -> httpx.Response:
        return httpx.Response(503, request=httpx.Request("GET", "https://example.invalid/"))

    with pytest.raises(ForgeReachedError, match=r"a retry back-off of 0\.5s on the real clock"):
        SimpleRetryTransport(env_prefix="PROBE", max_retries=1, backoff_base=0.5).run(overloaded, idempotent=True)

    assert attempts == ["a retry back-off of 0.5s on the real clock"]
    attempts.clear()


def test_a_refusal_that_code_under_test_swallowed_fails_the_test_unless_the_test_took_it(
    no_real_services: Refusals,
) -> None:
    for call in (lambda: httpx.post(SLACK_URL, json={}), lambda: fetch_secret("any-secret")):
        with contextlib.suppress(Exception):
            call()

    with pytest.raises(AssertionError) as left:
        no_real_services.assert_none_left()
    assert NEVER_SLACK in str(left.value)
    assert NEVER_SECRET in str(left.value)

    no_real_services.seen.clear()
    no_real_services.assert_none_left()


@pytest.mark.usefixtures("write_log_channel")
def test_the_writers_slack_line_swallows_its_refused_secret_read_and_the_record_keeps_it(
    tmp_path: Path, marker_gcloud_log: Path, no_real_services: Refusals
) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    reservation = ledger.reserve(
        project="example-group/example-product",
        item="merge_requests/7",
        kind="note",
        caller=Caller("r"),
        limits=WriteLimits(),
    )
    ledger.land(reservation.row_id, "https://gitlab.com/example-group/example-product/-/merge_requests/7#note_5150")

    SlackLog(ledger).announce()

    assert marker_gcloud_log.read_text(encoding="utf-8") == ""
    (refusal,) = no_real_services.seen
    assert NEVER_SECRET in refusal
    no_real_services.seen.clear()
