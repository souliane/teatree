"""A Sentry client that records its events, a clock the limiter reads and a fresh limiter: the reporting test double."""

from collections.abc import Iterator

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from teatree.core.factory import report as reporting

FAKE_DSN = "https://public@example.invalid/1"


class Recorder(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        if (event := envelope.get_event()) is not None:
            self.events.append(event)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def close_surface() -> None:
    """Leave no client in the process: the next test starts with the inert one, as before any surface was opened.

    A bare ``sentry_sdk.init()`` here would leave a client that turns the Django integration on by itself, and every
    signal receiver call for the rest of the process would open a span.
    """
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def open_surface() -> Iterator[tuple[Clock, Recorder]]:
    """Open the surface through a ``MonkeyPatch`` of its own, never the test's shared one.

    Undoing the shared one early lets a later teardown put back an environment snapshot taken while the shared
    patches were still in place, and the next test starts with them.
    """
    recorder, clock = Recorder(), Clock()
    real_init = sentry_sdk.init
    with pytest.MonkeyPatch.context() as own:
        own.setattr(sentry_sdk, "init", lambda **kwargs: real_init(transport=recorder, **kwargs))
        own.setenv("FACTORY_ERROR_REPORT_DSN", FAKE_DSN)
        reporting._STATE = reporting._State(limiter=reporting.Limiter(clock=clock))
        reporting.configure_reporting()
        sentry_sdk.get_isolation_scope().clear_breadcrumbs()
        yield clock, recorder
    close_surface()
