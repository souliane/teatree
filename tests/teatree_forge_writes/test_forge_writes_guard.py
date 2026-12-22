import os
import tempfile
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.db import DatabaseError
from django.test import TestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.payloads import WORK_ITEM_CONVERT_MUTATION, WorkItemRef
from teatree.backends.types import Service
from teatree.config.closed_projects import ProjectWriteRefusedError
from teatree.config.control_database import URL_SETTING
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.push.fast_push import GlabForge
from teatree.core.send_proxy import OutboundBlockedError, route_forge_write
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.forge_writer.slack_log import LOG_CHANNEL_SETTING
from teatree.forge_writes import audit_link, guard
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.forge_writes.limits import WriteLimits
from teatree.mcp.server import build_server
from teatree.ops.models import ForgeWrite, GitLabProject, Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.run import CommandFailedError
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._declared_repos import BOT_ACTIONS, declaring, entry
from tests._forge_write_kit import (
    BOT,
    COLLEAGUE,
    MR_IID,
    PATH,
    PROJECT_ID,
    TOKEN,
    FakeGitLab,
    FakeReviewedMergeRequest,
    FakeSlackLog,
    web_url,
)
from tests._overlay_hooks import hooked

pytestmark = pytest.mark.usefixtures("write_log_channel")

MR_NOTES = f"projects/{PROJECT_ID}/merge_requests/7/notes"
ISSUES = f"projects/{PROJECT_ID}/issues"
FACTORY_REPO = "example-group/tooling/example-factory"
RUN = "session-1"


class GuardCase(TestCase):
    author = BOT
    login = BOT
    fake_gitlab = FakeGitLab

    def setUp(self) -> None:
        self.gitlab = self.enterContext(self.fake_gitlab(author=self.author, login=self.login))
        self.slack = FakeSlackLog()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=self.slack))
        self.enterContext(patch("teatree.forge_writes.guard.self_identity_set", return_value={BOT, "owner"}))
        self.enterContext(patch("teatree.forge_writes.guard.current_session_id", return_value=RUN))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(
            declaring([entry("fixture-project", PATH), entry("factory", FACTORY_REPO, actions=list(BOT_ACTIONS))])
        )
        audit_link._pending.set(())
        GitLabProject.objects.learn(PROJECT_ID, PATH)
        self.config = get_overlay(FACTORY_OVERLAY).config

    def set_caps(self, *, per_item: int = 120, per_day: int = 2000) -> None:
        self.enterContext(patch.object(self.config, "forge_write_cap_per_item_per_hour", per_item))
        self.enterContext(patch.object(self.config, "forge_write_cap_per_day", per_day))

    @staticmethod
    def api() -> GitLabAPI:
        return GitLabAPI(token=TOKEN)


