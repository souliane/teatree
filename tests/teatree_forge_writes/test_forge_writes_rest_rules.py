"""On a ruled repository the worker's guard sends only comments, merge request and issue create and edit, for every token."""

import os
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from tests._forge_write_kit import FakeGitLab, FakeSlackLog

RULED = "example-group%2Fexample-product"
FACTORY = "example-group%2Ftooling%2Fexample-factory"
BOT_TOKEN = "bot-fixture"
OPERATOR_TOKEN = "operator-fixture"
TOKEN_CLASSES = {
    "the bot's": BOT_TOKEN,
    "a person's under an exception": "user-fixture",
    "the operator's": OPERATOR_TOKEN,
    "a project read token": "read-fixture",
}
OWNER_ROUTES = {
    "approve": ("post_status", "merge_requests/7/approve", {}),
    "unapprove": ("post_status", "merge_requests/7/unapprove", {}),
    "merge": ("put_status", "merge_requests/7/merge", {"sha": "a" * 40, "squash": True}),
    "auto-merge": ("put_status", "merge_requests/7/merge", {"merge_when_pipeline_succeeds": True}),
}
REFUSED_ROUTES = {
    "rebase": ("put_status", "merge_requests/7/rebase", {}),
    "approval rule": ("post_status", "merge_requests/7/approvals", {}),
    "item delete": ("delete", "merge_requests/7", None),
    "branch delete": ("delete", "repository/branches/factory%2F1-x", None),
    "tag delete": ("delete", "repository/tags/v1", None),
    "merged branches": ("delete", "repository/merged_branches", None),
    "pipeline cancel": ("post_status", "pipelines/5/cancel", {}),
    "pipeline create": ("post_status", "pipeline", {}),
    "project approvals": ("put_status", "approvals", {}),
}
WRITER_SOCKET = {"FACTORY_FORGE_WRITER_SOCKET": "/nonexistent/forge-writer.sock"}


def _call(client: GitLabHTTPClient, how: str, endpoint: str, payload: dict[str, object] | None) -> object:
    send = getattr(client, how)
    return send(endpoint) if payload is None else send(endpoint, payload)


class RuleCase(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        # These tests are about the ruled repositories, not the config store: a neighbouring test in the same worker
        # can leave it unreadable, and core's guard then refuses every write before the rules are asked.

    def refuses_everything(self, base_url: str) -> None:
        for token_class, token in TOKEN_CLASSES.items():
            client = GitLabHTTPClient(token=token, base_url=base_url)
            for route, (how, suffix, payload) in REFUSED_ROUTES.items():
                with (
                    self.subTest(token=token_class, route=route),
                    pytest.raises(ForgeWriteRefusedError, match="is refused on example-group/example-product"),
                ):
                    _call(client, how, f"projects/{RULED}/{suffix}", payload)

        assert self.gitlab.writes == []
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED).count() == len(TOKEN_CLASSES) * len(
            REFUSED_ROUTES
        )


class TestARuledRepositoryRefusesEveryOtherRoute(RuleCase):
    def test_nothing_reaches_gitlab_for_any_token_class_and_each_refusal_leaves_a_ledger_row(self) -> None:
        self.refuses_everything("https://gitlab.com/api/v4")

    def test_the_decision_does_not_depend_on_the_host(self) -> None:
        self.refuses_everything("https://gitlab.example.test/api/v4")

    def test_the_decision_does_not_depend_on_a_writer_socket(self) -> None:
        with patch.dict(os.environ, WRITER_SOCKET):
            self.refuses_everything("https://gitlab.com/api/v4")

    def test_an_endpoint_that_spells_the_path_in_capitals_or_with_a_dot_git_is_the_same_project(self) -> None:
        client = GitLabHTTPClient(token=BOT_TOKEN)

        for spelling in ("Example-Group%2FExample-Product", "example-group%2Fexample-product.git"):
            with self.subTest(spelling), pytest.raises(ForgeWriteRefusedError, match="is refused on"):
                client.post_status(f"projects/{spelling}/pipelines/5/cancel", {})

        assert self.gitlab.writes == []


class TestADotSegmentCannotRouteAWriteToARuledRepository(RuleCase):
    DOT_SEGMENTS = ("..", "%2e%2e", "%2E%2E", ".%2e", "%2e.", ".", "%2e", "", "%252e%252e", "..#")

    def test_a_write_to_the_factory_project_that_climbs_into_a_ruled_one_is_refused_and_never_sent(self) -> None:
        client = GitLabHTTPClient(token=OPERATOR_TOKEN)

        for dots in self.DOT_SEGMENTS:
            endpoint = f"projects/{FACTORY}/{dots}/{RULED}/merge_requests/7/merge"
            with self.subTest(dots=dots), pytest.raises(ForgeWriteRefusedError, match="path segment"):
                client.put_status(endpoint, {"sha": "a" * 40})

        assert self.gitlab.requests == []
        assert ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED).count() == len(self.DOT_SEGMENTS)

    def test_the_same_climb_on_a_post_and_a_delete_is_refused(self) -> None:
        client = GitLabHTTPClient(token=OPERATOR_TOKEN)

        with pytest.raises(ForgeWriteRefusedError, match="path segment"):
            client.post_status(f"projects/{FACTORY}/../{RULED}/merge_requests/7/approve", {})
        with pytest.raises(ForgeWriteRefusedError, match="path segment"):
            client.delete(f"projects/{FACTORY}/../{RULED}/merge_requests/7")

        assert self.gitlab.requests == []

    def test_a_dot_inside_a_name_is_not_a_dot_segment(self) -> None:
        client = GitLabHTTPClient(token=BOT_TOKEN)

        note = client.post_json(f"projects/{RULED}/merge_requests/7/notes?x=..", {"body": "b"})

        assert note is not None


class TestWhatStillLands(RuleCase):
    def test_no_route_of_the_guard_approves_unapproves_or_merges_on_any_repository_for_any_token(self) -> None:
        for project in (RULED, FACTORY):
            for token_class, token in TOKEN_CLASSES.items():
                client = GitLabHTTPClient(token=token)
                for route, (how, suffix, payload) in OWNER_ROUTES.items():
                    with (
                        self.subTest(project=project, token=token_class, route=route),
                        pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"),
                    ):
                        _call(client, how, f"projects/{project}/{suffix}", payload)

        assert self.gitlab.writes == []

    def test_a_note_on_a_ruled_repository_lands(self) -> None:
        note = GitLabHTTPClient(token=BOT_TOKEN).post_json(f"projects/{RULED}/merge_requests/7/notes", {"body": "b"})

        assert note is not None
        assert [request.method for request in self.gitlab.writes] == ["POST"]

    def test_a_note_on_a_factory_repository_lands(self) -> None:
        note = GitLabHTTPClient(token=BOT_TOKEN).post_json(f"projects/{FACTORY}/merge_requests/7/notes", {"body": "b"})

        assert note is not None
        assert [request.method for request in self.gitlab.writes] == ["POST"]
