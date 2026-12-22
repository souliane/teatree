"""`t3 teatree smoke short` runs its scripted steps with no human and no merge, keeps no row, and files fix tickets."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models import Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.smoke.smoke_short_tier import ADMIN_QUESTION, BUDGET_SECONDS, CARD_ROUND_TRIP, LOST_RUNNER
from tests._smoke_host_kit import ISSUE_URL, FakeHost

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("factory_scene", "private_forge_projects", "smoke_filing_allowed"),
]


def _short(host: FakeHost) -> tuple[list[str], str]:
    out = StringIO()
    with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
        try:
            call_command("smoke", "short", "--target", "box-a", stdout=out)
        except CommandError as failed:
            return out.getvalue().splitlines(), str(failed)
    return out.getvalue().splitlines(), ""


class TestTheShortTier:
    def test_every_step_works_in_its_budget_and_the_run_keeps_no_row_and_files_nothing(self) -> None:
        host = FakeHost()
        rows = (DeferredQuestion.objects.count(), Task.objects.count(), Ticket.objects.count())

        shown, failed = _short(host)

        assert failed == ""
        assert [line.partition(": ")[0] for line in shown] == [ADMIN_QUESTION, CARD_ROUND_TRIP, LOST_RUNNER]
        assert all(line.partition(": ")[2].startswith("worked, ") for line in shown), shown
        assert (DeferredQuestion.objects.count(), Task.objects.count(), Ticket.objects.count()) == rows
        assert host.created == []

    def test_a_step_over_its_budget_files_one_fix_ticket_and_the_next_run_none(self) -> None:
        host = FakeHost()

        with patch.dict(BUDGET_SECONDS, {LOST_RUNNER: 0.0}):
            _, failed = _short(host)
            (filed,) = host.created
            host.open_issues = [{"web_url": ISSUE_URL, "description": filed["body"]}]
            _, again = _short(host)

        assert failed == "1 of 3 steps failed; fix tickets filed now: 1"
        assert again == "1 of 3 steps failed; fix tickets filed now: 0"
        assert str(filed["title"]).endswith(f"({LOST_RUNNER})")
        assert "longer than its budget" in str(filed["body"])
        assert "started on demand" in str(filed["body"])
