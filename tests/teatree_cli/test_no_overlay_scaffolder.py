from pathlib import Path

from typer.testing import CliRunner

from teatree.cli import app


def test_the_cli_scaffolds_no_overlay_package(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["startoverlay", "t3-acme", str(tmp_path)])

    assert result.exit_code != 0
    assert not (tmp_path / "t3-acme").exists()
