"""The proxy's answer to an HTTP CONNECT from a run pod, read as its status code."""

import re
import socket
from collections.abc import Mapping
from urllib.parse import urlsplit

CONNECT_SECONDS = 3.0
CONNECT_RETRY_SECONDS = 10.0
HTTP_STATUS = re.compile(r"^HTTP/\d(\.\d)? (\d{3})")


def connect_answer(env: Mapping[str, str], host: str, seconds: float) -> int | None:
    proxy = urlsplit(env.get("HTTPS_PROXY", ""))
    if not proxy.hostname or not proxy.port:
        return None
    request = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode()
    try:
        with socket.create_connection((proxy.hostname, proxy.port), timeout=seconds) as conn:
            conn.sendall(request)
            matched = HTTP_STATUS.match(conn.recv(1024).decode(errors="replace"))
    except OSError:
        return None
    return int(matched.group(2)) if matched else None


def connect_status(env: Mapping[str, str], host: str) -> int | None:
    """The proxy's answer to a CONNECT, asked a second time and given longer when the first got no answer at all.

    A dropped upstream SYN is retransmitted after about a second and is no verdict on the proxy; only two
    silent tries read as no answer. An answer, a refusal included, is final.
    """
    for seconds in (CONNECT_SECONDS, CONNECT_RETRY_SECONDS):
        if (status := connect_answer(env, host, seconds)) is not None:
            return status
    return None
