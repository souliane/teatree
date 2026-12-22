"""Classify a network host from its name or IP literal without resolving DNS."""

from ipaddress import ip_address


def is_loopback_host(host: str) -> bool:
    if host.removesuffix(".").casefold() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False
