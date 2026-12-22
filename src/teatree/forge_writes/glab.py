import re
from collections.abc import Callable, Mapping
from urllib.parse import quote

import httpx

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_identity import TokenHandle
from teatree.forge_writes.guard import ForgeWriteGuard
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.git_remote import web_base_from_remote
from teatree.utils.repo_argument import project_endpoint

_MERGE_REQUEST_URL = re.compile(r"https?://[^/]+/(?P<project>.+?)/-/merge_requests/(?P<iid>\d+)")


def _endpoint(location: str) -> str:
    if match := _MERGE_REQUEST_URL.match(location):
        return f"projects/{quote(match['project'], safe='')}/merge_requests/{match['iid']}"
    return f"{project_endpoint(location)}/merge_requests"


def guarded_glab(
    token: str, method: str, location: str, fields: dict[str, str], run: Callable[[dict[str, str]], str]
) -> str:
    def send(payload: object) -> httpx.Response:
        sent = {key: str(value) for key, value in payload.items()} if isinstance(payload, Mapping) else {}
        return httpx.Response(200, json={"web_url": run(sent)})

    origin = web_base_from_remote(location)
    client = GitLabHTTPClient(token=token, base_url=f"{origin}/api/v4" if origin else GITLAB_API_URL)
    response = ForgeWriteGuard(client, bound_to=TokenHandle(token)).write(method, _endpoint(location), fields, send)
    return str(response.json()["web_url"])
