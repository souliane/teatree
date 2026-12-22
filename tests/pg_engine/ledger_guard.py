"""Fail the test that leaves its worker database's migration ledger changed, at that test's own teardown.

Every later test on the worker reads or dumps that ledger, so a rewritten one, or a second one planted in another
schema, would otherwise fail them far from the test that did it. The ledger as migrated is read once the worker's
database is set up, and again after every test that uses a database; the failure is raised once its teardown ran.
"""

from collections.abc import Generator
from dataclasses import dataclass, field

import pytest
from django.db import connections
from django.test import SimpleTestCase
from pluggy import Result

from tests.pg_engine.ledger import LedgerReading, read_ledger

WATCH_KEY = pytest.StashKey["LedgerWatch"]()


@dataclass(slots=True)
class LedgerWatch:
    database: str
    connect: dict[str, object] = field(repr=False)
    expected: LedgerReading

    @classmethod
    def of_the_worker_database(cls) -> "LedgerWatch":
        worker = connections["default"]
        connect = worker.get_connection_params()
        return cls(str(worker.settings_dict["NAME"]), connect, read_ledger(connect))

    def change_left_by(self, test: str) -> str:
        now = read_ledger(self.connect)
        if not (changes := now.changes_since(self.expected)):
            return ""
        # Only the test that made the change fails; the tests after it are judged against what it left.
        self.expected = now
        return f"{test} left the migration ledger of {self.database} changed: {'; '.join(changes)}"


def uses_the_database(item: pytest.Item) -> bool:
    cls = getattr(item, "cls", None)
    if cls is not None and issubclass(cls, SimpleTestCase):
        return bool(cls.databases)
    return item.get_closest_marker("django_db") is not None or "django_db_setup" in getattr(item, "fixturenames", ())


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest
) -> Generator[None, Result[object]]:
    outcome = yield
    if fixturedef.argname == "django_db_setup" and outcome.exception is None and WATCH_KEY not in request.config.stash:
        request.config.stash[WATCH_KEY] = LedgerWatch.of_the_worker_database()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    watch = item.config.stash.get(WATCH_KEY, None) if uses_the_database(item) else None
    # The session's last teardown drops the worker database, so its last test is read just before that teardown.
    change = watch.change_left_by(item.nodeid) if watch is not None and nextitem is None else ""
    yield
    if watch is not None and nextitem is not None:
        change = watch.change_left_by(item.nodeid)
    if change:
        pytest.fail(change, pytrace=False)
