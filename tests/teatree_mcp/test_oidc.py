"""A bearer token of a standard OpenID Connect provider: found through discovery, checked against the provider's keys.

The provider (its discovery document and its key set) is an in-process transport over locally generated keys.
"""

from collections.abc import Callable, Mapping

import httpx
import pytest

from teatree.core.models.operator_identity import GoogleSignIn
from teatree.mcp.oidc import DISCOVERY_PATH, LEEWAY_SECONDS, OidcVerifier
from teatree.mcp.signed_token import SignInRefusalError
from tests.teatree_mcp._oidc_provider import AUDIENCE, EMAIL, ISSUER, OTHER_KEY, Provider, bearer, token


@pytest.fixture
def provider() -> Provider:
    return Provider()


def verifier(provider: Provider, *, domain_claim: str = "") -> OidcVerifier:
    return OidcVerifier.for_provider(
        ISSUER, AUDIENCE, domain_claim=domain_claim, transport=httpx.MockTransport(provider)
    )


def test_a_valid_token_names_its_verified_email_and_no_domain(provider: Provider) -> None:
    assert verifier(provider).sign_in_of(bearer(token())) == GoogleSignIn(EMAIL, "", email_verified=True)
    assert provider.asked == ["/realms/factory" + DISCOVERY_PATH, "/realms/factory/certs"]


def test_the_named_domain_claim_fills_the_domain_the_sign_up_rule_reads(provider: Provider) -> None:
    signed = verifier(provider, domain_claim="org_domain").sign_in_of(bearer(token(org_domain="example.com")))

    assert signed.hosted_domain == "example.com"


def test_a_token_a_little_past_its_expiry_is_accepted_within_the_clock_skew(provider: Provider) -> None:
    assert verifier(provider).sign_in_of(bearer(token(expires_in=-(LEEWAY_SECONDS // 2)))).email == EMAIL


@pytest.mark.parametrize(
    ("mint", "reason"),
    [
        pytest.param(lambda: token(expires_in=-(LEEWAY_SECONDS + 60)), "expired", id="expired"),
        pytest.param(lambda: token(aud="another-service"), "Audience doesn.t match", id="wrong-audience"),
        pytest.param(lambda: token(iss="https://other.example.test"), "issuer", id="wrong-issuer"),
        pytest.param(lambda: token(key=OTHER_KEY), "Signature verification failed", id="wrong-signature"),
        pytest.param(lambda: token(key=None, algorithm="none"), "algorithm 'none'", id="alg-none"),
        pytest.param(lambda: token(key="s" * 32, algorithm="HS256"), "algorithm 'HS256'", id="symmetric"),
        pytest.param(lambda: token(kid="unknown"), "no key 'unknown'", id="unknown-kid"),
        pytest.param(lambda: token(email_verified=False), "verified", id="email-not-verified"),
        pytest.param(lambda: token(drop=("email_verified",)), "verified", id="email-verified-missing"),
        pytest.param(lambda: token(drop=("email",)), '"email"', id="no-email"),
        pytest.param(lambda: "not-a-token", "not valid", id="garbage"),
    ],
)
def test_a_token_that_proves_nobody_is_refused(provider: Provider, mint: Callable[[], str], reason: str) -> None:
    presented = mint()
    with pytest.raises(SignInRefusalError, match=reason):
        verifier(provider).sign_in_of(bearer(presented))


@pytest.mark.parametrize(
    "headers", [{}, {"authorization": "Basic YW15OnB3"}, {"authorization": "Bearer "}, {"x-other": "Bearer x"}]
)
def test_a_request_without_a_bearer_token_is_refused_before_the_provider_is_asked(
    provider: Provider, headers: Mapping[str, str]
) -> None:
    with pytest.raises(SignInRefusalError, match="no bearer token"):
        verifier(provider).sign_in_of(headers)
    assert provider.asked == []


def test_a_provider_that_does_not_answer_refuses_every_token(provider: Provider) -> None:
    provider.down = True

    with pytest.raises(SignInRefusalError, match="did not answer"):
        verifier(provider).sign_in_of(bearer(token()))


def test_a_discovery_document_naming_another_issuer_is_not_trusted(provider: Provider) -> None:
    provider.document_issuer = "https://elsewhere.example.test"

    with pytest.raises(SignInRefusalError, match="names issuer"):
        verifier(provider).sign_in_of(bearer(token()))
    assert provider.asked == ["/realms/factory" + DISCOVERY_PATH]


@pytest.mark.parametrize(
    ("issuer", "audience", "reason"),
    [
        ("http://id.example.test", AUDIENCE, "https issuer"),
        ("https://id.example.test?realm=x", AUDIENCE, "https issuer"),
        ("", AUDIENCE, "https issuer"),
        (ISSUER, "", "is empty"),
    ],
)
def test_malformed_provider_settings_are_refused_at_start(issuer: str, audience: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        OidcVerifier.for_provider(issuer, audience)
