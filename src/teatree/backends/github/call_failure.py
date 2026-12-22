"""The failure a GitHub call raises, with its rate headers and message, and whether it was a genuine 404."""

import httpx

from teatree.utils.command_redaction import redact_secrets
from teatree.utils.run import CommandFailedError

_RATE_HEADERS = (("x-ratelimit-resource", "resource"), ("x-ratelimit-remaining", "remaining"), ("retry-after", "retry"))


def call_failure(argv: list[str], response: httpx.Response) -> CommandFailedError:
    details = [
        f"{label}={redact_secrets(value)[:50]}"
        for header, label in _RATE_HEADERS
        if (value := response.headers.get(header))
    ]
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(message := payload.get("message"), str) and message.strip():
        details.append(redact_secrets(" ".join(message.split()))[:200])
    suffix = f": {' '.join(details)}" if details else ""
    return CommandFailedError(argv, 1, "", f"GitHub API: HTTP {response.status_code}{suffix}")


def is_not_found(exc: CommandFailedError) -> bool:
    """Whether the request failed with a genuine HTTP 404, read from the first status in the error text."""
    return exc.http_status == httpx.codes.NOT_FOUND
