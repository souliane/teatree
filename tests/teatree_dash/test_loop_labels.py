"""Every dashboard surface labels a loop from one helper: the registry tags plus colleague-facing."""

# test-path: cross-cutting — drives the dash pages by URL over the seeded core loops and presets

from django.urls import reverse

from teatree.core.models import Loop
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase


class LoopLabelsTestCase(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def _row(self, body: str, loop: str, preset: str = "present") -> str:
        return body.split(f'data-preset="{preset}" data-loop="{loop}"', 1)[0].rsplit("<tr", 1)[1]

    def test_the_schedule_page_labels_a_colleague_facing_loop_and_not_a_box_only_one(self) -> None:
        assert Loop.objects.get(name="followup").colleague_facing
        assert not Loop.objects.get(name="db_backup").colleague_facing

        body = self.client.get(reverse("dash:presets")).content.decode()

        assert "colleague-facing" in self._row(body, "followup")
        assert "colleague-facing" not in self._row(body, "db_backup")

    def test_the_loops_table_shows_the_same_labels(self) -> None:
        body = self.client.get(reverse("dash:loops")).content.decode()

        followup = body.split("<code>followup</code>", 1)[1].split("</td>", 1)[0]
        assert "colleague-facing" in followup
