"""``pr post-test-plan`` on GitHub shows the branch's own pictures, and the recorded run counts them as read back."""

import hashlib
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

import httpx
from django.core.management import call_command
from django.test import TestCase, override_settings

import teatree.core.management.commands.pr as pr_mod
from teatree.backends.github import GitHubCodeHost
from teatree.core.management.commands._test_plan.evidence_note_check import require_posted_evidence
from teatree.core.models import PullRequest, Ticket
from teatree.types import RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._send_gate import allow_forge_repos
from tests.teatree_core.management_commands._overlays import FULL_OVERLAY, SETTINGS, _patch_overlays

SHOP = "acme/shop"
API = "acme/prices"
BOT = "factory-bot"
HEAD = "c" * 40
ISSUE = f"https://github.com/{SHOP}/issues/3"
PATH = "test-plans/evidence/shop-3/local/desk-lamp.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"desk lamp"
_MODULE = "teatree.core.management.commands._test_plan"


class _GitHub(GitHubCodeHost):
    """The real host over the recorded API, with the conversation of an issue or pull request kept here."""

    def __init__(self) -> None:
        super().__init__(token=TOKEN)
        self.threads: dict[str, list[RawAPIDict]] = {}

    def _post(self, thread: str, body: str) -> RawAPIDict:
        comment: RawAPIDict = {"id": 900 + len(self.threads), "body": body, "user": {"login": BOT}}
        self.threads.setdefault(thread, []).append(comment)
        return comment

    def current_user(self) -> str:
        return BOT

    def get_pr_author(self, *, pr_url: str) -> str:
        return BOT if pr_url else ""

    def get_issue(self, issue_url: str) -> RawAPIDict:
        return {"user": {"login": BOT}, "html_url": issue_url}

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return HEAD if slug and pr_id else ""

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self.threads.get(f"https://github.com/{repo}/pull/{pr_iid}", [])

    def list_issue_comments(self, *, issue_url: str) -> list[RawAPIDict]:
        return self.threads.get(issue_url, [])

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        return self._post(f"https://github.com/{repo}/pull/{pr_iid}", body)

    def post_issue_comment(self, *, issue_url: str, body: str) -> RawAPIDict:
        return self._post(issue_url, body)


class TestEvidenceOnAGitHubPullRequest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        allow_forge_repos(SHOP, API)
        self.ticket = Ticket.objects.create(issue_url=ISSUE, overlay="test")
        self.host = _GitHub()
        self.shot = Path(self.enterContext(tempfile.TemporaryDirectory())) / "desk-lamp.png"
        self.shot.write_bytes(PNG)

    def _serving(self, repo: str, *, private: bool) -> FakeGitHub:
        fake = FakeGitHub()
        blob = hashlib.sha1(b"blob %d\0" % len(PNG) + PNG, usedforsecurity=False).hexdigest()
        tree = [{"type": "blob", "path": PATH, "sha": blob}]
        fake.answer("GET", f"/repos/{repo}/git/trees/{HEAD}?recursive=1", {"truncated": False, "tree": tree})
        fake.answer("GET", f"/repos/{repo}", {"full_name": repo, "private": private})
        fake.rest[f"GET /repos/{repo}/contents/{PATH}?ref={HEAD}"] = httpx.Response(200, content=PNG)
        return fake

    def _post(self, repo: str, *, private: bool = True) -> dict[str, object]:
        url = f"https://github.com/{repo}/pull/7"
        PullRequest.objects.create(ticket=self.ticket, url=url, repo=repo, iid="7")
        with (
            self._serving(repo, private=private).serving(),
            patch.object(pr_mod, "code_host_from_overlay", return_value=self.host),
            patch(f"{_MODULE}.mr_post.pr_web_url_for_repo_slug", return_value=url),
            patch(f"{_MODULE}.mr_post.forge_for_repo_slug", return_value="github"),
            patch(f"{_MODULE}.mr_post.declared_identities_for_url", return_value=(BOT,)),
            patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=(BOT,)),
        ):
            return cast(
                "dict[str, object]",
                call_command("pr", "post-test-plan", "7", body="proof", files=[str(self.shot)]),
            )

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_picture_of_a_private_repository_counts_as_the_screenshot_of_the_run(self) -> None:
        posted = self._post(SHOP)

        assert posted["mr_note_url"] == f"https://github.com/{SHOP}/pull/7#issuecomment-900"
        assert posted["posted_url"] == f"{ISSUE}#issuecomment-901"
        address = f"https://github.com/{SHOP}/blob/{HEAD}/{PATH}?raw=true"
        with (
            self._serving(SHOP, private=True).serving(),
            patch(f"{_MODULE}.evidence_note_check.code_host_from_overlay", return_value=self.host),
            patch(f"{_MODULE}.evidence_note_check.self_identity_set", return_value={BOT}),
            patch(f"{_MODULE}.evidence_note_check.diff_display_impacting", return_value=True),
        ):
            for note in (posted["mr_note_url"], posted["posted_url"]):
                run = require_posted_evidence(self.ticket, head_sha=HEAD, posted_url=str(note))
                assert run.screenshots == (address,)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_private_repositorys_picture_stays_off_the_issue_of_another_one(self) -> None:
        posted = self._post(API)

        assert posted["issue_note_url"] == ""
        assert posted["posted_url"] == f"https://github.com/{API}/pull/7#issuecomment-900"
        assert list(self.host.threads) == [f"https://github.com/{API}/pull/7"]
