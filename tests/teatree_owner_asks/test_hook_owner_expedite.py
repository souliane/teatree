from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase

from teatree.core.models import DmContext, PendingChatInjection, Ticket
from teatree.loop.slack_answer.priority_directive import (
    handle_priority_directive,
    parse_priority_directive,
    select_tickets,
)
from teatree.owner_asks import question_answers
from tests._h3_hook_kit import OVERLAY_NAME, discovery_failing, without_hook

CONFIGURED = "U0CONFIGURED"
DELIVERED = "U0DELIVERED"
FORGE = "https://gitlab.com/example/group"
MENTION = "#445 is urgent, and tidy the readme"
URL_MENTION = f"{FORGE}/project/-/work_items/445 is urgent, and tidy the readme"


class TestOwnerExpediteHooks(TestCase):
    def setUp(self) -> None:
        self.ours = Ticket.objects.create(issue_url=f"{FORGE}/project/-/work_items/445", overlay=OVERLAY_NAME)
        Ticket.objects.create(issue_url=f"{FORGE}/elsewhere/-/work_items/445", overlay="another-overlay")
        self.enterContext(patch.object(question_answers, "resolve_user_id", return_value=DELIVERED))

    def message(self, text: str, *, user: str = CONFIGURED) -> PendingChatInjection:
        row = PendingChatInjection.record(
            channel="D0",
            slack_ts=f"{PendingChatInjection.objects.count() + 1}.0",
            text=text,
            overlay=OVERLAY_NAME,
            context=DmContext(user_id=user),
        )
        assert row is not None
        return row

    def selected(self) -> list[Ticket]:
        row = self.message(MENTION)
        return select_tickets(Mock(), row, MENTION, parse_priority_directive(MENTION), None)

    def directive_from_the_delivery_id(self) -> str:
        row = self.message(URL_MENTION, user=DELIVERED)
        unit = SimpleNamespace(lead=row, text=URL_MENTION, rows=[row])
        return handle_priority_directive(SimpleNamespace(user_id=CONFIGURED), unit, SimpleNamespace(), None)

    def test_a_bare_number_names_the_ticket_of_the_message_overlay(self) -> None:
        assert self.selected() == [self.ours]

    def test_without_the_hook_a_bare_number_names_nothing(self) -> None:
        with without_hook("owner_expedite"):
            assert self.selected() == []

    def test_a_directive_from_the_delivery_id_expedites_the_named_ticket(self) -> None:
        assert self.directive_from_the_delivery_id() == "mixed_on"

    def test_without_the_hook_a_directive_from_the_delivery_id_is_not_the_owners(self) -> None:
        with without_hook("owner_identity"):
            assert self.directive_from_the_delivery_id() == "none"

    def test_failing_overlay_discovery_leaves_core_to_pick_the_tickets_and_the_owner(self) -> None:
        with discovery_failing():
            assert self.selected() == []
            assert self.directive_from_the_delivery_id() == "none"
