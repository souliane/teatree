"""What GitLab last said a token may do is shared through the database, expires on its own, and is dropped on a denial."""

from contextlib import AbstractContextManager
from datetime import timedelta
from importlib import import_module
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.db import DatabaseError
from django.utils import timezone

from teatree.forge_identity import Action, Kind, Refusal, denied, resolve
from teatree.ops.models import CapabilityFact
from teatree.seam_default.credentials import BotCredential
from tests._forge_identity_kit import CANARY, PRODUCT, IdentityCase


def _bot_answers(level: int = 30) -> AbstractContextManager[object]:
    def get(url: str, **_kwargs: object) -> httpx.Response:
        body: dict[str, object] = {"id": 71}
        if url.endswith("/user"):
            body = {"id": 71, "username": "factory-bot"}
        elif "members/all" in url:
            body = {"access_level": level}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    return patch("teatree.forge_client.pool.api.get", side_effect=get)


def _api_down() -> AbstractContextManager[object]:
    return patch("teatree.forge_client.pool.api.get", side_effect=httpx.ReadTimeout("down"))


def _later(seconds: int) -> AbstractContextManager[object]:
    return patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(seconds=seconds))


class TestFactsAreSharedAndExpire(IdentityCase):
    def test_a_capable_fact_serves_the_next_resolve_for_sixty_seconds_and_not_after(self) -> None:
        with _bot_answers():
            first = resolve(PRODUCT, Action.GIT_PUSH)
        with _api_down(), _later(59):
            assert resolve(PRODUCT, Action.GIT_PUSH).fingerprint == first.fingerprint
        with _api_down(), _later(61), pytest.raises(Refusal, match="could not establish"):
            resolve(PRODUCT, Action.GIT_PUSH)
        assert first.kind is Kind.BOT_ACCOUNT

    def test_a_fact_recorded_for_one_action_does_not_answer_another(self) -> None:
        with _bot_answers(level=20):
            assert resolve(PRODUCT, Action.HOOK_CLONE).kind is Kind.BOT_ACCOUNT
        with _api_down(), pytest.raises(Refusal, match="could not establish"):
            resolve(PRODUCT, Action.GIT_PUSH)

    def test_a_negative_fact_holds_for_three_hundred_seconds_and_not_after(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
        ):
            assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.USER_FALLBACK
        fact = CapabilityFact.objects.get()
        assert (fact.capable, fact.reason) == (False, "project HTTP 404")
        assert fact.expires_at - fact.measured_at == timedelta(seconds=300)
        asked: list[str] = []

        def recording(url: str, **kwargs: dict[str, str]) -> httpx.Response:
            asked.append(kwargs["headers"]["PRIVATE-TOKEN"])
            return self.forge("GET", url, **kwargs)

        with (
            patch("teatree.forge_client.pool.api.get", side_effect=recording),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
        ):
            with _later(299):
                assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.USER_FALLBACK
            assert "bot-token" not in asked
            with _later(301):
                assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.USER_FALLBACK
        assert "bot-token" in asked

    def test_a_table_that_cannot_be_read_degrades_to_a_live_measurement_and_never_grants_capability(self) -> None:
        broken = {"side_effect": DatabaseError("locked")}
        with (
            _bot_answers(),
            patch.object(CapabilityFact.objects, "fresh", **broken),
            patch.object(CapabilityFact.objects, "record", **broken),
        ):
            assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.BOT_ACCOUNT
        with (
            _api_down(),
            patch.object(CapabilityFact.objects, "fresh", **broken),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
            pytest.raises(Refusal, match="unreadable"),
        ):
            resolve(PRODUCT, Action.GIT_PUSH)
        read.assert_called_once_with("gitlab/user/operator/token")


class TestDenied(IdentityCase):
    def test_a_401_drops_the_capable_fact_and_the_next_resolve_falls_to_the_user_lane(self) -> None:
        with _bot_answers():
            bot = resolve(PRODUCT, Action.GIT_PUSH)
            denied(bot, httpx.codes.UNAUTHORIZED)
        fact = CapabilityFact.objects.get()
        assert (fact.capable, fact.reason) == (False, "GitLab answered HTTP 401")
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
        ):
            assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.USER_FALLBACK

    def test_a_rotated_bot_secret_is_used_at_once_after_a_401_with_a_new_fingerprint(self) -> None:
        with _bot_answers():
            old = resolve(PRODUCT, Action.GIT_PUSH)
            denied(old, httpx.codes.UNAUTHORIZED)
            with patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("rotated-bot-token")):
                new = resolve(PRODUCT, Action.GIT_PUSH)
        assert new.kind is Kind.BOT_ACCOUNT
        assert new.fingerprint != old.fingerprint

    def test_only_a_401_a_403_or_a_404_is_a_denial(self) -> None:
        with _bot_answers():
            bot = resolve(PRODUCT, Action.GIT_PUSH)
            for status in (200, 409, 422, 500, 503):
                denied(bot, status)
            assert CapabilityFact.objects.get().capable
            for status in (401, 403, 404):
                denied(bot, status)
                assert not CapabilityFact.objects.get().capable


class TestExplainNamesTheFactsAndTheAccounts(IdentityCase):
    def test_explain_lists_each_fact_with_its_age_and_the_account_each_held_token_signs_in_as(self) -> None:
        # The command binds `read_pass` at its first import: import it before the patch, or the stand-in outlives it.
        import_module("teatree.ops.management.commands.factory_secrets")
        out = StringIO()
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
        ):
            call_command("factory_secrets", "explain", PRODUCT, "git_push", stdout=out)
        text = out.getvalue()
        assert "fact git_push" in text
        assert "denied (project HTTP 404)" in text
        assert "age " in text
        assert "bot token: fp:" in text
        assert "operator token: fp:" in text
        assert "signs in as operator" in text
        assert CANARY not in text
