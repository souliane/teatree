"""The Slack REST leaf's short-lived ``httpx.Client``; a caller-supplied client is borrowed, never closed."""

import httpx

_READ_TIMEOUT = 15.0
_CONNECT_TIMEOUT = 5.0
# httpcore replays only a ConnectError or ConnectTimeout, so a request that reached the host is never sent twice.
_CONNECT_RETRIES = 3


def client_or_default(client: httpx.Client | None) -> tuple[httpx.Client, bool]:
    """Return ``(client, owns_it)``; ``owns_it`` is False for a borrowed client."""
    if client is not None:
        return client, False
    return (
        httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT),
            transport=httpx.HTTPTransport(retries=_CONNECT_RETRIES),
        ),
        True,
    )
