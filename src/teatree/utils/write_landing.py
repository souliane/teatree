"""Whether the forge took a write: a 2xx only, never a redirect or an error."""

import httpx


def write_landed(status: int) -> bool:
    return httpx.codes.is_success(status)


__all__ = ["write_landed"]
