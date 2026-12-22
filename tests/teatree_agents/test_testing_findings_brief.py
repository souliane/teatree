from django.test import TestCase

from teatree.agents.testing_findings_brief import carried_findings_lines
from teatree.core.modelkit.testing_findings import FINDINGS_HEADER
from teatree.core.models import Session, Task, Ticket

_FINDINGS = {"testing_findings": ["unit run (`pytest tests`): 1 failed"]}


def _task(phase: str, extra: dict[str, object]) -> Task:
    ticket = Ticket.objects.create(overlay="test", issue_url="https://example.test/issues/9", extra=extra)
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="agent"), phase=phase
    )


class TestTestingFindingsLines(TestCase):
    def test_a_reviewing_task_shows_the_carried_failures(self) -> None:
        lines = carried_findings_lines(_task("reviewing", _FINDINGS))

        assert FINDINGS_HEADER in lines
        assert any("`pytest tests`" in line for line in lines)

    def test_another_phase_shows_nothing(self) -> None:
        assert carried_findings_lines(_task("coding", _FINDINGS)) == ()

    def test_a_reviewing_task_without_findings_shows_nothing(self) -> None:
        assert carried_findings_lines(_task("reviewing", {})) == ()
