from pathlib import Path

import pytest

from teatree.agents.live_mailbox import shared_broker
from teatree.paths import CONTROL_DB_DIR_ENV


def test_a_broker_started_by_an_overlay_test_never_publishes_in_the_control_db_volume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(CONTROL_DB_DIR_ENV, str(tmp_path))

    socket_path = shared_broker().socket_path

    assert not socket_path.is_relative_to(tmp_path)
