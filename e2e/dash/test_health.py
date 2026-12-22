"""The health page: verdict lead and the three bands, and the Database part in plain sentences."""

import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.layout_audit import LayoutAudit
from teatree.config import control_storage
from tests.backup_artifacts import write_backup_artifact
from tests.data_dir import redirect_data_dir

VIEWPORTS = {"phone": {"width": 375, "height": 812}, "laptop": {"width": 1440, "height": 900}}
_SIZE = r"\d+(\.\d)?\s(KB|MB|GB)"
_BANDS_POLL = re.compile(r"/dash/health/bands/")


def _exactly(sentences: str) -> re.Pattern[str]:
    return re.compile(rf"^\s*{sentences}\s*$")


@pytest.fixture
def database_site(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A data directory of its own and a server whose tables were just cleaned up and whose volume has 2 GiB free."""
    request.getfixturevalue("transactional_db")
    redirect_data_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(control_storage, "_read_volume_free", lambda _cursor: 2 * 1024**3)
    with connection.cursor() as cursor:
        cursor.execute("VACUUM")


@pytest.mark.usefixtures("seeded_board")
def test_verdict_lead_and_the_three_bands_render(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/health/")
    expect(page.get_by_test_id("health-verdict")).to_be_visible()
    expect(page.locator("#findings")).to_contain_text("no worker runs")
    expect(page.locator("#capacity-title")).to_have_text("Capacity")
    expect(page.locator("#health-mode-title")).to_have_text("Mode")


@pytest.mark.usefixtures("database_site")
def test_the_database_part_says_its_state_in_plain_sentences_and_stays_closed_while_nothing_is_wrong(
    live_server: LiveServer, page: Page, picture: Callable[[str], Path]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    page.route(_BANDS_POLL, lambda route: route.abort())
    part = page.get_by_test_id("control-database")

    for width_name, viewport in VIEWPORTS.items():
        page.set_viewport_size(viewport)
        page.goto(f"{live_server.url}/dash/health/")
        expect(part).not_to_have_attribute("open", "")

        part.get_by_test_id("control-database-summary").click()

        expect(part).to_have_attribute("open", "")
        expect(part.get_by_test_id("control-database-backup")).to_have_text(
            _exactly(rf"The last good backup was made 1\shour\sago and takes up {_SIZE}\.")
        )
        expect(part.get_by_test_id("control-database-maintenance")).to_have_text(
            _exactly(
                rf"The database takes {_SIZE}\.\s+Its disk has 2\.0\sGB\sfree\."
                r"\s+PostgreSQL last cleaned up its tables (just now|\d+\s\w+\sago)\."
            )
        )
        expect(part).not_to_contain_text(re.compile(r"unavailable|unrecorded|KiB|bytes"))
        LayoutAudit(page).raise_if_broken(f"the database part at {width_name}")
        picture(f"health-database-{width_name}")


@pytest.mark.usefixtures("database_site")
def test_with_no_backup_the_database_part_opens_and_says_what_to_do(live_server: LiveServer, page: Page) -> None:
    page.route(_BANDS_POLL, lambda route: route.abort())

    page.goto(f"{live_server.url}/dash/health/")

    expect(page.get_by_test_id("control-database")).to_have_attribute("open", "")
    expect(page.get_by_test_id("control-database-backup")).to_have_text(
        "No good backup was found. Check the db_backup loop for errors and run a backup."
    )
