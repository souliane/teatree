"""``_check_config_rows_shadowing_shipped_defaults`` — the drifted-row advisory.

A stored ``ConfigSetting`` row silently shadows a shipped default forever. ``config_setting
get`` reports ``[source: db, global]`` — accurate, and it does not say that the default moved
underneath. The instance that motivated the finding (a label setting stored at a retired
value while the shipped default had moved on) cost an hour and three wrong conclusions in a row.

Most such rows are deliberate operator intent, so this is an ADVISORY listing and never a
failure: it must not gate the exit code, and it must not crash a doctor run. A drifted row is
currently indistinguishable from an intended one — that is the whole finding.
"""

import io
import subprocess
import sys
from contextlib import redirect_stdout
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase

from teatree.cli.doctor.checks_config_drift import (
    DriftedSetting,
    _check_config_rows_shadowing_shipped_defaults,
    drifted_settings,
)
from teatree.core.models import ConfigSetting, ConfigSettingChange


def test_doctor_module_imports_before_django_setup() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import teatree.cli.doctor.checks_config_drift"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _run() -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        _check_config_rows_shadowing_shipped_defaults()
    return buf.getvalue()


class TheDriftPredicateTestCase(TestCase):
    """The pure half: which stored rows diverge from the shipped floor."""

    def test_a_row_that_differs_from_the_shipped_default_is_listed(self) -> None:
        found = drifted_settings(
            stored=[("dream_umbrella_url", "", "t3-batch")],
            shipped={"dream_umbrella_url": "backend"},
        )
        assert found == (DriftedSetting("dream_umbrella_url", "", "t3-batch", "backend"),)

    def test_a_row_equal_to_the_shipped_default_is_not_listed(self) -> None:
        # The common case by far — a row written before the value became the default, or one
        # the operator set to the same thing. Nothing to report.
        found = drifted_settings(stored=[("mode", "", "auto")], shipped={"mode": "auto"})
        assert found == ()

    def test_a_key_absent_from_the_shipped_file_is_skipped(self) -> None:
        # There is no shipped VALUE to diverge from, so any claim of drift would be invented.
        # Personal/Secret keys are absent by construction, so this is not an edge case.
        found = drifted_settings(stored=[("openai_compatible_model", "", "some-model")], shipped={})
        assert found == ()

    def test_each_scope_is_judged_on_its_own_row(self) -> None:
        # An overlay row and the global row are separate overrides of the same shipped floor.
        found = drifted_settings(
            stored=[("mode", "", "auto"), ("mode", "demo", "interactive")],
            shipped={"mode": "auto"},
        )
        assert found == (DriftedSetting("mode", "demo", "interactive", "auto"),)


