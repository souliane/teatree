import io
from contextlib import redirect_stdout

from django.core.management import call_command
from django.test import TestCase

_CORE_FIXTURE_URL = "https://github.com/souliane/teatree/issues/1308"


def _planned_ticket_step(overlay: str) -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        call_command("dogfood", "overlay-provision-smoke", overlay=overlay, dry_run=True)
    return next(line for line in out.getvalue().splitlines() if "workspace_ticket:" in line)


class TestTheFixtureTicketTheSmokeProvisions(TestCase):
    def test_another_overlays_smoke_keeps_the_core_fixture(self) -> None:
        assert _planned_ticket_step("t3-another").endswith(f"workspace ticket {_CORE_FIXTURE_URL}")
