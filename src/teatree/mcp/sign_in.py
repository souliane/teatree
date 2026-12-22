"""Who calls the MCP server over HTTP: the configured sign-in mode proves a sign-in; one function maps it to a person.

Exactly one mode is configured: the Identity-Aware Proxy (``FACTORY_MCP_IAP_AUDIENCE``) or an OpenID Connect provider
(``FACTORY_MCP_OIDC_ISSUER`` and ``FACTORY_MCP_OIDC_AUDIENCE``). A signed-in email is a registered person, or, for an
account at the sign-up domain, one registered on first use.
"""

import logging
import os
from collections.abc import Mapping

from asgiref.sync import sync_to_async
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from teatree.config import get_effective_settings
from teatree.core.models import OperatorIdentity
from teatree.core.models.operator_identity import GoogleSignIn
from teatree.mcp import iap, oidc
from teatree.mcp.access import Caller
from teatree.mcp.signed_token import SignInRefusalError, SignInVerifier
from teatree.mcp.transport_caller import CALLER_STATE
from teatree.types import AskerLevel

logger = logging.getLogger(__name__)


def verifier_from_environment(env: Mapping[str, str] = os.environ) -> SignInVerifier:
    iap_audience = env.get(iap.AUDIENCE_ENV, "").strip()
    issuer, audience = env.get(oidc.ISSUER_ENV, "").strip(), env.get(oidc.AUDIENCE_ENV, "").strip()
    domain_claim = env.get(oidc.DOMAIN_CLAIM_ENV, "").strip()
    if iap_audience and (issuer or audience or domain_claim):
        msg = f"both sign-in modes are configured: set {iap.AUDIENCE_ENV} or the {oidc.ISSUER_ENV} pair, not both"
        raise ValueError(msg)
    if iap_audience:
        return iap.IapVerifier.for_audience(iap_audience)
    if issuer or audience or domain_claim:
        return oidc.OidcVerifier.for_provider(issuer, audience, domain_claim=domain_claim)
    msg = (
        f"no sign-in mode is configured: set {iap.AUDIENCE_ENV} behind the Identity-Aware Proxy, "
        f"or {oidc.ISSUER_ENV} and {oidc.AUDIENCE_ENV} for an OpenID Connect provider"
    )
    raise ValueError(msg)


def caller_for(sign_in: GoogleSignIn, source: str) -> Caller | None:
    identity = OperatorIdentity.objects.signed_in(
        sign_in, signup_domain=get_effective_settings().self_signup_email_domain
    )
    if identity is None:
        return None
    if not (forge_key := OperatorIdentity.objects.person_key(identity.key)):
        return Caller.signed_up(identity.key, source, over_network=True)
    caller = Caller.person(forge_key, source, over_network=True)
    return None if caller.role is AskerLevel.UNKNOWN else caller


class SignInCallerMiddleware:
    def __init__(self, app: ASGIApp, *, verifier: SignInVerifier, open_paths: frozenset[str]) -> None:
        self.app = app
        self.verifier = verifier
        self.open_paths = open_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return
        try:
            sign_in = await sync_to_async(self.verifier.sign_in_of, thread_sensitive=False)(Headers(scope=scope))
        except SignInRefusalError as refused:
            challenge = {"www-authenticate": self.verifier.challenge} if self.verifier.challenge else {}
            await _refusal(401, str(refused), challenge)(scope, receive, send)
            return
        caller = await sync_to_async(caller_for, thread_sensitive=True)(sign_in, self.verifier.source)
        if caller is None:
            await _refusal(403, f"{sign_in.email} is not a person of this factory")(scope, receive, send)
            return
        scope.setdefault("state", {})[CALLER_STATE] = caller
        await self.app(scope, receive, send)


def _refusal(status: int, reason: str, headers: Mapping[str, str] | None = None) -> PlainTextResponse:
    logger.warning("MCP over HTTP refused (%s): %s", status, reason)
    return PlainTextResponse(f"MCP sign-in refused: {reason}", status_code=status, headers=dict(headers or {}))
