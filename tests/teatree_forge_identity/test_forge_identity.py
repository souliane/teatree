import re
from datetime import UTC, date, datetime, timedelta
from multiprocessing.reduction import ForkingPickler
from unittest.mock import patch

import httpx
import pytest

from teatree.core.models import ConfigSetting
from teatree.forge_identity import Action, Kind, Refusal, TokenHandle, resolve
from teatree.forge_identity.agreements import ExceptionRecord, active_exceptions
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.ops.models import CapabilityFact, ForgeWrite, Operator
from teatree.seam_default import overlay_settings
from teatree.seam_default.credentials import BotCredential
from tests._factory_store_fakes import fake_venue
from tests._forge_identity_kit import CANARY, FACTORY, PRODUCT, RULED, IdentityCase
from tests._label_events_kit import registry

_TODAY = date(2026, 11, 26)
_TOMORROW = _TODAY + timedelta(days=1)


class TestIdentityLadder(IdentityCase):
    def test_push_uses_scoped_user_only_after_a_proven_bot_denial(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
        ):
            identity = resolve(PRODUCT, Action.GIT_PUSH)
        assert (identity.kind, identity.rung, identity.account, identity.via) == (
            Kind.USER_FALLBACK,
            4,
            "operator",
            "direct",
        )
        assert identity.token.env() == {"FACTORY_GITLAB_PUSH_TOKEN": CANARY}
        read.assert_called_once_with("gitlab/user/operator/token")
        assert CANARY not in repr(identity)

    def test_unreadable_bot_and_user_entries_still_refuse(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=httpx.ReadTimeout("offline")),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
            pytest.raises(Refusal, match="unreadable"),
        ):
            resolve(PRODUCT, Action.GIT_PUSH)
        read.assert_called_once_with("gitlab/user/operator/token")

    def test_expired_wrong_action_wrong_repo_and_malformed_records_use_the_grant_route(self) -> None:
        cases = (
            {"until": "2000-01-01"},
            {"actions": ["hook_clone"]},
            {"repo": "example/elsewhere"},
            {"actions": ["git_push", "unknown"]},
            {"until": "invalid"},
        )
        for change in cases:
            with self.subTest(change=change):
                self.grant(**change)
                with (
                    patch(
                        "teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)
                    ),
                    patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
                ):
                    identity = resolve(PRODUCT, Action.GIT_PUSH)
                assert identity.kind is Kind.USER_FALLBACK
                assert identity.expires_on == datetime.now(UTC).date() + timedelta(days=1)
                read.assert_called_once_with("gitlab/user/operator/token")

    def test_mr_fallback_is_held_without_reading_the_api_token_or_contacting_the_writer(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass") as read,
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post") as writer,
            pytest.raises(Refusal, match="held: the ship push of the branch opens") as caught,
        ):
            resolve(RULED, Action.MR_WRITE)
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert row.status == "refused"
        assert row.reason == str(caught.value)
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
        read.assert_not_called()
        writer.assert_not_called()

    def test_removing_a_record_uses_a_one_day_grant_for_the_next_request(self) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
        ):
            assert resolve(PRODUCT, Action.GIT_PUSH).expires_on.isoformat() == self.until
            ConfigSetting.objects.set_value("overlays", {"t3-teatree": {}})
            assert resolve(PRODUCT, Action.GIT_PUSH).expires_on == datetime.now(UTC).date() + timedelta(days=1)

    def test_bot_authored_repo_stays_bot_without_a_user_secret_or_network_probe(self) -> None:
        with patch("teatree.forge_client.pool.api.get") as get, patch("teatree.utils.secrets.read_pass") as read:
            identity = resolve(FACTORY, Action.MR_WRITE)
        assert (identity.kind, identity.rung, identity.via) == (Kind.BOT_ACCOUNT, 1, "direct")
        get.assert_not_called()
        read.assert_not_called()
        assert resolve(FACTORY, Action.HOOK_CLONE).credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == "bot-token"

    def test_one_bad_member_invalidates_the_entire_exception_list(self) -> None:
        records = list(active_exceptions())
        assert records
        registry = ConfigSetting.objects.get_effective("overlays")
        registry["t3-teatree"]["forge_identity_exceptions"].append(None)
        ConfigSetting.objects.set_value("overlays", registry)
        assert active_exceptions() == ()

    def test_the_person_rung_accepts_a_login_with_scopes_above_the_minimum_for_push_and_hook_clone(self) -> None:
        extras = ["api", "read_registry", "k8s_proxy", "read_user", "ai_features"]

        def answer(url: str, **kwargs: object) -> httpx.Response:
            response = self.forge("GET", url, **kwargs)
            if "personal_access_tokens" in url:
                return httpx.Response(200, json=response.json() | {"scopes": scopes[0]}, request=response.request)
            return response

        scopes = [["read_repository", *extras]]
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=answer),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY) as read,
        ):
            with pytest.raises(Refusal, match="wrong account or scopes"):
                resolve(PRODUCT, Action.GIT_PUSH)
            identity = resolve(PRODUCT, Action.HOOK_CLONE)
            assert identity.token.git_login() == f"username=oauth2\npassword={CANARY}\n"
            scopes[0] = ["write_repository", *extras]
            assert resolve(PRODUCT, Action.GIT_PUSH).kind is Kind.USER_FALLBACK
        assert [call.args[0] for call in read.call_args_list] == ["gitlab/user/operator/token"] * 3

    def test_user_token_with_another_accounts_username_refuses(self) -> None:
        def answer(url: str, **kwargs: object) -> httpx.Response:
            response = self.forge("GET", url, **kwargs)
            if url.endswith("/user"):
                return httpx.Response(
                    200, json=response.json() | {"username": "another-operator"}, request=response.request
                )
            return response

        with (
            patch("teatree.forge_client.pool.api.get", side_effect=answer),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            pytest.raises(Refusal, match="wrong account or scopes"),
        ):
            resolve(PRODUCT, Action.GIT_PUSH)

    def test_bot_membership_and_unproven_status_table(self) -> None:
        for project_status, member_status, level, action, expected in (
            (200, 200, 30, Action.GIT_PUSH, Kind.BOT_ACCOUNT),
            (200, 200, 20, Action.MR_WRITE, None),
            (200, 200, 20, Action.HOOK_CLONE, Kind.BOT_ACCOUNT),
            (200, 404, 0, Action.MR_WRITE, None),
            (403, 200, 30, Action.MR_WRITE, None),
            (200, 403, 30, Action.MR_WRITE, None),
        ):
            with self.subTest(project_status=project_status, member_status=member_status, level=level, action=action):
                CapabilityFact.objects.all().delete()
                ForgeWrite.objects.all().delete()

                def answer(
                    url: str,
                    *,
                    ps: int = project_status,
                    ms: int = member_status,
                    access: int = level,
                    **_kwargs: object,
                ) -> httpx.Response:
                    status, data = ps, {"id": 71}
                    if url.endswith("/user"):
                        status, data = 200, {"id": 71, "username": "factory-bot"}
                    elif "members/all" in url:
                        status, data = ms, {"access_level": access}
                    return httpx.Response(status, json=data, request=httpx.Request("GET", url))

                with (
                    patch("teatree.forge_client.pool.api.get", side_effect=answer),
                    patch("teatree.utils.secrets.read_pass") as user,
                    patch("teatree.forge_writes.log_line.post_text", return_value=True),
                    patch.object(ForgeWriterRelay, "_post") as writer,
                ):
                    if expected is None:
                        with pytest.raises(Refusal, match="held: the ship push of the branch opens") as caught:
                            resolve(RULED, action)
                        row = ForgeWrite.objects.get(kind="capability_missing")
                        assert row.status == "refused"
                        assert row.reason == str(caught.value)
                        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
                    else:
                        assert resolve(RULED, action).kind is expected
                    user.assert_not_called()
                    writer.assert_not_called()

    def test_missing_secret_bad_secret_and_unreadable_expiry_refuse(self) -> None:
        with patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)):
            for token in ("", "bad\nlogin"):
                with (
                    self.subTest(token=repr(token)),
                    patch("teatree.utils.secrets.read_pass", return_value=token),
                    pytest.raises(Refusal, match="missing or malformed"),
                ):
                    resolve(PRODUCT, Action.GIT_PUSH)
            with (
                patch("teatree.utils.secrets.read_pass", return_value=CANARY),
                patch("teatree.forge_identity.introspect.api_get", side_effect=httpx.ReadTimeout("unreadable")),
                pytest.raises(Refusal),
            ):
                resolve(PRODUCT, Action.GIT_PUSH)
        with (
            patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("")),
            patch("teatree.forge_identity.ladder.read_entry", return_value=""),
            pytest.raises(Refusal, match="missing or malformed"),
        ):
            resolve(PRODUCT, Action.GIT_PUSH)
        with pytest.raises(Refusal, match="project path"):
            resolve("not-a-path", Action.READ)

    def test_malformed_record_container_and_missing_authorization_fields_disable_all(self) -> None:
        self.grant(granted_by="")
        assert not active_exceptions()

        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {"forge_identity_exceptions": {}}})
        assert not active_exceptions()

    def test_default_resolvers_use_the_bot_store_entry_and_the_operator_registrys_active_owner(self) -> None:
        self.config.stop()
        self.owner.stop()
        registry("First-Operator", "second-operator")

        def answer(url: str, **kwargs: object) -> httpx.Response:
            response = self.forge("GET", url, **kwargs)
            if url.endswith("/user"):
                return httpx.Response(200, json={"id": 71, "username": "first-operator"}, request=response.request)
            return response

        with (
            fake_venue() as venue,
            patch("teatree.forge_client.pool.api.get", side_effect=answer),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post") as writer,
        ):
            venue.hold(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY, "bot-token")
            with pytest.raises(Refusal, match="held: the ship push of the branch opens") as caught:
                resolve(RULED, Action.MR_WRITE)
            row = ForgeWrite.objects.get(kind="capability_missing")
            assert row.status == "refused"
            assert row.reason == str(caught.value)
            assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
            assert resolve(PRODUCT, Action.GIT_PUSH).account == "first-operator"
            registry("", "second-operator")
            with pytest.raises(Refusal, match="operator registry"):
                resolve(PRODUCT, Action.GIT_PUSH)
            Operator.objects.create(gitlab_handle="retired-owner", role="admin", active=False)
            with pytest.raises(Refusal, match="operator registry"):
                resolve(PRODUCT, Action.GIT_PUSH)
        writer.assert_not_called()

    def test_empty_scopes_and_mismatched_token_subjects_fail_closed(self) -> None:
        for changes in ({"scopes": []}, {"user_id": 99}):

            def answer(url: str, *, changed: dict[str, object] = changes, **kwargs: object) -> httpx.Response:
                response = self.forge("GET", url, **kwargs)
                if "personal_access_tokens" in url:
                    return httpx.Response(200, json=response.json() | changed, request=response.request)
                return response

            with (
                patch("teatree.forge_client.pool.api.get", side_effect=answer),
                patch("teatree.utils.secrets.read_pass", return_value=CANARY),
                pytest.raises(Refusal, match="unreadable"),
            ):
                resolve(PRODUCT, Action.GIT_PUSH)


