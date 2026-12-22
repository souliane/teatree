"""``run_agent`` starts an agent only in the worker role, or with no role set, and opens nothing before it refuses."""

import os
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents import runner as runner_mod
from teatree.agents.runner import run_agent
from teatree.core.models import Session, Task, Ticket
from teatree.deploy_roles import ROLE_SETTING, Role


class _CheckoutReachedError(Exception):
    pass


class TestAnAgentRunOutsideTheWorkerRole(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        self.task.claim(claimed_by="loop-slot")

    def _dispatch(self, role: str) -> None:
        with (
            patch.dict(os.environ, {ROLE_SETTING: role}),
            patch.object(runner_mod, "occupy_ticket_checkout", side_effect=_CheckoutReachedError),
        ):
            run_agent(self.task, phase="coding", overlay_skill_metadata={})

    def test_the_admin_role_refuses_before_it_holds_the_checkout(self) -> None:
        self._dispatch(Role.ADMIN)

        self.task.refresh_from_db()
        attempt = self.task.attempts.order_by("-pk").first()
        assert self.task.status == Task.Status.FAILED
        assert attempt is not None
        assert Role.ADMIN in attempt.error
        assert Role.WORKER in attempt.error

    def test_the_worker_role_goes_on_to_hold_the_checkout(self) -> None:
        with pytest.raises(_CheckoutReachedError):
            self._dispatch(Role.WORKER)
