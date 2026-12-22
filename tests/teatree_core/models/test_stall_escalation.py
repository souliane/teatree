"""The requeue chokepoint's stall names the repeated error and the route state, even when the routes cannot be read."""

import os
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.config.control_database import URL_SETTING
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.repair_loop import IterationStalled
from tests._control_store import bound_control_store


def _stalled_task(error: str) -> Task:
    ticket = Ticket.objects.create()
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    for _ in range(2):
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error=error, route_source_skill="code"
        )
    return task


class TestTheRequeueStallNamesItsErrorAndRoute(TestCase):
    def test_a_malformed_route_list_is_named_unread_instead_of_absent(self) -> None:
        bound_control_store(self).set_setting("agent_skill_models", {"code": "not a list"})

        with pytest.raises(IterationStalled) as stalled:
            _stalled_task("the migration test failed again").check_requeue_allowed()

        assert "could not be read" in stalled.value.halt.notice
        assert 'It failed with "the migration test failed again".' in stalled.value.halt.notice

    def test_a_refused_route_read_preserves_the_error(self) -> None:
        task = _stalled_task("the storage check failed")
        with (
            patch.dict(os.environ, {URL_SETTING: "postgresql://test@127.0.0.1:1/unreachable"}),
            pytest.raises(IterationStalled) as stalled,
        ):
            task.check_requeue_allowed()
        assert "could not be read" in stalled.value.halt.notice
        assert "the storage check failed" in stalled.value.halt.notice

    def test_an_invalid_effort_preserves_the_stall(self) -> None:
        bound_control_store(self).set_setting(
            "agent_skill_models", {"code": [{"harness": "sample", "model": "small", "effort": []}]}
        )
        with pytest.raises(IterationStalled) as stalled:
            _stalled_task("the table is missing").check_requeue_allowed()
        assert "could not be read" in stalled.value.halt.notice
        assert "effort" in stalled.value.halt.notice
        assert "the table is missing" in stalled.value.halt.notice


@pytest.mark.django_db
class TestRepeatedErrorExcerpt:
    @pytest.mark.parametrize(
        ("error", "said"),
        [
            ("\n  the first line\nthe second line", 'It failed with "the first line".'),
            ("x" * 301, f'It failed with "{"x" * 300}…".'),
            ("  \n", "It left no error text."),
        ],
        ids=["first-line", "long", "blank"],
    )
    def test_the_stall_quotes_one_bounded_line_of_its_error(self, error: str, said: str) -> None:
        task = _stalled_task(error)
        task.attempts.update(error_fingerprint="same-failure")
        with pytest.raises(IterationStalled) as stalled:
            task.check_requeue_allowed()
        assert said in stalled.value.halt.notice
