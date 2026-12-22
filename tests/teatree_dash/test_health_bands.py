"""Each health band fails open on its own — one raising reader never 500s the page.

SHOULD-FIX #3: the module docstring promises per-band fail-open, but only
``_spend_summary`` was guarded. A raising verdict/loops/mode reader used to
propagate and blank the whole ``/dash/health/`` page.
"""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from teatree.core.models import AnthropicActivePick, AnthropicTokenUsage, FactoryFigures
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.known_issue import KnownIssue
from teatree.dash import health_bands
from teatree.loops.factory_figures_beat import publish_factory_figures
from tests._factory_store_fakes import fake_venue
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase


class PerBandFailOpenTestCase(TestCase):
    def test_unreadable_issue_registry_never_renders_the_all_clear(self) -> None:
        with patch.object(KnownIssue.objects, "open", side_effect=OSError("unavailable")):
            response = self.client.get(reverse("dash:health"))
        page = response.content.decode()
        assert response.status_code == 200
        assert "Health registry could not be read" in page
        assert "Everything the readers check is passing" not in page
        assert "0 open issues" not in page

    def test_raising_verdict_reader_degrades_only_its_band(self) -> None:
        with patch.object(health_bands, "read_health", side_effect=RuntimeError("verdict boom")):
            view = health_bands.build_health_view()
        # the failed band carries a visible error…
        assert view.verdict.error is not None
        assert view.verdict.status == "error"
        # …and the other three bands are unaffected.
        assert view.loops.error is None
        assert view.capacity.error is None
        assert view.mode.error is None

    def test_raising_mode_reader_degrades_only_its_band(self) -> None:
        with patch.object(health_bands, "resolve_active_mode", side_effect=RuntimeError("mode boom")):
            view = health_bands.build_health_view()
        assert view.mode.error is not None
        assert view.verdict.error is None
        assert view.loops.error is None
        assert view.capacity.error is None

    def test_health_page_survives_a_raising_band(self) -> None:
        # The page still renders 200 with the degraded band's error visible.
        with patch.object(health_bands, "read_health", side_effect=RuntimeError("verdict boom")):
            response = self.client.get(reverse("dash:health"))
        assert response.status_code == 200
        assert "verdict band unavailable" in response.content.decode()


class AccountRoutingIsVisibleTestCase(TestCase):
    """The page showed what each account had LEFT but never which one work is routed to."""

    @staticmethod
    def _seed(pass_path: str, *, u7: float) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", ["anthropic/a/oauth", "anthropic/b/oauth"])
        AnthropicTokenUsage.objects.record(
            pass_path,
            TokenHealthReading(
                organization_id="org-1",
                utilization_5h=0.0,
                utilization_7d=u7,
                status_5h="allowed",
                status_7d="allowed",
                reset_5h=None,
                reset_7d=None,
            ),
        )

    def test_each_account_names_the_scopes_currently_routed_to_it(self) -> None:
        self._seed("anthropic/a/oauth", u7=0.96)
        self._seed("anthropic/b/oauth", u7=0.05)
        AnthropicActivePick.objects.set_pick("oauth", "", "anthropic/a/oauth")
        AnthropicActivePick.objects.set_pick("oauth", "alpha", "anthropic/a/oauth")

        accounts = {account.pass_path: account for account in health_bands.build_health_view().capacity.accounts}

        assert accounts["anthropic/a/oauth"].pinned_scopes == ("oauth:global", "oauth:alpha")
        assert accounts["anthropic/b/oauth"].pinned_scopes == ()

    def test_an_unpinned_account_names_no_scope(self) -> None:
        self._seed("anthropic/a/oauth", u7=0.05)

        (account,) = health_bands.build_health_view().capacity.accounts

        assert account.pinned_scopes == ()

    def test_the_rendered_page_shows_the_routed_scope(self) -> None:
        self._seed("anthropic/a/oauth", u7=0.05)
        AnthropicActivePick.objects.set_pick("oauth", "alpha", "anthropic/a/oauth")

        body = self.client.get(reverse("dash:health")).content.decode()

        assert "Routed for" in body
        assert "oauth:alpha" in body

    @pytest.mark.real_secret_store
    def test_the_admin_projection_uses_the_workers_instance_login_reading(self) -> None:
        self._seed("model/subscription", u7=0.95)
        self._seed("anthropic/ada--org/oauth-token", u7=0.1)
        with fake_venue() as worker, patch.dict("os.environ", {"FACTORY_ROLE": "worker"}):
            worker.mount_file("factory-model-login", "worker-login")
            publish_factory_figures()

        with fake_venue(), patch.dict("os.environ", {"FACTORY_ROLE": "admin"}):
            response = self.client.get(reverse("dash:health"))
            assert response.status_code == 200
            assert b"model/subscription" in response.content
            assert b"anthropic/ada--org/oauth-token" not in response.content
            (login,) = health_bands.build_health_view().capacity.accounts
            assert login.utilization_7d == pytest.approx(0.95)

        FactoryFigures.objects.update(published_at=timezone.now() - timedelta(minutes=1))
        with fake_venue(), patch.dict("os.environ", {"FACTORY_ROLE": "worker"}):
            publish_factory_figures()
        with fake_venue(), patch.dict("os.environ", {"FACTORY_ROLE": "admin"}):
            assert health_bands.build_health_view().capacity.accounts == ()


class FindingsAreOrderedForAttentionTestCase(TestCase):
    """The findings that need a person come first: critical, error, warning, then the newest of each."""

    @staticmethod
    def _issue(name: str, severity: str, *, age_hours: int) -> None:
        seen = timezone.now() - timedelta(hours=age_hours)
        KnownIssue.objects.create(
            fingerprint=name,
            severity=severity,
            summary=name,
            source=KnownIssue.Source.MANUAL,
            first_seen=seen,
            last_seen=seen,
        )

    def test_critical_then_error_then_warning_and_newest_first_within_each(self) -> None:
        severity = KnownIssue.Severity
        self._issue("old-warning", severity.WARNING, age_hours=1)
        self._issue("old-critical", severity.CRITICAL, age_hours=9)
        self._issue("new-critical", severity.CRITICAL, age_hours=2)
        self._issue("only-error", severity.ERROR, age_hours=5)
        self._issue("new-warning", severity.WARNING, age_hours=0)

        view = health_bands.build_health_view()

        assert [issue.summary for issue in view.verdict.open_issues] == [
            "new-critical",
            "old-critical",
            "only-error",
            "new-warning",
            "old-warning",
        ]

    def test_only_critical_and_error_rows_are_marked_for_the_pager(self) -> None:
        self._issue("a-critical", KnownIssue.Severity.CRITICAL, age_hours=1)
        self._issue("an-error", KnownIssue.Severity.ERROR, age_hours=1)
        self._issue("a-warning", KnownIssue.Severity.WARNING, age_hours=1)

        body = self.client.get(reverse("dash:health_bands")).content.decode()

        assert len(re.findall(r'data-variant="issue" data-ui-attention', body)) == 2
        assert "data-ui-walker" in body
