"""Reusable connector-preflight probes an overlay wires into its preflight.

Core owns the preflight seam (:meth:`ConnectorHooks.connector_preflight`) and these are
the probes for it, so no overlay writes its own transport classification. The dangerous failures are the
fail-OPEN ones: a broken connector produces a quiet no-op loop rather than an error.

This module is that probe library, written and tested ONCE:

:func:`is_transient` is the single transient/definitive taxonomy, decided in one
place so "DNS / connect / read-timeout / transient-5xx ⇒ transient; 4xx ⇒
definitive" is testable on its own.

:func:`reachability_probe` is a generic HTTP host-reachability probe encoding the
non-obvious inversion "any HTTP status proves the host is up; only a transport
failure is down".
"""

import logging
from collections.abc import Callable

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 5.0

#: A ``5xx`` status is a transient server error; a ``4xx`` is a definitive rejection.
_SERVER_ERROR_MIN = 500


def is_transient_status(status: int) -> bool:
    return status >= _SERVER_ERROR_MIN


def is_transient(exc: BaseException) -> bool:
    """Classify a probe failure: transient (proves nothing) vs definitive.

    Transient — never hard-fail a healthy loop on these: a DNS failure, a
    connect / read / pool timeout, a network or protocol error, or a transient
    ``5xx`` HTTP status. Definitive — a ``4xx`` HTTP status (a live host that
    rejected the request), a malformed URL, or an unsupported scheme (a
    configuration bug, not a blip). Anything unrecognised is treated as
    definitive: an unexpected error is not something to silently fail open on.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return is_transient_status(exc.response.status_code)
    if isinstance(exc, httpx.TransportError):
        # Covers ConnectError (incl. DNS), the timeouts, and protocol/network
        # errors — all transient — EXCEPT an unsupported scheme, a config bug.
        return not isinstance(exc, httpx.UnsupportedProtocol)
    return False


def reachability_probe(
    *,
    name: str,
    url: str,
    required: bool = True,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Callable[[], bool | None]:
    """Return a zero-arg probe asserting *url*'s host is reachable.

    ANY HTTP status proves the host is up — for a pure reachability check a
    ``401`` / ``403`` is a SUCCESS signal (the host answered), so the probe passes
    on any response. A TRANSIENT transport failure proves nothing and never
    hard-fails (fail-open on a blip); a DEFINITIVE transport failure (a malformed
    URL or unsupported scheme) raises for a required connector and warns for an
    optional one. Tolerated failures return False so an open incident survives.
    """

    def probe() -> bool | None:
        try:
            httpx.get(url, timeout=timeout, follow_redirects=True)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            if is_transient(exc):
                logger.warning("reachability probe for %r hit a transient error, not failing: %s", name, exc)
            else:
                message = f"connector {name!r} unreachable at {url}: {exc}"
                if required:
                    raise RuntimeError(message) from exc
                logger.warning("%s (optional connector — continuing degraded)", message)
            return False
        return None

    return probe


__all__ = ["is_transient", "is_transient_status", "reachability_probe"]
