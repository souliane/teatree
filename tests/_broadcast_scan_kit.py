import os
from unittest.mock import create_autospec, patch
from urllib.parse import quote, urlsplit

import httpx
import pytest
from django.test import TestCase

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ConfigSetting, Mode, ModeOverride
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.types import RawAPIDict
from tests._followup_forge_kit import REVIEW_CHANNEL

CHANNEL = REVIEW_CHANNEL.channel_id
TS = "1779990001.000001"
GITLAB_API = "https://gitlab.com/api/v4/projects"
HEAD_SHA = "abc123"
HEAD_PUSHED_AT = "2026-11-01T09:00:00+00:00"
APPROVED_AT = "2026-11-01T10:00:00+00:00"

type Answer = tuple[int, RawAPIDict, dict[str, str]]


def mr_url(project: str, iid: int) -> str:
    return f"https://gitlab.com/example-group/{project}/-/merge_requests/{iid}"


def api_url(project: str, iid: int) -> str:
    return f"{GITLAB_API}/{quote(f'example-group/{project}', safe='')}/merge_requests/{iid}"


def answer(state: str = "opened", *, author: str = "a-colleague", upvotes: int = 0) -> Answer:
    return 200, {"state": state, "upvotes": upvotes, "author": {"username": author}, "sha": HEAD_SHA}, {}


def approvals_url(project: str, iid: int) -> str:
    return f"{api_url(project, iid)}/approvals"


def approvals(*, approved_by: str = "") -> Answer:
    people = [{"user": {"username": approved_by}, "approved_at": APPROVED_AT}] if approved_by else []
    return 200, {"approved_by": people, "approvals_left": 0 if approved_by else 1}, {}


def refusal(status: int, headers: dict[str, str] | None = None) -> Answer:
    return status, {"message": f"{status} refused"}, headers or {}


class GitlabForge:
    def __init__(self, answers: dict[str, Answer]) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self.tokens: list[str] = []

    def __call__(self, url: str, *, headers: dict[str, str] | None = None, **_: object) -> httpx.Response:
        if url.endswith("/approvals"):
            status, payload, headers = self.answers.get(url, approvals())
            return httpx.Response(status, json=payload, headers=headers, request=httpx.Request("GET", url))
        if (path := urlsplit(url).path).endswith(("/versions", "/notes", "/discussions")):
            listed = [{"head_commit_sha": HEAD_SHA, "created_at": HEAD_PUSHED_AT}] if path.endswith("/versions") else []
            return httpx.Response(200, json=listed, request=httpx.Request("GET", url))
        self.seen.append(url)
        self.tokens.append((headers or {}).get("PRIVATE-TOKEN", ""))
        if url not in self.answers:
            pytest.fail(f"unexpected GitLab read: {url}")
        status, payload, headers = self.answers[url]
        return httpx.Response(status, json=payload, headers=headers, request=httpx.Request("GET", url))


def enter_present_posture(case: TestCase, forge: GitlabForge) -> None:
    case.enterContext(patch.dict(os.environ, {"PATH": ""}))
    case.enterContext(patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(forge)))
    case.enterContext(
        patch("teatree.core.overlays.forge_credential_provider.read_pass", return_value="not-a-real-credential")
    )
    case.enterContext(patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post"))
    Mode.objects.update_or_create(name="present", defaults={"entries": {}, "allowed_actions": ["*"]})
    ModeOverride.objects.set_override("present", reason="the posture this test exercises")
    ConfigSetting.objects.set_value("send_proxy_allowlist", [CHANNEL])


def scan_message(
    text: str, *, owner_identities: tuple[str, ...] = (), backend: MessagingBackend | None = None, author: str = ""
) -> list[ScanSignal]:
    backend = backend or create_autospec(MessagingBackend, instance=True)
    backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT"}
    message: RawAPIDict = {"text": text, "ts": TS, **({"user": author} if author else {})}
    backend.fetch_message.side_effect = lambda *, channel, ts: message if (channel, ts) == (CHANNEL, TS) else {}

    def history(*, channel: str) -> list[RawAPIDict]:
        return [message] if channel == CHANNEL else []

    scanner = SlackBroadcastsScanner(
        backend=backend,
        channels=[CHANNEL],
        fetch_channel_history=history,
        classify_mrs=ForgeMrStateClassifier(),
        overlay="t3-teatree",
        owner_identities=owner_identities,
    )
    return scanner.scan()
