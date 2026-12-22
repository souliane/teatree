"""Secret Manager answers only for the bot's own entry, and the writer still sends what it admits on the product repositories."""

import json
from collections.abc import Iterator
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.views import bot_tokens
from tests._forge_writer_kit import health, raw_write, token_store_learns, writer_on_socket

BOT_ENTRY = "host-factory-gitlab-token"
BOT_TOKEN = "bot-token-canary"
MR = "merge_requests/7"
REPOSITORIES = ("example-product", "example-client", "example-translations")
ROUTES = {
    "note": ("POST", f"{MR}/notes"),
    "discussion": ("POST", f"{MR}/discussions"),
    "draft_note": ("POST", f"{MR}/draft_notes"),
    "publish_drafts": ("POST", f"{MR}/draft_notes/bulk_publish"),
    "note_edit": ("PUT", f"{MR}/notes/5"),
}


def _only_the_bots_entry(name: str) -> str:
    if name != BOT_ENTRY:
        msg = "gcloud exited 1 (permission_denied)"
        raise SecretUnreadableError(msg, "permission_denied")
    return BOT_TOKEN


@pytest.fixture(autouse=True)
def the_vm_service_account_reads_only_the_bots_entry() -> Iterator[None]:
    bot_tokens.cache_clear()
    with (
        pytest.MonkeyPatch.context() as patched,
        token_store_learns(),
    ):
        patched.setattr("teatree.forge_writer.tokens.fetch_secret", _only_the_bots_entry)
        yield
    bot_tokens.cache_clear()


@pytest.mark.parametrize("repository", REPOSITORIES)
@pytest.mark.parametrize("kind", ROUTES)
def test_each_comment_route_lands_on_each_product_repository_under_the_bots_token(repository: str, kind: str) -> None:
    method, route = ROUTES[kind]
    with writer_on_socket(tokens=bot_tokens()) as (path, seen, _answers):
        response = ForgeWriterRelay(path).send(method, f"projects/example-group%2F{repository}/{route}", {"body": "x"})

    assert response.status_code == 201
    (outbound,) = seen.gitlab
    assert outbound.headers["private-token"] == BOT_TOKEN
    assert [(entry.status, entry.kind, entry.project) for entry in seen.recorded] == [
        ("landed", kind, f"example-group/{repository}")
    ]


HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(("method", "route"), [("POST", "approve"), ("POST", "unapprove"), ("PUT", "merge")])
def test_approve_unapprove_and_merge_are_refused_by_name_recorded_and_never_sent(method: str, route: str) -> None:
    with writer_on_socket(tokens=bot_tokens()) as (path, seen, _answers):
        answer = raw_write(
            path,
            {
                "method": method,
                "endpoint": f"projects/example-group%2Fexample-product/{MR}/{route}",
                "payload": {"sha": HEAD.upper()},
            },
        )

    assert answer.status_code == 403
    assert f"{route} is refused on example-group/example-product" in answer.json()["refused"]
    assert seen.gitlab == []
    assert [(entry.kind, entry.status, entry.project, entry.head_sha) for entry in seen.recorded] == [
        (route, "refused", "example-group/example-product", None if route == "unapprove" else HEAD)
    ]


def test_a_project_whose_membership_cannot_be_read_is_refused_by_name_and_nothing_is_sent() -> None:
    def unreadable(url: str, **_: object) -> httpx.Response:
        no_route = "no route"
        raise httpx.ConnectError(no_route, request=httpx.Request("GET", url))

    with (
        writer_on_socket(tokens=bot_tokens()) as (path, seen, _answers),
        patch("teatree.forge_client.pool.api.get", unreadable),
        pytest.raises(ForgeWriterRefusedError, match=r"no write token for project .*could not be read"),
    ):
        ForgeWriterRelay(path).send("POST", f"projects/example-group%2Fsomething-else/{MR}/notes", {"body": "x"})

    assert seen.gitlab == []


def test_health_reports_the_bot_without_its_token() -> None:
    with writer_on_socket(tokens=bot_tokens()) as (path, _seen, _answers):
        ForgeWriterRelay(path).send("POST", f"projects/example-group%2Fexample-product/{MR}/notes", {"body": "x"})
        reported = health(path).json()

    assert (reported["readable"], reported["error_class"], reported["account"]) == (True, "", "factory-bot")
    assert reported["projects"] == ["example-group/example-product"]
    assert BOT_TOKEN not in json.dumps(reported)
