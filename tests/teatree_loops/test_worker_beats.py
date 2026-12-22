"""An overlay's worker beat runs on every beat; a step that fails never stops the others."""

import logging
from collections.abc import Iterator
from unittest import mock

import pytest

from teatree.loops import worker_beats


@pytest.fixture(autouse=True)
def _clean_beats() -> Iterator[None]:
    with mock.patch.dict(worker_beats._BEATS, clear=True):
        yield


def test_every_registered_step_runs_on_a_beat() -> None:
    ran: list[str] = []
    worker_beats.register_worker_beat("a", lambda: ran.append("a"))
    worker_beats.register_worker_beat("b", lambda: ran.append("b"))

    worker_beats.run_worker_beats()
    worker_beats.run_worker_beats()

    assert ran == ["a", "b", "a", "b"]


def test_a_failing_step_is_named_in_the_log_and_the_next_step_still_runs(caplog: pytest.LogCaptureFixture) -> None:
    ran: list[str] = []

    def broken() -> None:
        message = "the control database is locked"
        raise RuntimeError(message)

    worker_beats.register_worker_beat("broken", broken)
    worker_beats.register_worker_beat("fine", lambda: ran.append("fine"))

    with caplog.at_level(logging.WARNING, logger=worker_beats.logger.name):
        worker_beats.run_worker_beats()

    assert ran == ["fine"]
    assert "The worker beat broken failed" in caplog.text


def test_registering_a_name_again_replaces_its_step() -> None:
    ran: list[str] = []
    worker_beats.register_worker_beat("a", lambda: ran.append("old"))
    worker_beats.register_worker_beat("a", lambda: ran.append("new"))

    worker_beats.run_worker_beats()

    assert ran == ["new"]
