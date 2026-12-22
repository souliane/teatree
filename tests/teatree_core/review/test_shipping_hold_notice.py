"""The owner note names the held ticket and uses the registered push key."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import Ticket
from teatree.core.notify_payload import format_notification, maybe_linkify
from teatree.core.owner_dm.admin_post_contract import AdminMessage, problems
from teatree.core.review.shipping_hold_notice import send_shipping_hold_notice


class TestShippingHoldNotice(TestCase):
    def test_note_links_titled_ticket_and_uses_owner_escalation(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://github.com/souliane/teatree/issues/5346",
            extra={"issue_title": "Review found no diff"},
        )
        with patch("teatree.core.review.shipping_hold_notice.notify_user", return_value=True) as notify:
            send_shipping_hold_notice(ticket.pk)
        text = notify.call_args.args[0]
        assert "#5346 (Review found no diff)" in text
        assert ticket.issue_url in text
        assert notify.call_args.kwargs["idempotency_key"] == f"shipping-hold:{ticket.pk}"
        assert notify.call_args.kwargs["audience"] is NotifyAudience.ADMIN_ESCALATION

    def test_an_untitled_ticket_is_named_by_its_recorded_request(self) -> None:
        request = "https://github.com/souliane/teatree/pull/5347"
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://github.com/souliane/teatree/issues/5346",
            extra={"prs": {request: {"title": "Count the widgets"}}},
        )
        with patch("teatree.core.review.shipping_hold_notice.notify_user", return_value=True) as notify:
            send_shipping_hold_notice(ticket.pk)

        assert "#5346 (Count the widgets)" in notify.call_args.args[0]
        assert "held ticket" not in notify.call_args.args[0]

    def test_note_as_it_leaves_for_the_admin_passes_the_plain_words_check(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://github.com/souliane/teatree/issues/5346",
            extra={"issue_title": "Review found no diff"},
        )
        with patch("teatree.core.review.shipping_hold_notice.notify_user", return_value=True) as notify:
            send_shipping_hold_notice(ticket.pk)
        outgoing = format_notification(maybe_linkify(notify.call_args.args[0]), notify.call_args.kwargs["kind"])

        assert problems(AdminMessage(channel="D0ADMIN", text=outgoing)) == []
