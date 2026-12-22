"""A refused access is told to the approver with one mention, kept open and chased until it clears."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.access_failure import (
    AccessFailure,
    AccessKind,
    announce,
    announce_park,
    announce_refusal,
    clear,
)
from teatree.core.factory.access_failure import remind_open_failures as remind
from teatree.core.models import LIMIT_PARKED_PREFIX
from teatree.core.models.known_issue import KnownIssue
from tests._owner_channel import ADMIN_CHANNEL

_FAILURE = AccessFailure(
    kind=AccessKind.FORGE,
    refused="git.example.org refused the token on acme/shop with 403",
    effect="no merge request of that project can be read or opened",
    fix="give the account access to the project",
)


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = ADMIN_CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000009"}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/C0ADMINCARDS/p1800000000000009"
    return backend


class TestAnAccessFailureIsToldAndChased(TestCase):
    def setUp(self) -> None:
        self.backend = _backend()
        self.enterContext(patch("teatree.core.factory.access_failure.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.backend, None)))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    def texts(self) -> list[str]:
        return [call.kwargs["text"] for call in self.backend.post_message.call_args_list]

    def test_one_message_names_what_was_refused_the_effect_and_the_fix_with_one_mention(self) -> None:
        announce(_FAILURE)
        announce(_FAILURE)

        [text] = self.texts()
        assert text.count("<@") == 1
        assert "<@U0APPROVER> git.example.org refused the token" in text
        assert "Effect: no merge request" in text
        assert "Fix: give the account access" in text
        [issue] = KnownIssue.objects.open().filter(kind="access_refused")
        assert issue.severity == KnownIssue.Severity.CRITICAL

    def test_it_is_chased_at_widening_gaps_until_the_access_works_again(self) -> None:
        announce(_FAILURE)
        opened = KnownIssue.objects.get().first_seen

        assert remind(now=opened + timedelta(minutes=30)) == 0
        assert remind(now=opened + timedelta(hours=1)) == 1
        assert remind(now=opened + timedelta(hours=1, minutes=10)) == 0
        assert remind(now=opened + timedelta(hours=2)) == 1
        assert all(text.count("<@") == 1 for text in self.texts())

        assert clear(_FAILURE) == 1
        assert remind(now=opened + timedelta(hours=9)) == 0
        assert len(self.texts()) == 3

    def test_a_provider_that_makes_the_work_wait_is_told_and_a_rotation_to_another_account_is_not(self) -> None:
        announce_park(f"{LIMIT_PARKED_PREFIX}rotating to a healthy account", not_before=timezone.now())
        assert self.texts() == []

        announce_park(f"{LIMIT_PARKED_PREFIX}the weekly window", not_before=timezone.now() + timedelta(hours=5))

        [text] = self.texts()
        assert "The model provider refused this run" in text
        assert "Work waits until" in text
        assert "the weekly window" in KnownIssue.objects.get(kind="access_refused").summary

    def test_a_wait_names_the_account_it_waits_on(self) -> None:
        announce_park(
            f"{LIMIT_PARKED_PREFIX}the weekly window",
            not_before=timezone.now() + timedelta(hours=5),
            account="anthropic/team@example.com/oauth-token",
        )

        [text] = self.texts()
        assert "the account is anthropic/team@example.com/oauth-token" in text

    def test_a_wait_whose_restart_has_passed_is_closed_and_not_reminded(self) -> None:
        announce_park(f"{LIMIT_PARKED_PREFIX}the weekly window", not_before=timezone.now() + timedelta(hours=5))
        told = len(self.texts())

        assert remind(now=timezone.now() + timedelta(hours=6)) == 0
        assert len(self.texts()) == told
        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_a_long_refusal_keeps_its_restart_time_so_the_wait_still_closes_once_it_passed(self) -> None:
        held = "claude_sdk: provider_access_denied: http 403 — the provider REFUSED the key " + "x" * 300
        announce_park(
            f"{LIMIT_PARKED_PREFIX}route hold until soon; route candidates: {held}; {held}",
            not_before=timezone.now() + timedelta(hours=1),
            account="anthropic/team@example.com/oauth-token",
        )
        told = len(self.texts())

        summary = KnownIssue.objects.get(kind="access_refused").summary
        assert "starts again at" in summary
        assert "the account is anthropic/team@example.com/oauth-token" in summary
        assert remind(now=timezone.now() + timedelta(hours=2)) == 0
        assert len(self.texts()) == told
        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_a_refusal_no_wait_can_mend_names_the_fix_to_the_approver(self) -> None:
        announce_refusal("the credential was refused with 401")

        [text] = self.texts()
        assert "The model provider refused this run" in text
        assert "Renew or replace the credential" in text
        assert "then retry the work" in text
        assert "401" not in text
        assert "the credential was refused with 401" in KnownIssue.objects.get(kind="access_refused").summary

    def test_a_legacy_model_refusal_without_effect_fields_stays_visible_as_plain_health_context(self) -> None:
        announce_refusal("the credential was refused with 401")
        issue = KnownIssue.objects.get(kind="access_refused")
        original = "The model provider refused a run (provider_access_denied): old internal diagnostic"
        issue.summary = original
        issue.save(update_fields=["summary"])
        self.backend.reset_mock()

        assert remind(now=issue.first_seen + timedelta(hours=1)) == 1

        [text] = self.texts()
        assert "The model provider rejected the account's credential or permissions" in text
        assert "its recorded error is on the factory's health report" in text
        assert "old internal diagnostic" not in text
        issue.refresh_from_db()
        assert issue.summary == original
