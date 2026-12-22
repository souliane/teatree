"""A task a coordinator run creates carries the run that created it."""

from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.dispatch_origin import DISPATCH_ORIGIN_ENV, dispatch_origin_tag, stamp_dispatch_origin
from teatree.core.models import Session, Task, Ticket


class TestStampingADispatch(TestCase):
    def test_a_coordinator_run_tags_the_tasks_it_creates(self) -> None:
        assert (
            stamp_dispatch_origin("Plan X.", {DISPATCH_ORIGIN_ENV: "42"})
            == "[dispatched by coordinator task 42] Plan X."
        )

    def test_a_plain_run_leaves_the_reason_alone(self) -> None:
        assert stamp_dispatch_origin("Plan X.", {}) == "Plan X."

    def test_a_garbled_origin_is_ignored_rather_than_trusted(self) -> None:
        assert stamp_dispatch_origin("Plan X.", {DISPATCH_ORIGIN_ENV: "4; rm -rf /"}) == "Plan X."

    def test_tasks_create_stamps_the_reason_when_the_run_carries_an_origin(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        Session.objects.create(ticket=ticket, overlay="t3-teatree")

        with patch.dict("os.environ", {DISPATCH_ORIGIN_ENV: "7"}):
            call_command("tasks", "create", ticket.pk, phase="scoping", reason="Decide Y.")

        assert Task.objects.get(ticket=ticket).execution_reason.startswith(dispatch_origin_tag(7))
