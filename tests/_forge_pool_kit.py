"""A network backend that answers HTTP/1.1 from memory and counts every connect, so the pool is judged on the wire."""

import socket
import threading
import time
from dataclasses import dataclass, field
from typing import override

import httpcore

ANSWER = b"[]"
IPV4 = "203.0.113.7"
IPV6 = "2001:db8::1"


@dataclass
class FakeClock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def resolve_both_families(host: str, port: int) -> list[tuple]:
    return [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (IPV6, port, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (IPV4, port)),
    ]


class StubStream(httpcore.NetworkStream):
    def __init__(self, backend: "StubBackend") -> None:
        self._backend = backend
        self._pending: list[bytes] = []
        self._served = 0

    @override
    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._pending.pop(0) if self._pending else b""

    @override
    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if b" HTTP/1.1\r\n" not in buffer:
            return
        request_line = buffer.split(b"\r\n", 1)[0]
        self._backend.request_lines.append(request_line)
        self._backend.requests.append(buffer)
        self._served += 1
        if self._backend.drop_reused and self._served > 1:
            return
        connection = b"keep-alive" if self._backend.keep_alive else b"close"
        head = b"HTTP/1.1 %b\r\nContent-Type: application/json\r\nConnection: %b\r\n" % (
            self._backend.status,
            connection,
        )
        head += self._backend.response_headers
        body = next((body for needle, body in self._backend.responses.items() if needle in request_line), ANSWER)
        self._pending.append(head + b"Content-Length: %d\r\n\r\n" % len(body) + body)

    @override
    def close(self) -> None:
        pass

    @override
    def start_tls(
        self, ssl_context: object, server_hostname: str | None = None, timeout: float | None = None
    ) -> "StubStream":
        return self

    @override
    def get_extra_info(self, info: str) -> object:
        return None


@dataclass
class StubBackend(httpcore.NetworkBackend):
    connect_seconds: float = 0.0
    clock: FakeClock | None = None
    clock_seconds_per_connect: float = 0.0
    keep_alive: bool = True
    drop_reused: bool = False
    status: bytes = b"200 OK"
    response_headers: bytes = b""
    failures: dict[str, Exception] = field(default_factory=dict)
    fail_first: int = 0
    responses: dict[bytes, bytes] = field(default_factory=dict)
    connects: list[str] = field(default_factory=list)
    timeouts: list[float | None] = field(default_factory=list)
    request_lines: list[bytes] = field(default_factory=list)
    requests: list[bytes] = field(default_factory=list)
    peak: int = 0
    _active: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> StubStream:
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
            self.connects.append(host)
            self.timeouts.append(timeout)
        try:
            time.sleep(self.connect_seconds)
            if self.clock is not None:
                self.clock.sleep(self.clock_seconds_per_connect)
            if host in self.failures:
                raise self.failures[host]
            if len(self.connects) <= self.fail_first:
                msg = "[Errno 111] Connection refused"
                raise httpcore.ConnectError(msg)
            return StubStream(self)
        finally:
            with self._lock:
                self._active -= 1

    @override
    def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: object = None) -> StubStream:
        raise NotImplementedError

    @override
    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
