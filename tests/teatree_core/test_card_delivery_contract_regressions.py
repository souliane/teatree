from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.access_failure import announce_park, announce_refusal, remind_open_failures
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.plain_sentence import fitted_card
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.blocked_work import BlockedWork
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify import owner_question_payload
from teatree.core.owner_dm.admin_post_contract import AdminMessage, Rule, problems
from teatree.core.owner_question_message import render_blocks, render_text
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD
from tests.teatree_core.owner_dm.test_admin_post_contract import _bot


class OwnerCardDeliveryRegressionTest(TestCase):
    def _message(self, card: QuestionCard) -> AdminMessage:
        row = DeferredQuestion.objects.create(
            question="Which account should this run use?",
            evidence=card.to_evidence(),
            options_json=card.options_json(),
        )
        text, blocks = owner_question_payload(render_text(row), render_blocks(row), "U0APPROVER")
        return AdminMessage(channel=ADMIN_CHANNEL, text=text, blocks=blocks)

    def test_a_lowercase_factory_subject_is_a_heading_on_both_surfaces(self) -> None:
        message = self._message(replace(OWNER_CARD, about=CardSubject.factory("the account this run uses")))

        assert problems(message) == []
        assert "the account this run uses" in message.text

    def test_a_long_fact_keeps_its_complete_evidence_and_passes_the_send_contract(self) -> None:
        complete = "The suite declares " + ", ".join(f"customershop{number}" for number in range(30)) + "."
        proposed = "The current proposal keeps every existing permission."
        card = fitted_card(replace(OWNER_CARD, checked=(complete,), exhibit=proposed))

        assert problems(self._message(card)) == []
        assert complete in card.exhibit
        assert proposed in card.exhibit

    def test_blocked_work_keeps_the_complete_title_and_reason(self) -> None:
        title = "Restore every account permission before another run starts and preserve the original refusal details"
        reason = (
            "The account cannot read the stored configuration until its administrator restores the required permission."
        )
        # A forge title longer than the short description column is kept as the recorded issue title.
        ticket = Ticket.objects.create(
            issue_url="https://git.acme.example/widgets/issues/7", extra={"issue_title": title}
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        row = DeferredQuestion.objects.create(question="Choose the account?")
        item = BlockedWork(
            question=row, task=task, blocks=reason, since=timezone.now(), unblocks="the access is restored"
        )

        line = item.line()

        assert title in line
        assert reason.rstrip(".") in line
        assert "…" not in line

    def test_a_real_unresolved_placeholder_still_refuses_delivery(self) -> None:
        message = self._message(replace(OWNER_CARD, checked=("The account belongs to <customer>.",)))

        assert Rule.UNFILLED in {problem.rule for problem in problems(message)}

    def test_fitting_a_long_fact_does_not_hide_an_unresolved_customer(self) -> None:
        checked = "The account was inspected " + "carefully " * 30 + "but still belongs to <customer>."
        message = self._message(fitted_card(replace(OWNER_CARD, checked=(checked,))))

        assert Rule.UNFILLED in {problem.rule for problem in problems(message)}

    def test_a_broken_sentence_in_input_still_refuses_delivery(self) -> None:
        message = self._message(replace(OWNER_CARD, checked=("The account has credit\nand may continue.",)))

        assert Rule.NO_HARD_BREAKS in {problem.rule for problem in problems(message)}


class ModelAccessNoticeDeliveryRegressionTest(TestCase):
    def setUp(self) -> None:
        self.backend, self.wire = _bot()
        self.enterContext(patch("teatree.core.factory.access_failure.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.backend, None)))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    def test_provider_refusal_reaches_slack_with_actionable_words_and_retains_the_diagnostic(self) -> None:
        reason = (
            "provider_access_denied: http 403 — the provider REFUSED the key (HTTP 401/403) "
            "— check its spend limit, cycle budget and permissions"
        )

        announce_refusal(reason)

        [text] = self.wire.texts()
        assert "credential" in text.lower()
        assert "retry" in text.lower()
        assert not any(word in text for word in ("provider_access_denied", "401/403", "claude_sdk"))
        assert reason in KnownIssue.objects.get(kind="access_refused").summary

    def test_a_wait_notice_and_its_reminder_keep_the_reset_and_pass_the_real_transport_contract(self) -> None:
        reset = timezone.now() + timedelta(hours=5)
        reason = "all_accounts_exhausted: every configured account has reached its weekly limit"

        announce_park(reason, not_before=reset)
        opened = KnownIssue.objects.get(kind="access_refused").first_seen
        remind_open_failures(now=opened + timedelta(hours=1))

        texts = self.wire.texts()
        assert len(texts) == 2
        assert all(f"{reset:%Y-%m-%d %H:%M} UTC" in text for text in texts)
        assert all("all_accounts_exhausted" not in text for text in texts)
        assert all("limit" in text.lower() for text in texts)
