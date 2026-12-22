"""Measure whether a direct TCP connection to a configured endpoint can be made."""

import errno
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

_CLOSED = {errno.ECONNREFUSED, errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM}


@dataclass(frozen=True, slots=True)
class TcpProbe:
    reachable: bool | None
    detail: str


def _endpoint(address: str) -> tuple[str, int] | None:
    if not address.isprintable() or any(character.isspace() for character in address):
        return None
    host, _, port = address.rpartition(":")
    if not port.isascii() or not port.isdecimal():
        return None
    if ":" in host and not host.startswith("["):
        address = f"[{host}]:{port}"
    try:
        parts = urlsplit(f"//{address}")
        if (
            parts.hostname
            and parts.port
            and parts.username is None
            and not (parts.path or parts.query or parts.fragment)
        ):
            return parts.hostname, parts.port
    except ValueError:
        pass
    return None


def probe_tcp_endpoint(address: str, *, timeout: float = 3.0) -> TcpProbe:
    if (endpoint := _endpoint(address)) is None:
        return TcpProbe(None, f"{address!r} needs a host and numeric TCP port")
    try:
        targets = socket.getaddrinfo(*endpoint, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return TcpProbe(None, f"{endpoint[0]} did not resolve here, so the direct path was not tried")
    unknown = TcpProbe(None, f"could not try a TCP connection to {address}")
    verdict = TcpProbe(reachable=False, detail=f"{address} refuses a TCP connect")
    for family, kind, proto, _, target in targets:
        try:
            with socket.socket(family, kind, proto) as probe:
                probe.settimeout(timeout)
                try:
                    probe.connect(target)
                except OSError as exc:
                    if not isinstance(exc, TimeoutError) and exc.errno not in _CLOSED:
                        verdict = unknown
                    continue
        except OSError:
            verdict = unknown
            continue
        return TcpProbe(reachable=True, detail=f"{address} answers a TCP connect")
    return verdict if targets else unknown
