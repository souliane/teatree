"""Fixtures the loop unit tests share."""

import pytest

from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop import mechanical_resources
from teatree.loop.review_done_reactions import forget_missing_message_logs


@pytest.fixture(autouse=True)
def routed_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give loop unit tests an explicit owner-routed token, never ambient CLI auth."""
    monkeypatch.setattr(
        "teatree.forge_credentials.resolve_slug_token",
        lambda _slug, **_kwargs: ForgeTokenResolution(
            credential="github_token",
            overlay_name="test-overlay",
            state=ForgeTokenState.TOKEN,
            token="test-token",
            pass_key="test/github",
            route_source="overlay_db",
        ),
    )


@pytest.fixture(autouse=True)
def fresh_missing_message_log_memo() -> None:
    """Each test sees the first missing-message line of a merge request at INFO."""
    forget_missing_message_logs()


@pytest.fixture(autouse=True)
def no_real_cache_dirs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk reclaim under test never reaches the cache directories of the machine running it."""
    monkeypatch.setattr(mechanical_resources, "DISK_CACHE_ALLOWLIST", ())
