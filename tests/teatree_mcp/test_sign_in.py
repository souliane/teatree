"""Exactly one sign-in mode is configured, and either mode maps a sign-in to a person through the one mapping.

The OpenID Connect requests go through the real Starlette app, person lookup, access table and audit row; the provider
is the one boundary replaced, by an in-process transport.
"""

from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from starlette.applications import Starlette

from teatree.core.models import ConfigSetting, McpCallAudit, OperatorIdentity
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp import iap, oidc
from teatree.mcp.http_transport import MCP_PATH, http_app
from teatree.mcp.server import build_server
from teatree.mcp.sign_in import verifier_from_environment
from teatree.types import AskerLevel
from tests._overlay_hooks import StubOverlay
from tests.teatree_mcp._oidc_provider import AUDIENCE, ISSUER, Provider, bearer, token

_ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "laptop", "version": "1"}},
}
_IAP_AUDIENCE = "/projects/12345/global/backendServices/67890"


@pytest.mark.parametrize(
    ("env", "mode"),
    [
        ({iap.AUDIENCE_ENV: _IAP_AUDIENCE}, iap.IapVerifier),
        ({oidc.ISSUER_ENV: ISSUER, oidc.AUDIENCE_ENV: AUDIENCE}, oidc.OidcVerifier),
    ],
)
def test_one_configured_mode_is_the_verifier(env: Mapping[str, str], mode: type) -> None:
    assert isinstance(verifier_from_environment(env), mode)


def test_the_provider_mode_reads_the_named_domain_claim() -> None:
    env = {oidc.ISSUER_ENV: ISSUER, oidc.AUDIENCE_ENV: AUDIENCE, oidc.DOMAIN_CLAIM_ENV: " org_domain "}

    verifier = verifier_from_environment(env)

    assert isinstance(verifier, oidc.OidcVerifier)
    assert verifier.domain_claim == "org_domain"


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({}, "no sign-in mode is configured"),
        ({iap.AUDIENCE_ENV: " "}, "no sign-in mode is configured"),
        ({iap.AUDIENCE_ENV: _IAP_AUDIENCE, oidc.AUDIENCE_ENV: AUDIENCE}, "both sign-in modes"),
        ({iap.AUDIENCE_ENV: _IAP_AUDIENCE, oidc.ISSUER_ENV: ISSUER}, "both sign-in modes"),
        ({iap.AUDIENCE_ENV: _IAP_AUDIENCE, oidc.DOMAIN_CLAIM_ENV: "org_domain"}, "both sign-in modes"),
        ({oidc.DOMAIN_CLAIM_ENV: "org_domain"}, oidc.ISSUER_ENV),
        ({oidc.ISSUER_ENV: ISSUER}, oidc.AUDIENCE_ENV),
    ],
)
def test_no_mode_both_modes_or_half_a_provider_refuse_to_start(env: Mapping[str, str], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        verifier_from_environment(env)


class _Roles(ConnectorHooks):
    @staticmethod
    def mcp_caller_role(key: str) -> AskerLevel:
        return {"gitlab:amy": AskerLevel.ADMIN}.get(key, AskerLevel.UNKNOWN)


class _Overlay(_Roles, StubOverlay):
    config = OverlayConfig()


async def _post(app: Starlette, body: Mapping[str, Any], headers: Mapping[str, str]) -> httpx.Response:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp.test") as client,
    ):
        return await client.post(MCP_PATH, json=dict(body), headers={**_ACCEPT, **headers})


class TestTheServerBehindAnOpenIdConnectProvider(TestCase):
    def setUp(self) -> None:
        user = get_user_model().objects.create(username="amy")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="amy")
        OperatorIdentity.objects.create(user=user, platform="google", handle="amy@example.com")
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)
        for target in ("teatree.mcp.access.get_all_overlays", "teatree.mcp.server.get_all_overlays"):
            self.enterContext(patch(target, return_value={"a": _Overlay()}))
        self.provider = Provider()

    def post(self, body: Mapping[str, Any], headers: Mapping[str, str], *, domain_claim: str = "") -> httpx.Response:
        verifier = oidc.OidcVerifier.for_provider(
            ISSUER, AUDIENCE, domain_claim=domain_claim, transport=httpx.MockTransport(self.provider)
        )
        return async_to_sync(_post)(http_app(build_server(over_network=True), verifier), body, headers)

    def test_a_registered_person_is_served_and_the_call_is_recorded_under_the_provider_mode(self) -> None:
        listed = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ticket_list", "arguments": {}}}

        initialized = self.post(_INITIALIZE, bearer(token()))
        called = self.post(listed, bearer(token()))

        assert (initialized.status_code, called.status_code) == (200, 200), called.text
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.caller_source, row.tool) == ("gitlab:amy", "oidc", "ticket_list")

    def test_a_token_that_proves_nobody_is_refused_with_a_bearer_challenge_and_reaches_no_tool(self) -> None:
        for case, headers in {"no token": {}, "expired": bearer(token(expires_in=-600))}.items():
            with self.subTest(case=case):
                response = self.post(_INITIALIZE, headers)

                assert response.status_code == 401, response.text
                assert response.headers["www-authenticate"].startswith("Bearer")
        assert not McpCallAudit.objects.exists()

    def test_a_provider_that_does_not_answer_lets_nobody_in(self) -> None:
        self.provider.down = True

        assert self.post(_INITIALIZE, bearer(token())).status_code == 401

    def test_an_unregistered_email_is_refused_while_sign_up_is_off(self) -> None:
        response = self.post(_INITIALIZE, bearer(token(email="new@example.com", org_domain="example.com")))

        assert response.status_code == 403, response.text
        assert not OperatorIdentity.objects.filter(handle="new@example.com").exists()

    def test_the_sign_up_domain_registers_an_account_whose_domain_claim_names_it(self) -> None:
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.com")
        signed_up = bearer(token(email="new@example.com", org_domain="example.com"))

        without_claim = self.post(_INITIALIZE, signed_up)
        with_claim = self.post(_INITIALIZE, signed_up, domain_claim="org_domain")

        assert (without_claim.status_code, with_claim.status_code) == (403, 200), with_claim.text
        assert OperatorIdentity.objects.filter(platform="google", handle="new@example.com").count() == 1