class TestAnExceptionRecordExpiresExclusivelyInUtc(IdentityCase):
    def _active_on(self, today: date, until: date) -> tuple[ExceptionRecord, ...]:
        self.grant(until=until.isoformat())
        with patch("teatree.forge_identity.agreements.datetime") as clock:
            clock.now.return_value.date.return_value = today
            records = active_exceptions()
        clock.now.assert_called_once_with(UTC)
        return records

    def test_a_record_until_today_is_no_longer_active(self) -> None:
        assert self._active_on(_TODAY, until=_TODAY) == ()

    def test_a_record_until_tomorrow_is_still_active_today(self) -> None:
        assert [record.until for record in self._active_on(_TODAY, until=_TOMORROW)] == [_TOMORROW]


def test_token_handle_never_prints_the_value() -> None:
    handle = TokenHandle(CANARY)
    assert CANARY not in str(handle) + repr(handle)
    assert re.fullmatch(r"fp:[0-9a-f]{8}", repr(handle))


@pytest.mark.parametrize(("forge", "username"), [("gitlab", "oauth2"), ("github", "x-access-token")])
def test_token_handle_logs_in_with_the_forge_s_token_username(forge: str, username: str) -> None:
    assert TokenHandle(CANARY, forge=forge).git_login() == f"username={username}\npassword={CANARY}\n"


@pytest.mark.parametrize("protocol", range(6))
def test_token_handle_cannot_be_pickled_at_any_protocol(protocol: int) -> None:
    with pytest.raises(TypeError, match="cannot be serialized"):
        ForkingPickler.dumps(TokenHandle(CANARY), protocol)
