"""Each object is drawn in full on its home page only; every other page shows a compact variant or a link."""

# test-path: cross-cutting — one contract over every dash page, seeded across the core models they read

import re

from django.urls import reverse
from django.utils import timezone

from teatree.core.models import Loop, Mode
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.dash.components import COMPONENTS
from teatree.dash.views.base import NAV_ITEMS
from tests.factories import PullRequestFactory, TaskAttemptFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}
PAGES = (*(name for name, _ in NAV_ITEMS if name.startswith("dash:")), "dash:board_lifecycle")
MARK = re.compile(r'data-object="(\w+)" data-variant="(\w+)"')


def _marks(body: str) -> set[tuple[str, str]]:
    return set(MARK.findall(body))


class ObjectHomesTestCase(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        Loop.objects.create(name="demo", delay_seconds=60, script="run.py", description="the demo loop")
        Mode.objects.create(name="present", entries={"demo": True})
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, short_description="a ticket on the board")
        PullRequestFactory(ticket=ticket)
        task = TaskFactory(ticket=ticket, phase="coding")
        TaskAttempt.objects.create(task=task, ended_at=None, agent_session_id="sess-running")
        TaskAttemptFactory(
            task=TaskFactory(ticket=ticket, status="completed"), ended_at=timezone.now(), agent_session_id="sess-done"
        )
        KnownIssue.objects.create(
            fingerprint="home-test",
            severity=KnownIssue.Severity.CRITICAL,
            summary="a finding",
            source=KnownIssue.Source.MANUAL,
        )

    def _page(self, name: str) -> str:
        response = self.client.get(reverse(name), **_LOOPBACK)
        assert response.status_code == 200, name
        return response.content.decode()

    def test_every_object_is_drawn_in_full_on_its_home_page_and_on_no_other(self) -> None:
        marks = {name: _marks(self._page(name)) for name in PAGES}

        for object_type, component in COMPONENTS.items():
            full = {(object_type.value, variant) for variant in component.full}
            with self.subTest(object=object_type.value):
                assert marks[component.home] & full, f"{object_type.value} is not drawn on its home {component.home}"
                elsewhere = {
                    name: found & full for name, found in marks.items() if name != component.home and found & full
                }
                assert elsewhere == {}, f"{object_type.value} is drawn in full away from {component.home}"

    def test_the_schedule_matrix_rows_are_loop_rows_that_link_to_the_loops_page(self) -> None:
        body = self._page("dash:presets")

        row = body.split('id="row-loop-demo"', 1)[1].split("</tr>", 1)[0]
        assert f'href="{reverse("dash:loops")}#loop-demo"' in row
        assert 'data-variant="full"' not in row

    def test_the_health_mode_block_has_no_switch_and_links_to_the_loops_page(self) -> None:
        body = self._page("dash:health")

        assert 'data-component="mode" data-object="mode" data-variant="compact"' in body
        assert reverse("dash:mode-switch") not in body
        paragraph = body.split('data-object="mode" data-variant="compact"', 1)[1].split("</p>", 1)[0]
        assert f'href="{reverse("dash:loops")}"' in paragraph

    def test_the_loops_page_shows_the_active_preset_as_one_line_linking_to_the_schedule(self) -> None:
        body = self._page("dash:loops")

        line = body.split('data-variant="line"', 1)[1].split("</p>", 1)[0]
        assert f'href="{reverse("dash:presets")}"' in line
        assert "<table" not in line

    def test_the_live_page_counts_incidents_and_links_to_health_without_drawing_loops_or_findings(self) -> None:
        body = self._page("dash:live")

        assert 'data-variant="count"' in body
        count_line = body.split('id="live-incident-count"', 1)[1].split("</p>", 1)[0]
        assert f'href="{reverse("dash:health")}"' in count_line
        assert 'data-object="loop"' not in body

    def test_the_skills_page_shows_attempt_assurance_as_a_link_to_the_sessions_page(self) -> None:
        body = self._page("dash:skills")

        attempts = body.split('id="attempt-skill-assurance"', 1)[1].split("</section>", 1)[0]
        assert f'href="{reverse("dash:sessions")}"' in attempts
