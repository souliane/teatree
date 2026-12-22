"""A coordinating run states the factory instance it speaks for, so two instances in one Slack thread are told apart."""

import pytest
from django.test import TestCase

from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.coordinator_context import owner_context_lines
from teatree.core.models import Session, Task, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY

BOX = "box-under-test"


def _coordinating_task(asker_level: str) -> Task:
    conversation = Ticket.objects.create(overlay=FACTORY_OVERLAY, state=Ticket.State.NOT_STARTED)
    return Task.objects.create(
        ticket=conversation,
        session=Session.objects.create(ticket=conversation, agent_id="coordinating"),
        phase="coordinating",
        status=Task.Status.CLAIMED,
        execution_reason="[question] Owner Slack message",
        slack_origin={"asker_level": asker_level},
    )


def _naming(lines: tuple[str, ...]) -> list[str]:
    return [line for line in lines if BOX in line]


class TestTheCoordinatorNamesItsInstance(TestCase):
    def setUp(self) -> None:
        patcher = self.enterContext(pytest.MonkeyPatch.context())
        patcher.setattr(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", BOX, raising=False)

    def test_an_admins_brief_names_the_instance(self) -> None:
        assert len(_naming(coordinating_phase_lines(_coordinating_task("admin")))) == 1

    def test_a_message_steered_into_the_live_session_names_it(self) -> None:
        assert len(_naming(owner_context_lines(_coordinating_task("admin")))) == 1

    def test_a_colleagues_brief_names_it(self) -> None:
        assert len(_naming(coordinating_phase_lines(_coordinating_task("colleague")))) == 1

    def test_a_name_that_is_not_a_box_name_is_not_stated(self) -> None:
        get_overlay(FACTORY_OVERLAY).config.factory_instance_name = "Not A Box"

        lines = coordinating_phase_lines(_coordinating_task("admin"))

        assert not [line for line in lines if "Not A Box" in line]
