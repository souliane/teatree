"""The model-lane stage: the provider and harness rows and the mounted login counts, read in one process."""

import os
import re
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.boot import boot_converge, boot_model_lane
from teatree.boot.boot_converge import BUSY_PAUSES_SECONDS, EXIT_CODE_BY_BOOT_STAGE, BootStage
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.core.models import ConfigSetting
from teatree.deploy_roles import ROLE_SETTING, Role
from tests._db_failure import database_failure
from tests._factory_store_fakes import fake_venue
from tests._scoped_sleep import sleep_recorded

OVERLAY = "t3-teatree"
GLOBAL_SCOPE = ""
SHIPPED_PROVIDER = "subscription_then_api_key"
LANE_LINE = re.compile(r"^factory-init: model-lane (?P<field>[a-z_]+)=(?P<value>.*)$", re.MULTILINE)


def run_stage() -> dict[str, str]:
    out = StringIO()
    call_command(
        "boot_converge",
        "model-lane",
        "--overlay-name",
        OVERLAY,
        "--slack-token-ref",
        "host-factory/slack",
        stdout=out,
    )
    return {line["field"]: line["value"] for line in LANE_LINE.finditer(out.getvalue())}


def store_row(key: str, value: object, scope: str = GLOBAL_SCOPE) -> None:
    ConfigSetting.objects.update_or_create(scope=scope, key=key, defaults={"value": value})


class TestModelLaneStage(TestCase):
    def test_provider_and_harness_come_from_the_overlay_row_then_the_global_row(self) -> None:
        cases = (
            ("no row", {}, {}, (SHIPPED_PROVIDER, "")),
            ("a harness that refuses the shipped provider", {}, {"harness": "pydantic_ai"}, ("", "pydantic_ai")),
            ("global only", {}, {"provider": "api_key", "harness": "pydantic_ai"}, ("api_key", "pydantic_ai")),
            ("overlay only", {"provider": "subscription_oauth"}, {}, ("subscription_oauth", "")),
            (
                "overlay beats global",
                {"provider": "subscription_oauth", "harness": "claude_sdk"},
                {"provider": "api_key", "harness": "pydantic_ai"},
                ("subscription_oauth", "claude_sdk"),
            ),
        )
        for label, overlay_rows, global_rows, expected in cases:
            with self.subTest(label):
                ConfigSetting.objects.all().delete()
                for field, key in (
                    ("provider", boot_model_lane.PROVIDER_KEY),
                    ("harness", boot_model_lane.HARNESS_KEY),
                ):
                    if field in overlay_rows:
                        store_row(key, overlay_rows[field], OVERLAY)
                    if field in global_rows:
                        store_row(key, global_rows[field])

                lane = run_stage()

                assert (lane["provider"], lane["harness"]) == expected

    def test_printing_the_shipped_default_writes_no_row(self) -> None:
        ConfigSetting.objects.all().delete()

        run_stage()

        assert ConfigSetting.objects.count() == 0

    def test_a_row_of_another_overlay_is_not_this_overlays_lane(self) -> None:
        store_row(boot_model_lane.PROVIDER_KEY, "api_key", "t3-other")

        assert run_stage()["provider"] == SHIPPED_PROVIDER

    def test_a_stored_value_that_is_not_text_reads_as_unset_never_as_the_shipped_default(self) -> None:
        store_row(boot_model_lane.PROVIDER_KEY, 3)

        assert run_stage()["provider"] == ""

    def test_a_multi_line_value_cannot_add_another_field(self) -> None:
        store_row(boot_model_lane.PROVIDER_KEY, "api_key\nfactory-init: model-lane oauth=9")

        lane = run_stage()

        assert lane["provider"] == "api_key factory-init: model-lane oauth=9"
        assert lane["oauth"] == "-"

    def test_credential_counts_are_the_mounted_logins_and_read_only_where_secrets_are_mounted(self) -> None:
        without_mount = run_stage()
        with fake_venue() as venue:
            for secret_id in (
                "factory-user-claude-ada--one",
                "factory-user-claude-bob--two",
                "factory-user-anthropic-ada--one",
            ):
                venue.mount_file(secret_id, "x")
            mounted = run_stage()

        assert (without_mount["oauth"], without_mount["api_key"]) == ("-", "-")
        assert (mounted["oauth"], mounted["api_key"]) == ("2", "1")

    def test_a_role_that_reads_no_model_login_counts_none_and_the_worker_counts_its_own(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-user-claude-ada--one", "x")
            with patch.dict(os.environ, {ROLE_SETTING: Role.INIT}):
                in_init = run_stage()
            with patch.dict(os.environ, {ROLE_SETTING: Role.WORKER}):
                in_worker = run_stage()

        assert (in_init["oauth"], in_init["api_key"]) == ("-", "-")
        assert (in_worker["oauth"], in_worker["api_key"]) == ("1", "0")

    def test_a_read_that_stays_locked_stops_init_at_the_db_stage_and_prints_no_lane(self) -> None:
        def locked(*_args: object, **_kwargs: object) -> None:
            raise database_failure()

        out = StringIO()
        naps: list[float] = []

        with (
            patch.object(ConfigSetting.objects, "get_effective_with_scope", locked),
            sleep_recorded(side_effect=naps.append),
            patch.object(boot_converge, "connections"),
            pytest.raises(SystemExit) as exited,
        ):
            call_command(
                "boot_converge",
                "model-lane",
                "--overlay-name",
                OVERLAY,
                "--slack-token-ref",
                "host-factory/slack",
                stdout=out,
            )

        assert exited.value.code == EXIT_CODE_BY_BOOT_STAGE[BootStage.DB]
        assert naps == list(BUSY_PAUSES_SECONDS)
        assert LANE_LINE.search(out.getvalue()) is None

    def test_the_two_keys_it_reads_are_live_core_settings(self) -> None:
        keys = {boot_model_lane.PROVIDER_KEY, boot_model_lane.HARNESS_KEY}

        assert keys == {"agent_harness_provider", "agent_harness"}, "the check below would pass vacuously"
        assert sorted(key for key in keys if key not in ALL_KNOWN_CONFIG_SETTINGS) == []
