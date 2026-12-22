"""The reads a sign-in verifier makes of its provider: https only, no redirect followed, a short timeout."""

from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx

Transport = httpx.BaseTransport
ProviderClient = httpx.Client
_FETCH_TIMEOUT_SECONDS = 5


class ProviderReadError(Exception):
    pass


def provider_client(transport: Transport | None = None) -> ProviderClient:
    return httpx.Client(transport=transport, timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False)


def read_document(http: ProviderClient, url: str) -> Mapping[str, object]:
    if urlsplit(url).scheme != "https":
        msg = f"the sign-in provider's address {url!r} is not https"
        raise ProviderReadError(msg)
    try:
        response = http.get(url)
        response.raise_for_status()
        document = response.json()
    except (httpx.HTTPError, ValueError) as unreachable:
        msg = f"the sign-in provider did not answer {url}: {unreachable}"
        raise ProviderReadError(msg) from unreachable
    if not isinstance(document, dict):
        msg = f"the sign-in provider answered {url} with no JSON object"
        raise ProviderReadError(msg)
    return document
