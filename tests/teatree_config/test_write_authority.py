"""Review phases may write private test databases, never the live config store."""

import pytest

from teatree.config.control_database import URL_SETTING
from teatree.config.write_authority import (
    CONFIG_WRITE_PHASE_ENV,
    LIVE_DATABASE_REFUSAL,
    review_write_refusal_for_connection,
)

LIVE_URL = "postgresql://operator:pw@db.internal:5432/control"
LIVE_CONNECTION = {"NAME": "control", "HOST": "db.internal", "PORT": "5432"}


@pytest.mark.parametrize(
    ("settings_dict", "refused"),
    [
        pytest.param(LIVE_CONNECTION, True, id="live"),
        pytest.param({**LIVE_CONNECTION, "NAME": "test_control"}, False, id="other-database"),
        pytest.param({**LIVE_CONNECTION, "HOST": "elsewhere"}, False, id="other-host"),
        pytest.param({**LIVE_CONNECTION, "PORT": "6432"}, False, id="other-port"),
    ],
)
def test_a_review_refuses_a_connection_only_when_it_names_the_live_database(
    settings_dict: dict[str, str], *, refused: bool
) -> None:
    env = {CONFIG_WRITE_PHASE_ENV: "reviewing", URL_SETTING: LIVE_URL}

    assert (review_write_refusal_for_connection(settings_dict, env=env) == LIVE_DATABASE_REFUSAL) is refused


def test_a_connection_is_never_refused_outside_a_review_or_without_a_live_url() -> None:
    assert review_write_refusal_for_connection(LIVE_CONNECTION, env={URL_SETTING: LIVE_URL}) is None
    assert review_write_refusal_for_connection(LIVE_CONNECTION, env={CONFIG_WRITE_PHASE_ENV: "reviewing"}) is None


@pytest.mark.parametrize(
    ("phase", "refused"),
    [
        ("reviewing", True),
        ("critic_reviewing", True),
        ("review", True),
        ("e2e_review", True),
        (" ReViEwInG ", True),
        ("unknown_review", True),
        ("coding", False),
        ("requesting_review", False),
    ],
)
def test_only_a_review_or_critic_phase_is_refused_the_live_database(phase: str, *, refused: bool) -> None:
    env = {CONFIG_WRITE_PHASE_ENV: phase, URL_SETTING: LIVE_URL}

    assert (review_write_refusal_for_connection(LIVE_CONNECTION, env=env) is not None) is refused