class TheDeclaredRepositoriesTests(GuardCase):
    def test_no_write_goes_out_while_the_declared_repositories_cannot_be_read(self) -> None:
        merge = f"projects/{PROJECT_ID}/merge_requests/7/merge"
        for write in (
            lambda: self.api().post_json(MR_NOTES, {"body": "hi"}),
            lambda: self.api().post_json(ISSUES, {"title": "a finding"}),
            lambda: self.api().put_json(merge, {}),
        ):
            with (
                self.subTest(),
                declaring(readable=False),
                pytest.raises(ForgeWriteRefusedError, match="no forge write goes out: the repos row could not be read"),
            ):
                write()

        assert self.gitlab.writes == []
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED).count() == 3

    def test_a_closed_project_takes_no_write(self) -> None:
        with (
            declaring([entry("repo", PATH, closed=True)]),
            pytest.raises(ForgeWriteRefusedError, match="closed to the factory"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert self.gitlab.writes == []


class CapTests(GuardCase):
    def test_a_write_past_the_per_item_cap_is_refused_unsent_recorded_warned_and_logged(self) -> None:
        self.set_caps(per_item=2)
        for _ in range(2):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        with (
            self.assertLogs("teatree.forge_writes.guard", "WARNING") as logs,
            pytest.raises(ForgeWriteRefusedError, match="2 writes per item per hour"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.gitlab.writes) == 2
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED).count() == 1
        assert "refused" in logs.output[0]
        assert [line for line in self.slack.lines if line.startswith("refused note")]

    def test_the_daily_cap_counts_writes_on_different_merge_requests(self) -> None:
        self.set_caps(per_day=2)
        for iid in (7, 8):
            self.api().post_json(f"projects/{PROJECT_ID}/merge_requests/{iid}/notes", {"body": "hi"})

        with pytest.raises(ForgeWriteRefusedError, match="2 writes per day"):
            self.api().post_json(f"projects/{PROJECT_ID}/merge_requests/9/notes", {"body": "hi"})

        assert len(self.gitlab.writes) == 2

    def test_a_ledger_that_cannot_count_refuses_the_write(self) -> None:
        with (
            patch.object(ForgeWrite.objects, "reserve", side_effect=DatabaseError("locked")),
            pytest.raises(ForgeWriteRefusedError, match="cannot count"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert self.gitlab.writes == []

    def test_a_refusal_is_both_an_http_error_and_an_outbound_block(self) -> None:
        self.set_caps(per_item=0)

        with pytest.raises(ForgeWriteRefusedError) as refused:
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert isinstance(refused.value, httpx.HTTPError)
        assert isinstance(refused.value, OutboundBlockedError)

    def test_a_status_returning_write_is_refused_loudly_not_as_a_status_code(self) -> None:
        self.set_caps(per_item=0)

        with pytest.raises(ForgeWriteRefusedError):
            self.api().post_status(f"projects/{PROJECT_ID}/merge_requests/7/approve")

        assert self.gitlab.writes == []

    def test_a_put_keeps_the_idempotent_flag_of_its_caller_for_the_retry_machine(self) -> None:
        edit = f"projects/{PROJECT_ID}/merge_requests/7"
        with patch.object(GitLabAPI, "_run", autospec=True, side_effect=GitLabAPI._run) as run:
            self.api().put_response(edit, {"title": "a"}, idempotent=False)
            self.api().put_json(f"projects/{PROJECT_ID}/merge_requests/7/notes/900", {"body": "x"})

        flags = [call.kwargs["idempotent"] for call in run.call_args_list]
        assert (flags.count(False), flags[-1]) == (1, True)

    def test_a_write_gitlab_rejects_is_a_failed_row_that_still_counts_and_returns_its_status(self) -> None:
        self.set_caps(per_item=1)
        self.gitlab.write_status = 422

        status = self.api().post_status(MR_NOTES, {"body": "x"})

        assert (status, ForgeWrite.objects.get().status) == (422, ForgeWrite.Status.FAILED)
        with pytest.raises(ForgeWriteRefusedError):
            self.api().post_status(MR_NOTES, {"body": "x"})


class EveryWriteVerbTests(GuardCase):
    def test_a_graphql_mutation_is_counted_and_logged_and_a_query_is_not(self) -> None:
        self.api().graphql("query { project { id } }")
        assert ForgeWrite.objects.count() == 0

        item = WorkItemRef(PATH, 5, "gid://gitlab/WorkItem/1")
        self.api().graphql(WORK_ITEM_CONVERT_MUTATION, {"id": item.global_id, "typeId": "2"}, work_item=item)

        assert ForgeWrite.objects.get().kind == "graphql_mutation"
        assert len(self.slack.lines) == 1

    def test_a_delete_is_counted(self) -> None:
        status = self.api().delete(f"projects/{PROJECT_ID}/merge_requests/7/notes/900")

        assert status == httpx.codes.NO_CONTENT
        assert ForgeWrite.objects.get().kind == "note_delete"

    def test_an_upload_is_counted_and_logged(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".png") as picture:
            picture.write(b"png")
            picture.flush()
            self.api().upload_file(PROJECT_ID, picture.name)

        assert ForgeWrite.objects.get().kind == "upload"
        assert len(self.slack.lines) == 1

    def test_a_delete_past_the_cap_is_refused_unsent(self) -> None:
        self.set_caps(per_item=0)

        with pytest.raises(ForgeWriteRefusedError):
            self.api().delete(f"projects/{PROJECT_ID}/merge_requests/7/notes/900")

        assert self.gitlab.writes == []


class ErrorPathTests(GuardCase):
    def test_limits_that_cannot_be_read_refuse_the_write_and_log_nothing(self) -> None:
        with (
            patch.object(WriteLimits, "current", side_effect=ValueError("bad")),
            pytest.raises(ForgeWriteRefusedError, match="limits cannot be read"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert self.gitlab.writes == []
        assert ForgeWrite.objects.get().status == ForgeWrite.Status.REFUSED
        assert self.slack.lines == []

    def test_a_redirect_is_no_landed_write(self) -> None:
        self.gitlab.write_status = 302

        status = self.api().post_status(MR_NOTES, {"body": "x"})

        assert (status, ForgeWrite.objects.get().status) == (302, ForgeWrite.Status.FAILED)

    def test_a_send_that_raises_marks_the_row_failed_and_reraises(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                reason = "down"
                raise httpx.ConnectError(reason)
            return self.gitlab._transport(request)

        with (
            patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond),
            pytest.raises(httpx.ConnectError),
        ):
            GitLabAPI(token=TOKEN, max_retries=0).post_json(MR_NOTES, {"body": "hi"})

        row = ForgeWrite.objects.get()
        assert (row.status, "ConnectError" in row.reason) == (ForgeWrite.Status.FAILED, True)

    def test_a_ledger_that_fails_after_the_send_does_not_fail_the_write(self) -> None:
        with (
            patch.object(ForgeWrite, "landed", side_effect=DatabaseError("locked")),
            self.assertLogs("teatree.forge_writes.guard", "WARNING"),
        ):
            note = self.api().post_json(MR_NOTES, {"body": "hi"})

        assert note is not None
        assert note["id"] == 901

    def test_an_item_that_is_not_an_object_is_refused(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/issues/5"):
                return httpx.Response(200, json=[], request=request)
            return self.gitlab._transport(request)

        with (
            patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond),
            pytest.raises(ForgeWriteRefusedError, match="did not come back as an item"),
        ):
            self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"description": "x"})

    def test_a_response_without_an_object_keeps_the_request_project(self) -> None:
        with patch.object(FakeGitLab, "_answer", return_value=[]):
            item = WorkItemRef(PATH, 5, "gid://gitlab/WorkItem/1")
            self.api().graphql(WORK_ITEM_CONVERT_MUTATION, {"id": item.global_id, "typeId": "2"}, work_item=item)

        assert ForgeWrite.objects.get().project_path == PATH


class ReadAfterWriteTests(GuardCase):
    fake_gitlab = FakeReviewedMergeRequest
    gitlab: FakeReviewedMergeRequest

    def test_a_read_cached_before_a_write_whose_response_was_lost_is_fetched_again_after_it(self) -> None:
        api = self.api()
        threads = f"projects/{PROJECT_ID}/merge_requests/{MR_IID}/discussions"
        assert api.get_mr_discussions(PROJECT_ID, MR_IID) == []
        self.gitlab.lose_write_responses = True

        with pytest.raises(httpx.ReadTimeout):
            api.post_json(threads, {"body": "landed before the response was lost"})

        (discussion,) = api.get_mr_discussions(PROJECT_ID, MR_IID)
        notes = discussion["notes"]
        assert isinstance(notes, list)
        assert [note["body"] for note in notes] == ["landed before the response was lost"]


class DiscussionAndPathTests(GuardCase):
    def test_a_named_write_checks_the_live_path_after_a_rename_or_failed_read(self) -> None:
        old = "group/old-name"
        project_route = f"/api/v4/projects/{quote(old, safe='')}"

        def lookup(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.method == "GET" and request.url.raw_path.decode() == project_route:
                return httpx.Response(status, json={"id": PROJECT_ID, "path_with_namespace": PATH}, request=request)
            return self.gitlab._transport(request)

        for status in (200, 404):
            requests: list[httpx.Request] = []
            with (
                self.subTest(status=status),
                declaring([entry("repo", PATH, closed=True)]),
                patch.object(httpx.HTTPTransport, "handle_request", side_effect=lookup),
                pytest.raises(ForgeWriteRefusedError),
            ):
                self.api().post_json(f"projects/{quote(old, safe='')}/merge_requests/7/notes", {"body": "hi"})
            assert [request.method for request in requests] == ["GET"]

    def test_numeric_project_uses_the_sending_forge_path_when_the_cached_path_differs(self) -> None:
        GitLabProject.objects.learn(PROJECT_ID, "another/project")
        api = GitLabAPI(token=TOKEN, base_url="https://forge.example.com/api/v4")
        with (
            declaring([entry("repo", PATH, closed=True)]),
            pytest.raises(ForgeWriteRefusedError, match="closed to the factory"),
        ):
            api.post_json(MR_NOTES, {"body": "hi"})

        assert self.gitlab.writes == []
        assert [(request.url.host, request.url.path) for request in self.gitlab.requests] == [
            ("forge.example.com", f"/api/v4/projects/{PROJECT_ID}"),
        ]

    def test_numeric_project_with_a_cached_path_is_refused_when_the_live_lookup_fails(self) -> None:
        project_url = f"/api/v4/projects/{PROJECT_ID}"

        def unavailable(request: httpx.Request) -> httpx.Response:
            assert request.url.path == project_url
            return httpx.Response(404, request=request)

        with (
            patch.object(httpx.HTTPTransport, "handle_request", side_effect=unavailable) as transport,
            pytest.raises(ForgeWriteRefusedError, match=f"project {PROJECT_ID} could not be resolved to a path"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert [call.args[0].method for call in transport.call_args_list] == ["GET"]

    def test_a_new_discussion_is_linked_to_its_first_note(self) -> None:
        self.api().post_json(f"projects/{PROJECT_ID}/merge_requests/7/discussions", {"body": "finding"})

        assert ForgeWrite.objects.get().url == f"{web_url('merge_requests', 7)}#note_777"

    def test_a_project_answer_without_a_path_is_refused_as_unresolved_and_sends_nothing(self) -> None:
        GitLabProject.objects.all().delete()
        with (
            patch.object(GitLabAPI, "get_json", return_value={}),
            pytest.raises(ForgeWriteRefusedError, match=f"project {PROJECT_ID} could not be resolved to a path"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert self.gitlab.writes == []


class LedgerStepTests(GuardCase):
    def test_a_failed_ledger_step_rolls_back_its_own_writes_and_leaves_the_transaction_usable(self) -> None:
        def failing() -> None:
            ForgeWrite.objects.create(method="POST", kind="half-done")
            reason = "boom"
            raise DatabaseError(reason)

        with self.assertLogs("teatree.forge_writes.guard", "WARNING"):
            guard._in_ledger(failing)

        assert ForgeWrite.objects.count() == 0


class QuickActionTests(GuardCase):
    def test_a_note_starting_with_a_slash_reaches_the_wire_escaped(self) -> None:
        self.api().post_json(MR_NOTES, {"body": "/close"})

        assert self.gitlab.payload(self.gitlab.writes[0])["body"] == "\\/close"

    def test_a_slash_command_on_a_later_line_is_escaped_and_a_fenced_one_is_not(self) -> None:
        body = "text\n/label ~x\n```\n/close\n```"

        self.api().post_json(MR_NOTES, {"body": body})

        assert self.gitlab.payload(self.gitlab.writes[0])["body"] == "text\n\\/label ~x\n```\n/close\n```"

    def test_a_draft_note_and_an_issue_description_are_escaped_too(self) -> None:
        self.api().post_json(f"projects/{PROJECT_ID}/merge_requests/7/draft_notes", {"note": "/approve"})
        self.api().post_json(ISSUES, {"title": "/close", "description": "/confidential"})

        draft, issue = (self.gitlab.payload(request) for request in self.gitlab.writes)
        assert (draft["note"], issue["description"], issue["title"]) == ("\\/approve", "\\/confidential", "/close")

    def test_an_edited_description_is_escaped(self) -> None:
        self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"description": "/close"})

        assert self.gitlab.payload(self.gitlab.writes[0])["description"] == "\\/close"


class LabelTests(GuardCase):
    def test_an_allowlisted_label_on_a_new_issue_reaches_the_wire(self) -> None:
        self.api().post_json(ISSUES, {"title": "t", "labels": "needs-triage,nit"})

        assert self.gitlab.payload(self.gitlab.writes[0])["labels"] == "needs-triage,nit"

    def test_an_access_request_with_its_three_board_labels_is_filed_through_the_writer(self) -> None:
        labels = "Keys,New key,Stage::new"
        board = [*self.config.forge_write_label_allowlist, *labels.split(",")]
        self.enterContext(patch.object(self.config, "forge_write_label_allowlist", board))

        self.enterContext(declaring([entry("access", "example-group/access-requests")]))
        self.api().post_json("projects/example-group%2Faccess-requests/issues", {"title": "t", "labels": labels})

        row = ForgeWrite.objects.get()
        assert (self.gitlab.payload(self.gitlab.writes[0])["labels"], row.status, row.project_path) == (
            labels,
            ForgeWrite.Status.LANDED,
            "example-group/access-requests",
        )

    def test_a_label_outside_the_allowlist_is_refused_without_sending_a_write(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match="bug"):
            self.api().post_json(ISSUES, {"title": "t", "labels": "needs-triage,bug"})

        assert self.gitlab.writes == []

    def test_the_label_tool_adds_then_removes_nit_on_our_own_work_item_through_the_guard(self) -> None:
        gitlab = hooked(
            SimpleNamespace(config=OverlayConfig(required_third_party_services=frozenset({Service.GITLAB}))),
            ConnectorHooks(),
        )
        self.enterContext(patch("teatree.mcp.server.get_all_overlays", return_value={"example": gitlab}))
        self.enterContext(patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False))
        self.enterContext(
            patch("teatree.mcp.services_forge._forge_client", return_value=GitLabCodeHost(client=self.api()))
        )
        server, item = build_server(), web_url("work_items", 5)

        for change in ({"add": ["nit"]}, {"remove": ["nit"]}):
            async_to_sync(server.call_tool)("gitlab_issue_labels", {"issue_url": item, **change})

        assert [self.gitlab.payload(request) for request in self.gitlab.writes] == [
            {"add_labels": "nit"},
            {"remove_labels": "nit"},
        ]
        assert list(ForgeWrite.objects.values_list("status", flat=True)) == [ForgeWrite.Status.LANDED] * 2

    def test_a_put_with_the_replace_all_labels_key_is_refused(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match="replaces every label"):
            self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"labels": "needs-triage"})

        assert self.gitlab.writes == []


class ColleagueItemTests(GuardCase):
    author = COLLEAGUE

    EDITS = (
        {"state_event": "close"},
        {"description": "rewritten"},
        {"title": "renamed"},
        {"add_labels": "needs-triage"},
        {"remove_labels": "needs-triage"},
        {"reviewer_ids": [3]},
    )

    def test_closing_editing_or_relabelling_a_colleagues_item_is_refused_with_no_put_sent(self) -> None:
        for kind in ("issues", "merge_requests"):
            for fields in self.EDITS:
                with self.subTest(kind=kind, fields=fields), pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
                    self.api().put_json(f"projects/{PROJECT_ID}/{kind}/5", fields)

        assert self.gitlab.writes == []

    def test_deleting_a_colleagues_item_or_acting_on_it_by_an_unlisted_route_is_refused_with_nothing_sent(self) -> None:
        for kind in ("issues", "merge_requests"):
            with self.subTest(kind=kind), pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
                self.api().delete(f"projects/{PROJECT_ID}/{kind}/5")
        with pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
            self.api().post_status(f"projects/{PROJECT_ID}/issues/5/move")
        with pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
            self.api().put_status(f"projects/{PROJECT_ID}/merge_requests/5/rebase")

        assert self.gitlab.writes == []

    def test_a_note_on_a_colleagues_item_is_sent_and_an_approval_or_a_merge_is_the_owners(self) -> None:
        self.api().post_json(f"projects/{PROJECT_ID}/merge_requests/5/notes", {"body": "hi"})
        with pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"):
            self.api().post_status(f"projects/{PROJECT_ID}/merge_requests/5/approve")
        with pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"):
            self.api().put_response(f"projects/{PROJECT_ID}/merge_requests/5/merge", {"sha": "a"})

        assert len(self.gitlab.writes) == 1

    def test_an_item_whose_author_cannot_be_read_is_refused(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/issues/5"):
                reason = "down"
                raise httpx.ConnectError(reason)
            return self.gitlab._transport(request)

        with (
            patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond),
            pytest.raises(ForgeWriteRefusedError, match="could not be read"),
        ):
            self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"description": "x"})

        assert self.gitlab.writes == []

    def test_the_presence_sync_may_set_its_own_label_on_a_colleagues_issue_in_a_factory_repo(self) -> None:
        issues = GitLabIssues(token=TOKEN, purpose="presence")

        issues.update(FACTORY_REPO, 5, {"add_labels": "factory::box-1"})

        assert [self.gitlab.payload(request) for request in self.gitlab.writes] == [{"add_labels": "factory::box-1"}]

    def test_the_presence_sync_may_not_set_an_assignee(self) -> None:
        with pytest.raises(ForgeWriteRefusedError):
            GitLabIssues(token=TOKEN, purpose="presence").update(FACTORY_REPO, 5, {"assignee_ids": [3]})

        assert self.gitlab.writes == []

    def test_the_presence_sync_may_not_set_any_other_label_or_edit_anything_else(self) -> None:
        issues = GitLabIssues(token=TOKEN, purpose="presence")

        for fields in ({"add_labels": "needs-triage"}, {"add_labels": "factory::box-1", "title": "x"}):
            with self.subTest(fields=fields), pytest.raises(ForgeWriteRefusedError):
                issues.update(FACTORY_REPO, 5, fields)

        assert self.gitlab.writes == []

    def test_the_presence_exemption_stops_at_the_factory_repos(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
            GitLabIssues(token=TOKEN, purpose="presence").update(PATH, 5, {"add_labels": "factory::box-1"})

        assert self.gitlab.writes == []

    def test_a_write_that_is_not_the_presence_sync_gets_no_exemption(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=COLLEAGUE):
            GitLabIssues(token=TOKEN).update(FACTORY_REPO, 5, {"add_labels": "factory::box-1"})


class WriterOwnItemTests(GuardCase):
    author = login = "the-token-user"

    def test_an_item_the_writing_tokens_own_account_filed_may_be_edited_though_no_setting_names_it(self) -> None:
        self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"state_event": "close"})

        assert len(self.gitlab.writes) == 1

    def test_an_unreadable_writer_login_narrows_the_set_and_refuses(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user"):
                reason = "down"
                raise httpx.ConnectError(reason)
            return self.gitlab._transport(request)

        with (
            patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond),
            pytest.raises(ForgeWriteRefusedError, match=self.author),
        ):
            self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"state_event": "close"})


