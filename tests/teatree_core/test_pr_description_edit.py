"""A failed row about the MR description is fixed by the author's own edit and regraded, with no hand step.

Only the forge host is stubbed; the publish scan, the rubric, the sweep and the ticket record run for real.
"""

from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import PullRequest, Rubric, Ticket
from teatree.core.publishing.publish import PublishKind
from teatree.core.review.rubric_regrade import description_hash_of
from tests._send_gate import allow_forge_repos
from tests.teatree_agents.test_review_envelope_recorder import _PR_ID, _SLUG, _author_ticket
from tests.teatree_core.publishing._recording_host import FakeCodeHost, RecordingHost
from tests.teatree_loop.test_pr_sweep_regrade import BEHAVIOUR_ROW, DESCRIPTION_ROW, _fail, _regrades, _sweep

_COMMAND = "teatree.core.management.commands._note_commands"
_PR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_CORRECTED = "the corrected description"
_TITLE = "fix: name every persisted change"


@pytest.fixture(autouse=True)
def _private_allowlisted_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)
    allow_forge_repos(f"gitlab:{_SLUG}")


class TestTheAuthorFixesItsOwnDescription(TestCase):
    def _edit(self, ticket: Ticket, body: str, host: RecordingHost) -> None:
        with patch(f"{_COMMAND}.build_publish_host", return_value=host):
            call_command("ticket", "pr-description", str(ticket.pk), "--body", body)

    def test_a_failed_description_row_is_regraded_after_the_edit_and_nothing_else_is_written(self) -> None:
        ticket = _author_ticket(criteria=None)
        Rubric.add_criteria(ticket, [DESCRIPTION_ROW, BEHAVIOUR_ROW])
        _fail(ticket, 0)
        host = RecordingHost(title=_TITLE)
        _sweep("the first description")
        assert _regrades(ticket) == []

        self._edit(ticket, _CORRECTED, host)

        [(kind, target, published)] = host.writes
        assert (kind, target) == (PublishKind.PR_BODY, _PR_URL)
        assert published.splitlines()[0] == _TITLE
        assert _CORRECTED in published
        [audit] = Ticket.objects.get(pk=ticket.pk).extra["pr_description_edits"]
        assert audit["pr"] == _PR_URL
        assert audit["digest"] == description_hash_of(published)
        assert {"heads", "at", "task"} <= set(audit)
        _sweep(host.live)
        _sweep(host.live)
        assert len(_regrades(ticket)) == 1
        row = Ticket.objects.get(pk=ticket.pk)
        assert row.state == Ticket.State.REVIEW_REQUESTED
        assert not row.tasks.filter(phase__in=("coding", "testing")).exists()

    def test_only_the_authors_own_open_merge_request_takes_a_plain_description(self) -> None:
        ticket = _author_ticket(criteria=None)
        colleague = RecordingHost()
        colleague.backend = FakeCodeHost(author="a-colleague")
        no_pull_request = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR)
        refused = {
            "a colleague's merge request": (ticket, _CORRECTED, colleague),
            "a merge round declaration": (ticket, f"{_CORRECTED}\n\nCarries: {_PR_URL}", RecordingHost()),
            "an empty text": (ticket, "  ", RecordingHost()),
            "no open merge request": (no_pull_request, _CORRECTED, RecordingHost()),
        }
        for name, (target, body, host) in refused.items():
            with self.subTest(name), pytest.raises(SystemExit):
                self._edit(target, body, host)
            assert host.writes == []

        assert not PullRequest.objects.live().filter(ticket=no_pull_request).exists()
        assert "pr_description_edits" not in (Ticket.objects.get(pk=ticket.pk).extra or {})
