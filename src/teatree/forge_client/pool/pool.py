import ipaddress
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from typing import ClassVar, override

import httpcore
import httpx

from teatree.backends.http_retry import SimpleRetryTransport
from teatree.forge_client.pool.admission import ConnectAdmission
from teatree.forge_client.pool.backend import AdmittedBackend, Resolver, resolve_addresses
from teatree.forge_client.pool.stats import ConnectStats

logger = logging.getLogger(__name__)

MAX_CONNECTIONS = 4
KEEPALIVE_SECONDS = 30.0
DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_REPLAYABLE = frozenset({"GET", "HEAD"})


def https_proxy_url(environ: Mapping[str, str]) -> str | None:
    """The proxy a slot reaches the forge through: only the egress proxy has DNS and a route out of a slot."""
    if "*" in _no_proxy_entries(environ):
        return None
    return environ.get("HTTPS_PROXY") or environ.get("https_proxy") or None


def _no_proxy_entries(environ: Mapping[str, str]) -> list[str]:
    raw = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
    return [entry.strip().lstrip(".") for entry in raw.split(",") if entry.strip()]


def _bypass_patterns(entry: str) -> list[str]:
    """The mount patterns of one NO_PROXY entry: an address matches itself, a domain also its subdomains."""
    host = entry.removeprefix("*.").lstrip(".")
    bare = host.strip("[]")
    try:
        address = ipaddress.ip_address(bare)
    except ValueError:
        candidates = [f"all://{host}", f"all://*.{host}"]
    else:
        candidates = [f"all://[{bare}]" if isinstance(address, ipaddress.IPv6Address) else f"all://{bare}"]
    kept = []
    for pattern in candidates:
        try:
            httpx.URL(pattern)
        except httpx.InvalidURL:
            logger.warning("NO_PROXY pattern %r of entry %r is not valid, ignored", pattern, entry)
            continue
        kept.append(pattern)
    return kept


def retrying_connects(attempt: Callable[[], httpx.Response]) -> httpx.Response:
    return SimpleRetryTransport(env_prefix="T3_GITLAB_HTTP").run(attempt, idempotent=False)


class PooledTransport(httpx.HTTPTransport):
    def __init__(self, backend: AdmittedBackend, stats: ConnectStats, *, proxy_url: str | None = None) -> None:
        ssl_context = httpx.create_ssl_context()
        super().__init__(verify=ssl_context)
        if proxy_url:
            self._pool: httpcore.ConnectionPool = httpcore.HTTPProxy(
                proxy_url=proxy_url,
                ssl_context=ssl_context,
                max_connections=MAX_CONNECTIONS,
                max_keepalive_connections=MAX_CONNECTIONS,
                keepalive_expiry=KEEPALIVE_SECONDS,
                network_backend=backend,
            )
        else:
            self._pool = httpcore.ConnectionPool(
                ssl_context=ssl_context,
                max_connections=MAX_CONNECTIONS,
                max_keepalive_connections=MAX_CONNECTIONS,
                keepalive_expiry=KEEPALIVE_SECONDS,
                network_backend=backend,
            )
        self._stats = stats

    @override
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._stats.request()
        connected = False
        extensions = request.extensions
        previous_trace = extensions.get("trace")

        def trace(name: str, info: Mapping[str, object]) -> None:
            nonlocal connected
            if name == "connection.connect_tcp.complete":
                connected = True
            if previous_trace is not None:
                previous_trace(name, info)

        request.extensions = {**extensions, "trace": trace}
        try:
            response = self._send(request)
            if not connected:
                self._stats.reused()
            return response
        finally:
            request.extensions = extensions
            self._stats.log_if_due()

    def _send(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except httpx.RemoteProtocolError:
            if request.method not in _REPLAYABLE:
                raise
            return super().handle_request(request)


class RejectResponseCookies(DefaultCookiePolicy):
    @override
    def set_ok(self, cookie: Cookie, request: object) -> bool:
        return False


class ForgePool:
    """The one keep-alive client of a process, so every GitLab call shares its connections and its connect caps."""

    _shared: ClassVar["ForgePool | None"] = None
    _shared_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(
        self,
        *,
        inner: httpcore.NetworkBackend | None = None,
        resolve: Resolver = resolve_addresses,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pid = os.getpid()
        self.stats = ConnectStats(clock=clock)
        backend = AdmittedBackend(
            inner or httpcore.SyncBackend(),
            ConnectAdmission(clock=clock, sleep=sleep),
            self.stats,
            resolve=resolve,
            clock=clock,
        )
        direct = PooledTransport(backend, self.stats)
        self.client = httpx.Client(
            transport=direct,
            mounts=self._proxy_mounts(backend, direct),
            timeout=DEFAULT_TIMEOUT,
            cookies=CookieJar(policy=RejectResponseCookies()),
        )

    def _proxy_mounts(self, backend: AdmittedBackend, direct: PooledTransport) -> dict[str, PooledTransport]:
        """HTTPS goes through the environment's proxy, the hosts named in NO_PROXY and plain HTTP stay direct.

        A client with its own transport ignores the proxy variables, which left every slot without a route to the forge.
        """
        proxy_url = https_proxy_url(os.environ)
        if proxy_url is None:
            return {}
        via_proxy = PooledTransport(backend, self.stats, proxy_url=proxy_url)
        bypass = {pattern: direct for entry in _no_proxy_entries(os.environ) for pattern in _bypass_patterns(entry)}
        return {"https://": via_proxy, **bypass}

    @classmethod
    def shared(cls) -> "ForgePool":
        with cls._shared_lock:
            if cls._shared is None or cls._shared.pid != os.getpid():
                cls._shared = cls()
            return cls._shared
