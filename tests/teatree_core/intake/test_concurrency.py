"""Intake's ticket budget is its own: a quiet box or an expired seat reading does not shrink it."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

import teatree
from teatree.core.admission import measured_runtime
from teatree.core.intake.concurrency import INTAKE_TICKET_BUDGET, resolve_intake_concurrency

SOURCE = Path(teatree.__file__).parent


@pytest.mark.parametrize("measured", [0, 1, 19])
def test_the_intake_budget_does_not_follow_the_measured_seat_count(measured: int) -> None:
    with patch.object(measured_runtime, "recorded_count", return_value=measured):
        assert resolve_intake_concurrency() == INTAKE_TICKET_BUDGET


def test_an_expired_seat_reading_leaves_the_whole_budget() -> None:
    with patch.object(measured_runtime, "_fresh_state", return_value=None):
        assert measured_runtime.recorded_count() == 1
        assert resolve_intake_concurrency() == INTAKE_TICKET_BUDGET > 1


def test_the_intake_limit_has_one_definition() -> None:
    defining = [
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if any(
            isinstance(node, ast.FunctionDef) and node.name == "resolve_intake_concurrency"
            for node in ast.walk(ast.parse(path.read_text()))
        )
    ]
    intake_modules = [path for path in (SOURCE / "core/intake").glob("*.py") if "recorded_count" in path.read_text()]

    assert defining == ["core/intake/concurrency.py"]
    assert intake_modules == []
