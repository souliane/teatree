"""A fake GitLab label-events endpoint and an explicit operator registry, for tests that run issue intake as t3-teatree."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from unittest.mock import patch

import httpx

from teatree.forge_client.pool.pool import PooledTransport
from teatree.ops.models import Operator
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.ticket_intake.intake_requester import _label_events, _system_notes

type Answer = list[dict] | Callable[[httpx.Request], httpx.Response]

OWNER = "alex.doe"
COLLEAGUE = "colleague"


def registry(owner: str = OWNER, *others: str, inactive: tuple[str, ...] = ()) -> None:
    Operator.objects.all().delete()
    if owner:
        Operator.objects.create(gitlab_handle=owner, role="admin", slack_id="U0OWNER", holds_merge_pool=True)
    for handle in others:
        Operator.objects.create(gitlab_handle=handle, slack_id=f"U0{handle.upper()}")
    for handle in inactive:
        Operator.objects.create(gitlab_handle=handle, slack_id="U0GONE", active=False)


def label_event(
    action: str,
    username: str | None,
    *,
    label: str | None = "backend",
    event_id: int = 1,
    at: str = "2026-10-01T00:00:00Z",
) -> dict:
    return {
        "id": event_id,
        "action": action,
        "created_at": at,
        "label": {"name": label} if label else None,
        "user": {"username": username} if username else None,
    }


def _credential_seam(*, credential: bool) -> AbstractContextManager[object]:
    if credential:
        return patch("teatree.ticket_intake.intake_requester._authoring_token", return_value="bot-token")
    return patch.object(DefaultOverlayConfig, "get_gitlab_token_for_remote", return_value="")


@contextmanager
def label_history(answer: Answer, *, credential: bool = True) -> Iterator[list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answer(request) if callable(answer) else httpx.Response(200, json=answer)

    pooled_request = PooledTransport.handle_request

    def route(transport: PooledTransport, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/resource_label_events"):
            return handle(request)
        return pooled_request(transport, request)

    _label_events.cache_clear()
    with _credential_seam(credential=credential), patch.object(PooledTransport, "handle_request", route):
        yield requests
    _label_events.cache_clear()


def assignment_note(assigned: str, by: str | None) -> dict:
    return {
        "system": True,
        "body": f"assigned to @{assigned}",
        "created_at": "2026-10-01T00:00:00Z",
        "author": {"username": by} if by else None,
    }


@contextmanager
def assignment_history(answer: Answer, *, credential: bool = True) -> Iterator[list[httpx.Request]]:
    """The issue's notes endpoint answers *answer*; every other request goes on to the real transport."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answer(request) if callable(answer) else httpx.Response(200, json=answer)

    pooled_request = PooledTransport.handle_request

    def route(transport: PooledTransport, request: httpx.Request) -> httpx.Response:
        return handle(request) if request.url.path.endswith("/notes") else pooled_request(transport, request)

    _system_notes.cache_clear()
    with _credential_seam(credential=credential), patch.object(PooledTransport, "handle_request", route):
        yield requests
    _system_notes.cache_clear()
