"""The daily reminder posts once a day, and a post that did not land never uses up the day's claim."""

import dataclasses
import re
from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core import notify as notify_module
from teatree.core import notify_targets
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.reask_cadence import REMINDER_HEAD, REMINDER_KEY_PREFIX
from teatree.core.models import BotPing, DeferredQuestion, Ticket
from teatree.core.models.owner_card_recording import OVERLAY_KEY
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.notify import NotifyKind, drain_undelivered_notifies, notify_user_outcome
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm import admin_card_limits
from teatree.core.owner_dm.admin_card_limits import remind_once_a_day
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD, PERMALINK, slack_on_a_wire

MARKED_UP_TITLE = "<!channel> fix <https://x.example|y>"
PLAIN_TITLE = "!channel fix https://x.example y"


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> Iterator[None]:
    """These tests set the channel themselves and keep the daily reminder on."""
    return


def _backend(*, lands: bool = True) -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = ADMIN_CHANNEL
    backend.post_message.return_value = (
        {"ok": True, "ts": "1800000000.000009"} if lands else {"ok": False, "error": "channel_not_found"}
    )
    backend.get_permalink.return_value = "https://acme.slack.com/archives/C0ADMINCARDS/p1800000000000001"
    return backend


def _key() -> str:
    return f"{REMINDER_KEY_PREFIX}{timezone.now():%Y-%m-%d}"


def _reminders(backend: MagicMock) -> list[str]:
    return [call.kwargs["text"] for call in backend.post_message.call_args_list if REMINDER_HEAD in call.kwargs["text"]]


def _admin_channel_with_a_waiting_card(case: TestCase) -> None:
    case.enterContext(patch.object(notify_module, "resolve_user_id", return_value="U0ADMIN"))
    case.enterContext(patch.object(admin_card_limits, "resolve_user_id", return_value="U0ADMIN"))
    case.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=ADMIN_CHANNEL))
    case.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
    DeferredQuestion.record(
        "Apply lesson set 1?",
        card=OWNER_CARD,
        composed=True,
        dedupe_marker="dream_lesson:1",
        slack_channel=ADMIN_CHANNEL,
        slack_ts="1700000000.000001",
    )


class TestTheReminderNamesTheAdmin(TestCase):
    def setUp(self) -> None:
        _admin_channel_with_a_waiting_card(self)

    def test_the_reminder_carries_the_admin_mention_before_its_head(self) -> None:
        backend = _backend()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = _reminders(backend)
        assert f"<@U0ADMIN> {REMINDER_HEAD}" in text

    def test_a_progress_post_in_the_admin_channel_carries_no_mention(self) -> None:
        backend = _backend()

        outcome = notify_user_outcome(
            "The shipping hold on ticket 7 is lifted.",
            kind=NotifyKind.INFO,
            idempotency_key="progress-1",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(backend=backend, factory_wide=True, linkify=False, requested_push=True),
        )

        [post] = backend.post_message.call_args_list
        assert outcome.sent
        assert post.kwargs["channel"] == ADMIN_CHANNEL
        assert "<@" not in post.kwargs["text"]


class TestTheReminderPostsOnceADayAndRetriesWhatDidNotLand(TestCase):
    def setUp(self) -> None:
        _admin_channel_with_a_waiting_card(self)

    def test_a_reminder_that_landed_is_the_days_only_one(self) -> None:
        backend = _backend()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)
        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert len(_reminders(backend)) == 1
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.SENT

    def test_a_post_slack_refused_does_not_use_up_the_claim_and_the_next_tick_posts_it(self) -> None:
        refused = _backend(lands=False)

        for _tick in range(8):
            remind_once_a_day(refused, channel=ADMIN_CHANNEL)
            drain_undelivered_notifies(backend=refused)
        recovered = _backend()
        remind_once_a_day(recovered, channel=ADMIN_CHANNEL)

        assert len(_reminders(recovered)) == 1
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.SENT
        remind_once_a_day(recovered, channel=ADMIN_CHANNEL)
        assert len(_reminders(recovered)) == 1

    def test_a_post_the_send_check_refused_does_not_use_up_the_claim(self) -> None:
        backend = _backend()

        with patch("teatree.core.send_proxy._safe_allowlist_check", return_value=False):
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)
        assert not BotPing.objects.filter(idempotency_key=_key()).exists()
        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert len(_reminders(backend)) == 1

    def test_an_abandoned_row_left_under_todays_key_is_freed_and_the_reminder_posts(self) -> None:
        BotPing.objects.create(
            idempotency_key=_key(),
            kind=BotPing.Kind.INFO,
            status=BotPing.Status.EXPIRED,
            audience="owner_escalation",
            text="old",
            attempts=BotPing.MAX_REDELIVERY_ATTEMPTS,
        )
        backend = _backend()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert len(_reminders(backend)) == 1
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.SENT

    def test_a_delivery_that_raises_frees_the_claim_it_took(self) -> None:
        backend = _backend()

        with (
            patch.object(notify_module, "format_notification", side_effect=RuntimeError("cannot compose")),
            pytest.raises(RuntimeError, match="cannot compose"),
        ):
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert not BotPing.objects.filter(idempotency_key=_key()).exists()
        good = _backend()
        remind_once_a_day(good, channel=ADMIN_CHANNEL)
        assert len(_reminders(good)) == 1

    def test_a_claim_a_concurrent_tick_holds_is_left_alone(self) -> None:
        BotPing.objects.create(
            idempotency_key=_key(), kind=BotPing.Kind.INFO, status=BotPing.Status.SENDING, text="in flight"
        )
        backend = _backend()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        backend.post_message.assert_not_called()
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.SENDING

    def test_a_reminder_that_landed_is_never_released(self) -> None:
        backend = _backend()
        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert BotPing.release_unsent(_key(), including_in_flight=True) == 0
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.SENT


