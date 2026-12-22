"""The limiter keeps Sentry readable: first event at once, repeats counted, daily caps, names and ids only."""

import json
import logging
from collections.abc import Callable, Iterator

import pytest

from teatree.core.factory import report as reporting
from teatree.core.factory.report import ReportKind, report
from tests.teatree_core._reporting_surface import Clock, Recorder, open_surface

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_HOUR = reporting.REPEAT_WINDOW_SECONDS
_DAY = 86400


@pytest.fixture
def surface() -> Iterator[tuple[Clock, Recorder]]:
    yield from open_surface()


def _reports(repeat: int, *, subject: str = "team/repo") -> None:
    for _ in range(repeat):
        report(ReportKind.CLAIM_REFUSED, subject=subject)


class TestRepeatsAreCountedNotSent:
    def test_a_hundred_repeats_are_one_event_then_one_summary_with_the_count_after_the_hour(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        clock, recorder = surface

        _reports(100)
        assert len(recorder.events) == 1

        clock.advance(_HOUR + 1)
        _reports(1)

        assert len(recorder.events) == 2
        assert recorder.events[1]["tags"]["repeats"] == "99"

    def test_the_counted_repeats_are_sent_once_at_process_exit(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface

        _reports(100)
        reporting.flush_summaries()

        assert len(recorder.events) == 2
        assert recorder.events[1]["tags"]["repeats"] == "99"
        reporting.flush_summaries()
        assert len(recorder.events) == 2

    def test_two_subjects_are_two_first_events(self, surface: tuple[Clock, Recorder]) -> None:
        _reports(3, subject="team/one")
        _reports(3, subject="team/two")

        assert len(surface[1].events) == 2

    def test_log_records_with_one_template_are_one_event_whatever_the_arguments(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        for number in range(50):
            logging.getLogger("teatree.test_limiter").error("reading %s failed", number)

        assert len(surface[1].events) == 1


class TestAnHourOfSilencePerFingerprint:
    def test_a_problem_is_reported_again_once_its_hour_has_passed(self) -> None:
        times = iter([100.0, 200.0, 100.0 + _HOUR])
        limiter = reporting.Limiter(clock=lambda: next(times))

        admitted = [limiter.admit(("kind", "subject"))[0] for _ in range(3)]

        assert admitted == [True, False, True]


class TestTheCaps:
    def test_six_events_per_fingerprint_per_day(self, surface: tuple[Clock, Recorder]) -> None:
        clock, recorder = surface

        for _ in range(8):
            _reports(1)
            clock.advance(_HOUR + 1)

        assert len(recorder.events) == reporting.PER_FINGERPRINT_PER_DAY

    def test_sixty_events_per_process_per_day_then_one_cap_event_and_nothing_more(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        _clock, recorder = surface

        for number in range(80):
            _reports(1, subject=f"team/repo-{number}")

        kinds = [event["tags"]["kind"] for event in recorder.events]
        assert kinds.count("claim_refused") == reporting.PER_PROCESS_PER_DAY
        assert kinds.count("reporting_cap_reached") == 1
        assert len(kinds) == reporting.PER_PROCESS_PER_DAY + 1

    def test_the_next_day_starts_again(self, surface: tuple[Clock, Recorder]) -> None:
        clock, recorder = surface
        for number in range(80):
            _reports(1, subject=f"team/repo-{number}")
        before = len(recorder.events)

        clock.advance(_DAY)
        _reports(1, subject="team/another")

        assert len(recorder.events) == before + 1


class TestAnEventHoldsNamesAndIdsOnly:
    _MARKER = "private-text-marker"

    def _delivered(self, surface: tuple[Clock, Recorder], emit: Callable[[], None]) -> str:
        emit()
        return json.dumps(surface[1].events)

    def test_a_logged_error_carries_neither_its_text_nor_its_arguments(self, surface: tuple[Clock, Recorder]) -> None:
        delivered = self._delivered(
            surface, lambda: logging.getLogger("teatree.test_limiter").error("reading failed for %s", self._MARKER)
        )

        assert self._MARKER not in delivered
        assert "reading failed for %s" in delivered

    def test_a_logged_exception_carries_no_exception_value(self, surface: tuple[Clock, Recorder]) -> None:
        def emit() -> None:
            try:
                raise ValueError(self._MARKER)  # noqa: TRY301 — the raise is the fixture
            except ValueError:
                logging.getLogger("teatree.test_limiter").exception("work failed")

        assert self._MARKER not in self._delivered(surface, emit)

    def test_a_logged_error_carries_no_extras(self, surface: tuple[Clock, Recorder]) -> None:
        delivered = self._delivered(
            surface,
            lambda: logging.getLogger("teatree.test_limiter").error("work failed", extra={"detail": self._MARKER}),
        )

        assert self._MARKER not in delivered

    def test_a_warning_breadcrumb_carries_the_template_not_the_text(self, surface: tuple[Clock, Recorder]) -> None:
        def emit() -> None:
            logging.getLogger("teatree.test_limiter").warning("a refusal for %s", self._MARKER)
            logging.getLogger("teatree.test_limiter").error("work failed")

        delivered = self._delivered(surface, emit)

        assert self._MARKER not in delivered
        assert "a refusal for %s" in delivered
