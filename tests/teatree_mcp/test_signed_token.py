"""The keys behind every sign-in token: kept for a short time, refetched for a new key id at most once a cooldown.

The key endpoint is an in-process transport and the clock is a counter; nothing reaches the network.
"""

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from teatree.mcp.signed_token import KEYS_LIFESPAN_SECONDS, REFETCH_COOLDOWN_SECONDS, ProviderKeys, SignInRefusalError
from teatree.utils.sign_in_provider_http import provider_client

KEYS_URL = "https://id.example.test/keys"
_FIRST = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_SECOND = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class KeySet:
    def __init__(self) -> None:
        self.published: dict[str, rsa.RSAPrivateKey] = {"one": _FIRST}
        self.fetches = 0
        self.down = False

    def __call__(self, _request: httpx.Request) -> httpx.Response:
        self.fetches += 1
        if self.down:
            return httpx.Response(503)
        keys = [
            {**RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "alg": "RS256", "use": "sig"}
            for kid, key in self.published.items()
        ]
        return httpx.Response(200, json={"keys": keys})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def key_set() -> KeySet:
    return KeySet()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def keys(key_set: KeySet, clock: Clock) -> ProviderKeys:
    return ProviderKeys(lambda: KEYS_URL, http=provider_client(httpx.MockTransport(key_set)), clock=clock)


def test_a_known_key_is_served_from_the_cache_until_its_lifespan_ends(
    keys: ProviderKeys, key_set: KeySet, clock: Clock
) -> None:
    keys.key_for("one", "RS256")
    clock.now += KEYS_LIFESPAN_SECONDS - 1
    keys.key_for("one", "RS256")
    assert key_set.fetches == 1

    clock.now += 1
    keys.key_for("one", "RS256")
    assert key_set.fetches == 2


def test_a_rotated_key_is_found_once_the_cooldown_after_the_last_fetch_has_passed(
    keys: ProviderKeys, key_set: KeySet, clock: Clock
) -> None:
    keys.key_for("one", "RS256")
    key_set.published = {"two": _SECOND}

    with pytest.raises(SignInRefusalError, match="no key 'two'"):
        keys.key_for("two", "RS256")
    clock.now += REFETCH_COOLDOWN_SECONDS

    assert keys.key_for("two", "RS256").key_id == "two"
    assert key_set.fetches == 2


def test_a_flood_of_unknown_key_ids_fetches_the_keys_once_per_cooldown(
    keys: ProviderKeys, key_set: KeySet, clock: Clock
) -> None:
    for attempt in range(REFETCH_COOLDOWN_SECONDS - 1):
        clock.now += 1
        with pytest.raises(SignInRefusalError, match="no key"):
            keys.key_for(f"forged-{attempt}", "RS256")

    assert key_set.fetches == 1


@pytest.mark.parametrize("warm", [False, True], ids=["first-fetch", "after-expiry"])
def test_a_provider_that_does_not_answer_refuses_every_token_and_is_not_asked_again_within_the_cooldown(
    keys: ProviderKeys, key_set: KeySet, clock: Clock, *, warm: bool
) -> None:
    if warm:
        keys.key_for("one", "RS256")
        clock.now += KEYS_LIFESPAN_SECONDS
    key_set.down = True
    fetched = key_set.fetches

    with pytest.raises(SignInRefusalError, match="did not answer"):
        keys.key_for("one", "RS256")
    with pytest.raises(SignInRefusalError, match="are stale"):
        keys.key_for("one", "RS256")

    assert key_set.fetches == fetched + 1


def test_a_key_declared_for_one_algorithm_is_refused_for_another(keys: ProviderKeys) -> None:
    with pytest.raises(SignInRefusalError, match="is for RS256, the token says RS512"):
        keys.key_for("one", "RS512")


def test_a_key_set_address_that_is_not_https_is_refused(key_set: KeySet) -> None:
    keys = ProviderKeys(lambda: "http://id.example.test/keys", http=provider_client(httpx.MockTransport(key_set)))

    with pytest.raises(SignInRefusalError, match="not https"):
        keys.key_for("one", "RS256")
    assert key_set.fetches == 0
