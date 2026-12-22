"""``dream_fallen_behind`` — the reportable-stall predicate behind the health chip.

The shipped ``dream`` row is admitted by ``present`` and the ``low-token`` / ``off``
presets mask it, so an ADMITTED loop is the precondition for every emitting case here, not
the ambient state of a fresh DB.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.core.checking_report.status import StatusByFeature
from teatree.core.factory.dream_staleness import dream_fallen_behind, dream_queue_blocked, dream_silence_line
from teatree.core.management.commands.checking import _status_lines
from teatree.core.models import ConsolidatedMemory, Loop, LoopState, Prompt, Ticket
from teatree.core.models.dream_run_marker import CRITICAL_STALE_MULTIPLE, STALE_THRESHOLD_HOURS, DreamRunMarker

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _dream_loop(*, enabled: bool) -> Loop:
    """The dream ``Loop`` row in a known enabled state — seeded or not, migrations or not."""
    prompt, _ = Prompt.objects.get_or_create(name="dream", defaults={"body": "consolidate"})
    return Loop.objects.update_or_create(
        name=DreamRunMarker.NAME,
        defaults={"prompt": prompt, "script": "", "delay_seconds": 86400, "enabled": enabled},
    )[0]


def _succeeded_hours_ago(hours: float) -> None:
    DreamRunMarker.objects.mark_succeeded(timezone.now() - timedelta(hours=hours))


class TestAnAdmittedLoopReportsItsStall:
    @pytest.fixture(autouse=True)
    def _admitted(self) -> None:
        _dream_loop(enabled=True)

    def test_a_recent_success_is_not_behind(self) -> None:
        _succeeded_hours_ago(1)

        assert dream_fallen_behind(timezone.now()) is None

    def test_past_the_window_is_behind_but_not_critical(self) -> None:
        _succeeded_hours_ago(STALE_THRESHOLD_HOURS + 1)

        behind = dream_fallen_behind(timezone.now())

        assert behind is not None
        assert behind.critical is False

    def test_past_the_critical_multiple_is_critical(self) -> None:
        _succeeded_hours_ago(STALE_THRESHOLD_HOURS * CRITICAL_STALE_MULTIPLE + 1)

        behind = dream_fallen_behind(timezone.now())

        assert behind is not None
        assert behind.critical is True

    def test_it_carries_the_marker_timestamp_the_summary_quotes(self) -> None:
        _succeeded_hours_ago(STALE_THRESHOLD_HOURS + 1)
        marker = DreamRunMarker.objects.get(name=DreamRunMarker.NAME)

        behind = dream_fallen_behind(timezone.now())

        assert behind is not None
        assert behind.last_succeeded_at == marker.last_succeeded_at


class TestBootstrapHasNoBaselineToRegressFrom:
    """Mirrors ``is_critically_stale``'s exclusion, not ``is_stale``'s advisory reading."""

    @pytest.fixture(autouse=True)
    def _admitted(self) -> None:
        _dream_loop(enabled=True)

    def test_no_marker_row_is_not_behind(self) -> None:
        assert not DreamRunMarker.objects.filter(name=DreamRunMarker.NAME).exists()

        assert dream_fallen_behind(timezone.now()) is None

    def test_a_marker_that_only_ever_attempted_is_not_behind(self) -> None:
        DreamRunMarker.objects.update_or_create(
            name=DreamRunMarker.NAME,
            defaults={"last_succeeded_at": None, "last_attempted_at": timezone.now()},
        )

        assert dream_fallen_behind(timezone.now()) is None


class TestADeliberateOffIsANoteNotAFault:
    """Every arm the enable verdict refuses on — the list that must not fork."""

    @pytest.fixture(autouse=True)
    def _critically_stale(self) -> None:
        _succeeded_hours_ago(STALE_THRESHOLD_HOURS * CRITICAL_STALE_MULTIPLE + 1)

    def test_the_shipped_disabled_row_is_not_behind(self) -> None:
        _dream_loop(enabled=False)

        assert dream_fallen_behind(timezone.now()) is None

    def test_a_loopstate_pause_is_not_behind(self) -> None:
        _dream_loop(enabled=True)
        LoopState.objects.pause(DreamRunMarker.NAME)

        assert dream_fallen_behind(timezone.now()) is None

    def test_a_loopstate_disable_is_not_behind(self) -> None:
        _dream_loop(enabled=True)
        LoopState.objects.disable(DreamRunMarker.NAME)

        assert dream_fallen_behind(timezone.now()) is None

    def test_a_manual_off_override_is_not_behind(self) -> None:
        _dream_loop(enabled=True)
        Loop.objects.set_manual_override(DreamRunMarker.NAME, runs=False, reason="test override")

        assert dream_fallen_behind(timezone.now()) is None

    def test_a_missing_loop_row_is_not_behind(self) -> None:
        Loop.objects.filter(name=DreamRunMarker.NAME).delete()

        assert dream_fallen_behind(timezone.now()) is None

    def test_an_admitted_loop_is_still_behind(self) -> None:
        _dream_loop(enabled=True)

        assert dream_fallen_behind(timezone.now()) is not None


UMBRELLA = "https://github.com/o/r/issues/249"


def _funnel_pass_hours_ago(hours: float) -> None:
    at = (timezone.now() - timedelta(hours=hours)).isoformat()
    Ticket.objects.create(issue_url=UMBRELLA, extra={"dream_funnel": [{"at": at, "rows": 1}]})


class TestTheDreamSilenceLine:
    @pytest.fixture(autouse=True)
    def _admitted_with_an_umbrella(self):
        _dream_loop(enabled=True)
        with patch("teatree.core.factory.dream_staleness.dream_umbrella_url", return_value=UMBRELLA):
            yield

    def test_a_pass_inside_the_window_is_silent(self) -> None:
        _funnel_pass_hours_ago(1)

        assert dream_silence_line(timezone.now()) == ""

    def test_a_pass_past_the_window_says_for_how_many_hours_the_dream_did_not_run(self) -> None:
        _funnel_pass_hours_ago(100)

        assert dream_silence_line(timezone.now()) == "The dream did not run for 100 hours."

    def test_a_funnel_with_no_pass_has_nothing_to_measure_from_and_stays_silent(self) -> None:
        assert dream_silence_line(timezone.now()) == ""

    def test_a_dream_switched_off_on_purpose_is_silent(self) -> None:
        _dream_loop(enabled=False)

        assert dream_silence_line(timezone.now()) == ""

    def test_the_check_in_report_opens_with_it(self) -> None:
        _funnel_pass_hours_ago(100)

        assert _status_lines(StatusByFeature(), timezone.now())[0] == "The dream did not run for 100 hours."


UMBRELLA_URL = "https://gitlab.com/o/factory/-/work_items/476"
_UMBRELLA_SETTING = "teatree.core.factory.dream_staleness.dream_umbrella_url"


def _waiting_findings(count: int) -> None:
    for number in range(count):
        ConsolidatedMemory.objects.create(
            cluster_key=f"waiting-{number}", rule="r", member_count=1, max_member_weight=1
        ).classify_core_gap()


class TestFindingsThatCannotBeQueuedAreReported:
    @pytest.fixture(autouse=True)
    def _admitted(self) -> None:
        _dream_loop(enabled=True)

    def test_nothing_waiting_is_not_a_stop(self) -> None:
        with patch(_UMBRELLA_SETTING, return_value=""):
            assert dream_queue_blocked(timezone.now()) is None

    def test_a_blank_setting_with_findings_waiting_is_a_stop_counting_them(self) -> None:
        _waiting_findings(2)

        with patch(_UMBRELLA_SETTING, return_value=""):
            blocked = dream_queue_blocked(timezone.now())

        assert blocked is not None
        assert (blocked.waiting, blocked.reason) == (2, "dream_umbrella_url is blank")

    def test_a_setting_that_resolves_to_no_row_is_a_stop_naming_the_url(self) -> None:
        _waiting_findings(1)

        with patch(_UMBRELLA_SETTING, return_value=UMBRELLA_URL):
            blocked = dream_queue_blocked(timezone.now())

        assert blocked is not None
        assert blocked.reason == f"no ticket tracks the dream umbrella {UMBRELLA_URL}"

    def test_a_queueing_that_failed_is_a_stop_naming_its_failure(self) -> None:
        _waiting_findings(1)
        Ticket.objects.create(issue_url=UMBRELLA_URL)
        DreamRunMarker.objects.record_queue_outcome("OperationalError: canceling statement due to lock timeout")

        with patch(_UMBRELLA_SETTING, return_value=UMBRELLA_URL):
            blocked = dream_queue_blocked(timezone.now())

        assert blocked is not None
        assert blocked.reason == "OperationalError: canceling statement due to lock timeout"

    def test_a_row_and_no_failure_is_no_stop(self) -> None:
        _waiting_findings(9)
        Ticket.objects.create(issue_url=UMBRELLA_URL)

        with patch(_UMBRELLA_SETTING, return_value=UMBRELLA_URL):
            assert dream_queue_blocked(timezone.now()) is None

    def test_a_deliberately_stopped_dream_reports_nothing(self) -> None:
        _waiting_findings(1)
        LoopState.objects.pause(DreamRunMarker.NAME)

        with patch(_UMBRELLA_SETTING, return_value=""):
            assert dream_queue_blocked(timezone.now()) is None
