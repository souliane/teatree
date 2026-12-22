"""The coverage floor the one pyproject sets: the number this file pins, never below the minimum."""

import tomllib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ROOT_PYPROJECT = _REPO_ROOT / "pyproject.toml"

# Branch coverage over the instance packages measures 93.5%.
_FACTORY_FLOOR = 93

# Policy: the floor may rise but never drops below 93%.
_MINIMUM_FLOOR = 93


@pytest.fixture(scope="module")
def root_pyproject() -> dict:
    return tomllib.loads(_ROOT_PYPROJECT.read_text(encoding="utf-8"))


class TestOverlayTreeFloor:
    def test_the_floor_matches_the_config_it_restates(self, root_pyproject: dict) -> None:
        assert root_pyproject["tool"]["coverage"]["report"]["fail_under"] == _FACTORY_FLOOR, (
            "The root pyproject `fail_under` moved off the floor pinned here; move both together, "
            "so one number is the floor every coverage run applies."
        )


class TestTheCoreFloorStaysUp:
    def test_the_config_floor_never_falls_below_the_minimum(self, root_pyproject: dict) -> None:
        assert root_pyproject["tool"]["coverage"]["report"]["fail_under"] >= _MINIMUM_FLOOR, (
            f"The coverage policy requires pyproject.toml `fail_under` "
            f">= {_MINIMUM_FLOOR}. Raise the floor when coverage improves; never lower it below this minimum."
        )
