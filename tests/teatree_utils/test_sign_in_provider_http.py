from collections.abc import Callable

import httpx
import pytest

from teatree.utils.sign_in_provider_http import ProviderReadError, provider_client, read_document

URL = "https://id.example.test/keys"


def _read(answer: Callable[[httpx.Request], httpx.Response], url: str = URL) -> object:
    return read_document(provider_client(httpx.MockTransport(answer)), url)


def test_the_provider_s_document_is_returned() -> None:
    assert _read(lambda _request: httpx.Response(200, json={"keys": []})) == {"keys": []}


def test_an_address_that_is_not_https_is_never_asked() -> None:
    asked: list[httpx.Request] = []

    with pytest.raises(ProviderReadError, match="not https"):
        _read(lambda request: asked.append(request) or httpx.Response(200, json={}), "http://id.example.test/keys")

    assert asked == []


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        pytest.param(httpx.Response(302, headers={"location": URL}), "did not answer", id="redirect"),
        pytest.param(httpx.Response(503), "did not answer", id="server-error"),
        pytest.param(httpx.Response(200, text="no"), "did not answer", id="not-json"),
        pytest.param(httpx.Response(200, json=[]), "no JSON object", id="not-an-object"),
    ],
)
def test_anything_but_a_document_is_refused_naming_the_address(response: httpx.Response, reason: str) -> None:
    with pytest.raises(ProviderReadError, match=reason) as refused:
        _read(lambda _request: response)

    assert URL in str(refused.value)
