"""A capped GET of a forge file: a job log or an artifact, its token sent to the forge's own origin only."""

import httpx

MAX_RAW_BYTES = 256 * 1024 * 1024
MAX_REDIRECTS = 20
RAW_TIMEOUT_SECONDS = 120.0


def capped(response: httpx.Response, limit: int) -> bytes:
    too_large = f"response exceeds {limit} bytes; request a smaller page"
    if int(response.headers.get("content-length", "0")) > limit:
        raise ValueError(too_large)
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=65536):
        if len(body) + len(chunk) > limit:
            raise ValueError(too_large)
        body.extend(chunk)
    return bytes(body)


def origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


def download(url: str, token: str, *, limit: int = MAX_RAW_BYTES) -> bytes:
    """A GET whose token goes to *url* only: a redirect is followed off the forge's origin without it, never onto it."""
    forge, headers = origin(httpx.URL(url)), {"PRIVATE-TOKEN": token}
    with httpx.Client(timeout=RAW_TIMEOUT_SECONDS) as client:
        target = httpx.URL(url)
        for _hop in range(MAX_REDIRECTS + 1):
            with client.stream("GET", target, headers=headers) as response:
                if not response.has_redirect_location:
                    response.raise_for_status()
                    return capped(response, limit)
                target = response.url.join(response.headers["Location"])
            if origin(target) == forge:
                msg = f"the forge redirected {url} to {target.copy_with(query=None)} on its own origin: not followed"
                raise ValueError(msg)
            headers = {}
    msg = f"more than {MAX_REDIRECTS} redirects from {url}"
    raise httpx.TooManyRedirects(msg, request=httpx.Request("GET", url))
