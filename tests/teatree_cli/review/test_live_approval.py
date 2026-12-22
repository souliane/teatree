from unittest.mock import MagicMock, patch

from click.testing import Result
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from typer.testing import CliRunner

from teatree.backends.slack.bot import SlackBotBackend
from teatree.cli import app
from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.models import LivePostApproval, OnBehalfApproval, OperatorIdentity, Ticket


class TestRequesterBoundLiveApproval(TestCase):
    def setUp(self) -> None:
        user = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="alice", external_id="101")
        OperatorIdentity.objects.create(user=user, platform="slack", handle="U-ALICE")
        Ticket.objects.create(
            issue_url="https://gitlab.com/org/repo/-/merge_requests/7",
            requested_by="gitlab:alice",
        )
        self.backend = MagicMock()
        self.backend.open_dm.return_value = "D-ALICE"

    def _invoke(self, *args: str) -> Result:
        with (
            patch("teatree.core.notify.resolve_user_id", return_value="U-OWNER"),
            patch("teatree.core.notify.resolve_user_channel", return_value="D-OWNER"),
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend),
        ):
            return CliRunner().invoke(app, ["review", "approve-live-post", "org/repo!7", *args])

    def test_slack_approval_uses_requesters_dm_and_author(self) -> None:
        ts = f"{timezone.now().timestamp():.4f}"
        self.backend.fetch_message.return_value = {"ts": ts, "user": "U-ALICE", "text": "go ahead"}

        result = self._invoke("--slack-ts", ts)

        assert result.exit_code == 0, result.output
        self.backend.open_dm.assert_called_once_with("U-ALICE")
        assert LivePostApproval.objects.get(mr_url="org/repo!7").slack_user_id == "U-ALICE"

    def test_an_earlier_message_slack_returns_for_the_approval_time_does_not_count(self) -> None:
        now = timezone.now().timestamp()
        ts, earlier = f"{now:.6f}", f"{now - 5:.6f}"
        backend = SlackBotBackend(bot_token="xoxb-test", user_id="U-OWNER")
        history = {"ok": True, "messages": [{"ts": earlier, "user": "U-ALICE", "text": "go ahead"}]}
        self.enterContext(patch.object(backend, "get", return_value=history))
        self.enterContext(patch.object(backend, "open_dm", return_value="D-ALICE"))
        self.enterContext(patch.object(backend, "auth_test", return_value={"ok": True, "user_id": "U-BOT"}))
        self.backend = backend

        result = self._invoke("--slack-ts", ts)

        assert result.exit_code == 1
        assert "no Slack message found" in result.output
        assert not LivePostApproval.objects.exists()

    def test_an_approval_message_older_than_its_window_does_not_count(self) -> None:
        ts = f"{timezone.now().timestamp():.4f}"
        stale = f"{timezone.now().timestamp() - 86_400:.4f}"
        self.backend.fetch_message.return_value = {"ts": stale, "user": "U-ALICE", "text": "go ahead"}

        result = self._invoke("--slack-ts", ts)

        assert result.exit_code == 1
        assert "approval has expired" in result.output
        assert not LivePostApproval.objects.exists()

    def test_an_unreadable_approval_message_reports_the_failed_read_and_creates_no_approval(self) -> None:
        ts = f"{timezone.now().timestamp():.4f}"
        self.backend.fetch_message.side_effect = MessagingReadRefusedError(
            "conversations.history", "D-ALICE", "missing_scope"
        )

        result = self._invoke("--slack-ts", ts)

        assert result.exit_code == 1
        assert "could not read the Slack approval message" in result.output
        assert not LivePostApproval.objects.exists()

    def test_recorded_approval_uses_requesters_identity(self) -> None:
        OnBehalfApproval.record("org/repo!7", "post_comment", "gitlab:alice")

        result = self._invoke("--from-on-behalf")

        assert result.exit_code == 0, result.output
        assert LivePostApproval.objects.get(mr_url="org/repo!7").slack_user_id == "U-ALICE"

    def test_other_persons_recorded_approval_cannot_authorize_requester(self) -> None:
        OnBehalfApproval.record("org/repo!7", "post_comment", "gitlab:bob")

        result = self._invoke("--from-on-behalf")

        assert result.exit_code == 1
        assert not LivePostApproval.objects.exists()


class TestARequesterWithNoChatApprovesAsThemselves(TestCase):
    def test_a_recorded_approval_mints_the_live_token_under_the_person_with_no_chat_set_up(self) -> None:
        user = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="alice", external_id="101")
        Ticket.objects.create(
            issue_url="https://gitlab.com/org/repo/-/merge_requests/7",
            requested_by="gitlab:alice",
        )
        OnBehalfApproval.record("org/repo!7", "post_comment", "gitlab:alice")

        with (
            patch("teatree.core.notify.resolve_user_id", return_value=""),
            patch("teatree.core.notify.resolve_user_channel", return_value=""),
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=None),
        ):
            result = CliRunner().invoke(app, ["review", "approve-live-post", "org/repo!7", "--from-on-behalf"])

        assert result.exit_code == 0, result.output
        assert LivePostApproval.objects.get(mr_url="org/repo!7").slack_user_id == "gitlab:alice"
