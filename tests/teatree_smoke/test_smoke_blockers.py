"""A failed smoke check is matched to the cause and the fix its error text names; an error nobody knows matches nothing."""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.smoke.smoke_blockers import KNOWN_BLOCKERS, fix_line, make_the_clone, match

_SEEDED = [
    ("missing local clone for example-group/tooling/example-factory", "missing-clone"),
    ("fleet claim ref infra unreachable: git push refs/teatree/claims/abc was rejected", "claim-push-refused"),
    ("no entry host-factory-gitlab-owner-pool in Secret Manager", "admin-pool-missing"),
    ("gitlab_events_subscription is not set, so no event arrives", "event-route-missing"),
    ("secret 'sentry/token' not found in the secret store", "secret-not-cached"),
    ("the secret-cache row is stale for notion/integration-token", "secret-not-cached"),
    ("403 Forbidden: project example-group/charts", "bot-no-access"),
    ("NoAvailableHarnessError: No available harness among the candidates", "no-model-route"),
    ("no Slack user token is configured on this host", "slack-user-token-absent"),
    ("conversations.history failed for D0123456789: missing_scope (needed scope: im:history)", "slack-scope-missing"),
    ("conversations.history failed for D0123456789: channel_not_found", "slack-channel-unreadable"),
    ("the message was not found in the channel", "slack-message-not-found"),
    ("pytest: error: unrecognized arguments: --browser chromium", "browser-plugin-missing"),
    ("ModuleNotFoundError: No module named 'playwright'", "browser-plugin-missing"),
    ("BrowserType.launch: Executable doesn't exist at /ms-playwright/chromium", "no-headless-browser"),
    ("the dashboard did not start: port 8000 refused the connection", "dashboard-not-started"),
    ("FAILED e2e/dash/test_health.py::test_verdict_lead_and_the_three_bands_render", "dashboard-scenario-failed"),
]


@pytest.mark.parametrize(("error", "key"), _SEEDED)
def test_each_seeded_error_text_matches_its_own_row(error: str, key: str) -> None:
    blocker = match(error)

    assert blocker is not None
    assert blocker.key == key


def test_an_error_nobody_knows_matches_no_row() -> None:
    assert match("the dishwasher is on fire") is None


def test_every_row_has_a_one_line_cause_and_fix_a_reader_can_act_on() -> None:
    assert all(blocker.cause.strip() and blocker.fix.strip() for blocker in KNOWN_BLOCKERS)
    assert len({blocker.key for blocker in KNOWN_BLOCKERS}) == len(KNOWN_BLOCKERS)


def test_only_the_missing_clone_is_applied() -> None:
    assert [blocker.key for blocker in KNOWN_BLOCKERS if blocker.apply is not None] == ["missing-clone"]


class TestSmokeBlockers:
    @pytest.mark.django_db
    def test_the_clone_fix_makes_the_clone_the_error_names_and_says_whether_it_exists(self) -> None:
        error = "missing local clone for example-group/tooling/example-factory"

        with patch("teatree.smoke.smoke_blockers.ensure_clone", return_value=Path("/clones/example-factory")) as ensure:
            assert make_the_clone(error) is True
        assert ensure.call_args.args[1] == "example-factory"

        with patch("teatree.smoke.smoke_blockers.ensure_clone", return_value=None):
            assert make_the_clone(error) is False


def test_the_clone_fix_does_nothing_for_an_error_that_names_no_repository() -> None:
    with patch("teatree.smoke.smoke_blockers.ensure_clone") as ensure:
        assert make_the_clone("the dishwasher is on fire") is False
    ensure.assert_not_called()


def test_the_fix_line_is_the_rows_fix_or_says_nothing_is_known() -> None:
    assert fix_line(_SEEDED[0][0]) == "Make the clone on this box."
    assert fix_line("the dishwasher is on fire").startswith("No known fix")


def test_the_dashboard_causes_carry_the_fix_the_check_names_and_are_never_applied() -> None:
    fixes = {blocker.key: blocker.fix for blocker in KNOWN_BLOCKERS}

    assert fixes["no-headless-browser"] == "Rebuild the slot image so its browser probe passes."
    assert fixes["dashboard-not-started"] == (
        "Read the server's first error line and repair the sample-data seed or the settings."
    )
    assert fixes["dashboard-scenario-failed"] == "Repair the dashboard page, not the scenario."
    assert fixes["browser-plugin-missing"].startswith("Add the test dependencies to the slot image")
    dashboard = [blocker for blocker in KNOWN_BLOCKERS if blocker.key.startswith(("dashboard", "no-h", "browser"))]
    assert len(dashboard) == 4
    assert all(blocker.apply is None for blocker in dashboard)
