"""Durable history for settings writes through the public manager seam."""

from enum import StrEnum
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections
from django.test import TestCase, override_settings

from teatree.config.control_database import URL_SETTING
from teatree.config.write_authority import CONFIG_WRITE_PHASE_ENV
from teatree.core.models import ConfigSetting, ConfigSettingChange
from teatree.core.session_identity import LOOP_RUNNER_SESSION_ID
from tests._database_url import database_url_of
from tests._loop_principal_env import pinned_loop_principal
from tests._refused_write import refused_write


class _Skill(StrEnum):
    ELITE = "elite-review"


def _reviewing_the_live_database(phase: str = "reviewing") -> dict[str, str]:
    """A review phase whose control URL names the very database the test writes to."""
    settings = connections[ConfigSetting.objects.db].settings_dict
    return {
        CONFIG_WRITE_PHASE_ENV: phase,
        URL_SETTING: database_url_of({**settings, "USER": "someone", "PASSWORD": "pw"}),
    }


class TestConfigSettingChange(TestCase):
    def test_review_phase_refuses_a_write_to_the_live_control_database(self) -> None:
        with (
            patch.dict("os.environ", _reviewing_the_live_database()),
            pytest.raises(ValidationError, match="review or critic"),
        ):
            ConfigSetting.objects.set_value("provision_max_concurrency", 1000)
        assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False

    def test_review_phase_can_write_a_throwaway_test_database(self) -> None:
        with patch.dict("os.environ", {"T3_CONFIG_WRITE_PHASE": "reviewing"}):
            ConfigSetting.objects.set_value("provision_max_concurrency", 1000)
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 1000

    def test_review_phase_refuses_direct_orm_setting_writes(self) -> None:
        with (
            override_settings(DATABASE_ROUTERS=["teatree.config.review_write_router.ReviewConfigWriteRouter"]),
            patch.dict("os.environ", _reviewing_the_live_database("critic_reviewing")),
            pytest.raises(ValidationError, match="review or critic"),
        ):
            ConfigSetting.objects.create(key="provision_max_concurrency", value=9)

    def test_review_phase_refuses_bulk_seed_and_clear(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="operator")
        with patch.dict("os.environ", _reviewing_the_live_database()):
            with pytest.raises(ValidationError, match="review or critic"):
                ConfigSetting.objects.set_values([("provision_max_concurrency", 2000, "")])
            with pytest.raises(ValidationError, match="review or critic"):
                ConfigSetting.objects.seed("provision_max_concurrency", 2000, code_default=3000)
            with pytest.raises(ValidationError, match="review or critic"):
                ConfigSetting.objects.clear("provision_max_concurrency")
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 1000
        assert ConfigSettingChange.objects.filter(key="provision_max_concurrency").count() == 1

    def test_unattended_clear_cannot_remove_a_governed_setting(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["acme/repo"], authorized_by="operator")
        with (
            pinned_loop_principal(LOOP_RUNNER_SESSION_ID),
            pytest.raises(ValidationError, match="not an unattended write"),
        ):
            ConfigSetting.objects.clear("send_proxy_allowlist")
        assert ConfigSetting.objects.get_effective("send_proxy_allowlist") == ["acme/repo"]
        assert ConfigSettingChange.objects.filter(key="send_proxy_allowlist").count() == 1

    def test_set_then_clear_keeps_both_old_values_and_writers(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1500, authorized_by="operator")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="review-loop")
        assert ConfigSetting.objects.clear("provision_max_concurrency", authorized_by="operator") is True

        changes = list(ConfigSettingChange.objects.filter(key="provision_max_concurrency").order_by("changed_at", "pk"))
        assert [(row.action, row.old_value, row.new_value, row.written_by) for row in changes] == [
            ("set", None, 1500, "operator"),
            ("set", 1500, 1000, "review-loop"),
            ("clear", 1000, None, "operator"),
        ]
        assert all(row.changed_at is not None for row in changes)

    def test_same_value_write_does_not_add_an_audit_row(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="operator")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="operator")
        assert ConfigSettingChange.objects.filter(key="provision_max_concurrency").count() == 1

    def test_same_str_enum_value_does_not_add_an_audit_row(self) -> None:
        ConfigSetting.objects.set_value("review_skill", _Skill.ELITE, authorized_by="operator")
        ConfigSetting.objects.set_value("review_skill", _Skill.ELITE, authorized_by="operator")
        assert ConfigSettingChange.objects.filter(key="review_skill").count() == 1

    def test_a_write_without_session_identity_names_the_missing_attribution(self) -> None:
        with pinned_loop_principal():
            ConfigSetting.objects.set_value("provision_max_concurrency", 1000)
        assert ConfigSettingChange.objects.get(key="provision_max_concurrency").written_by == "unattributed"

    def test_equal_python_values_with_different_json_types_are_written(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True, authorized_by="operator")
        ConfigSetting.objects.set_value("worker_quiescing", 1, authorized_by="operator")
        assert ConfigSettingChange.objects.filter(key="worker_quiescing").count() == 2
        assert ConfigSetting.objects.get(key="worker_quiescing").value == 1
        ConfigSetting.objects.set_value("review_auto_daily_cap", 2, authorized_by="operator")
        ConfigSetting.objects.set_value("review_auto_daily_cap", 2.0, authorized_by="operator")
        assert ConfigSettingChange.objects.filter(key="review_auto_daily_cap").count() == 2

    def test_nested_json_type_change_is_written_and_audited(self) -> None:
        key = "e2e_repos"
        ConfigSetting.objects.set_value(key, {"sample": [1]}, authorized_by="operator")
        ConfigSetting.objects.set_value(key, {"sample": [True]}, authorized_by="operator")

        assert ConfigSetting.objects.get(key=key).value["sample"][0] is True
        assert ConfigSettingChange.objects.filter(key=key).count() == 2

    def test_same_value_new_writer_and_seed_takeover_are_recorded(self) -> None:
        ConfigSetting.objects.seed("provision_max_concurrency", 1200, code_default=3000, seeded_by="deploy")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1200, authorized_by="operator")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1200, authorized_by="other-operator")
        assert list(
            ConfigSettingChange.objects.filter(key="provision_max_concurrency").values_list(
                "action", "old_value", "new_value", "written_by"
            )
        ) == [
            ("seed", None, 1200, "deploy"),
            ("set", 1200, 1200, "operator"),
            ("set", 1200, 1200, "other-operator"),
        ]

    def test_seed_update_and_removal_are_recorded(self) -> None:
        ConfigSetting.objects.seed("provision_max_concurrency", 1400, code_default=3000, seeded_by="deploy")
        ConfigSetting.objects.seed("provision_max_concurrency", 1500, code_default=3000, seeded_by="deploy")
        ConfigSetting.objects.seed("provision_max_concurrency", 3000, code_default=3000, seeded_by="deploy")
        assert list(
            ConfigSettingChange.objects.filter(key="provision_max_concurrency").values_list(
                "action", "old_value", "new_value", "written_by"
            )
        ) == [
            ("seed", None, 1400, "deploy"),
            ("seed", 1400, 1500, "deploy"),
            ("clear", 1500, None, "deploy"),
        ]

    def test_rejected_bulk_write_rolls_back_settings_and_history(self) -> None:
        with pytest.raises(ValidationError):
            ConfigSetting.objects.set_values(
                [("agent_harness", "claude_sdk", ""), ("agent_harness_provider", "openai_compatible", "")]
            )
        assert ConfigSetting.objects.filter(key__in=["agent_harness", "agent_harness_provider"]).exists() is False
        assert ConfigSettingChange.objects.filter(key__in=["agent_harness", "agent_harness_provider"]).exists() is False

    def test_a_failed_audit_insert_rolls_back_the_setting(self) -> None:
        with refused_write(
            "teatree_config_setting_change",
            "INSERT",
            message="forced audit failure",
            using=ConfigSettingChange.objects.db,
        ):
            with pytest.raises(IntegrityError, match="forced audit failure"):
                ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="operator")
            assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False
            assert ConfigSettingChange.objects.filter(key="provision_max_concurrency").exists() is False

    def test_sensitive_values_are_masked_in_history(self) -> None:
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "private",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
            authorized_by="operator",
        )
        change = ConfigSettingChange.objects.get(key="operator_oauth_apps")
        assert change.old_value is None
        assert "private" not in str(change.new_value)