class RegistryIssueAuthorTests(GuardCase):
    author = "second-active-admin"

    def test_a_registered_admins_issue_uses_the_same_ownership_at_the_writer(self) -> None:
        Operator.objects.create(gitlab_handle=self.author, role="admin", slack_id="U0SECOND")

        self.api().put_json(f"projects/{PROJECT_ID}/issues/5", {"description": "new evidence"})

        assert [request.method for request in self.gitlab.writes] == ["PUT"]

    def test_the_issue_author_rule_does_not_treat_their_merge_request_as_ours(self) -> None:
        Operator.objects.create(gitlab_handle=self.author, role="admin", slack_id="U0SECOND")

        with pytest.raises(ForgeWriteRefusedError, match=self.author):
            self.api().put_json(f"projects/{PROJECT_ID}/merge_requests/5", {"description": "new evidence"})

        assert self.gitlab.writes == []


class SelfAuthoredItemTests(GuardCase):
    def test_the_same_edits_on_an_item_we_authored_land(self) -> None:
        for fields in ColleagueItemTests.EDITS:
            self.api().put_json(f"projects/{PROJECT_ID}/issues/5", fields)

        assert len(self.gitlab.writes) == len(ColleagueItemTests.EDITS)

    def test_deleting_an_item_we_authored_or_acting_on_it_by_an_unlisted_route_lands(self) -> None:
        self.api().delete(f"projects/{PROJECT_ID}/issues/5")
        self.api().post_status(f"projects/{PROJECT_ID}/issues/5/move")
        self.api().put_status(f"projects/{PROJECT_ID}/merge_requests/5/rebase")

        assert [request.method for request in self.gitlab.writes] == ["DELETE", "POST", "PUT"]

    def test_a_merge_request_created_through_glab_is_counted_escaped_and_logged(self) -> None:
        created = CompletedProcess([], 0, stdout=f"{web_url('merge_requests', 9)}\n", stderr="")
        with (
            patch(
                "teatree.core.push.fast_push.run_checked",
                side_effect=[CompletedProcess([], 0, f'{{"path_with_namespace": "{PATH}"}}', ""), created],
            ) as run,
            patch("teatree.core.push.fast_push.git.remote_url", return_value=f"git@gitlab.com:{PATH}.git"),
            patch("teatree.core.push.fast_push.unapprovable_author_refusal", return_value=""),
            patch("teatree.core.push.fast_push.authoring_credential_for_remote") as credential,
        ):
            credential.return_value.refusal = ""
            credential.return_value.token = TOKEN
            url = GlabForge(Path("/nonexistent")).create_pr(branch="b", title="/title", body="/close")

        assert url == web_url("merge_requests", 9)
        assert run.call_args.args[0][5:9] == ["--title", "/title", "--description", "\\/close"]
        assert ForgeWrite.objects.get().kind == "mr_create"

    def test_fast_push_checks_the_live_glab_destination_on_both_routes(self) -> None:
        old = "group/old-name"
        remote = f"https://gitlab.com/{old}.git"

        def glab(argv: list[str], **_kwargs: object) -> CompletedProcess[str]:
            if argv[:2] == ["glab", "api"]:
                if status == 404:
                    raise CommandFailedError(argv, 1, "", "HTTP 404")
                return CompletedProcess(argv, 0, f'{{"id": {PROJECT_ID}, "path_with_namespace": "{PATH}"}}', "")
            sends.append(argv)
            return CompletedProcess(argv, 0, web_url("merge_requests", 9), "")

        real_hook = get_overlay(FACTORY_OVERLAY).forge_writes
        for registered, status in [(False, 200), (False, 404), (True, 200), (True, 404)]:
            sends: list[list[str]] = []
            with (
                self.subTest(registered=registered, status=status),
                declaring([entry("repo", PATH, closed=True)]),
                patch("teatree.core.push.fast_push.git.remote_url", return_value=remote),
                patch(
                    "teatree.core.push.fast_push.authoring_credential_for_remote",
                    return_value=SimpleNamespace(refusal="", token=TOKEN),
                ),
                patch("teatree.core.push.fast_push.unapprovable_author_refusal", return_value=""),
                patch("teatree.core.push.fast_push.forge_write_hook", return_value=real_hook if registered else None),
                patch("teatree.core.push.fast_push.run_checked", glab),
                pytest.raises((ForgeWriteRefusedError, ProjectWriteRefusedError)),
            ):
                GlabForge(Path("/nonexistent")).create_pr(branch="b", title="Title", body="Description")
            assert sends == []


