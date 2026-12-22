"""``manage.py loop_cadence set`` — a loop's period from the command line, through the cadence editor."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase

from teatree.core.models import Loop
from teatree.loops.seed import seed_default_loops_and_prompts


def _period(name: str) -> int | None:
    return Loop.objects.get(name=name).delay_seconds


class TestLoopCadenceSet(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()

    def test_sets_the_period_and_reports_the_landed_value(self) -> None:
        out = StringIO()

        call_command("loop_cadence", "set", "dispatch", "1800", stdout=out)

        assert _period("dispatch") == 1800
        assert "dispatch" in out.getvalue()
        assert "1800" in out.getvalue()

    def test_an_off_grid_period_is_refused_and_nothing_is_written(self) -> None:
        before = _period("dispatch")

        with pytest.raises(CommandError, match="multiple of 60s"):
            call_command("loop_cadence", "set", "dispatch", "90")

        assert _period("dispatch") == before

    def test_a_self_gated_loop_cannot_be_slowed_past_its_registry_maximum(self) -> None:
        with pytest.raises(CommandError, match="at most 60s"):
            call_command("loop_cadence", "set", "resource_pressure", "120")

        assert _period("resource_pressure") == 60

    def test_an_unknown_loop_is_refused(self) -> None:
        with pytest.raises(CommandError, match="no loop named 'ghost'"):
            call_command("loop_cadence", "set", "ghost", "600")
