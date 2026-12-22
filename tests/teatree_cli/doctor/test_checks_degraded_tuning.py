"""The doctor says so when a tuning value is running on its shipped default."""

from pathlib import Path

import pytest

from teatree import paths
from teatree.agents.degraded_tuning import clear_degraded, record_degraded
from teatree.cli.doctor.checks_degraded_tuning import _check_no_tuning_value_degraded


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data")


def test_a_box_with_every_tuning_value_readable_passes(capsys: pytest.CaptureFixture[str]) -> None:
    assert _check_no_tuning_value_degraded() is True
    assert "OK" in capsys.readouterr().out


def test_a_degraded_tuning_value_fails_and_names_the_key_and_the_cause(capsys: pytest.CaptureFixture[str]) -> None:
    record_degraded("agent_model_context_windows", "the config store could not be read")

    assert _check_no_tuning_value_degraded() is False
    out = capsys.readouterr().out
    assert "agent_model_context_windows" in out
    assert "shipped default" in out


def test_a_cleared_value_passes_again() -> None:
    record_degraded("agent_model_context_windows", "x")
    clear_degraded("agent_model_context_windows")

    assert _check_no_tuning_value_degraded() is True