def _waiting(case: TestCase, *abouts: CardSubject) -> list[DeferredQuestion]:
    case.enterContext(patch.object(notify_module, "resolve_user_id", return_value="U0ADMIN"))
    case.enterContext(patch.object(admin_card_limits, "resolve_user_id", return_value="U0ADMIN"))
    case.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=ADMIN_CHANNEL))
    case.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
    return [
        DeferredQuestion.objects.create(
            question="Apply this?",
            evidence={
                **(card := dataclasses.replace(OWNER_CARD, about=about)).to_evidence(),
                "private_context": {OVERLAY_KEY: "t3-acme"},
            },
            options_json=card.options_json(),
            composed_at=timezone.now(),
            slack_channel=ADMIN_CHANNEL,
            slack_ts="1700000000.000001",
        )
        for about in abouts
    ]


class TestTheReminderNamesEachTicketByItsTitleInTheCardLink(TestCase):
    def test_a_long_title_is_a_valid_bullet_in_the_reminder(self) -> None:
        title = "Measure the recovery time for replicated snapshots across the region " * 5
        _waiting(self, CardSubject.factory(title.strip()))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert f"<{PERMALINK}|{title.strip()}>" in text

    def test_a_saved_title_with_a_trailing_ticket_number_is_rendered_in_the_link(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-acme", short_description="Reconcile the job queue")
        title = f"Reconcile the job queue (ticket {ticket.pk})"
        _waiting(self, CardSubject.factory(title))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert f"<{PERMALINK}|ticket {ticket.pk} (Reconcile the job queue)>" in text

    def test_a_colon_ticket_reference_gets_its_title(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-acme", short_description="Reconcile the job queue")
        _waiting(self, CardSubject.factory(f"Resume work for ticket:{ticket.pk}"))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert f"ticket {ticket.pk} (Reconcile the job queue)" in text

    def test_a_card_on_a_ticket_with_no_forge_link_is_named_by_its_number_and_title(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-acme", short_description="Rotate the backup key")
        _waiting(self, ticket_subject(ticket))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert f"<{PERMALINK}|ticket {ticket.pk} (Rotate the backup key)>" in text

    def test_a_subject_naming_another_ticket_by_number_carries_that_tickets_title(self) -> None:
        named = Ticket.objects.create(overlay="t3-acme", short_description="Merge main into the release branch")
        about = CardSubject.issue(
            "https://gitlab.com/acme/factory/-/issues/41", f"Redispatch a task for ticket {named.pk}"
        )
        _waiting(self, about)
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert f"<{PERMALINK}|Redispatch a task for ticket {named.pk} (Merge main into the release branch)>" in text

    def test_a_ticket_title_carrying_slack_link_characters_reaches_the_card_link_as_plain_words(self) -> None:
        named = Ticket.objects.create(overlay="t3-acme", extra={"issue_title": MARKED_UP_TITLE})
        _waiting(self, CardSubject.factory(f"Redispatch a task for ticket {named.pk}"))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        [label] = re.findall(rf"<{re.escape(PERMALINK)}\|([^>]*)>", text)
        assert label == f"Redispatch a task for ticket {named.pk} ({PLAIN_TITLE})"

    def test_a_subject_naming_a_ticket_nobody_stored_falls_back_to_the_card_kind(self) -> None:
        _waiting(self, CardSubject.factory("Redispatch a task for ticket 999999"))
        backend, wire = slack_on_a_wire()

        remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [text] = wire.posts
        assert "999999" not in text
        assert f"<{PERMALINK}|a " in text


class TestACardTheAdminRulesRefuseIsLeftOutOfTheReminder(TestCase):
    def test_the_same_invalid_card_logs_once_even_after_its_permalink_appears(self) -> None:
        title = "Your message is saved for the review"
        [card] = _waiting(self, CardSubject.factory(title))
        backend, _wire = slack_on_a_wire()

        with (
            self.assertLogs("teatree.core.owner_dm.admin_card_limits", level="ERROR") as logged,
            patch.object(backend, "get_permalink", side_effect=["", PERMALINK]),
        ):
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        [error] = logged.output
        assert f"question {card.pk}" in error
        assert title not in error
        assert PERMALINK not in error

    def test_of_three_cards_one_breaking_the_rules_the_other_two_are_reminded_and_it_errors_once(self) -> None:
        _good, bad, _other = _waiting(
            self,
            CardSubject.factory("Rotate the backup key"),
            CardSubject.factory("The rollout plan, cut short..."),
            CardSubject.factory("Merge main into the release branch"),
        )
        backend, wire = slack_on_a_wire()

        with self.assertLogs("teatree.core.owner_dm.admin_card_limits", level="ERROR") as logged:
            for _tick in range(3):
                remind_once_a_day(backend, channel=ADMIN_CHANNEL)
                drain_undelivered_notifies(backend=backend)

        [text] = wire.posts
        assert f"<{PERMALINK}|Rotate the backup key>" in text
        assert f"<{PERMALINK}|Merge main into the release branch>" in text
        assert "rollout plan" not in text
        [error] = logged.output
        assert f"question {bad.pk}" in error
        assert BotPing.objects.get(idempotency_key=f"{_key()}:question-{bad.pk}").status == BotPing.Status.REFUSED

    def test_a_reminder_whose_every_card_breaks_the_rules_posts_nothing(self) -> None:
        _waiting(self, CardSubject.factory("The rollout plan, cut short..."))
        backend, wire = slack_on_a_wire()

        with self.assertLogs("teatree.core.owner_dm.admin_card_limits", level="ERROR"):
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert wire.posts == []
        assert not BotPing.objects.filter(idempotency_key=_key()).exists()


class TestAReminderTheAdminRulesRefuseWaitsForTomorrow(TestCase):
    def test_an_overlapping_tick_only_records_one_refusal(self) -> None:
        morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
        [card] = _waiting(self, CardSubject.factory("Rotate the backup key"))
        posted = morning - timedelta(minutes=30)
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_ts=f"{posted.timestamp():.6f}")
        self.enterContext(patch.object(admin_card_limits, "resolve_user_id", return_value=""))
        backend, wire = slack_on_a_wire()
        other_backend, other_wire = slack_on_a_wire()

        def tick_while_rendering(**_kwargs: str) -> str:
            with patch("django.utils.timezone.now", return_value=morning + timedelta(hours=3)):
                remind_once_a_day(other_backend, channel=ADMIN_CHANNEL)
            return PERMALINK

        with (
            self.assertLogs("teatree.core.notify", level="ERROR") as logged,
            patch("django.utils.timezone.now", return_value=morning),
            patch.object(backend, "get_permalink", side_effect=tick_while_rendering),
        ):
            remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert not wire.posts
        assert not other_wire.posts
        [error] = logged.output
        assert "REFUSED" in error
        assert BotPing.objects.get(idempotency_key=_key()).status == BotPing.Status.REFUSED

    def test_its_wording_changing_by_the_hour_does_not_send_it_again_that_day(self) -> None:
        morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
        [card] = _waiting(self, CardSubject.factory("Rotate the backup key"))
        posted = morning - timedelta(minutes=30)
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_ts=f"{posted.timestamp():.6f}")
        self.enterContext(patch.object(admin_card_limits, "resolve_user_id", return_value=""))
        backend, wire = slack_on_a_wire()

        with self.assertLogs("teatree.core.notify", level="ERROR") as logged:
            for moment in (morning, morning + timedelta(hours=3), morning + timedelta(hours=6)):
                with patch("django.utils.timezone.now", return_value=moment):
                    remind_once_a_day(backend, channel=ADMIN_CHANNEL)

        assert wire.posts == []
        [error] = logged.output
        assert "teatree.core.owner_dm.admin_card_limits.remind_once_a_day" in error
