"""The Identity-Aware Proxy sign-in mode: the proxy's signed assertion, checked against Google's keys.

The load balancer's IAP signs every request it admits; in this mode the server trusts that signature and nothing else
(no shared token, no client-supplied identity header).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from teatree.core.models.operator_identity import GoogleSignIn
from teatree.mcp.signed_token import ProviderKeys, SignInRefusalError, TokenCheck, verified_flag
from teatree.utils.sign_in_provider_http import Transport, provider_client

ASSERTION_HEADER = "x-goog-iap-jwt-assertion"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_KEYS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_SOURCE = "iap"
AUDIENCE_ENV = "FACTORY_MCP_IAP_AUDIENCE"
_BACKEND_AUDIENCE = re.compile(r"/projects/\d+/global/backendServices/\d+")


@dataclass(frozen=True)
class IapVerifier:
    audience: str
    check: TokenCheck
    source: ClassVar[str] = IAP_SOURCE
    challenge: ClassVar[str] = ""

    @classmethod
    def for_audience(cls, audience: str, *, transport: Transport | None = None) -> "IapVerifier":
        if not _BACKEND_AUDIENCE.fullmatch(audience):
            msg = (
                f"{AUDIENCE_ENV} {audience!r} is not /projects/<number>/global/backendServices/<id>, "
                "the MCP backend's id on the load balancer"
            )
            raise ValueError(msg)
        keys = ProviderKeys(lambda: IAP_KEYS_URL, http=provider_client(transport))
        return cls(audience, TokenCheck(IAP_ISSUER, audience, frozenset({"ES256"}), keys))

    def sign_in_of(self, headers: Mapping[str, str]) -> GoogleSignIn:
        if not (assertion := headers.get(ASSERTION_HEADER, "")):
            msg = f"no {ASSERTION_HEADER} header: the request did not pass the Identity-Aware Proxy"
            raise SignInRefusalError(msg)
        claims = self.check.claims_of(assertion)
        return GoogleSignIn(
            email=str(claims["email"]), hosted_domain=str(claims.get("hd", "")), email_verified=verified_flag(claims)
        )