class LogLineTests(GuardCase):
    def test_one_landed_note_posts_one_line_naming_repository_kind_link_and_run(self) -> None:
        self.api().post_json(MR_NOTES, {"body": "hi"})

        note_url = f"{web_url('merge_requests', 7)}#note_901"
        assert len(self.slack.lines) == 1
        assert all(part in self.slack.lines[0] for part in (PATH, "note", note_url, RUN))
        assert ForgeWrite.objects.get().url == note_url

    def test_a_write_routed_through_the_send_proxy_links_its_audit_row_to_the_note_url(self) -> None:
        with patch("teatree.core.send_proxy.scan_outbound_text") as scan:
            scan.return_value.refused = False
            route_forge_write(forge="gitlab", repo=PATH, text="hi", action="test_post", target="mr")
            self.api().post_json(f"projects/{PATH.replace('/', '%2F')}/merge_requests/7/notes", {"body": "hi"})

        write = ForgeWrite.objects.get()
        assert write.send_audit is not None
        assert write.send_audit.forge_write.url == f"{web_url('merge_requests', 7)}#note_901"

    def test_a_send_audit_row_for_another_repository_is_not_linked(self) -> None:
        with patch("teatree.core.send_proxy.scan_outbound_text") as scan:
            scan.return_value.refused = False
            route_forge_write(forge="gitlab", repo="other/repo", text="hi", action="test_post", target="mr")
            self.api().post_json(f"projects/{PATH.replace('/', '%2F')}/merge_requests/7/notes", {"body": "hi"})

        assert ForgeWrite.objects.get().send_audit is None

    def test_a_down_log_leaves_the_write_landed_and_the_next_write_drains_the_backlog_once(self) -> None:
        self.slack.ok = False
        self.api().post_json(MR_NOTES, {"body": "first"})
        assert ForgeWrite.objects.get().logged_at is None

        self.slack.ok = True
        self.api().post_json(MR_NOTES, {"body": "second"})
        self.api().post_json(MR_NOTES, {"body": "third"})

        assert len(self.slack.lines) == 3
        assert ForgeWrite.objects.filter(logged_at__isnull=True).count() == 0

    def test_a_backend_that_raises_leaves_the_line_pending_and_the_write_landed(self) -> None:
        with (
            patch("teatree.forge_writes.log_line.messaging_from_overlay", side_effect=RuntimeError("no slack")),
            self.assertLogs("teatree.forge_writes.log_line", "WARNING"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.gitlab.writes) == 1
        assert ForgeWrite.objects.get().logged_at is None

    def test_a_ledger_that_cannot_list_the_backlog_is_warned_and_the_line_still_posts(self) -> None:
        with (
            patch.object(ForgeWrite.objects, "unlogged", side_effect=DatabaseError("locked")),
            self.assertLogs("teatree.forge_writes.log_line", "WARNING"),
        ):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.slack.lines) == 1

    def test_the_drain_stops_at_the_first_pending_line_slack_refuses(self) -> None:
        self.slack.ok = False
        for body in ("first", "second"):
            self.api().post_json(MR_NOTES, {"body": body})

        self.slack.ok = True
        self.slack.script = [True, False]
        self.api().post_json(MR_NOTES, {"body": "third"})

        assert len(self.slack.lines) == 1
        assert ForgeWrite.objects.filter(logged_at__isnull=True).count() == 2

    def test_a_line_another_process_already_claimed_is_not_posted_twice(self) -> None:
        with patch.object(ForgeWrite.objects, "claim_log", return_value=False):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert self.slack.attempts == 0

    def test_a_line_that_would_go_out_under_the_owners_token_is_not_posted(self) -> None:
        self.slack.routed_token = self.slack.user_token

        with self.assertLogs("teatree.forge_writes.log_line", "WARNING") as logs:
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert "owner's token" in logs.output[0]
        assert (self.slack.attempts, len(self.gitlab.writes)) == (0, 1)
        assert ForgeWrite.objects.get().logged_at is None

    def test_a_line_routed_to_the_bot_posts_though_an_owner_token_exists(self) -> None:
        self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.slack.lines) == 1

    def test_the_worker_logs_to_the_channel_the_writers_environment_names(self) -> None:
        with patch.dict(os.environ, {LOG_CHANNEL_SETTING: "C0ONEHOME"}):
            assert WriteLimits.current().log_destination == "C0ONEHOME"
        with patch.dict(os.environ, {LOG_CHANNEL_SETTING: ""}):
            assert WriteLimits.current().log_destination == ""

    def test_without_a_bot_token_no_post_is_attempted_and_the_write_still_lands(self) -> None:
        with patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=None):
            self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.gitlab.writes) == 1
        assert ForgeWrite.objects.get().logged_at is None
        assert self.slack.attempts == 0


