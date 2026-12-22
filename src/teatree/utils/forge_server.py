"""Whether a forge URL is a plain https address on a configured server, which is then the only base a read uses."""

from urllib.parse import urlsplit

_DEFAULT_HTTPS_PORT = 443


class UntrustedForgeHostError(RuntimeError):
    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"{url!r} is not on the configured forge: {reason}")
        self.reason = reason


def configured_server(url: str, server: str) -> str:
    """*server*, when *url* is a plain https address on its host; the base is never text taken from *url*."""
    base = server.rstrip("/")
    forge_host = urlsplit(base).hostname
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UntrustedForgeHostError(url, "it is not a parsable URL") from exc
    if parts.scheme != "https":
        raise UntrustedForgeHostError(url, f"scheme {parts.scheme!r} is not https")
    if "@" in parts.netloc:
        raise UntrustedForgeHostError(url, "it carries user info")
    if port not in {None, _DEFAULT_HTTPS_PORT}:
        raise UntrustedForgeHostError(url, f"port {port} is not the default")
    if not parts.hostname or parts.hostname != forge_host:
        raise UntrustedForgeHostError(url, f"host {parts.hostname!r} is not {forge_host!r}")
    return base
