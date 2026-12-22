"""The repos the factory bot authors are the repositories with ``write_as_bot``; every reader reaches that one set."""

import pytest

from teatree.config.overlay_code_defaults import cold_bot_authored_repo_slugs
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from tests._declared_repos import BOT_ACTIONS, entry, pin_row, row_of

_OWN = "example-group/tooling/example-factory"


@pytest.fixture
def _declared(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(
        monkeypatch,
        row_of(entry("example-factory", _OWN, actions=list(BOT_ACTIONS)), entry("other", "example-group/other")),
    )


@pytest.mark.usefixtures("_declared")
def test_the_django_reader_and_the_cold_read_answer_the_same_set() -> None:
    assert bot_authored_slugs() == cold_bot_authored_repo_slugs() == frozenset({_OWN})
