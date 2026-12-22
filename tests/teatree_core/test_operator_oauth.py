import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConfigSetting, OnBehalfApproval, OperatorGrant, OperatorIdentity, Ticket
from teatree.core.models.operator_grant import OperatorGrantTokens, forget_stored_grants
from teatree.core.operator_auth.grant_renewal import OperatorGrantSyncingError, OperatorOAuthUnavailableError
from teatree.core.operator_auth.operator_oauth import (
    operator_access_token,
    refresh_due_approval_grants,
    revoke_operator_grant,
    sign_in_origin,
)
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.utils.secrets import SecretStoreError, read_pass, use_store, write_pass
from tests.secret_memory_store import MemoryStore


class _RefusingStore(MemoryStore):
    def write(self, key: str, value: str) -> bool:
        message = f"{key!r} cannot be stored here"
        raise SecretStoreError(message)


class _CountingStore(MemoryStore):
    def __init__(self, writes: list[str]) -> None:
        super().__init__()
        self.writes = writes

    def write(self, key: str, value: str) -> bool:
        self.writes.append(key)
        return super().write(key, value)


class _OnceUnavailableStore(_CountingStore):
    def write(self, key: str, value: str) -> bool:
        if not self.writes:
            self.writes.append(key)
            message = "approval grant storage is briefly unavailable"
            raise SecretStoreError(message)
        return super().write(key, value)


