import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import unquote

import httpx
import pytest
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.models import ConfigSetting
from teatree.deployment_mode import MODE_SETTING, SWITCHES
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.seam_default.credentials import BotCredential

PRODUCT = "example/product"
RULED = "example-group/example-product"
FACTORY = "example-group/tooling/example-factory"
CANARY = "identity-canary-secret-92f7"
#: The client's own read, for a test whose forge fake answers the project read itself.
READ_GITLAB = GitLabHTTPClient.get_json


def _read_project(client: GitLabHTTPClient, endpoint: str) -> object:
    ref = endpoint.removeprefix("projects/")
    if ref != endpoint and "/" not in ref and not ref.isdecimal():
        return {"path_with_namespace": unquote(ref)}
    return READ_GITLAB(client, endpoint)


@contextmanager
def personal_without_a_writer() -> Iterator[None]:
    with patch.dict("os.environ", {MODE_SETTING: "personal", SOCKET_SETTING: ""}):
        for name in SWITCHES:
            os.environ.pop(name, None)
        yield


@pytest.mark.usefixtures("cold_config_store")
class IdentityCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(GitLabHTTPClient, "get_json", _read_project))
        self.until = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
        self.grant()
        self.config = patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("bot-token"))
        self.config.start()
        self.addCleanup(self.config.stop)
        self.owner = patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value="operator")
        self.owner.start()
        self.addCleanup(self.owner.stop)

    def grant(self, **changes: object) -> None:
        record = {
            "repo": PRODUCT,
            "actions": ["git_push", "hook_clone", "mr_write"],
            "until": self.until,
            "granted_by": "operator",
            "reason": "temporary lane",
            "ref": "test authorization",
        } | changes
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {"forge_identity_exceptions": [record]}})

    @staticmethod
    def forge(method: str, url: str, **kwargs: object) -> httpx.Response:
        request = httpx.Request(method, url)
        headers = kwargs.get("headers", {})
        token = headers.get("PRIVATE-TOKEN")
        if "personal_access_tokens/self" in url:
            return httpx.Response(
                200,
                json={"scopes": ["write_repository"], "user_id": 71, "expires_at": "2099-01-01", "revoked": False},
                request=request,
            )
        if url.endswith("/user"):
            return httpx.Response(200, json={"id": 71, "username": "operator"}, request=request)
        if "members/all/" in url and token != "bot-token":
            return httpx.Response(200, json={"access_level": 30}, request=request)
        return httpx.Response(404 if token == "bot-token" else 200, json={}, request=request)
