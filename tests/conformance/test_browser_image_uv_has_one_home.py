"""The CI test image selects uv. Browser image builds can read that single pin from their context."""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_PIN = re.compile(r"(?:UV_VERSION=|astral-sh/uv:|astral.sh/uv/)[0-9]+[.][0-9]+[.][0-9]+")


def test_the_browser_recipe_consumes_the_only_test_image_uv_pin() -> None:
    ci_recipe = _ROOT / "dev/Dockerfile.test"
    browser_recipe = _ROOT / "dev/Dockerfile.e2e"
    owners = [recipe for recipe in (ci_recipe, browser_recipe) if _PIN.search(recipe.read_text())]

    assert owners == [ci_recipe]
    assert "source=dev/Dockerfile.test,target=/tmp/Dockerfile.test" in browser_recipe.read_text()
    assert "!dev/Dockerfile.test" in browser_recipe.with_suffix(".e2e.dockerignore").read_text().splitlines()
