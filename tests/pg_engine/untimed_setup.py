"""A worker's one-off database setup counts against no test's timeout; the test that triggers it keeps its own budget.

pytest-timeout times setup, call and teardown as one span, so the first database test on a worker would pay for
migrating the worker's database, and pytest re-raises that failed session fixture for every later test on the worker.
"""

import time
from collections.abc import Generator
from dataclasses import dataclass

import pytest
from pluggy import Result
from pytest_timeout import Settings

ONE_OFF_SETUP = frozenset({"django_db_setup", "worker_template_built"})


@dataclass(frozen=True, slots=True)
class _ArmedTimer:
    item: pytest.Item
    settings: Settings
    armed_at: float

    def remaining(self) -> Settings:
        return self.settings._replace(timeout=self.settings.timeout - (time.monotonic() - self.armed_at))


_ARMED = pytest.StashKey[_ArmedTimer]()


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_timeout_set_timer(item: pytest.Item, settings: Settings) -> None:
    item.config.stash[_ARMED] = _ArmedTimer(item, settings, time.monotonic())


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_timeout_cancel_timer(item: pytest.Item) -> None:
    if _ARMED in item.config.stash:
        del item.config.stash[_ARMED]


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest
) -> Generator[None, Result[object]]:
    armed = request.config.stash.get(_ARMED, None)
    if armed is None or fixturedef.argname not in ONE_OFF_SETUP:
        yield
        return
    hook = request.config.hook
    resumed = armed.remaining()
    hook.pytest_timeout_cancel_timer(item=armed.item)
    yield
    hook.pytest_timeout_set_timer(item=armed.item, settings=resumed)
