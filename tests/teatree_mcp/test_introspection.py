"""Config, gate, and command introspection MCP reads."""

from datetime import timedelta
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.config import COLD_HOOK_SETTINGS
from teatree.core.models import ConfigSetting, DeferredQuestion
from teatree.mcp import introspection
from teatree.mcp.introspection import question_list
from tests._owner_channel import OWNER_CARD, OWNER_DECISION


class TestQuestionList(TestCase):
    def test_returns_only_owner_pending_questions_oldest_first(self) -> None:
        older = DeferredQuestion.record("First?", **OWNER_DECISION)
        internal = DeferredQuestion.record("Repair halt?")
        newer = DeferredQuestion.record("Second?", **OWNER_DECISION)
        answered = DeferredQuestion.record("Done?", **OWNER_DECISION)
        answered.answered_at = answered.created_at
        answered.save(update_fields=["answered_at"])
        DeferredQuestion.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=2))

        rows = question_list()

        ids = [row["id"] for row in rows]
        assert ids == [older.pk, newer.pk]
        assert internal.pk not in ids
        assert answered.pk not in ids
        assert next(row for row in rows if row["id"] == older.pk)["question"] == "First?"

    def test_later_owner_cards_are_pageable_with_decision_fields(self) -> None:
        rows = [DeferredQuestion.record(f"Decision {i}?", **OWNER_DECISION) for i in range(52)]

        first = question_list()
        later = question_list(offset=50)

        assert len(first) == 50
        assert [row["id"] for row in later] == [row.pk for row in rows[50:]]
        assert later[0]["decision"] == OWNER_CARD.decision
        assert later[0]["owner_only"] is True


class TestConfigSettingGet(TestCase):
    def test_an_invalid_other_row_does_not_break_single_key_diagnostics(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", scope="", value="garbage")
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1000)
        assert introspection.config_setting_get(key="review_auto_daily_cap")["value"] == 1000

    def test_an_invalid_other_row_does_not_break_an_unset_key_diagnostic(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", scope="", value="garbage")
        assert isinstance(introspection.config_setting_get(key="review_auto_daily_cap")["value"], int)

    def test_alias_scope_reads_the_stored_value(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, scope="teatree")

        row = introspection.config_setting_get(key="provision_max_concurrency", overlay="t3-teatree")

        assert row["value"] == 1000
        assert row["source"] == "db"
        assert row["scope"] == "overlay:teatree"

    def test_overlay_reads_a_global_stored_value(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000)

        row = introspection.config_setting_get(key="provision_max_concurrency", overlay="t3-teatree")

        assert row["value"] == 1000
        assert row["source"] == "db"
        assert row["scope"] == "global"

    def test_db_override_reports_db_source(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", value=1400)

        row = introspection.config_setting_get(key="provision_max_concurrency")

        assert row["known"] is True
        assert row["value"] == 1400
        assert row["source"] == "db"
        assert row["scope"] == "global"

    def test_absent_row_falls_through_to_file_env(self) -> None:
        row = introspection.config_setting_get(key="provision_max_concurrency")

        assert row["known"] is True
        assert row["source"] == "file/env"
        assert isinstance(row["value"], int)

    def test_overlay_scope_row_reports_overlay_scope(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", value=1400, scope="t3-teatree")

        row = introspection.config_setting_get(key="provision_max_concurrency", overlay="t3-teatree")

        assert row["source"] == "db"
        assert row["scope"] == "overlay:t3-teatree"
        assert row["overlay"] == "t3-teatree"

    def test_cold_setting_key_reads_its_db_row(self) -> None:
        # A COLD_SETTINGS key (set by the CLI, read by the cold-reader hooks)
        # must be known on the MCP surface too — it was reported known=False
        # because only two of the four key registries were consulted.
        call_command("config_setting", "set", "admin_card_channel", '"C0ADMIN"')

        row = introspection.config_setting_get(key="admin_card_channel")

        assert row["known"] is True
        assert row["value"] == "C0ADMIN"
        assert row["source"] == "db"

    def test_cold_hook_key_without_row_reports_its_code_default(self) -> None:
        row = introspection.config_setting_get(key="out_of_band_merge_gate_enabled")

        assert row["known"] is True
        assert row["value"] == COLD_HOOK_SETTINGS["out_of_band_merge_gate_enabled"].default
        assert row["source"] == "code default"

    def test_unknown_key_is_flagged_not_raised(self) -> None:
        row = introspection.config_setting_get(key="not_a_real_setting")

        assert row["known"] is False
        assert row["value"] is None

    def test_list_valued_setting_round_trips_as_a_list(self) -> None:
        row = introspection.config_setting_get(key="review_skill_alternates")

        assert isinstance(row["value"], list)


class TestJsonable:
    def test_primitives_and_none_pass_through(self) -> None:
        assert introspection._jsonable(None) is None
        assert introspection._jsonable(value=True) is True
        assert introspection._jsonable(3) == 3
        assert introspection._jsonable("x") == "x"

    def test_nested_containers_are_coerced_recursively(self) -> None:
        coerced = introspection._jsonable({"p": Path("/tmp/x"), "nums": [1, 2]})

        assert coerced == {"p": "/tmp/x", "nums": [1, 2]}

    def test_a_non_json_scalar_is_stringified(self) -> None:
        assert introspection._jsonable(object()).startswith("<object object")


class TestGateStatus(TestCase):
    def test_reports_review_and_raw_merge_gate_shape(self) -> None:
        report = introspection.gate_status()

        assert report["review_gate"] == {"human_approval_to_merge_required": True}
        assert isinstance(report["raw_merge_gate"]["out_of_band_merge_gate_enabled"], bool)


class TestConfigSettingGetForCredentialPassKeys(TestCase):
    def test_a_pass_key_reports_its_resolution_source(self) -> None:
        ConfigSetting.objects.set_value("notion_token_pass_key", "venue/notion", scope="t3-teatree")

        row = introspection.config_setting_get(key="notion_token_pass_key", overlay="t3-teatree")

        assert (row["known"], row["value"], row["source"]) == (True, "venue/notion", "db, overlay scope")

    def test_an_undeclared_credential_is_unknown(self) -> None:
        assert introspection.config_setting_get(key="notoin_token_pass_key")["known"] is False
