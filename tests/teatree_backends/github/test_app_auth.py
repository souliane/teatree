import base64
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from teatree.backends.github.api import api_app_call
from teatree.backends.github.app_auth import AppAuthError, InstallationTokens, TokenRequest
from teatree.core.send_proxy import OutboundBlockedError
from tests._github_api_fake import FakeGitHub

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
APP_ID = 4242
MINT = "POST /app/installations/77/access_tokens"
READ_PERMISSIONS = {"contents": "read", "metadata": "read"}
READ = TokenRequest(77, tuple(READ_PERMISSIONS.items()), repository_ids=(9001,))


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def pem(key: rsa.RSAPrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _minted(fake: FakeGitHub, token: str, *, expires: datetime) -> None:
    answer = {"token": token, "expires_at": expires.isoformat(), "permissions": {"contents": "read"}}
    fake.answer("POST", "/app/installations/77/access_tokens", answer, status=201)


def _claims(jwt: str) -> dict[str, object]:
    payload = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_a_token_is_minted_once_and_reused_until_five_minutes_before_it_ends(pem: str) -> None:
    clock, fake = Clock(), FakeGitHub(bearer=None)
    _minted(fake, "ghs_invented_first", expires=NOW + timedelta(hours=1))
    tokens = InstallationTokens(clock=clock)

    with fake.serving():
        first = tokens.token(APP_ID, pem, READ)
        clock.now = NOW + timedelta(minutes=54)
        again = tokens.token(APP_ID, pem, READ)
        _minted(fake, "ghs_invented_second", expires=NOW + timedelta(hours=2))
        clock.now = NOW + timedelta(minutes=56)
        renewed = tokens.token(APP_ID, pem, READ)

    assert (first.token, again.token, renewed.token) == (
        "ghs_invented_first",
        "ghs_invented_first",
        "ghs_invented_second",
    )
    assert fake.targets == [MINT, MINT]
    assert json.loads(fake.requests[0].content) == {"repository_ids": [9001], "permissions": READ_PERMISSIONS}
    assert first.level == 20


def test_the_bearer_is_a_jwt_the_app_key_signed(key: rsa.RSAPrivateKey, pem: str) -> None:
    fake = FakeGitHub(bearer=None)
    _minted(fake, "ghs_invented", expires=NOW + timedelta(hours=1))

    with fake.serving():
        InstallationTokens(clock=Clock()).token(APP_ID, pem, READ)

    jwt = fake.requests[0].headers["Authorization"].removeprefix("Bearer ")
    signing_input, _, signature = jwt.rpartition(".")
    key.public_key().verify(
        base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        signing_input.encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    assert _claims(jwt)["iss"] == str(APP_ID)


def test_a_token_for_no_repository_is_refused_before_any_request(pem: str) -> None:
    fake = FakeGitHub(bearer=None)

    with fake.serving(), pytest.raises(AppAuthError, match="no repository"):
        InstallationTokens(clock=Clock()).token(APP_ID, pem, TokenRequest(77, (("contents", "read"),)))

    assert fake.requests == []


@pytest.mark.parametrize(
    ("endpoint", "bearer"),
    [
        ("repos/example-owner/example-repo/issues", "a-jwt"),
        ("app-manifests/an-invented-code/conversions", "a-jwt"),
        ("app/installations/77/access_tokens", ""),
    ],
    ids=["a-repository-write", "a-code-exchange-with-a-token", "a-mint-with-no-token"],
)
def test_an_app_call_reaches_only_the_app_s_own_endpoints_with_their_own_credential(endpoint: str, bearer: str) -> None:
    fake = FakeGitHub(bearer=None)

    with fake.serving(), pytest.raises(OutboundBlockedError):
        api_app_call("POST", endpoint, {"title": "x"}, bearer=bearer)

    assert fake.requests == []
