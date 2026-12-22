import pytest

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import Session, Task, Ticket
from teatree.core.overlay_loader import get_overlay
from tests._merge_chain_fixtures import planned_ticket

pytestmark = pytest.mark.django_db

OVERLAY_LINES = ("the contract line", "a second line")


def _coding_task() -> Task:
    ticket = planned_ticket(Ticket.State.WORK_STARTED)
    session = Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="brief-probe")
    return Task.objects.create(ticket=ticket, session=session, phase="coding")


class TestTheOverlayHookEndsTheBrief:
    def test_the_overlay_hook_ends_the_brief_with_its_lines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[tuple[Task, str]] = []

        def hook(task: Task, phase: str) -> tuple[str, ...]:
            seen.append((task, phase))
            return OVERLAY_LINES

        monkeypatch.setattr(get_overlay("t3-teatree"), "phase_brief_lines", hook)
        task = _coding_task()

        assert phase_specific_lines(task, [])[-2:] == OVERLAY_LINES
        assert seen == [(task, "coding")]

    def test_with_no_hook_the_brief_has_no_overlay_lines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(get_overlay("t3-teatree"), "phase_brief_lines", None)

        assert not set(OVERLAY_LINES) & set(phase_specific_lines(_coding_task(), []))
