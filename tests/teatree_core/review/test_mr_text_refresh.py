"""An open merge request's text follows its branch once new commits change the files the change touches.

Only the forge is stubbed; git, the composer, the publish scan and the ticket record run for real.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config.repos_row import DeclaredRow
from teatree.core.models import ConfigSetting, Ticket
from teatree.core.publishing.publish import PublishKind
from teatree.core.review.mr_text_record import SentText
from teatree.core.review.mr_text_refresh import (
    EDITED,
    SCOPE_UNCHANGED,
    OpenMergeRequest,
    refresh_after_push,
    refresh_mr_text,
)
from tests._declared_repos import declaring, entry
from tests._send_gate import allow_forge_repos
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_core.publishing._recording_host import RecordingHost
from tests.teatree_core.review.test_mr_text import OWN, SECTIONS, _commit, build_story_branch

_SLUG = "group/project"
_PR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/7"
_SENT = "feat: user-facing actions wait\n\n## What\nthe text the factory sent"
_APPENDED = "\n\n## E2E evidence\nappended by another step"


@pytest.fixture(autouse=True)
def _private_allowlisted_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)
    allow_forge_repos(f"gitlab:{_SLUG}")


class TestTheTextFollowsAMovedScope(TestCase):
    @pytest.fixture(autouse=True)
    def _story(self, tmp_path: Path) -> None:
        self.repo = build_story_branch(tmp_path)

    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mr_description_sections", SECTIONS)
        self.ticket = Ticket.objects.create(
            overlay="test", issue_url="https://example.com/issues/5", extra={"pr_url_by_branch": {"feature": _PR_URL}}
        )
        SentText(frozenset({"actions.py", "filters.py"}), _SENT).record(self.ticket, "feature")
        discovery = patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()})
        discovery.start()
        self.addCleanup(discovery.stop)

    def _push_landed(self, host: RecordingHost) -> str:
        with patch("teatree.core.review.mr_text_refresh.build_publish_host", return_value=host):
            return refresh_after_push.call(self.ticket.pk, str(self.repo), "feature")

    def test_a_commit_touching_a_new_file_rewrites_the_title_and_description_and_keeps_what_others_added(self) -> None:
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")
        host = RecordingHost()
        host.live = _SENT + _APPENDED

        assert self._push_landed(host) == ""

        (title_kind, _, _title), (body_kind, target, body) = host.writes
        assert (title_kind, body_kind, target) == (PublishKind.PR_TITLE, PublishKind.PR_BODY, _PR_URL)
        assert all(subject in body for subject in (*OWN, "feat: the widget waits too"))
        assert body.endswith(_APPENDED.strip())
        assert SentText.of(Ticket.objects.get(pk=self.ticket.pk), "feature").paths == {
            "actions.py",
            "filters.py",
            "widget.py",
        }

    def test_a_commit_touching_a_new_file_refreshes_only_the_description_of_a_product_merge_request(self) -> None:
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")
        host = RecordingHost()
        host.live = _SENT + _APPENDED

        with declaring([entry("product", _SLUG, product_workflow=True)]):
            assert self._push_landed(host) == ""

        assert [(kind, target) for kind, target, _body in host.writes] == [(PublishKind.PR_BODY, _PR_URL)]
        assert "feat: the widget waits too" in host.writes[0][2]

    def test_a_commit_touching_a_new_file_keeps_the_title_when_the_repository_class_cannot_be_read(self) -> None:
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")
        host = RecordingHost()
        host.live = _SENT + _APPENDED

        with patch.object(DeclaredRow, "colleague_repository_when_read", return_value=None):
            assert self._push_landed(host) == ""

        assert [(kind, target) for kind, target, _body in host.writes] == [(PublishKind.PR_BODY, _PR_URL)]

    def test_the_runs_own_rewrite_retitles_a_product_merge_request(self) -> None:
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")
        host = RecordingHost()
        host.live = _SENT
        target = OpenMergeRequest(str(self.repo), "feature", _PR_URL)

        with declaring([entry("product", _SLUG, product_workflow=True)]):
            refreshed = refresh_mr_text(self.ticket, target, rewritten=True, host=host)

        assert refreshed.published
        assert [kind for kind, _target, _text in host.writes] == [PublishKind.PR_TITLE, PublishKind.PR_BODY]

    def test_a_commit_within_the_same_files_leaves_the_text_alone(self) -> None:
        _commit(self.repo, "actions.py", "async def act() -> int: ...\n", "fix: return a value")
        host = RecordingHost()
        host.live = _SENT

        assert self._push_landed(host) == SCOPE_UNCHANGED
        assert host.writes == []

    def test_a_description_someone_edited_is_left_as_it_is(self) -> None:
        _commit(self.repo, "widget.py", "x\n", "feat: the widget waits too")
        host = RecordingHost()
        host.live = "a reviewer rewrote this description"

        assert self._push_landed(host) == EDITED
        assert host.writes == []