class OperatorOAuthTestCase(TestCase):
    def setUp(self) -> None:
        class MockTransport:
            def request(
                self, method: str, url: str, *, payload: object, headers: dict[str, str], timeout: float
            ) -> httpx.Response:
                assert method == "POST"
                assert isinstance(payload, str)
                return httpx.post(
                    url,
                    data={key: values[0] for key, values in parse_qs(payload).items()},
                    headers=headers,
                    timeout=timeout,
                )

            def get(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
                return httpx.get(url, headers=headers, timeout=timeout)

        transport = patch("teatree.core.operator_auth.operator_oauth.client_for_url", return_value=MockTransport())
        transport.start()
        self.addCleanup(transport.stop)
        ConfigSetting.objects.create(
            scope="",
            key="operator_oauth_apps",
            value={
                "gitlab": {
                    "client_id": "gitlab-client",
                    "client_secret_pass_key": "gitlab/oauth-app",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                    "base_url": "https://gitlab.example",
                },
            },
        )

    def test_admin_login_offers_the_gitlab_grant_only(self) -> None:
        for path in ("/login/", "/admin/login/"):
            body = self.client.get(path).content.decode()
            assert "/login/oauth/gitlab/start/" in body
            assert "/login/oauth/github/start/" not in body

    def test_a_forge_with_no_sign_in_is_refused_at_both_starts(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("alice", email="", password=None))

        for route in ("start", "approvals"):
            with self.subTest(route=route):
                response = self.client.get(f"/login/oauth/bitbucket/{route}/")

                assert response.status_code == 400
                assert b"unsupported forge" in response.content
                assert "operator_oauth_pending" not in self.client.session

    def test_the_sign_in_origin_is_the_host_of_the_configured_callback_and_empty_without_one(self) -> None:
        assert sign_in_origin("gitlab") == "https://factory.example"

        ConfigSetting.objects.filter(key="operator_oauth_apps").delete()

        assert not sign_in_origin("gitlab")

    def test_start_without_a_configured_app_reports_configuration_action(self) -> None:
        ConfigSetting.objects.filter(key="operator_oauth_apps").delete()

        response = self.client.get("/login/oauth/gitlab/start/")

        assert response.status_code == 503
        assert b"operator_oauth_apps" in response.content

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", side_effect=SecretStoreError("store unavailable"))
    def test_secret_store_failure_is_reported_without_server_error(self, secret: Mock) -> None:
        start = self.client.get("/login/oauth/gitlab/start/")
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 502
        assert b"SecretStoreError" in response.content
        secret.assert_called_once_with("gitlab/oauth-app")

    def test_non_ascii_state_is_refused_without_server_error(self) -> None:
        self.client.get("/login/oauth/gitlab/start/")

        response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": "é"})

        assert response.status_code == 403
        assert not OperatorGrant.objects.exists()

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_token_exchange_without_refresh_grant_reports_relogin_action(self, post: Mock, secret: Mock) -> None:
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"error": "access_denied"},
        )
        start = self.client.get("/login/oauth/gitlab/start/")
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        response = self.client.get("/login/oauth/gitlab/callback/", {"code": "denied", "state": state})

        assert response.status_code == 502
        assert b"t3 login gitlab" in response.content
        assert b"--approvals" not in response.content
        assert not OperatorGrant.objects.exists()
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_uninvited_forge_account_cannot_sign_in(self, post: Mock, get: Mock, secret: Mock) -> None:
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"access_token": "access-secret", "refresh_token": "refresh-secret", "expires_in": 3600},
        )
        get.return_value = httpx.Response(
            200,
            request=httpx.Request("GET", "https://gitlab.example/api/v4/user"),
            json={"id": 123, "username": "Alice"},
        )
        users_before = get_user_model().objects.count()
        identities_before = OperatorIdentity.objects.count()
        state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/start/").headers["Location"]).query)["state"][0]

        response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 403
        assert b"administrator" in response.content
        assert get_user_model().objects.count() == users_before
        assert not get_user_model().objects.filter(is_superuser=True).exists()
        assert OperatorIdentity.objects.count() == identities_before
        assert not OperatorGrant.objects.exists()
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_signed_in_admin_cannot_link_an_uninvited_forge_account(self, post: Mock, get: Mock, secret: Mock) -> None:
        user = get_user_model().objects.create_superuser("operator", email="", password="password")
        self.client.force_login(user)
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"access_token": "access-secret", "refresh_token": "refresh-secret", "expires_in": 3600},
        )
        get.return_value = httpx.Response(
            200,
            request=httpx.Request("GET", "https://gitlab.example/api/v4/user"),
            json={"id": 123, "username": "Alice"},
        )
        state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/start/").headers["Location"]).query)["state"][0]

        response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 403
        assert not OperatorIdentity.objects.filter(platform="gitlab", external_id="123").exists()
        assert not OperatorGrant.objects.filter(user=user, forge="gitlab").exists()
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_pkce_login_uses_identity_scope_without_storing_a_grant(self, post: Mock, get: Mock, secret: Mock) -> None:
        user = self._invited_operator("alice", "123")
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={
                "access_token": "access-secret",
                "refresh_token": "refresh-secret",
                "expires_in": 3600,
                "refresh_token_expires_in": 86400,
                "scope": "read_user",
            },
        )
        get.return_value = httpx.Response(
            200,
            request=httpx.Request("GET", "https://gitlab.example/api/v4/user"),
            json={"id": 123, "username": "Alice"},
        )

        start = self.client.get("/login/oauth/gitlab/start/")
        assert start.status_code == 302
        query = parse_qs(urlsplit(start.headers["Location"]).query)
        assert urlsplit(start.headers["Location"]).netloc == "gitlab.example"
        assert query["code_challenge_method"] == ["S256"]
        assert query["scope"] == ["read_user"]
        assert "client_secret" not in start.headers["Location"]
        state = query["state"][0]

        callback = self.client.get("/login/oauth/gitlab/callback/", {"code": "one-use-code", "state": state})
        assert callback.status_code == 302
        assert callback.headers["Location"] == "/dash/"
        user.refresh_from_db()
        assert user.is_superuser
        assert user.is_staff
        assert not user.has_usable_password()
        assert OperatorIdentity.objects.get(platform="gitlab", external_id="123").user == user
        assert not OperatorGrant.objects.filter(user=user, forge="gitlab").exists()
        assert not ConfigSetting.objects.filter(value__icontains="refresh-secret").exists()
        assert not any("refresh-secret" in value or "access-secret" in value for value in os.environ.values())
        assert self.client.get("/admin/").status_code == 200
        assert post.call_args.kwargs["data"]["code_verifier"]
        assert post.call_args.kwargs["data"]["client_secret"] == "app-secret"
        assert get.call_args.args[0] == "https://gitlab.example/api/v4/user"
        secret.assert_called_once_with("gitlab/oauth-app")
        assert self.client.get("/login/oauth/gitlab/callback/", {"code": "replay", "state": state}).status_code == 403

    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_wrong_state_never_exchanges_code(self, post: Mock) -> None:
        self._start_login()
        assert self.client.get("/login/oauth/gitlab/callback/", {"code": "x", "state": "wrong"}).status_code == 403
        post.assert_not_called()

    def test_approval_consent_is_separate_and_stores_the_tokens_as_the_persons_own_secret_once(self) -> None:
        user = self._invited_operator("alice", "123")
        self.client.force_login(user)
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            start = self.client.get("/login/oauth/gitlab/approvals/")
            query = parse_qs(urlsplit(start.headers["Location"]).query)
            response = self.client.get(
                "/login/oauth/gitlab/callback/", {"code": "approval-code", "state": query["state"][0]}
            )
        assert response.status_code == 302
        grant = OperatorGrant.objects.get(user=user, forge="gitlab")
        assert grant.reveal().refresh_token == "refresh-secret"
        assert json.loads(read_pass("gitlab/user/alice/approval-consent"))["refresh"] == "refresh-secret"
        assert "refresh-secret" not in str(OperatorGrant.objects.filter(pk=grant.pk).values().get())
        assert post.call_count == 1
        assert post.call_args.kwargs["data"]["code"] == "approval-code"

    def test_gitlab_approval_consent_asks_for_the_api_scope_that_sign_in_does_not(self) -> None:
        user = self._invited_operator("alice", "1")
        self.client.force_login(user)

        approvals = self.client.get("/login/oauth/gitlab/approvals/")
        sign_in = self.client.get("/login/oauth/gitlab/start/")

        assert urlsplit(approvals.headers["Location"]).netloc == "gitlab.example"
        assert parse_qs(urlsplit(approvals.headers["Location"]).query)["scope"] == ["api"]
        assert parse_qs(urlsplit(sign_in.headers["Location"]).query)["scope"] == ["read_user"]

    def test_approval_consent_the_store_refuses_reports_why_and_records_no_grant(self) -> None:
        user = self._invited_operator("alice", "123")
        self.client.force_login(user)
        with self._forge_account({"id": 123, "username": "alice"}), use_store(_RefusingStore()):
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 503
        assert b"could not be stored" in response.content
        assert not OperatorGrant.objects.exists()

    def test_failed_approval_exchange_names_approval_consent_remedy(self) -> None:
        user = self._invited_operator("alice", "123")
        self.client.force_login(user)
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
                json={"error": "access_denied"},
            )
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "denied", "state": state})

        assert response.status_code == 502
        assert b"t3 login gitlab --approvals" in response.content
        assert not OperatorGrant.objects.exists()

    def test_approval_consent_without_refresh_grant_stores_nothing(self) -> None:
        user = self._invited_operator("alice", "123")
        self.client.force_login(user)
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
                json={"access_token": "access-secret", "expires_in": 3600},
            )
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 403
        assert b"refresh grant" in response.content
        assert not OperatorGrant.objects.exists()

    def test_refresh_grant_without_access_expiry_stores_nothing(self) -> None:
        user = self._invited_operator("alice", "123")
        self.client.force_login(user)
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
                json={"access_token": "access-secret", "refresh_token": "refresh-secret"},
            )
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})

        assert response.status_code == 502
        assert not OperatorGrant.objects.exists()

    def test_an_identity_token_without_expiry_can_sign_in(self) -> None:
        self._invited_operator("alice", "123")
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
                json={"access_token": "access-secret", "scope": "read_user"},
            )
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})

        assert response.status_code == 302
        assert "_auth_user_id" in self.client.session
        assert not OperatorGrant.objects.exists()

    def test_missing_grant_names_the_approval_consent_command(self) -> None:
        assert "t3 login gitlab --approvals" in str(OperatorOAuthUnavailableError("gitlab"))

    def test_approval_consent_refuses_a_different_signed_in_operator(self) -> None:
        alice = self._invited_operator("alice", "123")
        bob = self._invited_operator("bob", "456")
        self.client.force_login(alice)
        with self._forge_account({"id": 123, "username": "alice"}):
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            self.client.force_login(bob)
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        assert response.status_code == 403
        assert not OperatorGrant.objects.exists()

    def test_approval_consent_refuses_another_operators_forge_account(self) -> None:
        alice = self._invited_operator("alice", "123")
        self._invited_operator("bob", "456")
        self.client.force_login(alice)
        with self._forge_account({"id": 456, "username": "bob"}):
            state = parse_qs(urlsplit(self.client.get("/login/oauth/gitlab/approvals/").headers["Location"]).query)[
                "state"
            ][0]
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        assert response.status_code == 403
        assert not OperatorGrant.objects.exists()

    def test_approval_consent_starts_only_for_a_signed_in_superuser(self) -> None:
        staff = get_user_model().objects.create_user("staff", password=None, is_staff=True)
        for user in (None, staff):
            with self.subTest(user=user):
                if user is not None:
                    self.client.force_login(user)
                response = self.client.get("/login/oauth/gitlab/approvals/")
                assert response.status_code == 403
                assert "operator_oauth_pending" not in self.client.session

    def test_a_login_started_signed_out_cannot_finish_under_another_signed_in_session(self) -> None:
        alice = self._invited_operator("alice", "123")
        self._invited_operator("bob", "456")
        state = self._start_login()
        self.client.force_login(alice)
        with self._forge_account({"id": 456, "username": "bob"}) as post:
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        assert response.status_code == 403
        assert self.client.session["_auth_user_id"] == str(alice.pk)
        post.assert_not_called()

    def test_an_expired_login_state_exchanges_nothing_and_signs_nobody_in(self) -> None:
        self._invited_operator("alice", "123")
        state = self._start_login()
        session = self.client.session
        session["operator_oauth_pending"]["expires"] = 0
        session.save()
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        assert response.status_code == 403
        assert "_auth_user_id" not in self.client.session
        post.assert_not_called()

    def test_provisioned_handle_binds_forge_id_on_first_sign_in(self) -> None:
        user = self._invited_operator("alice", "")
        with self._forge_account({"id": 123, "username": "Alice"}):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 302
        assert OperatorIdentity.objects.get(user=user, platform="gitlab").external_id == "123"
        assert not OperatorGrant.objects.exists()

    def test_invited_non_superuser_cannot_sign_in(self) -> None:
        user = get_user_model().objects.create_user("alice", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="alice", external_id="123")
        with self._forge_account({"id": 123, "username": "alice"}):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 403
        assert "_auth_user_id" not in self.client.session

    @contextmanager
    def _forge_account(self, profile: dict[str, object]) -> Generator[Mock]:
        tokens = {"access_token": "access-secret", "refresh_token": "refresh-secret", "expires_in": 3600}
        with (
            patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret"),
            patch(
                "teatree.core.operator_auth.operator_oauth.httpx.get",
                return_value=httpx.Response(
                    200, request=httpx.Request("GET", "https://gitlab.example/api/v4/user"), json=profile
                ),
            ),
            patch(
                "teatree.core.operator_auth.operator_oauth.httpx.post",
                return_value=httpx.Response(
                    200, request=httpx.Request("POST", "https://gitlab.example/oauth/token"), json=tokens
                ),
            ) as post,
        ):
            yield post

    def _start_login(self, query: str = "") -> str:
        location = self.client.get(f"/login/oauth/gitlab/start/{query}").headers["Location"]
        return parse_qs(urlsplit(location).query)["state"][0]

    @staticmethod
    def _invited_operator(handle: str, external_id: str) -> object:
        """A person the registry invited: an active admin row, its user and the user's GitLab identity."""
        user = get_user_model().objects.create_superuser(f"gitlab:{external_id}", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle, external_id=external_id)
        Operator.objects.create(gitlab_handle=handle, slack_id=f"U{external_id}", role=OperatorRole.ADMIN, user=user)
        return user

    def test_callback_without_state_exchanges_nothing_and_signs_nobody_in(self) -> None:
        self._invited_operator("alice", "123")
        self._start_login()
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code"})
        assert response.status_code == 403
        assert "_auth_user_id" not in self.client.session
        post.assert_not_called()

    def test_callback_without_the_session_verifier_signs_nobody_in(self) -> None:
        self._invited_operator("alice", "123")
        state = self._start_login()
        session = self.client.session
        del session["operator_oauth_pending"]["verifier"]
        session.save()
        with self._forge_account({"id": 123, "username": "alice"}) as post:
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        assert response.status_code == 502
        assert "_auth_user_id" not in self.client.session
        post.assert_not_called()
        assert not OperatorGrant.objects.exists()

    def test_a_renamed_forge_handle_signs_in_the_same_user(self) -> None:
        user = self._invited_operator("alice", "123")
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/org/repo/-/issues/7", requested_by="gitlab:alice")
        consent = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        with self._forge_account({"id": 123, "username": "Alice-Renamed"}):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 302
        identity = OperatorIdentity.objects.get(platform="gitlab", external_id="123")
        assert (identity.user, identity.handle) == (user, "alice-renamed")
        assert self.client.session["_auth_user_id"] == str(user.pk)
        assert get_user_model().objects.count() == 1
        ticket.refresh_from_db()
        consent.refresh_from_db()
        assert ticket.requested_by == "gitlab:alice-renamed"
        assert consent.approver_id == "gitlab:alice-renamed"

    def test_a_recycled_handle_with_another_forge_id_is_refused(self) -> None:
        self._invited_operator("alice", "123")
        with self._forge_account({"id": 999, "username": "alice"}):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 403
        assert "_auth_user_id" not in self.client.session
        assert OperatorIdentity.objects.get(platform="gitlab", handle="alice").external_id == "123"
        assert get_user_model().objects.count() == 1
        assert not OperatorGrant.objects.exists()

    def test_a_rename_onto_another_operators_handle_is_refused_and_changes_nothing(self) -> None:
        self._invited_operator("alice", "123")
        self._invited_operator("carol", "999")
        with self._forge_account({"id": 123, "username": "carol"}):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 403
        assert "_auth_user_id" not in self.client.session
        assert OperatorIdentity.objects.get(external_id="123").handle == "alice"
        assert OperatorIdentity.objects.get(external_id="999").handle == "carol"
        assert not OperatorGrant.objects.exists()

    def test_sign_in_stores_nothing_even_where_no_consent_can_be_stored(self) -> None:
        self._invited_operator("alice", "123")
        with self._forge_account({"id": 123, "username": "alice-renamed"}), use_store(_RefusingStore()):
            response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": self._start_login()})
        assert response.status_code == 302
        assert self.client.session["_auth_user_id"]
        assert OperatorIdentity.objects.get(external_id="123").handle == "alice-renamed"
        assert not OperatorGrant.objects.exists()

    def test_only_a_same_host_next_path_survives_sign_in(self) -> None:
        self._invited_operator("alice", "123")
        for requested, landing in (
            ("https://evil.example/steal", "/dash/"),
            ("//evil.example/steal", "/dash/"),
            ("/dash/board/", "/dash/board/"),
        ):
            with self.subTest(requested=requested), self._forge_account({"id": 123, "username": "alice"}):
                state = self._start_login(f"?next={requested}")
                response = self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
                assert response.headers["Location"] == landing

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_logout_revokes_at_forge_then_deletes_only_that_users_grant(
        self, post: Mock, get: Mock, secret: Mock
    ) -> None:
        user = self._with_gitlab_login("alice")
        other = self._with_gitlab_login("bob")
        tokens = self._tokens("access", "refresh", timezone.now() + timedelta(hours=1))
        OperatorGrant.objects.store(user=user, forge="gitlab", tokens=tokens)
        OperatorGrant.objects.store(user=other, forge="gitlab", tokens=tokens)
        post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://gitlab.example/oauth/revoke"))
        get.return_value = httpx.Response(401, request=httpx.Request("GET", "https://gitlab.example/api/v4/user"))

        revoke_operator_grant(user, "gitlab")

        assert not OperatorGrant.objects.filter(user=user, forge="gitlab").exists()
        assert OperatorGrant.objects.filter(user=other, forge="gitlab").exists()
        assert [call.kwargs["data"]["token"] for call in post.call_args_list] == ["access", "refresh"]
        assert get.call_args.args[0] == "https://gitlab.example/api/v4/user"
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_logout_refreshes_expired_access_before_revoking(self, post: Mock, get: Mock, secret: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=self._tokens("expired-access", "refresh", timezone.now() - timedelta(minutes=1)),
        )
        refreshed = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"access_token": "fresh-access", "refresh_token": "fresh-refresh", "expires_in": 3600},
        )
        revoked = httpx.Response(200, request=httpx.Request("POST", "https://gitlab.example/oauth/revoke"))
        post.side_effect = [refreshed, revoked, revoked]
        get.return_value = httpx.Response(401, request=httpx.Request("GET", "https://gitlab.example/api/v4/user"))

        revoke_operator_grant(user, "gitlab")

        assert post.call_args_list[0].kwargs["data"]["refresh_token"] == "refresh"
        assert [call.kwargs["data"]["token"] for call in post.call_args_list[1:]] == ["fresh-access", "fresh-refresh"]
        assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer fresh-access"
        assert not OperatorGrant.objects.filter(user=user, forge="gitlab").exists()

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.get")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_logout_keeps_grant_when_forge_still_accepts_it(self, post: Mock, get: Mock, secret: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=self._tokens("access", "refresh", timezone.now() + timedelta(hours=1)),
        )
        post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://gitlab.example/oauth/revoke"))
        get.return_value = httpx.Response(200, request=httpx.Request("GET", "https://gitlab.example/api/v4/user"))

        with pytest.raises(RuntimeError, match="still active"):
            revoke_operator_grant(user, "gitlab")

        assert OperatorGrant.objects.filter(user=user, forge="gitlab").exists()
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_expired_grant_refreshes_under_its_own_operator(self, post: Mock, secret: Mock) -> None:
        user = self._with_gitlab_login("alice")
        other = self._with_gitlab_login("bob")
        expired = timezone.now() - timedelta(minutes=1)
        OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=self._tokens("old-access", "old-refresh", expired),
        )
        OperatorGrant.objects.store(
            user=other,
            forge="gitlab",
            tokens=self._tokens("other-access", "other-refresh", timezone.now() + timedelta(hours=1)),
        )
        refreshed = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600},
        )
        baseline_savepoints = len(connection.savepoint_ids)

        def refresh_without_a_write_lock(*args: object, **kwargs: object) -> httpx.Response:
            assert len(connection.savepoint_ids) == baseline_savepoints
            return refreshed

        post.side_effect = refresh_without_a_write_lock

        assert operator_access_token(user, "gitlab") == "new-access"
        assert operator_access_token(other, "gitlab") == "other-access"
        assert OperatorGrant.objects.get(user=user, forge="gitlab").reveal().refresh_token == "new-refresh"
        assert post.call_count == 1
        assert post.call_args.kwargs["data"]["refresh_token"] == "old-refresh"
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_an_approval_spends_the_stored_consent_without_asking_the_forge(self, post: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=OperatorGrantTokens("access", "refresh", timezone.now() + timedelta(hours=1), scope="api"),
        )
        consent = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        forget_stored_grants()

        token = operator_access_token(user, "gitlab", consent=consent)

        assert token == "access"
        post.assert_not_called()

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_a_refresh_stores_one_new_version_and_the_next_approvals_reuse_it(self, post: Mock, secret: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(
            user=user, forge="gitlab", tokens=self._tokens("old-access", "old-refresh", timezone.now())
        )
        writes: list[str] = []
        store = _CountingStore(writes)
        store.entries["gitlab/user/alice/approval-consent"] = read_pass("gitlab/user/alice/approval-consent")
        post.return_value = httpx.Response(
            200,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 7200},
        )

        with use_store(store):
            tokens = [operator_access_token(user, "gitlab") for _ in range(3)]

        assert tokens == ["new-access"] * 3
        assert post.call_count == 1
        assert writes == ["gitlab/user/alice/approval-consent"]
        assert json.loads(store.entries["gitlab/user/alice/approval-consent"])["refresh"] == "new-refresh"
        secret.assert_called_with("gitlab/oauth-app")

    def test_a_grant_whose_stored_value_is_gone_answers_the_consent_remedy(self) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(
            user=user, forge="gitlab", tokens=self._tokens("access", "refresh", timezone.now() + timedelta(hours=1))
        )
        forget_stored_grants()
        write_pass("gitlab/user/alice/approval-consent", "")

        with pytest.raises(OperatorOAuthUnavailableError, match="t3 login gitlab --approvals"):
            operator_access_token(user, "gitlab")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_worker_retries_storage_of_the_returned_grant(self, post: Mock, secret: Mock) -> None:
        grant = self._queue_renewal("alice")
        store = _OnceUnavailableStore([])
        store.entries[grant.entry] = read_pass(grant.entry)
        post.side_effect = [
            self._refresh_reply("alice"),
            self._refresh_reply("alice", status=400, error="invalid_grant"),
        ]

        with use_store(store):
            refresh_due_approval_grants()
            refresh_due_approval_grants()
            grant.refresh_from_db()
            assert grant.reveal().refresh_token == "alice-next-refresh"

        assert post.call_count == 1
        assert store.writes == [grant.entry, grant.entry]
        assert grant.refresh_requested_at is None
        secret.assert_called_once_with("gitlab/oauth-app")

    @patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret")
    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_missing_refresh_token_leaves_the_next_grant_serviceable(self, post: Mock, secret: Mock) -> None:
        first = self._queue_renewal("alice")
        second = self._queue_renewal("bob")
        post.side_effect = [self._refresh_reply("alice", refresh=""), self._refresh_reply("bob")]

        refresh_due_approval_grants()

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.reveal().refresh_token == "alice-old-refresh"
        assert second.reveal().refresh_token == "bob-next-refresh"
        assert second.refresh_requested_at is None
        assert post.call_count == secret.call_count == 2

    def _queue_renewal(self, handle: str) -> OperatorGrant:
        grant = OperatorGrant.objects.store(
            user=self._with_gitlab_login(handle),
            forge="gitlab",
            tokens=self._tokens(f"{handle}-access", f"{handle}-old-refresh", timezone.now()),
        )
        OperatorGrant.objects.filter(pk=grant.pk).update(refresh_requested_at=timezone.now())
        return grant

    @staticmethod
    def _refresh_reply(
        handle: str, *, refresh: str | None = None, status: int = 200, error: str = ""
    ) -> httpx.Response:
        return httpx.Response(
            status,
            request=httpx.Request("POST", "https://gitlab.example/oauth/token"),
            json={
                "access_token": f"{handle}-next-access",
                "refresh_token": f"{handle}-next-refresh" if refresh is None else refresh,
                "expires_in": 7200,
                "error": error,
            },
        )

    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_an_older_stored_copy_is_never_refreshed_from_and_says_the_consent_is_syncing(self, post: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(user=user, forge="gitlab", tokens=self._tokens("a1", "r1", timezone.now()))
        older = read_pass("gitlab/user/alice/approval-consent")
        OperatorGrant.objects.store(user=user, forge="gitlab", tokens=self._tokens("a2", "r2", timezone.now()))
        forget_stored_grants()
        write_pass("gitlab/user/alice/approval-consent", older)

        with pytest.raises(OperatorGrantSyncingError, match="try again in a few minutes"):
            operator_access_token(user, "gitlab")
        post.assert_not_called()

    @patch("teatree.core.operator_auth.operator_oauth.httpx.post")
    def test_a_process_that_cannot_store_a_refresh_never_spends_the_refresh_token(self, post: Mock) -> None:
        user = self._with_gitlab_login("alice")
        OperatorGrant.objects.store(user=user, forge="gitlab", tokens=self._tokens("a1", "r1", timezone.now()))

        with (
            patch("teatree.core.models.operator_grant.secret_writable", return_value=False),
            pytest.raises(OperatorOAuthUnavailableError, match="cannot be stored from this process"),
        ):
            operator_access_token(user, "gitlab")
        post.assert_not_called()
        assert json.loads(read_pass("gitlab/user/alice/approval-consent"))["refresh"] == "r1"

    @staticmethod
    def _with_gitlab_login(handle: str) -> object:
        user = get_user_model().objects.create_superuser(handle, email="", password="unused")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
        return user

    @staticmethod
    def _tokens(access: str, refresh: str, expires_at: datetime) -> OperatorGrantTokens:
        return OperatorGrantTokens(access_token=access, refresh_token=refresh, expires_at=expires_at)
