import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html import unescape
from unittest.mock import MagicMock, patch

import httpx
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse

from teatree.dash.views.base import NAV_ITEMS
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import REMOVED_VALUE
from teatree.secret_store.user_secret_ids import USER_KINDS
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError
from teatree.user_secrets.guides import guide_for

CANARY = "sk-ant-oat01-page-canary"
PAGE = "/dash/me/secrets/"


@contextmanager
def _service(code: int, body: dict[str, object]) -> Iterator[list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(code, json=body)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    with patch("teatree.user_secrets.token_check.http_client", return_value=client):
        yield seen


@contextmanager
def _gitlab(username: str) -> Iterator[list[str]]:
    seen: list[str] = []
    expiry = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    own = {"scopes": ["read_api", "read_repository", "write_repository"], "expires_at": expiry, "user_id": 3}

    def get(url: str, **_kwargs: object) -> httpx.Response:
        seen.append(url)
        body = own if url.endswith("/personal_access_tokens/self") else {"id": 3, "username": username}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    with patch("teatree.forge_client.pool.api.get", side_effect=get):
        yield seen


@contextmanager
def _writer() -> Iterator[MagicMock]:
    with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "1")) as put:
        yield put


class UserSecretsPageTestCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id="U0BOSS", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="amy", slack_id="U0AMY")
        invite("boss")
        invite("amy")
        self.amy = Operator.objects.get(gitlab_handle="amy")
        self.boss = Operator.objects.get(gitlab_handle="boss")
        self.client.force_login(self.amy.user)

    def plug(self, kind: str, label: str = "", value: str = CANARY, **extra: str) -> HttpResponse:
        return self.client.post(PAGE, {"kind": kind, "label": label, "value": value, **extra})


class TestWhoOpensThePage(UserSecretsPageTestCase):
    def test_an_operator_without_staff_opens_the_page_and_the_board_but_no_admin_page(self) -> None:
        assert not self.amy.user.is_staff
        assert self.client.get(PAGE).status_code == 200
        assert self.client.get(reverse("dash:loops")).status_code == 200
        assert self.client.get("/dash/vertex/").status_code == 302

    def test_the_page_is_the_active_my_secrets_tab_of_the_dashboard(self) -> None:
        response = self.client.get(PAGE)

        assert response.status_code == 200
        assert ("user-secrets", "My secrets") in NAV_ITEMS
        assert f'<a href="{PAGE}" aria-current="page">My secrets</a>' in response.content.decode()

    def test_an_admin_reaches_the_page_from_the_pages_beside_it(self) -> None:
        self.client.force_login(self.boss.user)

        response = self.client.get(reverse("dash:loops"))

        assert self.boss.user.is_staff
        assert response.status_code == 200
        assert f'<a href="{PAGE}">My secrets</a>' in response.content.decode()

    def test_the_page_lists_only_the_signed_in_persons_own_tokens(self) -> None:
        with _writer():
            own = UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")
            other = UserSecret.objects.plug(self.boss, "claude", "max", CANARY, by="boss")

        page = self.client.get(PAGE).content.decode()

        assert own.container_id in page
        assert other.container_id not in page

    def test_a_removal_is_confirmed_on_the_dashboard_page(self) -> None:
        with _writer():
            self.plug("claude", "max")
        row = UserSecret.objects.get()

        response = self.client.post(reverse("user-secret-remove", args=[row.pk]), follow=True)

        assert f"Removed {row.container_id}" in response.content.decode()

    def test_a_visitor_who_is_not_signed_in_is_sent_to_the_login(self) -> None:
        self.client.logout()
        response = self.client.get(PAGE)
        assert response.status_code == 302
        assert "/login/" in response.url

    def test_a_signed_in_user_without_an_operator_row_is_refused_on_a_page_that_says_what_to_do(self) -> None:
        self.client.force_login(get_user_model().objects.create_user(username="nobody"))
        for response in (self.client.get(PAGE), self.client.post(PAGE, {"kind": "gitlab", "value": CANARY})):
            page = unescape(response.content.decode())
            assert response.status_code == 404
            assert "t3 teatree operators invite <handle>" in page
            assert f'href="{reverse("dash:inbox")}"' in page
            assert CANARY not in page
            assert UserSecret.objects.count() == 0


