"""The status note reaches GitLab's notes endpoint through core's own client on a fake REST transport, not a mock host."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.models import ConfigSetting, Ticket, UnclaimedIntakeCandidate
from teatree.loop.preset_resolution import owner_zone
from teatree.ops.models import IntakeWaitingNote
from teatree.started_tickets.intake_notice import IntakeNoticeScanner
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import PATH, PROJECT_ID, TOKEN, FakeGitLab, FakeSlackLog, web_url
from tests._intake_kit import ISSUE as HOLDING_ISSUE
from tests._intake_kit import OVERLAY, busy, owner_transport, set_posture

ISSUE = web_url("issues", 61)
NOTES_PATH = f"/api/v4/projects/{PROJECT_ID}/issues/61/notes"
OWNER = "owner"
COLLEAGUE = "colleague"


def _now() -> dt.datetime:
    return dt.datetime(2026, 10, 23, 10, 0, tzinfo=owner_zone())


class _OverGitLab(TestCase):
    author = OWNER

    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab(author=self.author, login=OWNER))
        self.enterContext(declaring([entry("proj", PATH)]))
        # A neighbouring test of the same worker can leave the config store unreadable; the guard would then refuse.
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.forge_writes.guard.current_session_id", return_value="session-1"))
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value=None))
        set_posture("allow")
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{PATH}"])
        owner_transport(self)
        busy(1)
        busy(2)
        UnclaimedIntakeCandidate.objects.create(
            overlay=OVERLAY, issue_url=ISSUE, title="issue 61", first_seen_at=_now() - dt.timedelta(hours=30)
        )

    def scan(self) -> None:
        host = GitLabCodeHost(client=GitLabAPI(token=TOKEN))
        assert IntakeNoticeScanner(host=host, overlay_name=OVERLAY, limit=2, clock=_now).scan() == []


class TestAnOwnerFiledIssue(_OverGitLab):
    def test_one_note_is_posted_to_the_issue_and_its_id_recorded(self) -> None:
        self.scan()
        self.scan()

        (write,) = self.gitlab.writes
        assert (write.method, write.url.path) == ("POST", NOTES_PATH)
        body = FakeGitLab.payload(write)["body"]
        assert "has been waiting 1d." in body
        assert "Why it waits: 2 started ticket(s) or claims hold the 2 intake slot(s)" in body
        assert HOLDING_ISSUE.format(1) in body
        assert HOLDING_ISSUE.format(2) in body
        assert "The factory has not started it, and starts no issue on its own" in body
        assert "when an intake slot is free it asks the owner first" in body
        assert "works through" not in body
        assert "to claim it" not in body
        assert IntakeWaitingNote.objects.get(issue_url=ISSUE).comment_id == 901

    def test_an_issue_started_after_its_waiting_row_was_saved_gets_no_note(self) -> None:
        Ticket.objects.create(
            role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay=OVERLAY, issue_url=ISSUE
        )

        self.scan()

        assert self.gitlab.writes == []
        assert not IntakeWaitingNote.objects.filter(issue_url=ISSUE).exists()
        assert UnclaimedIntakeCandidate.objects.filter(issue_url=ISSUE).exists()


class TestAColleaguesIssue(_OverGitLab):
    author = COLLEAGUE

    def test_no_write_reaches_gitlab_and_the_refusal_is_recorded(self) -> None:
        self.scan()
        self.scan()

        assert self.gitlab.writes == []
        assert IntakeWaitingNote.objects.get(issue_url=ISSUE).refused
