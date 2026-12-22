import os
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from tests._forge_write_kit import FakeSlackLog

PROJECT = os.environ.get("FACTORY_QUICK_ACTION_PROBE_PROJECT", "")
TOKEN = os.environ.get("FACTORY_QUICK_ACTION_PROBE_TOKEN", "")
ESCAPED = "\\/confidential"
CONNECT_RETRIES = 6
RUNS_WHEN_RAW = {
    "a backtick fence whose info string holds a backtick": "``` a`b\n/confidential\n```",
    "a carriage return before the slash": "x\n\r/confidential",
    "a fence inside a list item": "- item\n  ```\n/confidential\n  ```",
}
INERT_WHEN_RAW = {
    "a tilde fence": "~~~\n/confidential\n~~~",
    "a four-backtick fence": "````\n/confidential\n````",
    "a suggestion fence": "```suggestion:-0+0\n/confidential\n```",
    "an indented line in a fence under a list item": "- run\n  ```\n  /confidential\n  ```",
}

pytestmark = [
    pytest.mark.live_gitlab,
    pytest.mark.timeout(900),
    pytest.mark.skipif(not (PROJECT and TOKEN), reason="needs a throwaway project, CI run tracked in #499"),
]


@pytest.fixture(autouse=True)
def no_real_gitlab() -> None:
    """This module is the one that talks to GitLab, so the suite-wide refusal is lifted here."""


def _raw(method: str, endpoint: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=CONNECT_RETRIES), timeout=httpx.Timeout(30, connect=10)
    ) as client:
        response = client.request(
            method, f"https://gitlab.com/api/v4/{endpoint}", headers={"PRIVATE-TOKEN": TOKEN}, json=payload
        )
    response.raise_for_status()
    return response.json()


class QuickActionProbeTests(TestCase):
    """Posts to a real private project and reads back whether GitLab ran the slash command.

    The raw control at the end must run the command, or the probe could pass whatever GitLab did.
    """

    def setUp(self) -> None:
        username = str(_raw("GET", "user")["username"]).casefold()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.forge_writes.guard.self_identity_set", return_value={username}))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.project = f"projects/{quote(PROJECT, safe='')}"
        self.api = GitLabAPI(token=TOKEN)
        created = self.api.post_json(f"{self.project}/issues", {"title": "quick-action probe"}) or {}
        self.issue = f"{self.project}/issues/{created['iid']}"
        self.addCleanup(_raw, "PUT", self.issue, {"state_event": "close"})

    def confidential(self) -> bool:
        return bool(_raw("GET", self.issue)["confidential"])

    def reset(self) -> None:
        _raw("PUT", self.issue, {"confidential": False})

    def test_each_form_the_escape_rewrites_runs_when_raw_and_is_inert_through_the_guard(self) -> None:
        for label, body in RUNS_WHEN_RAW.items():
            with self.subTest(label):
                self.reset()
                _raw("POST", f"{self.issue}/notes", {"body": body})
                assert self.confidential(), f"{label} does not run raw, so it proves nothing"

                self.reset()
                self.api.post_json(f"{self.issue}/notes", {"body": body})
                assert not self.confidential(), f"{label} ran through the guard"

    def test_each_fence_form_the_escape_leaves_raw_is_inert_on_gitlab(self) -> None:
        for label, body in INERT_WHEN_RAW.items():
            with self.subTest(label):
                _raw("POST", f"{self.issue}/notes", {"body": body})
                assert not self.confidential(), f"{label} ran, so the escape may not leave it raw"

    def test_gitlab_runs_a_raw_slash_command_and_none_of_the_escaped_or_fenced_forms(self) -> None:
        self.api.post_json(f"{self.issue}/notes", {"body": "/confidential"})
        assert not self.confidential(), "an escaped note ran the command"

        self.api.put_json(self.issue, {"description": "intro\n/confidential"})
        assert not self.confidential(), "an escaped description ran the command"
        assert ESCAPED in str(_raw("GET", self.issue)["description"])

        self.api.post_json(f"{self.issue}/notes", {"body": "```\n/confidential\n```"})
        assert not self.confidential(), "a fenced command ran"

        _raw("POST", f"{self.issue}/notes", {"body": "    /confidential"})
        assert not self.confidential(), "an indented command left raw ran"

        _raw("POST", f"{self.issue}/notes", {"body": "/confidential"})
        assert self.confidential(), "the raw control did not run, so this probe cannot tell"
