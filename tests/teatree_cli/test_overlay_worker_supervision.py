"""An overlay's CLI starts no worker and ticks no loop: both run only in the factory's Kubernetes pods."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli.overlay import OverlayAppBuilder


@pytest.mark.parametrize("argv", [["worker", "--count", "1"], ["loops", "tick", "--loop", "inbox"]])
def test_the_overlay_has_no_local_worker_or_tick_verb(tmp_path: Path, argv: list[str]) -> None:
    app = OverlayAppBuilder(overlay_name="acme", project_path=tmp_path).build()

    result = CliRunner().invoke(app, argv)

    assert result.exit_code == 2
    assert "No such command" in result.output
