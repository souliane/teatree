"""The webhook receiver's public address, the one place a GitHub repository hook the factory creates may point to."""

import os
from urllib.parse import urlsplit

RECEIVER_URL_SETTING = "FACTORY_WEBHOOK_PUBLIC_URL"
GITHUB_HOOK_PATH = "/hooks/github/"


def github_hook_url() -> str:
    """``https://<host>/hooks/github/`` from the receiver's public origin; ``""`` when unset or not an https origin."""
    origin = os.environ.get(RECEIVER_URL_SETTING, "").strip().rstrip("/")
    parts = urlsplit(origin)
    is_origin = parts.scheme == "https" and parts.hostname and not (parts.path or parts.query or parts.fragment)
    return f"{origin}{GITHUB_HOOK_PATH}" if is_origin else ""
