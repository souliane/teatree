"""The OpenID Connect sign-in mode: a bearer token of any standard provider, checked against the provider's own keys.

The provider is found through its discovery document under the configured issuer; its keys come from the document's
``jwks_uri``. Only asymmetric signatures are accepted, and the provider must mark the email verified.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urlsplit

from teatree.core.models.operator_identity import GoogleSignIn
from teatree.mcp.signed_token import ProviderKeys, SignInRefusalError, TokenCheck, fetch_json, verified_flag
from teatree.utils.sign_in_provider_http import ProviderClient, Transport, provider_client

ISSUER_ENV = "FACTORY_MCP_OIDC_ISSUER"
AUDIENCE_ENV = "FACTORY_MCP_OIDC_AUDIENCE"
DOMAIN_CLAIM_ENV = "FACTORY_MCP_OIDC_DOMAIN_CLAIM"
OIDC_SOURCE = "oidc"
DISCOVERY_PATH = "/.well-known/openid-configuration"
ACCEPTED_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)
LEEWAY_SECONDS = 30


@dataclass(frozen=True, slots=True)
class ProviderDocument:
    issuer: str
    http: ProviderClient

    def keys_url(self) -> str:
        document = fetch_json(self.http, self.issuer.rstrip("/") + DISCOVERY_PATH)
        if document.get("issuer") != self.issuer:
            msg = f"the discovery document names issuer {document.get('issuer')!r}, not {self.issuer!r}"
            raise SignInRefusalError(msg)
        if not isinstance(keys_url := document.get("jwks_uri"), str) or urlsplit(keys_url).scheme != "https":
            msg = f"the discovery document of {self.issuer} names no https jwks_uri"
            raise SignInRefusalError(msg)
        return keys_url


@dataclass(frozen=True)
class OidcVerifier:
    issuer: str
    audience: str
    domain_claim: str
    check: TokenCheck
    source: ClassVar[str] = OIDC_SOURCE
    challenge: ClassVar[str] = 'Bearer realm="mcp"'

    @classmethod
    def for_provider(
        cls, issuer: str, audience: str, *, domain_claim: str = "", transport: Transport | None = None
    ) -> "OidcVerifier":
        parts = urlsplit(issuer)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            msg = f"{ISSUER_ENV} {issuer!r} is not an https issuer URL without query or fragment"
            raise ValueError(msg)
        if not audience:
            msg = f"{AUDIENCE_ENV} is empty: name the audience the provider issues the MCP server's tokens for"
            raise ValueError(msg)
        http = provider_client(transport)
        keys = ProviderKeys(ProviderDocument(issuer, http).keys_url, http=http)
        check = TokenCheck(issuer, audience, ACCEPTED_ALGORITHMS, keys, leeway_seconds=LEEWAY_SECONDS)
        return cls(issuer, audience, domain_claim, check)

    def sign_in_of(self, headers: Mapping[str, str]) -> GoogleSignIn:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.casefold() != "bearer" or not token.strip():
            msg = "no bearer token in the Authorization header"
            raise SignInRefusalError(msg)
        claims = self.check.claims_of(token.strip())
        if verified_flag(claims) is not True:
            msg = f"the provider does not mark {claims['email']} as verified"
            raise SignInRefusalError(msg)
        domain = str(claims.get(self.domain_claim, "")) if self.domain_claim else ""
        return GoogleSignIn(email=str(claims["email"]), hosted_domain=domain, email_verified=True)
