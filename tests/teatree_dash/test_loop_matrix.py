"""The preset matrix: every loop and colleague action against every preset, toggled through the edit seams."""

# test-path: cross-cutting — drives the dash matrix page by URL over the seeded core loops, presets and actions

import html

from django.urls import reverse

from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from teatree.core.models import Mode
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import DEFAULT_LOOPS, seed_default_loops_and_prompts
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

SHIPPED_PRESETS = ("present", "afk", "maintenance", "token-outage", "off")


class PresetMatrixTestCase(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def test_the_page_renders_a_cell_for_every_loop_in_every_preset(self) -> None:
        body = self.client.get(reverse("dash:presets")).content.decode()

        for spec in DEFAULT_LOOPS:
            for preset in SHIPPED_PRESETS:
                assert f'data-preset="{preset}" data-loop="{spec.name}"' in body, (preset, spec.name)

    def test_the_page_renders_a_cell_for_every_colleague_action_in_every_preset(self) -> None:
        body = html.unescape(self.client.get(reverse("dash:presets")).content.decode())

        for action in COLLEAGUE_ACTIONS:
            for preset in SHIPPED_PRESETS:
                assert f'data-preset="{preset}" data-action="{action.name}"' in body, (preset, action.name)
        owner_voice = body.split('id="row-action-all"', 1)[1].split("</tr>", 1)[0]
        assert "every action, and posts in the owner's name" in owner_voice
        assert ">allow all</button>" in owner_voice
        assert ">hold</button>" in owner_voice

    def test_a_loop_toggle_writes_the_preset_and_marks_the_cell_against_the_shipped_table(self) -> None:
        self.client.post(reverse("dash:preset_entry"), {"preset": "maintenance", "loop": "news", "state": "on"})

        assert Mode.objects.get(name="maintenance").entries["news"] is True
        body = self.client.get(reverse("dash:presets")).content.decode()
        cell = body.split('data-preset="maintenance" data-loop="news"', 1)[1].split("</td>", 1)[0]
        assert "≠ shipped" in cell

    def test_an_action_toggle_writes_the_preset_allow_list(self) -> None:
        self.client.post(reverse("dash:preset_action"), {"preset": "afk", "action": "ticket_note", "verb": "hold"})

        assert "ticket_note" not in Mode.objects.get(name="afk").allowed_actions

    def test_switching_off_the_last_reclaim_loop_is_refused_in_plain_words(self) -> None:
        url = reverse("dash:preset_entry")

        response = self.client.post(
            url, {"preset": "present", "loop": "resource_pressure", "state": "off"}, headers={"HX-Request": "true"}
        )

        assert response.status_code == 400
        assert "a preset that backs up must keep resource_pressure on" in response.content.decode()
        assert Mode.objects.get(name="present").entries["resource_pressure"] is True

    def test_switching_to_a_preset_that_only_consumes_disk_is_refused_on_the_page(self) -> None:
        consuming = {**Mode.objects.get(name="present").entries, "resource_pressure": False}
        Mode.objects.create(name="consuming", entries=consuming)

        response = self.client.post(reverse("dash:preset_use"), {"preset": "consuming"}, headers={"HX-Request": "true"})

        assert response.status_code == 400
        assert "Switching to preset consuming refused" in response.content.decode()
