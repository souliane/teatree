from contextlib import AbstractContextManager
from datetime import UTC, date, timedelta
from unittest.mock import patch

import httpx
import pytest
from django.test import SimpleTestCase

from teatree.forge_identity.introspect import access_level, project_visible, signed_in_user, token_facts
from teatree.forge_identity.sources import read_entry

PATH = "example/product"
_TODAY = date(2026, 11, 26)
_TOMORROW = _TODAY + timedelta(days=1)


def _gitlab(project: int = 200, member: int = 200, level: int = 30) -> AbstractContextManager[object]:
    def get(url: str, **_kwargs: object) -> httpx.Response:
        status, body = project, {"id": 71}
        if url.endswith("/user"):
            status, body = 200, {"id": 71, "username": "factory-bot"}
        elif "members/all" in url:
            status, body = member, {"access_level": level}
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    return patch("teatree.forge_client.pool.api.get", side_effect=get)


class TestOneIntrospection(SimpleTestCase):
    def test_the_access_level_is_the_members_level_and_a_non_member_is_zero(self) -> None:
        with _gitlab(level=20):
            assert access_level(PATH, "token", 71) == 20
        with _gitlab(member=404, level=0):
            assert access_level(PATH, "token", 71) == 0

    def test_a_project_the_token_cannot_see_is_not_visible_and_an_other_error_raises(self) -> None:
        with _gitlab():
            assert project_visible(PATH, "token")
        with _gitlab(project=404):
            assert not project_visible(PATH, "token")
        with _gitlab(project=403), pytest.raises(httpx.HTTPStatusError):
            project_visible(PATH, "token")

    def test_the_signed_in_user_is_the_tokens_own_id_and_account(self) -> None:
        with _gitlab():
            assert signed_in_user("token") == (71, "factory-bot")

    def test_an_access_level_that_cannot_be_read_raises_instead_of_reading_zero(self) -> None:
        with _gitlab(member=403), pytest.raises(httpx.HTTPStatusError):
            access_level(PATH, "token", 71)


def _token_expiring(expires_at: date) -> AbstractContextManager[object]:
    def get(url: str, **_kwargs: object) -> httpx.Response:
        body: dict[str, object] = {"id": 71, "username": "operator"}
        if "personal_access_tokens/self" in url:
            body = {
                "scopes": ["write_repository"],
                "user_id": 71,
                "expires_at": expires_at.isoformat(),
                "revoked": False,
                "active": True,
            }
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    return patch("teatree.forge_client.pool.api.get", side_effect=get)


class TestATokenExpiresExclusivelyInUtc(SimpleTestCase):
    def test_a_token_expiring_today_is_refused(self) -> None:
        with _token_expiring(_TODAY), patch("teatree.forge_identity.introspect.datetime") as clock:
            clock.now.return_value.date.return_value = _TODAY
            with pytest.raises(ValueError, match=r"^$"):
                token_facts("token")
        clock.now.assert_called_once_with(UTC)

    def test_a_token_expiring_tomorrow_is_served_with_its_expiry(self) -> None:
        with _token_expiring(_TOMORROW), patch("teatree.forge_identity.introspect.datetime") as clock:
            clock.now.return_value.date.return_value = _TODAY
            facts = token_facts("token")
        assert (facts.expires_on, facts.account) == (_TOMORROW, "operator")
        clock.now.assert_called_once_with(UTC)


class TestTheStoreSeam(SimpleTestCase):
    def test_an_entry_is_read_from_the_store_by_name(self) -> None:
        with patch("teatree.utils.secrets.read_pass", return_value="stored") as read:
            assert read_entry("gitlab/user/operator/token") == "stored"
        read.assert_called_once_with("gitlab/user/operator/token")
