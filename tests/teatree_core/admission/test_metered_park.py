"""The metered lane's admission signal reads the provider's park and nothing else."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core import admission_governor
from teatree.core.admission import metered_park
from teatree.core.models import TaskAttempt, UsageWindowState


def test_the_governor_reads_the_signal_the_park_module_owns() -> None:
    assert admission_governor.read_metered_signal is metered_park.read_metered_signal


class TestTheMeteredSignalIsThePark(TestCase):
    def test_an_unparked_lane_reads_fresh_and_clear(self) -> None:
        signal = metered_park.read_metered_signal()

        assert signal.fresh is True
        assert signal.parked is False
        assert signal.park_detail == ""

    def test_an_active_metered_window_reads_parked_with_its_cause_and_reset(self) -> None:
        resets_at = timezone.now() + timedelta(hours=3)
        UsageWindowState.record_limit(lane=TaskAttempt.Lane.METERED, cause="five_hour", resets_at=resets_at)

        signal = metered_park.read_metered_signal()

        assert signal.parked is True
        assert "five_hour" in signal.park_detail
        assert resets_at.isoformat() in signal.park_detail

    def test_control_a_window_on_another_lane_does_not_park_the_metered_lane(self) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION, cause="five_hour", resets_at=timezone.now() + timedelta(hours=3)
        )

        assert metered_park.read_metered_signal().parked is False
