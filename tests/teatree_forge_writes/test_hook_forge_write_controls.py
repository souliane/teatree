"""The core GitLab write paths ask ``connectors.forge_writes``; without it they write as vendored core does."""

import json
import tempfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.models.send_audit import SendAudit
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post
from teatree.core.overlay_loader import get_overlay
from teatree.core.push.fast_push import GlabForge
from teatree.core.review.review_findings import neutralize_bare_references
from teatree.core.send_proxy import OutboundBlockedError, route_forge_write
from teatree.forge_writes import audit_link
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import BOT, PATH, PROJECT_ID, TOKEN, FakeGitLab, FakeSlackLog, web_url

NOTES = f"projects/{PROJECT_ID}/merge_requests/7/notes"
ISSUE = f"projects/{PROJECT_ID}/issues/5"
MR_URL = web_url("merge_requests", 9)
COMMENT_LED_MUTATION = "# set the parent\nmutation Parent($id: ID!) { workItemUpdate }"


def _glab(command: list[str], **_kwargs: object) -> CompletedProcess[str]:
    answer = json.dumps({"path_with_namespace": PATH}) if command[:2] == ["glab", "api"] else MR_URL
    return CompletedProcess(command, 0, stdout=answer)


class ForgeWritesHookCase(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        # A neighbouring test of the same worker can leave the config store unreadable; the guard would then refuse.
        self.slack = FakeSlackLog()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=self.slack))
        self.enterContext(patch("teatree.forge_writes.guard.self_identity_set", return_value={BOT, "owner"}))
        self.enterContext(patch("teatree.forge_writes.guard.current_session_id", return_value="session-1"))
        self.enterContext(patch("teatree.forge_writes.receipts.run_id", return_value="session-1"))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(declaring([entry("proj", PATH)]))
        audit_link._pending.set(())
        self.connectors = get_overlay(FACTORY_OVERLAY)
        self.run_checked = self.enterContext(patch("teatree.core.push.fast_push.run_checked", side_effect=_glab))

    def without_the_hook(self) -> None:
        self.enterContext(patch.object(self.connectors, "forge_writes", None))

    @staticmethod
    def api() -> GitLabAPI:
        return GitLabAPI(token=TOKEN)

    def create_pr(self) -> str:
        with (
            patch("teatree.core.push.fast_push.git.remote_url", return_value=f"git@gitlab.com:{PATH}.git"),
            patch("teatree.core.push.fast_push.unapprovable_author_refusal", return_value=""),
            patch("teatree.core.push.fast_push.authoring_credential_for_remote") as credential,
        ):
            credential.return_value.refusal = ""
            credential.return_value.token = TOKEN
            return GlabForge(Path("/nonexistent")).create_pr(branch="b", title="/title", body="/close")

    def upload(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".png") as picture:
            picture.write(b"png")
            picture.flush()
            self.api().upload_file(PROJECT_ID, picture.name)

    def audit_row_just_sent(self) -> int | None:
        with patch("teatree.core.send_proxy.scan_outbound_text") as scan:
            scan.return_value.refused = False
            route_forge_write(forge="gitlab", repo=PATH, text="hi", action="test_post", target="mr")
        return audit_link.claim(f"gitlab:{PATH}")

    def receipt(self) -> None:
        with patch("teatree.core.notify.notify_user") as notify:
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target="review channel",
                    action="post_comment",
                    destination="review channel",
                    artifact_url="U",
                    summary="s",
                ),
                actor="owner",
            )
        self.notified = notify


@pytest.mark.usefixtures("write_log_channel")
class TestTheOverlayHookGuardsTheWrite(ForgeWritesHookCase):
    def test_a_post_is_recorded_in_the_write_ledger(self) -> None:
        self.api().post_json(NOTES, {"body": "hi"})

        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.LANDED).count() == 1
        assert len(self.slack.lines) == 1

    def test_a_put_is_recorded_in_the_write_ledger(self) -> None:
        self.api().put_json(ISSUE, {"description": "x"})

        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.LANDED).count() == 1

    def test_a_delete_is_recorded_in_the_write_ledger(self) -> None:
        self.api().delete(f"{NOTES}/900")

        assert ForgeWrite.objects.get().kind == "note_delete"

    def test_a_mutation_led_by_a_comment_is_recorded_and_a_query_is_not(self) -> None:
        self.api().graphql("query { project { id } }")
        with pytest.raises(ForgeWriteRefusedError, match="the target repository"):
            self.api().graphql(COMMENT_LED_MUTATION, {"id": "1"})

        assert ForgeWrite.objects.get().kind == "graphql_mutation"

    def test_an_upload_is_recorded_in_the_write_ledger(self) -> None:
        self.upload()

        assert ForgeWrite.objects.get().kind == "upload"

    def test_a_glab_merge_request_create_is_recorded_with_its_text_escaped(self) -> None:
        assert self.create_pr() == MR_URL

        assert self.run_checked.call_args.args[0][5:9] == ["--title", "/title", "--description", "\\/close"]
        assert ForgeWrite.objects.get().kind == "mr_create"

    def test_a_neutralized_body_starts_no_quick_action(self) -> None:
        assert neutralize_bare_references("/close") == "\\/close"

    def test_the_send_audit_row_of_a_gitlab_send_is_remembered_for_the_write_that_follows(self) -> None:
        assert self.audit_row_just_sent() is not None

    def test_a_receipt_is_logged_to_the_factory_channel_and_sends_no_direct_message(self) -> None:
        self.receipt()

        assert len(self.slack.lines) == 1
        self.notified.assert_not_called()


