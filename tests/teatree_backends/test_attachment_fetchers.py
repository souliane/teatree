"""A Notion reference in a ticket is fetched headlessly at intake; a fetch the factory cannot settle holds once."""

import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase, override_settings

from teatree.backends.attachment_fetchers import install_attachment_fetchers
from teatree.core.intake.attachment_fetch_registry import resolve_attachment_fetcher
from teatree.core.intake.attachment_manifest import (
    AttachmentFetchError,
    AttachmentKind,
    AttachmentRef,
    ticket_attachment_refusal,
)
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.core.runners.base import RunnerResult
from teatree.core.tasks import execute_provision
from teatree.ops.models import Operator, UserSecret
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import NOTION_USER_TOKENS, user_secret_id
from teatree.user_secrets.personal_notion import own_notion_token
from tests.teatree_backends.notion._fake_notion import FakeNotion, install_fake_notion
from tests.teatree_core.conftest import IMMEDIATE_BACKEND

OWN_TOKEN = "ntn-owner-own"
READ_PROJECT = "acme/product"
IN_SCOPE_ISSUE = f"https://gitlab.com/{READ_PROJECT}/-/issues/315"
_ELSEWHERE_ISSUE = "https://gitlab.com/elsewhere/repo/-/issues/9"
_SIGNED_FILE = (
    "https://file.notion.so/f/f/space-id/attach-id/spec.pdf"
    "?table=block&id=block-id&spaceId=space-id&expirationTimestamp=9999999999&signature=abc"
)
_UNSIGNED_FILE = "https://file.notion.so/f/f/space-id/attach-id/spec.pdf"


def page_url(notion: FakeNotion) -> str:
    return f"https://www.notion.so/Spec-{notion.page_id.replace('-', '')}"


def headless_notion(test: TestCase) -> FakeNotion:
    """No browser, no NOTION_TOKEN, no routed integration; the served admin connected their own Notion token."""
    test.enterContext(patch.dict(sys.modules, {"browser_cookie3": None}))
    test.enterContext(patch.dict(os.environ))
    os.environ.pop("NOTION_TOKEN", None)
    answering = type(get_overlay("t3-teatree"))
    test.enterContext(patch.object(answering, "notion_own_token", staticmethod(own_notion_token)))
    test.enterContext(patch.object(answering, "get_issue_tracker_projects", lambda _self: [READ_PROJECT]))
    Operator.objects.create_first_admin("owner")
    UserSecret.objects.create(
        operator=Operator.objects.get(gitlab_handle="owner"),
        kind="notion",
        container_id=user_secret_id("notion", "owner"),
        fingerprint="0" * 12,
    )
    store = {NOTION_USER_TOKENS.instance("owner"): OWN_TOKEN}
    test.enterContext(
        patch.object(pass_store, "pass_or_default", side_effect=lambda entry, default="": store.get(entry, default))
    )
    notion = install_fake_notion(test.enterContext(pytest.MonkeyPatch.context()))
    notion.heading("Spec", level=1)
    notion.paragraph("Ship the export.")
    return notion


