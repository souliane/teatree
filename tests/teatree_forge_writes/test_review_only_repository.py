# test-path: cross-cutting — drives writes on an unlisted repository through the real GitLab client and write guard.
"""A repository with no repository row is read only."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.seam_default.connectors_facet import ForgeWritesHook
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import COLLEAGUE, MR_IID, PATH, FakeGitLab, FakeSlackLog

MR = f"projects/{PATH.replace('/', '%2F')}/merge_requests/{MR_IID}"


class TestAnUnlistedRepository(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab(author=COLLEAGUE, login="the-owner"))
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(patch("teatree.backends.gitlab.http_client.forge_write_hook", return_value=ForgeWritesHook()))
        self.enterContext(declaring())
        self.forge_client = GitLabHTTPClient(token="owner-fixture", base_url="https://gitlab.com/api/v4")

    def test_a_review_note_is_refused_and_sends_nothing(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=r"repos\.repositories"):
            self.forge_client.post_json(f"{MR}/notes", {"body": "The new line is never read."})

        assert self.gitlab.writes == []

    def test_an_edit_of_the_merge_request_is_refused_and_sends_nothing(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=r"repos\.repositories"):
            self.forge_client.put_json(MR, {"title": "fix: a better title"})

        assert self.gitlab.writes == []

    def test_a_listed_repository_keeps_every_write_its_rules_allow(self) -> None:
        self.enterContext(declaring([entry("service", PATH)]))
        self.gitlab.author = "the-owner"

        self.forge_client.put_json(MR, {"title": "fix: a better title"})

        assert len(self.gitlab.writes) == 1