class TestAnUnreadableConfigStore(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {URL_SETTING: UNREACHABLE_CONTROL_DB_URL}))

    def test_a_write_cap_does_not_depend_on_the_state_of_the_config_store(self) -> None:
        self.set_caps(per_item=2)

        self.api().post_json(MR_NOTES, {"body": "hi"})

        assert len(self.gitlab.writes) == 1


class RepositoryActionTests(GuardCase):
    def test_named_gitlab_reads_require_the_read_grant(self) -> None:
        with (
            declaring([entry("fixture-project", PATH, actions=["comment"])]),
            pytest.raises(BackendResolutionError, match="read is refused"),
        ):
            self.api().get_json(f"projects/{PROJECT_ID}/issues/5")

    def test_project_labels_use_the_issue_grant(self) -> None:
        with declaring([entry("fixture-project", PATH, actions=["read", "write_issue"])]):
            self.api().post_status(f"projects/{PROJECT_ID}/labels", {"name": "nit", "color": "#333333"})
        assert ForgeWrite.objects.get().kind == "label"

    def test_repository_write_grant_does_not_authorize_project_labels(self) -> None:
        with (
            declaring([entry("fixture-project", PATH, actions=["read", "write_repository"])]),
            pytest.raises(ForgeWriteRefusedError, match="write_issue"),
        ):
            self.api().post_status(f"projects/{PROJECT_ID}/labels", {"name": "nit", "color": "#333333"})
        assert self.gitlab.writes == []