class TheAdvisoryNeverFailsTheRunTestCase(TestCase):
    """The doctor half: it reports, and it never gates or crashes."""

    def test_a_drifted_row_is_named_with_both_values(self) -> None:
        ConfigSetting.objects.set_value("dream_umbrella_url", "t3-batch")
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            return_value={"dream_umbrella_url": "backend"},
        ):
            out = _run()
        assert "dream_umbrella_url" in out
        assert "t3-batch" in out
        assert "backend" in out

    def test_latest_audit_writer_is_reported(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", value=20, written_by="old-writer")
        ConfigSettingChange.objects.create(
            key="provision_max_concurrency",
            scope="",
            action="set",
            old_value=4,
            new_value=20,
            written_by="cold-writer",
        )
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            return_value={"provision_max_concurrency": 4},
        ):
            out = _run()
        assert "by cold-writer" in out

    def test_a_plans_only_provider_row_is_listed_against_the_shipped_plans_first_order(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")

        out = _run()

        assert "agent_harness_provider" in out
        assert "subscription_oauth" in out
        assert "subscription_then_api_key" in out

    def test_it_returns_without_raising_so_the_exit_code_is_untouched(self) -> None:
        # The invariant that makes it safe to ship: most drifted rows are deliberate, so a
        # finding here must never turn a green doctor run red.
        ConfigSetting.objects.set_value("dream_umbrella_url", "t3-batch")
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            return_value={"dream_umbrella_url": "backend"},
        ):
            assert _check_config_rows_shadowing_shipped_defaults() is None

    def test_an_undrifted_store_says_nothing(self) -> None:
        with patch("teatree.config.declared_defaults.declared_defaults", return_value={}):
            assert _run() == ""

    def test_a_crashing_read_degrades_to_a_warn_line(self) -> None:
        # Every sibling advisory is crash-proof: a doctor run must complete even when one
        # probe's read blows up, or one broken check hides every other finding.
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            side_effect=RuntimeError("db down"),
        ):
            out = _run()
        assert "WARN" in out

    def test_missing_audit_table_keeps_drift_findings(self) -> None:
        ConfigSetting.objects.set_value("dream_umbrella_url", "t3-batch")

        def unavailable(*args: object, **kwargs: object) -> None:
            message = "no audit table"
            raise OperationalError(message)

        with (
            patch(
                "teatree.config.declared_defaults.declared_defaults",
                return_value={"dream_umbrella_url": "backend"},
            ),
            patch("teatree.core.models.ConfigSettingChange.objects.filter", side_effect=unavailable),
        ):
            out = _run()
        assert "dream_umbrella_url" in out
        assert "no audit table" in out
        assert "was unknown (audit unreadable)" in out
        assert "written before audit" not in out

    def test_a_row_with_no_audit_entry_is_labelled_written_before_audit(self) -> None:
        ConfigSetting.objects.create(key="dream_umbrella_url", value="t3-batch")
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            return_value={"dream_umbrella_url": "backend"},
        ):
            out = _run()
        assert "was unknown (written before audit)" in out
        assert "audit unreadable" not in out

    def test_a_drifted_secret_is_reported_with_its_value_masked(self) -> None:
        # The row still has to surface — a secret that drifted is exactly as misleading as any
        # other — but neither the stored nor the shipped value may reach the output.
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "leaked-term",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        with patch(
            "teatree.config.declared_defaults.declared_defaults",
            return_value={
                "operator_oauth_apps": {
                    "gitlab": {
                        "client_id": "shipped-term",
                        "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                        "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                    }
                }
            },
        ):
            out = _run()
        assert "operator_oauth_apps" in out
        assert "leaked-term" not in out
        assert "shipped-term" not in out

    def test_an_ignored_overlay_row_is_listed(self) -> None:
        ConfigSetting.objects.create(key="gitlab_events_subscription", scope="demo", value="projects/p/subscriptions/s")
        with patch(
            "teatree.config.declared_defaults.declared_defaults", return_value={"gitlab_events_subscription": ""}
        ):
            out = _run()
        assert "gitlab_events_subscription" in out
        assert "ignored by every reader" in out
        assert out.count("gitlab_events_subscription [demo]") == 1

    def test_a_stray_overlay_row_of_a_key_with_no_shipped_default_is_listed_as_ignored(self) -> None:
        ConfigSetting.objects.create(
            key="agent_skill_models", scope="demo", value={"code": [{"floor": "opus"}]}, written_by="skill-route-fixer"
        )
        ConfigSetting.objects.create(
            key="agent_tier_models", scope="demo", value={"frontier": "stray-model"}, written_by="tier-fixer"
        )
        ConfigSettingChange.objects.create(
            key="agent_tier_models",
            scope="demo",
            action="set",
            old_value=None,
            new_value={"frontier": "stray-model"},
            written_by="tier-audit-writer",
        )
        with patch("teatree.config.declared_defaults.declared_defaults", return_value={}):
            out = _run()
        assert "crashed" not in out
        skill_line = next(line for line in out.splitlines() if "agent_skill_models [demo]" in line)
        tier_line = next(line for line in out.splitlines() if "agent_tier_models [demo]" in line)
        assert skill_line.startswith("WARN")
        assert "no shipped default" in skill_line
        assert "set 0h ago by skill-route-fixer" in skill_line
        assert "ignored by every reader" in skill_line
        assert "set 0h ago by tier-audit-writer" in tier_line
        assert "ignored by every reader" in tier_line

    def test_an_ignored_overlay_row_equal_to_its_shipped_default_is_still_listed(self) -> None:
        ConfigSetting.objects.create(key="gitlab_events_subscription", scope="demo", value="")
        with patch(
            "teatree.config.declared_defaults.declared_defaults", return_value={"gitlab_events_subscription": ""}
        ):
            out = _run()
        assert out.count("gitlab_events_subscription [demo]") == 1
        assert "ignored by every reader" in out
