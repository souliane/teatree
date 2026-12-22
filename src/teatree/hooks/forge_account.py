"""Whose account a forge token is, asked of the forge's own API: a deployed image has no forge program to ask."""

import json
from http.client import HTTPSConnection

from teatree.hooks._forge_tool import GITHUB

PROBE_TIMEOUT_SECONDS = 8
_GITHUB_HOST = "github.com"
_GITHUB_API = "api.github.com"
_OK = 200


def login_of(forge: str, host: str, token: str) -> str:
    """The login the forge's own API names for *token*; ``""`` when it names none."""
    api, path, key = (host, "/api/v4/user", "username")
    if forge == GITHUB:
        api, path = (_GITHUB_API, "/user") if host == _GITHUB_HOST else (host, "/api/v3/user")
        key = "login"
    connection = HTTPSConnection(api, timeout=PROBE_TIMEOUT_SECONDS)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}", "User-Agent": "teatree"})
        response = connection.getresponse()
        payload = json.load(response) if response.status == _OK else None
    finally:
        connection.close()
    login = payload.get(key) if isinstance(payload, dict) else None
    return login.strip() if isinstance(login, str) else ""
