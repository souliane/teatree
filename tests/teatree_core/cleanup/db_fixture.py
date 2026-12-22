"""Isolate filesystem and git cleanup tests even when pytest revisits their directory during collection."""

from pathlib import Path

import pytest

_CLEANUP_SUITE = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def _no_database_server(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests exercising a database drop supply their own executable or failure."""
    if request.path.is_relative_to(_CLEANUP_SUITE):
        monkeypatch.setattr("teatree.core.cleanup.cleanup.drop_db", lambda *_args, **_kwargs: None)
