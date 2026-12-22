"""``configure_reporting`` is the one Sentry init: errors are events, warnings are breadcrumbs, no local data leaves."""

import logging
from collections.abc import Callable, Iterator
from functools import partial

import pytest
import sentry_sdk

from teatree.core.factory import report as reporting
from tests.teatree_core._reporting_surface import FAKE_DSN, Recorder, close_surface


@pytest.fixture
def configured() -> Iterator[tuple[Callable[..., None], Recorder]]:
    """Patch through a ``MonkeyPatch`` of its own, so the test's shared one is undone once, at its own teardown."""
    recorder = Recorder()
    real_init = sentry_sdk.init
    parameters: dict = {}

    def init(**kwargs: object) -> None:
        parameters.update(kwargs)
        real_init(transport=recorder, **kwargs)

    def configure() -> None:
        reporting.configure_reporting()
        sentry_sdk.get_isolation_scope().clear_breadcrumbs()

    configure.parameters = parameters  # type: ignore[attr-defined]
    with pytest.MonkeyPatch.context() as own:
        own.setattr(sentry_sdk, "init", init)
        own.setenv("FACTORY_ERROR_REPORT_DSN", FAKE_DSN)
        reporting._STATE = reporting._State()
        yield configure, recorder
    close_surface()


class TestTheInitIsGatedOnTheDsn:
    def test_no_dsn_initialises_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FACTORY_ERROR_REPORT_DSN", raising=False)
        calls: list[dict] = []
        monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: calls.append(kwargs))

        reporting.configure_reporting()

        assert calls == []

    def test_no_local_variables_no_personal_data_no_request_bodies(self, configured) -> None:
        configure, _recorder = configured

        configure()

        parameters = configure.parameters
        assert parameters["include_local_variables"] is False
        assert parameters["send_default_pii"] is False
        assert parameters["max_request_body_size"] == "never"


class TestLogRecordsBecomeEventsOrBreadcrumbs:
    def test_an_error_record_is_one_event(self, configured) -> None:
        configure, recorder = configured
        configure()

        logging.getLogger("teatree.test_report_configure").error("a reading failed")

        assert len(recorder.events) == 1

    def test_a_warning_record_is_no_event_only_a_breadcrumb(self, configured) -> None:
        configure, recorder = configured
        configure()

        logging.getLogger("teatree.test_report_configure").warning("a refusal did its job")
        logging.getLogger("teatree.test_report_configure").error("a reading failed")

        [event] = recorder.events
        crumbs = event["breadcrumbs"]["values"]
        assert [crumb["message"] for crumb in crumbs if crumb.get("level") == "warning"] == ["a refusal did its job"]


class TestAnErrorItsCallerRetriesIsDropped:
    def test_an_unreported_error_files_no_event(self, configured) -> None:
        configure, recorder = configured
        configure()

        class RetriedNextTickError(reporting.UnreportedError):
            pass

        sentry_sdk.capture_exception(RetriedNextTickError())

        assert recorder.events == []

    def test_any_other_error_still_files_one(self, configured) -> None:
        configure, recorder = configured
        configure()

        sentry_sdk.capture_exception(RuntimeError())

        assert len(recorder.events) == 1


def test_exit_delivers_pending_summaries_before_flushing_the_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    handlers: list[tuple[Callable, Callable[[], None]]] = []

    def register(fn: Callable, *args: object, **kwargs: object) -> None:
        handlers.append((fn, partial(fn, *args, **kwargs)))

    def unregister(fn: Callable) -> None:
        handlers[:] = [pair for pair in handlers if pair[0] != fn]

    monkeypatch.setenv("FACTORY_ERROR_REPORT_DSN", FAKE_DSN)
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: None)
    monkeypatch.setattr(sentry_sdk, "flush", lambda **kwargs: calls.append("flush"))
    monkeypatch.setattr(reporting, "flush_summaries", lambda: calls.append("summaries"))
    monkeypatch.setattr(reporting.atexit, "register", register)
    monkeypatch.setattr(reporting.atexit, "unregister", unregister)

    reporting.configure_reporting()
    reporting.configure_reporting()
    for _, handler in reversed(handlers):
        handler()

    assert calls == ["summaries", "flush"]


def test_a_disabled_reporting_configuration_stops_monitor_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reporting, "_STATE", reporting._State())
    monkeypatch.setattr(sentry_sdk.crons, "capture_checkin", lambda **kwargs: "unused")
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: None)
    monkeypatch.setattr(reporting.atexit, "register", lambda *args, **kwargs: None)
    monkeypatch.setattr(reporting.atexit, "unregister", lambda *args: None)
    monkeypatch.setenv("FACTORY_ERROR_REPORT_DSN", FAKE_DSN)
    monkeypatch.setenv("FACTORY_ERROR_REPORT_WORKER_MONITOR", "example-worker")
    reporting.configure_reporting()
    monkeypatch.delenv("FACTORY_ERROR_REPORT_DSN")
    reporting.configure_reporting()

    reads: list[bool] = []

    def read() -> bool:
        reads.append(True)
        return True

    reporting.check_in_ready_worker(read)

    assert reads == []
