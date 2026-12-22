import socket
import time
from collections.abc import Callable, Iterable, Sequence

import httpcore

from teatree.forge_client.pool.admission import ConnectAdmission, SlotRefused
from teatree.forge_client.pool.stats import ConnectStats

type Address = tuple[int, int, int, str, tuple[object, ...]]
type Resolver = Callable[[str, int], Sequence[Address]]

_FAMILY = {socket.AF_INET: "IPv4", socket.AF_INET6: "IPv6"}
_DEFAULT_WAIT_SECONDS = 5.0


def resolve_addresses(host: str, port: int) -> Sequence[Address]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


class AdmittedBackend(httpcore.NetworkBackend):
    """Opens a connection only when the admission caps allow it, one address at a time, naming each failure."""

    def __init__(
        self,
        inner: httpcore.NetworkBackend,
        admission: ConnectAdmission,
        stats: ConnectStats,
        *,
        resolve: Resolver = resolve_addresses,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._admission = admission
        self._stats = stats
        self._resolve = resolve
        self._clock = clock

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[tuple] | None = None,
    ) -> httpcore.NetworkStream:
        peer = f"{host}:{port}"
        deadline = self._clock() + (_DEFAULT_WAIT_SECONDS if timeout is None else timeout)
        try:
            addresses = self._resolve(host, port)
        except OSError as exc:
            self._stats.connect_failed()
            msg = f"{peer}: DNS lookup failed: {exc}"
            raise httpcore.ConnectError(msg) from exc
        failures: list[str] = []
        timed_out = 0
        refused = False
        last_failure: Exception | None = None
        for family, *_, sockaddr in addresses:
            ip = str(sockaddr[0])
            try:
                return self._attempt(ip, port, deadline, local_address, socket_options)
            except SlotRefused as exc:
                failures.append(str(exc))
                refused = True
                break
            except (httpcore.ConnectTimeout, httpcore.ConnectError) as exc:
                last_failure = exc
                timed_out += isinstance(exc, httpcore.ConnectTimeout)
                failures.append(f"{_FAMILY.get(family, family)} {ip}: {exc}")
        msg = f"{peer}: {'; '.join(failures) or 'DNS returned no addresses'}"
        timeout = refused or (bool(failures) and timed_out == len(failures))
        error = (httpcore.ConnectTimeout if timeout else httpcore.ConnectError)(msg)
        error.__context__ = last_failure  # httpcore's pool re-raises `from None`, which keeps only the context
        raise error

    def _attempt(
        self,
        ip: str,
        port: int,
        deadline: float,
        local_address: str | None,
        socket_options: Iterable[tuple] | None,
    ) -> httpcore.NetworkStream:
        with self._admission.slot(wait_seconds=max(0.0, deadline - self._clock())):
            started = self._clock()
            try:
                stream = self._inner.connect_tcp(
                    ip, port, max(0.0, deadline - self._clock()), local_address, socket_options
                )
            except (httpcore.ConnectTimeout, httpcore.ConnectError):
                self._stats.connect_failed()
                raise
            self._stats.connected(self._clock() - started)
            return stream
