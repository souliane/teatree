"""Fixtures for the behavioral /dash/ e2e lane (pytest-playwright + live_server).

This lane lives OUTSIDE ``testpaths=[tests]``, so the default ``uv run pytest`` never
collects it and it never touches the 93% coverage floor. A dedicated CI job installs
chromium and runs ``uv run pytest e2e/dash --ds=e2e.dash.settings``. Assertions are
behavioral (htmx swap stability, drawer flows, mermaid render, loop round-trips,
theme toggle) — never pixel snapshots (the repo's recorded stance); pictures are
run evidence only, taken with the ``picture`` fixture.
"""

import importlib
import os
import sys
from collections.abc import Callable
from pathlib import Path

# pytest-playwright's sync API runs an event loop in the test thread, which trips
# Django's async-unsafe guard on the (thread-safe, in-memory) test-DB setup. This is
# the documented escape for the sync-Playwright + sync-Django combination; set before
# any Django DB call (conftest imports before fixtures run).
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")

import pytest
from playwright.sync_api import Page, Playwright

from e2e.dash.browser_launch import BROWSER_EXECUTABLE_ENV, browser_launch_overrides
from e2e.dash.pom import ConsoleGuard, SeededBoard
from e2e.dash.seed import UNBROKEN, seed_board, seed_layout
from tests.data_dir import redirect_data_dir

TESTS_DIR = Path(__file__).resolve().parents[2] / "tests"
sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != TESTS_DIR]
importlib.invalidate_caches()


@pytest.fixture(scope="session", autouse=True)
def _locate_by_data_test(playwright: Playwright) -> None:
    playwright.selectors.set_test_id_attribute("data-test")


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict[str, object]) -> dict[str, object]:
    """Honor ``E2E_CHROMIUM_EXECUTABLE`` so a host without a Playwright build can run the lane.

    Unset (CI, where the job installs Playwright's own chromium) this returns the
    plugin's arguments untouched, so the lane runs byte-identically to before.
    """
    return {**browser_type_launch_args, **browser_launch_overrides(os.environ.get(BROWSER_EXECUTABLE_ENV))}


@pytest.fixture
def seeded_board(request: pytest.FixtureRequest) -> SeededBoard:
    """One ticket in each of the four FSM groups + a transition, a PR and a loop.

    Depends on ``transactional_db`` (not ``db``) so the rows are committed and
    visible to the ``live_server`` thread that serves the browser.
    """
    request.getfixturevalue("transactional_db")
    return seed_board()


@pytest.fixture
def layout_site(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every audited page with the longest labels, in a data directory of its own and the default deployment mode."""
    request.getfixturevalue("transactional_db")
    data_dir = tmp_path / UNBROKEN
    data_dir.mkdir()
    monkeypatch.setenv("T3_DATA_DIR", str(data_dir))
    monkeypatch.delenv("FACTORY_DEPLOYMENT_MODE", raising=False)
    redirect_data_dir(monkeypatch, data_dir)
    seed_layout(data_dir)


@pytest.fixture
def picture(page: Page, tmp_path: Path) -> Callable[[str], Path]:
    """Saves the whole page under a name, where ``t3 <overlay> e2e run`` collects a run's evidence."""
    folder = Path(os.environ.get("T3_E2E_ARTIFACTS_DIR") or tmp_path)

    def take(name: str) -> Path:
        path = folder / f"{name}.png"
        page.screenshot(path=path, full_page=True)
        return path

    return take


@pytest.fixture
def console_guard(page: Page) -> ConsoleGuard:
    """Records console errors, failed requests + 4xx/5xx responses for clean-load asserts."""
    guard = ConsoleGuard()
    page.on("console", guard.on_console)
    page.on("pageerror", guard.on_page_error)
    page.on("requestfailed", guard.on_request_failed)
    page.on("response", guard.on_response)
    return guard