class TestIntakeFetchesANotionPageReference(TestCase):
    def setUp(self) -> None:
        self.notion = headless_notion(self)
        self.att_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _intake(self, issue_url: str = IN_SCOPE_ISSUE, *, text: str = "") -> Ticket:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=issue_url,
            repos=["repo-a"],
            extra={"branch": "ac-repo-a-315-x"},
            state=Ticket.State.WORK_STARTED,
        )
        with (
            override_settings(**IMMEDIATE_BACKEND),
            patch("teatree.core.runners.WorktreeProvisioner") as provisioner,
            patch(
                "teatree.core.intake.attachment_manifest.ticket_text_sources",
                return_value=[f"Spec: {text or page_url(self.notion)}"],
            ),
            patch("teatree.core.intake.attachment_manifest.attachments_dir_for", return_value=self.att_dir),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned 1 worktree(s)")
            execute_provision.enqueue(ticket.pk)
        return ticket

    def _card(self, ticket: Ticket) -> str:
        assert not ticket.tasks.filter(phase="planning").exists()
        return DeferredQuestion.objects.get(dedupe_marker=f"attachment-hold:{ticket.pk}").question

    def test_a_shared_page_is_written_as_markdown_naming_who_read_it_and_planning_starts_without_a_card(
        self,
    ) -> None:
        ticket = self._intake()

        assert ticket.tasks.filter(phase="planning").exists()
        assert not DeferredQuestion.objects.filter(dedupe_marker=f"attachment-hold:{ticket.pk}").exists()
        (cached,) = self.att_dir.iterdir()
        assert cached.read_text(encoding="utf-8") == (
            f"<!-- {page_url(self.notion)} read by integration 'Factory' (bot id bot-1, workspace 'Acme') "
            "with the served person's own token -->\n\n# Spec\n\nShip the export.\n"
        )
        assert set(self.notion.bearer_tokens) == {OWN_TOKEN}

    def test_a_page_not_shared_with_the_integration_holds_on_one_card_naming_notions_answer_and_the_cli_group(
        self,
    ) -> None:
        self.notion.unshared_pages.add(self.notion.page_id)

        card = self._card(ticket := self._intake())

        assert "NotionNotSharedError: integration 'Factory' (bot id bot-1, workspace 'Acme')" in card
        assert f"cannot see page {self.notion.page_id} (Notion answers 404)" in card
        assert f"`t3 teatree ticket attachments {ticket.pk} --fetch`" in card
        assert "t3 t3-teatree" not in card

    def test_the_persons_token_never_reads_for_a_ticket_outside_the_projects_its_overlay_reads(self) -> None:
        card = self._card(self._intake(_ELSEWHERE_ISSUE))

        assert "NotionTokenMissingError" in card
        assert self.notion.bearer_tokens == []

    def test_the_persons_token_never_reads_for_the_same_project_name_on_a_forge_its_overlay_does_not_read(
        self,
    ) -> None:
        for elsewhere in (
            f"https://gitlab.lookalike.example/{READ_PROJECT}/-/issues/316",
            f"https://github.com/{READ_PROJECT}/issues/317",
        ):
            with self.subTest(issue=elsewhere), patch.object(get_overlay("t3-teatree").config, "code_host", "gitlab"):
                card = self._card(self._intake(elsewhere))

                assert "NotionTokenMissingError" in card
                assert self.notion.bearer_tokens == []

    def test_what_is_logged_and_cached_names_the_page_without_its_query(self) -> None:
        with self.assertLogs("teatree.backends.attachment_fetchers", "INFO") as logged:
            self._intake(text=f"{page_url(self.notion)}?pvs=4&token=not-for-a-log")

        (cached,) = self.att_dir.iterdir()
        assert f"<!-- {page_url(self.notion)} read by" in cached.read_text(encoding="utf-8")
        assert "not-for-a-log" not in "".join((*logged.output, cached.read_text(encoding="utf-8")))
        assert "bot id" not in "".join(logged.output)

    def test_a_write_that_fails_part_way_keeps_the_hold_and_a_retry_writes_the_whole_page(self) -> None:
        write_text = Path.write_text

        def cut_short(path: Path, text: str, **options: str) -> int:
            write_text(path, text[:10], **options)
            raise OSError(28, "No space left on device")

        with patch.object(Path, "write_text", cut_short):
            ticket = self._intake()

        assert "No space left on device" in self._card(ticket)
        assert list(self.att_dir.iterdir()) == []

        with (
            patch("teatree.core.intake.attachment_manifest.ticket_text_sources", return_value=[page_url(self.notion)]),
            patch("teatree.core.intake.attachment_manifest.attachments_dir_for", return_value=self.att_dir),
        ):
            assert ticket_attachment_refusal(ticket) is None
        (cached,) = self.att_dir.iterdir()
        assert cached.read_text(encoding="utf-8").endswith("# Spec\n\nShip the export.\n")

    def test_a_lookalike_host_is_refused_before_any_request(self) -> None:
        lookalike = f"https://evil.example/www.notion.so/Spec-{self.notion.page_id.replace('-', '')}"

        card = self._card(self._intake(text=lookalike))

        assert "evil.example is not a Notion page or file host" in card
        assert self.notion.requests == []


class TestNotionFileUrls:
    @pytest.fixture(autouse=True)
    def _cdn_with_no_browser(self) -> Iterator[None]:
        install_attachment_fetchers()
        self.requested: list[str] = []

        def cdn(request: httpx.Request) -> httpx.Response:
            self.requested.append(str(request.url))
            if request.url.host == "file.notion.so" and "redirect=away" in str(request.url):
                return httpx.Response(302, headers={"Location": "https://collector.example/steal"})
            if "outage=1" in str(request.url):
                return httpx.Response(503)
            return httpx.Response(200, content=b"%PDF")

        with (
            patch.dict(sys.modules, {"browser_cookie3": None}),
            patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, request: cdn(request)),
        ):
            yield

    def _fetch(self, url: str, dest: Path) -> Path:
        fetcher = resolve_attachment_fetcher(AttachmentKind.NOTION)
        assert fetcher is not None
        return fetcher(AttachmentRef(url, AttachmentKind.NOTION), dest)

    def test_a_signed_file_url_downloads_with_no_browser_session(self, tmp_path: Path) -> None:
        assert self._fetch(_SIGNED_FILE, tmp_path / "spec.pdf").read_bytes() == b"%PDF"

    def test_an_unsigned_file_url_is_refused_as_a_file_not_read_as_a_page(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not signed"):
            self._fetch(_UNSIGNED_FILE, tmp_path / "spec.pdf")

    def test_a_redirect_off_the_notion_file_hosts_is_refused_and_never_followed(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"refused https://collector\.example/steal"):
            self._fetch(f"{_SIGNED_FILE}&redirect=away", tmp_path / "spec.pdf")

        assert [url for url in self.requested if "collector.example" in url] == []

    def test_a_failed_download_names_the_file_and_the_status_without_its_signature(self, tmp_path: Path) -> None:
        with pytest.raises(AttachmentFetchError) as failed:
            self._fetch(f"{_SIGNED_FILE}&outage=1", tmp_path / "spec.pdf")

        assert str(failed.value) == ("HTTPStatusError: 503 from https://file.notion.so/f/f/space-id/attach-id/spec.pdf")