class TestWithoutTheHookCoreWritesAsVendored(ForgeWritesHookCase):
    def setUp(self) -> None:
        super().setUp()
        self.without_the_hook()

    def test_a_post_is_sent_with_no_ledger_row(self) -> None:
        self.api().post_json(NOTES, {"body": "hi"})

        assert [request.method for request in self.gitlab.writes] == ["POST"]
        assert not ForgeWrite.objects.exists()

    def test_a_put_is_sent_with_no_ledger_row(self) -> None:
        self.api().put_json(ISSUE, {"description": "x"})

        assert [request.method for request in self.gitlab.writes] == ["PUT"]
        assert not ForgeWrite.objects.exists()

    def test_a_delete_is_sent_with_no_ledger_row(self) -> None:
        self.api().delete(f"{NOTES}/900")

        assert [request.method for request in self.gitlab.writes] == ["DELETE"]
        assert not ForgeWrite.objects.exists()

    def test_a_graphql_mutation_is_sent_with_no_ledger_row(self) -> None:
        self.api().graphql(COMMENT_LED_MUTATION, {"id": "1"})

        assert [request.method for request in self.gitlab.writes] == ["POST"]
        assert not ForgeWrite.objects.exists()

    def test_an_upload_is_sent_with_no_ledger_row(self) -> None:
        self.upload()

        assert [request.method for request in self.gitlab.writes] == ["POST"]
        assert not ForgeWrite.objects.exists()

    def test_a_glab_merge_request_create_runs_glab_with_the_text_as_given(self) -> None:
        assert self.create_pr() == MR_URL

        assert self.run_checked.call_args.args[0][5:9] == ["--title", "/title", "--description", "/close"]
        assert not ForgeWrite.objects.exists()

    def test_a_body_is_left_as_core_neutralized_it(self) -> None:
        assert neutralize_bare_references("/close") == "/close"

    def test_no_send_audit_row_is_remembered(self) -> None:
        assert self.audit_row_just_sent() is None

    def test_a_receipt_is_a_direct_message_and_logs_nothing(self) -> None:
        self.receipt()

        assert self.slack.lines == []
        self.notified.assert_called_once()


class TestAnUnreadableOverlayRegistry(ForgeWritesHookCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken"))
        )

    def test_every_guarded_write_is_refused_with_the_refusal_core_degrades_on(self) -> None:
        writes = {
            "post": lambda: self.api().post_json(NOTES, {"body": "hi"}),
            "put": lambda: self.api().put_json(ISSUE, {"description": "x"}),
            "delete": lambda: self.api().delete(f"{NOTES}/900"),
            "graphql mutation": lambda: self.api().graphql(COMMENT_LED_MUTATION, {"id": "1"}),
            "upload": self.upload,
            "merge request create": self.create_pr,
            "neutralised body": lambda: neutralize_bare_references("/close"),
        }
        for name, write in writes.items():
            with self.subTest(name), pytest.raises(OutboundBlockedError, match="overlay registry is unreadable"):
                write()

        assert self.gitlab.writes == []
        assert all(call.args[0][:2] == ["glab", "api"] for call in self.run_checked.call_args_list)

    def test_a_graphql_query_never_asks_the_registry(self) -> None:
        self.api().graphql("query { project { id } }")

        assert [request.method for request in self.gitlab.writes] == ["POST"]

    def test_the_audit_row_is_still_written_and_the_send_goes_on(self) -> None:
        assert self.audit_row_just_sent() is None
        assert SendAudit.objects.filter(channel="gitlab").count() == 1

    def test_a_receipt_is_a_direct_message(self) -> None:
        self.receipt()

        self.notified.assert_called_once()
