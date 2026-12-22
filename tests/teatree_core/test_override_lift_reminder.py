"""A manual override set with a lift time is raised to the owner once that time has passed."""

import datetime as dt

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import Loop
from teatree.loop.scanners.override_lift import override_lift_proposals


@override_settings(USE_TZ=True, TIME_ZONE="UTC")
class OverrideLiftReminderTest(TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()
        Loop.objects.create(name="review", script="loops/review.py", delay_seconds=60)
        self.now = timezone.now()

    def test_an_override_past_its_lift_time_is_raised_before_the_prose_reminder_age(self) -> None:
        Loop.objects.set_manual_override(
            "review", runs=False, reason="holiday", expected_lift_at=self.now + dt.timedelta(hours=1)
        )

        assert override_lift_proposals(self.now) == []
        [proposal] = override_lift_proposals(self.now + dt.timedelta(hours=2))
        assert proposal.loop_name == "review"
        assert "lift time" in proposal.summary

    def test_an_override_without_a_lift_time_still_waits_for_the_prose_reminder_age(self) -> None:
        Loop.objects.set_manual_override("review", runs=False, reason="holiday")

        assert override_lift_proposals(self.now + dt.timedelta(days=1)) == []
        assert len(override_lift_proposals(self.now + dt.timedelta(days=8))) == 1