class TestPlugging(UserSecretsPageTestCase):
    def test_every_kind_reads_missing_before_anything_is_plugged(self) -> None:
        response = self.client.get(PAGE)
        assert response.content.decode().count("<span>Missing</span>") == len(USER_KINDS)

    def test_the_handle_comes_from_the_signed_in_operator_never_from_the_form(self) -> None:
        with _writer() as put:
            response = self.plug("claude", "max", handle="boss")

        assert response.status_code == 302
        assert put.call_args.args == ("claude", "amy", "max", CANARY)
        assert UserSecret.objects.get().operator == self.amy

    def test_claude_takes_as_many_labels_as_are_added_and_still_offers_another(self) -> None:
        labels = ("max", "team", "spare", "night")
        with _writer() as put:
            for label in labels:
                self.plug("claude", label)

        assert put.call_count == 4
        page = self.client.get(PAGE).content.decode()
        assert all(f"factory-user-claude-amy--{label}" in page for label in labels)
        assert "Add another claude account" in page

    def test_the_value_appears_nowhere_on_the_page_or_in_the_database(self) -> None:
        with _writer():
            response = self.client.post(PAGE, {"kind": "anthropic", "label": "work", "value": CANARY}, follow=True)

        assert CANARY not in response.content.decode()
        assert all(CANARY not in str(value) for value in UserSecret.objects.values().get().values())

    def test_a_writer_refusal_is_shown_without_the_value_and_writes_no_row(self) -> None:
        with patch.object(SecretWriterClient, "put", side_effect=SecretWriterError("container refused", status=403)):
            response = self.plug("claude", "max")

        assert response.status_code == 200
        page = response.content.decode()
        assert "container refused" in page
        assert CANARY not in page
        assert not UserSecret.objects.exists()

    def test_a_bad_label_is_shown_as_a_form_error_with_no_writer_call(self) -> None:
        with _writer() as put:
            response = self.plug("claude", "Has-Hyphen")

        assert response.status_code == 200
        assert "account label" in response.content.decode()
        assert put.call_count == 0


class TestGettingAToken(UserSecretsPageTestCase):
    def test_every_kind_shows_its_guide_as_a_numbered_list_of_its_steps_with_their_links(self) -> None:
        page = unescape(self.client.get(PAGE).content.decode())

        lists = re.findall(r"<ol[^>]*>(.*?)</ol>", page, flags=re.DOTALL)
        assert len(lists) == len(USER_KINDS)
        for kind, steps in zip(USER_KINDS, lists, strict=True):
            guide = guide_for(kind)
            items = re.findall(r"<li>(.*?)</li>", steps, flags=re.DOTALL)
            assert len(items) == len(guide.steps), kind
            for item, step in zip(items, guide.steps, strict=True):
                assert step.text in item
                assert step.link is None or f'href="{step.link}"' in item

    def test_testing_a_token_says_who_it_is_and_stores_nothing(self) -> None:
        with _gitlab("amy") as seen, _writer() as put:
            response = self.plug("gitlab", action="test")

        page = response.content.decode()
        assert response.status_code == 200
        assert "works: you are amy" in page
        assert CANARY not in page
        assert [url.rpartition("/v4/")[2] for url in seen] == ["personal_access_tokens/self", "user"]
        assert put.call_count == 0
        assert not UserSecret.objects.exists()

    def test_testing_another_persons_gitlab_token_says_it_does_not_work(self) -> None:
        with _gitlab("boss"), _writer():
            page = self.plug("gitlab", action="test").content.decode()

        assert "does not work: it belongs to boss, not to amy" in page

    def test_testing_a_refused_token_says_it_does_not_work(self) -> None:
        with _service(401, {}), _writer() as put:
            page = self.plug("notion", action="test").content.decode()

        assert "does not work" in page
        assert "wrong, expired or revoked" in page
        assert put.call_count == 0


class TestRemoving(UserSecretsPageTestCase):
    def test_remove_marks_the_row_removed_and_overwrites_the_stored_token(self) -> None:
        with _writer() as put:
            self.plug("claude", "max")
            row = UserSecret.objects.get()
            response = self.client.post(reverse("user-secret-remove", args=[row.pk]))

        row.refresh_from_db()
        assert response.status_code == 302
        assert [call.args[3] for call in put.call_args_list][-1] == REMOVED_VALUE
        assert row.state == UserSecret.State.REMOVED

    def test_another_persons_row_is_not_found(self) -> None:
        with _writer():
            row = UserSecret.objects.plug(self.boss, "claude", "max", CANARY, by="boss")

        assert self.client.post(reverse("user-secret-remove", args=[row.pk])).status_code == 404
        row.refresh_from_db()
        assert row.state == UserSecret.State.ACTIVE

    def test_remove_answers_only_a_post(self) -> None:
        with _writer():
            row = UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")

        assert self.client.get(reverse("user-secret-remove", args=[row.pk])).status_code == 405


def _routes(patterns: Iterable[URLPattern | URLResolver], prefix: str = "") -> Iterator[tuple[str, URLPattern]]:
    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _routes(entry.url_patterns, prefix + str(entry.pattern))
        else:
            yield prefix + str(entry.pattern), entry


def test_the_routes_a_non_staff_operator_reaches_are_exactly_the_own_pages() -> None:
    routes = dict(_routes(get_resolver().url_patterns))
    own = {route for route in routes if route.startswith("dash/me/")}
    marked = {route for route, pattern in routes.items() if getattr(pattern.callback, "serves_any_operator", False)}

    assert {routes[route].name for route in own} == {
        "user-secrets",
        "user-secret-remove",
        "user-secret-connect",
        "user-secret-connect-callback",
    }
    assert marked == own
