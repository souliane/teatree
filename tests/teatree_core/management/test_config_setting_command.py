"""``t3 <overlay> config-setting`` admin path for the DB override tier.

The management command is the sanctioned way to set/clear a ``ConfigSetting``
row (the ORM-touching admin path). Integration-first via ``call_command``
against the real DB; the value is parsed as JSON so a bool kill-switch, a
string, an int, or a list all round-trip into the override store.
"""

import json
import re
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from typing import ClassVar
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase

from teatree.config import effective_default, get_effective_settings
from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.control_database import URL_SETTING
from teatree.config.feature_flags import FEATURE_FLAGS, FeatureFlag, FlagStage
from teatree.config.setting_groups import UNGROUPED_PATH
from teatree.config.setting_taxonomy import taxonomy
from teatree.core.config_interchange.secret_guard import is_private_backup
from teatree.core.models import ConfigSetting
from teatree.core.settings.config_setting_history import latest_change
from tests._control_store import provision_control_store
from tests._untouched_box import seed_an_untouched_box


def _teatree(document: dict[str, object]) -> dict[str, object]:
    """A dump's ``[teatree]`` table, flattened back to the flat key namespace."""
    return flatten_settings_table(document.get("teatree", {}))


@contextmanager
def _fixture_flag() -> Generator[None]:
    flag = FeatureFlag(field="worker_quiescing", stage=FlagStage.DARK, tracking_issue="#4189", summary="fixture")
    with mock.patch.dict(FEATURE_FLAGS, {"worker_quiescing": flag}):
        taxonomy.cache_clear()
        try:
            yield
        finally:
            taxonomy.cache_clear()


class TestConfigSettingSet(TestCase):
    def test_review_command_refuses_live_set_seed_and_clear(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000, authorized_by="operator")
        live_database_url = provision_control_store().url
        with mock.patch.dict("os.environ", {"T3_CONFIG_WRITE_PHASE": "reviewing", URL_SETTING: live_database_url}):
            for args in (
                ("set", "provision_max_concurrency", "2000"),
                ("seed", "provision_max_concurrency", "2000"),
                ("clear", "provision_max_concurrency"),
            ):
                errors = StringIO()
                with pytest.raises(SystemExit) as caught:
                    call_command("config_setting", *args, stderr=errors)
                assert caught.value.code == 2
                if args[0] == "set":
                    assert "refused config write" in errors.getvalue()
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 1000

    def test_set_and_clear_report_previous_audit_value(self) -> None:
        first = StringIO()
        second = StringIO()
        cleared = StringIO()
        call_command("config_setting", "set", "provision_max_concurrency", "1000", stdout=first)
        call_command("config_setting", "set", "provision_max_concurrency", "2000", stdout=second)
        call_command("config_setting", "clear", "provision_max_concurrency", stdout=cleared)
        assert "previous=none" in first.getvalue()
        assert "previous=1000" in second.getvalue()
        assert "cleared=2000" in cleared.getvalue()
        assert "previous=1000" in cleared.getvalue()

    def test_repeated_set_reports_the_unchanged_previous_value(self) -> None:
        call_command("config_setting", "set", "provision_max_concurrency", "1000")
        repeated = StringIO()
        call_command("config_setting", "set", "provision_max_concurrency", "1000", stdout=repeated)
        assert "previous=1000" in repeated.getvalue()

    def test_set_bool_creates_row(self) -> None:
        call_command("config_setting", "set", "worker_quiescing", "true")
        assert ConfigSetting.objects.get_effective("worker_quiescing") is True

    def test_set_is_upsert(self) -> None:
        call_command("config_setting", "set", "worker_quiescing", "true")
        call_command("config_setting", "set", "worker_quiescing", "false")
        assert ConfigSetting.objects.filter(key="worker_quiescing").count() == 1
        assert ConfigSetting.objects.get_effective("worker_quiescing") is False

    def test_set_string_value(self) -> None:
        call_command("config_setting", "set", "dream_umbrella_url", '"ready"')
        assert ConfigSetting.objects.get_effective("dream_umbrella_url") == "ready"

    def test_set_int_value(self) -> None:
        call_command("config_setting", "set", "provision_max_concurrency", "3")
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 3

    def test_set_rejects_non_overridable_key(self) -> None:
        # Out of scope of the DB tier: only OVERLAY_OVERRIDABLE_SETTINGS keys are
        # accepted so the admin cannot stash a row the resolver would ignore.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "not_a_real_setting", "true")
        assert ConfigSetting.objects.filter(key="not_a_real_setting").exists() is False

    def test_set_rejects_deleted_agent_review_request_disabled_key(self) -> None:
        # The parallel side flag ``agent_review_request_disabled``
        # is deleted.
        # Setting the old key must now be refused (it left OVERLAY_OVERRIDABLE_SETTINGS).
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "agent_review_request_disabled", "true")
        assert ConfigSetting.objects.filter(key="agent_review_request_disabled").exists() is False

    def test_set_rejects_invalid_json(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "worker_quiescing", "not-json")
        assert ConfigSetting.objects.filter(key="worker_quiescing").exists() is False

    def test_set_rejects_a_value_invalid_for_the_setting_type_and_leaves_reads_working(self) -> None:
        # Blocker 1: a value that JSON-parses but is invalid for the setting's type must be
        # rejected at WRITE time. Storing it would brick every config read, since the DB tier
        # coerces each stored value via the registry parser.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "provision_max_concurrency", '"bogus"')
        assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False
        assert get_effective_settings().provision_max_concurrency == 0

    def test_set_rejects_inconsistent_harness_provider_pair(self) -> None:
        # An agent_harness_provider valid only under pydantic_ai, written
        # while agent_harness sits at its claude_sdk default, is refused at WRITE
        # time (exit 2) with the store left untouched — one loud error instead of
        # a fleet-wide repair-halt flood on every later dispatch.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "agent_harness_provider", '"openai_compatible"')
        assert ConfigSetting.objects.filter(key="agent_harness_provider").exists() is False

    def test_set_accepts_consistent_harness_provider_pair(self) -> None:
        call_command("config_setting", "set", "agent_harness", '"pydantic_ai"')
        call_command("config_setting", "set", "agent_harness_provider", '"openai_compatible"')
        assert ConfigSetting.objects.get_effective("agent_harness_provider") == "openai_compatible"

    def test_set_rejects_quoted_bool_string(self) -> None:
        # Blocker 2: a JSON string ``"false"`` for a bool-typed setting
        # must be rejected, not truthy-coerced via ``bool("false") == True``.
        # Silently enabling an opt-in safety setting is the failure mode.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "worker_quiescing", '"false"')
        assert ConfigSetting.objects.filter(key="worker_quiescing").exists() is False

    def test_set_accepts_real_json_bool_false(self) -> None:
        # The GREEN side of blocker 2: a real JSON boolean ``false`` resolves
        # to Python ``False`` and the opt-in setting stays disabled.
        call_command("config_setting", "set", "worker_quiescing", "false")
        assert ConfigSetting.objects.get_effective("worker_quiescing") is False

    def test_set_rejects_bool_for_int_setting(self) -> None:
        # Fix round 2, blocker 1.1: JSON ``true`` decodes to Python ``True``,
        # and ``int(True) == 1`` (bool is a subclass of int), so the lenient
        # ``int`` registry parser silently ACCEPTED a bool for an int-typed
        # setting and the raw ``True`` was persisted. The strict int parser must
        # REJECT a bool at WRITE time, leaving the store untouched.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "provision_max_concurrency", "true")
        assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False

    def test_set_rejects_scalar_for_list_setting(self) -> None:
        # The strict list parser must RAISE on a non-list scalar so the bad value is rejected at write time.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "review_skill_alternates", "true")
        assert ConfigSetting.objects.filter(key="review_skill_alternates").exists() is False

    def test_set_header_map_round_trips_into_the_effective_settings(self) -> None:
        headers = '{"X-OrcaRouter-Include-Cost": "true", "X-OrcaRouter-Session-Id": "t3-{session}"}'
        call_command("config_setting", "set", "openai_compatible_extra_headers", headers)
        assert get_effective_settings().openai_compatible_extra_headers == {
            "X-OrcaRouter-Include-Cost": "true",
            "X-OrcaRouter-Session-Id": "t3-{session}",
        }

    def test_set_rejects_a_header_map_that_is_not_all_strings(self) -> None:
        for bad in ('{"X-OrcaRouter-Include-Cost": true}', '["X-OrcaRouter-Include-Cost"]', '"true"'):
            with self.subTest(value=bad), pytest.raises(SystemExit):
                call_command("config_setting", "set", "openai_compatible_extra_headers", bad)
        assert ConfigSetting.objects.filter(key="openai_compatible_extra_headers").exists() is False

    def test_set_int_persists_canonical_value(self) -> None:
        # No-regression GREEN guard + canonical-value invariant: a JSON numeric
        # STRING ``"5"`` parses to the int ``5``, and the CANONICAL parsed value
        # (the int, not the raw ``"5"`` string) is persisted — so the DB row and
        # the read-time coercion agree on the int.
        call_command("config_setting", "set", "provision_max_concurrency", '"5"')
        row = ConfigSetting.objects.get(key="provision_max_concurrency")
        assert row.value == 5
        assert isinstance(row.value, int)
        assert get_effective_settings().provision_max_concurrency == 5

    def test_set_list_persists_canonical_value(self) -> None:
        # No-regression GREEN guard for blocker 1.2: a real JSON list is accepted
        # and stored as the canonical parsed list, readable back unchanged.
        call_command("config_setting", "set", "review_skill_alternates", '["foo"]')
        row = ConfigSetting.objects.get(key="review_skill_alternates")
        assert row.value == ["foo"]
        assert get_effective_settings().review_skill_alternates == ["foo"]


class TestConfigSettingClear(TestCase):
    def test_clear_removes_row(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        call_command("config_setting", "clear", "worker_quiescing")
        assert ConfigSetting.objects.get_effective("worker_quiescing") is None

    def test_clear_absent_key_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "clear", "never_set")


class TestConfigSettingList(TestCase):
    def test_list_shows_rows(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        assert "worker_quiescing" in out.getvalue()

    def test_list_empty_is_clean(self) -> None:
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        assert "no" in out.getvalue().lower()

    def test_list_groups_rows_under_the_same_nested_hierarchy(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", value=["synthetic-a"])
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        rendered = out.getvalue()
        assert "Gates" in rendered
        assert "Quality" in rendered
        assert "Critic & send proxy" in rendered
        assert rendered.index("Critic & send proxy") < rendered.index("send_proxy_allowlist")
        # The level's indent is what makes the hierarchy readable in a flat terminal.
        assert re.search(r"^\s+Gates$", rendered, re.MULTILINE)
        assert re.search(r"^(\s+)Quality$", rendered, re.MULTILINE)
        gates_indent = re.search(r"^(\s+)Gates$", rendered, re.MULTILINE).group(1)
        quality_indent = re.search(r"^(\s+)Quality$", rendered, re.MULTILINE).group(1)
        assert len(quality_indent) > len(gates_indent), "a child level is not indented under its parent"

    def test_list_shows_a_row_no_declaration_owns_rather_than_hiding_it(self) -> None:
        ConfigSetting.objects.create(key="a_key_no_declaration_base_carries", value=True, scope="")
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        rendered = out.getvalue()
        assert "a_key_no_declaration_base_carries" in rendered
        assert UNGROUPED_PATH[0] in rendered


class TestConfigSettingListMarksDeadRows(TestCase):
    """A stored row no live declaration owns says so.

    The Ungrouped banner reads as "uncategorised setting", not "dead key", so a row
    the resolver silently drops rendered here as a live control — a stored
    ``issue_implementer_require_label = True`` was read as a live intake gate while
    ``decide_intake`` admits a trusted author with no label at all.
    """

    def _rendered(self) -> str:
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        return out.getvalue()

    def _row_line(self, key: str) -> str:
        return next(line for line in self._rendered().splitlines() if line.strip().startswith(f"{key} ="))

    def test_a_former_setting_row_is_marked_unknown_with_its_remedy(self) -> None:
        ConfigSetting.objects.create(key="issue_implementer_require_label", value=True, scope="")
        line = self._row_line("issue_implementer_require_label")
        assert "unknown" in line
        assert "config_setting clear" in line

    def test_an_unrecorded_stale_row_is_marked_too(self) -> None:
        ConfigSetting.objects.create(key="a_key_no_declaration_base_carries", value=True, scope="")
        assert "not a declared setting" in self._row_line("a_key_no_declaration_base_carries")

    def test_an_internal_state_row_is_named_state_not_offered_the_clear_remedy(self) -> None:
        # The stamp row is live state the transition chain rewrites every pass; telling
        # the operator to clear it would make the next pass read a switch that never
        # happened. Not-a-known-key is not the same question as not-in-use.
        ConfigSetting.objects.create(key="loop_preset_transition_stamp", value="maintenance", scope="")
        line = self._row_line("loop_preset_transition_stamp")
        assert "internal state" in line
        assert "config_setting clear" not in line

    def test_a_live_row_carries_no_marker(self) -> None:
        # Positive control: the marker must distinguish, not decorate every row.
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        line = self._row_line("worker_quiescing")
        assert "unknown" not in line
        assert "not a declared setting" not in line


class TestConfigSettingGet(TestCase):
    def test_get_reports_stored_db_value(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 7)
        out = StringIO()
        call_command("config_setting", "get", "provision_max_concurrency", stdout=out)
        rendered = out.getvalue()
        assert "7" in rendered
        # The source is named so the operator knows it came from the DB tier, not
        # the file/env fallback.
        assert "db" in rendered.lower()

    def test_get_reports_env_default_source_when_no_db_row(self) -> None:
        # No DB row -> get reports the resolved code-default value and names the
        # env/default source (DB-home: no file fallback), so an absent override
        # is visible.
        assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False
        out = StringIO()
        call_command("config_setting", "get", "provision_max_concurrency", stdout=out)
        rendered = out.getvalue().lower()
        assert "env/default" in rendered

    def test_get_rejects_non_overridable_key(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "get", "not_a_real_setting", stderr=StringIO())


class TestUnknownKeyRefusal(TestCase):
    """Former setting names follow the same refusal as any unknown name."""

    def _refusal(self, subcommand: str, key: str) -> str:
        err = StringIO()
        args = ["config_setting", subcommand, key] + ([] if subcommand == "get" else ["true"])
        with pytest.raises(SystemExit):
            call_command(*args, stderr=err, stdout=StringIO())
        return err.getvalue()

    def test_unknown_names_are_refused_identically(self) -> None:
        for key in ("issue_implementer_require_label", "not_a_real_setting"):
            for subcommand in ("get", "set", "seed"):
                with self.subTest(key=key, subcommand=subcommand):
                    assert self._refusal(subcommand, key) == self._refusal(subcommand, "not_a_real_setting").replace(
                        "not_a_real_setting", key
                    )
                    assert not ConfigSetting.objects.filter(key=key).exists()

    def test_retired_and_renamed_keys_name_their_remedy(self) -> None:
        assert "the repository row's branch_prefix" in self._refusal("set", "branch_prefix")
        assert "renamed to wip" in self._refusal("get", "speed")


class TestConfigSettingColdHookGateKey(TestCase):
    """A cold-hook gate key round-trips through get/list/set/clear.

    ``COLD_HOOK_SETTINGS`` keys (e.g. ``out_of_band_merge_gate_enabled``) that
    ``list`` shows are also settable/gettable/clearable — the unified known-key set.
    """

    def test_get_of_a_gate_key_reports_db_value(self) -> None:
        ConfigSetting.objects.set_value("out_of_band_merge_gate_enabled", value=False)
        out = StringIO()
        call_command("config_setting", "get", "out_of_band_merge_gate_enabled", stdout=out)
        rendered = out.getvalue().lower()
        assert "false" in rendered
        assert "db" in rendered

    def test_get_of_a_gate_key_reports_code_default_when_no_row(self) -> None:
        # No DB row: the resolved value is the in-code ColdHookSetting default
        # (out_of_band_merge_gate_enabled defaults to True), reported as a
        # code/default source — not a refusal.
        assert ConfigSetting.objects.filter(key="out_of_band_merge_gate_enabled").exists() is False
        out = StringIO()
        call_command("config_setting", "get", "out_of_band_merge_gate_enabled", stdout=out)
        rendered = out.getvalue().lower()
        assert "true" in rendered
        assert "default" in rendered

    def test_set_of_a_gate_key_is_accepted_and_round_trips(self) -> None:
        call_command("config_setting", "set", "out_of_band_merge_gate_enabled", "false")
        assert ConfigSetting.objects.get_effective("out_of_band_merge_gate_enabled") is False

    def test_set_of_a_gate_key_rejects_a_quoted_bool_string(self) -> None:
        # The cold-hook parser is strict (mirrors the cold reader): a quoted
        # "false" is not a bool and must be refused at write time.
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "out_of_band_merge_gate_enabled", '"false"')
        assert ConfigSetting.objects.filter(key="out_of_band_merge_gate_enabled").exists() is False

    def test_clear_of_a_gate_key_removes_the_row(self) -> None:
        ConfigSetting.objects.set_value("out_of_band_merge_gate_enabled", value=False)
        call_command("config_setting", "clear", "out_of_band_merge_gate_enabled")
        assert ConfigSetting.objects.get_effective("out_of_band_merge_gate_enabled") is None


class TestConfigSettingGovernanceTrailer(TestCase):
    """Set/get of a governed key names every class it holds; a plain setting names none."""

    def test_set_of_a_flag_key_prints_its_stage_and_tracking_issue(self) -> None:
        out = StringIO()
        with _fixture_flag():
            call_command("config_setting", "set", "worker_quiescing", "false", stdout=out)
        rendered = out.getvalue()
        assert "feature-flag" in rendered
        assert "stage=dark" in rendered
        assert "tracking" in rendered

    def test_set_of_a_durable_setting_has_no_trailer(self) -> None:
        out = StringIO()
        call_command("config_setting", "set", "provision_max_concurrency", "3", stdout=out)
        assert "feature-flag" not in out.getvalue()

    def test_get_of_a_flag_key_prints_the_trailer(self) -> None:
        out = StringIO()
        with _fixture_flag():
            call_command("config_setting", "get", "worker_quiescing", stdout=out)
        assert "feature-flag" in out.getvalue()

    def test_set_of_a_gate_key_announces_the_gate_a_flag_registry_never_named(self) -> None:
        out = StringIO()
        call_command("config_setting", "set", "out_of_band_merge_gate_enabled", "false", stdout=out)
        assert "gate" in out.getvalue()


class TestConfigSettingFlagsAudit(TestCase):
    """``config_setting flags`` is the read-only dead-toggle audit report."""

    def test_flags_lists_every_registered_flag_with_its_stage(self) -> None:
        out = StringIO()
        with _fixture_flag():
            call_command("config_setting", "flags", stdout=out)
        rendered = out.getvalue()
        assert "worker_quiescing" in rendered
        assert "stage=dark" in rendered

    def test_flags_is_read_only_creates_no_rows(self) -> None:
        call_command("config_setting", "flags", stdout=StringIO())
        assert ConfigSetting.objects.count() == 0


class TestConfigSettingGlobalScope(TestCase):
    """Every write addresses the global scope and folds the overlay rows still layered over it."""

    def test_set_writes_the_global_row(self) -> None:
        call_command("config_setting", "set", "worker_quiescing", "true")
        assert ConfigSetting.objects.get_effective("worker_quiescing") is True

    def test_the_overlay_option_is_gone(self) -> None:
        with pytest.raises(CommandError, match="No such option '--overlay'"):
            call_command("config_setting", "set", "worker_quiescing", "true", "--overlay", "ov")
        assert ConfigSetting.objects.count() == 0

    def test_set_folds_a_shadowing_overlay_row_so_the_new_value_is_the_one_in_force(self) -> None:
        ConfigSetting.objects.create(scope="ov", key="provision_max_concurrency", value=40)
        out = StringIO()
        call_command("config_setting", "set", "provision_max_concurrency", "5", stdout=out)
        assert get_effective_settings("ov").provision_max_concurrency == 5
        assert not ConfigSetting.objects.filter(scope="ov", key="provision_max_concurrency").exists()
        assert "folded overlay rows: ov=40" in out.getvalue()
        assert latest_change("provision_max_concurrency", "ov").old_value == 40

    def test_a_set_the_store_refuses_folds_nothing(self) -> None:
        ConfigSetting.objects.create(scope="ov", key="agent_harness_provider", value="anthropic")
        err = StringIO()
        with pytest.raises(SystemExit):
            call_command("config_setting", "set", "agent_harness_provider", '"openai_compatible"', stderr=err)
        assert "refused config write" in err.getvalue()
        assert ConfigSetting.objects.get_effective("agent_harness_provider", scope="ov") == "anthropic"

    def test_set_leaves_an_overlay_row_no_resolver_reads(self) -> None:
        ConfigSetting.objects.create(scope="ov", key="admin_card_channel", value="C-OVERLAY")
        call_command("config_setting", "set", "admin_card_channel", '"C-GLOBAL"')
        assert ConfigSetting.objects.get_effective("admin_card_channel", scope="ov") == "C-OVERLAY"

    def test_clear_removes_the_overlay_row_that_still_shadows_the_default(self) -> None:
        call_command("config_setting", "set", "provision_max_concurrency", "7")
        ConfigSetting.objects.create(scope="ov", key="provision_max_concurrency", value=40)
        call_command("config_setting", "clear", "provision_max_concurrency")
        assert not ConfigSetting.objects.filter(key="provision_max_concurrency").exists()
        assert get_effective_settings("ov").provision_max_concurrency == effective_default("provision_max_concurrency")

    def test_clear_with_only_an_overlay_row_removes_it(self) -> None:
        ConfigSetting.objects.create(scope="ov", key="provision_max_concurrency", value=40)
        out = StringIO()
        call_command("config_setting", "clear", "provision_max_concurrency", stdout=out)
        assert not ConfigSetting.objects.filter(key="provision_max_concurrency").exists()
        assert "folded overlay rows: ov=40" in out.getvalue()

    def test_clear_with_no_row_in_any_scope_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "clear", "provision_max_concurrency")

    def test_get_reports_the_overlay_row_that_is_in_force(self) -> None:
        call_command("config_setting", "set", "provision_max_concurrency", "7")
        ConfigSetting.objects.create(scope="ov", key="provision_max_concurrency", value=40)
        out = StringIO()
        with mock.patch.dict("os.environ", {"T3_OVERLAY_NAME": "ov"}):
            call_command("config_setting", "get", "provision_max_concurrency", stdout=out)
        assert "provision_max_concurrency = 40  [source: db, overlay 'ov']" in out.getvalue()

    def test_get_reports_the_global_db_source(self) -> None:
        call_command("config_setting", "set", "provision_max_concurrency", "7")
        out = StringIO()
        call_command("config_setting", "get", "provision_max_concurrency", stdout=out)
        assert "provision_max_concurrency = 7" in out.getvalue()
        assert "[source: db, global]" in out.getvalue()

    def test_list_names_each_rows_scope(self) -> None:
        call_command("config_setting", "set", "worker_quiescing", "true")
        ConfigSetting.objects.create(scope="ov", key="dream_umbrella_url", value="ready")
        out = StringIO()
        call_command("config_setting", "list", stdout=out)
        rendered = out.getvalue()
        assert "global" in rendered
        assert "ov" in rendered


class TestConfigSettingExport(TestCase):
    """``config_setting export`` — the inverse of import (TOML round-trip, PR6)."""

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_export_to_stdout_dumps_teatree_and_overlay_tables(self) -> None:
        call_command("config_setting", "set", "dream_umbrella_url", '"https://example.test/u/1"')
        call_command("config_setting", "set", "provision_max_concurrency", "3")
        ConfigSetting.objects.create(scope="myproj", key="dream_umbrella_url", value="https://example.test/u/2")
        out = StringIO()
        call_command("config_setting", "export", stdout=out)
        doc = tomllib.loads(out.getvalue())
        assert _teatree(doc)["dream_umbrella_url"] == "https://example.test/u/1"
        assert _teatree(doc)["provision_max_concurrency"] == 3
        assert isinstance(_teatree(doc)["provision_max_concurrency"], int)
        assert doc["overlays"]["myproj"]["dream_umbrella_url"] == "https://example.test/u/2"

    def test_export_output_writes_a_file(self) -> None:
        call_command("config_setting", "set", "worker_quiescing", "true")
        target = self.tmp_path / "dump.toml"
        call_command("config_setting", "export", "--output", str(target))
        doc = tomllib.loads(target.read_text(encoding="utf-8"))
        assert _teatree(doc)["worker_quiescing"] is True


class TestConfigSettingExportFilters(TestCase):
    """The two export filters over the CLI — both off by default, both together = the file shape."""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def _export(self, *flags: str) -> str:
        out = StringIO()
        call_command("config_setting", "export", *flags, stdout=out)
        return out.getvalue()

    def test_no_flag_dumps_only_the_overridden_rows(self) -> None:
        call_command("config_setting", "set", "dream_umbrella_url", '"https://example.test/u/1"')
        assert set(_teatree(tomllib.loads(self._export()))) == {"dream_umbrella_url"}

    def test_default_keys_only_drops_the_overlay_scopes(self) -> None:
        call_command("config_setting", "set", "dream_umbrella_url", '"https://example.test/u/1"')
        ConfigSetting.objects.create(scope="myproj", key="dream_umbrella_url", value="https://example.test/u/2")
        assert "overlays" not in tomllib.loads(self._export("--default-keys-only"))

    def test_include_defaults_emits_the_unoverridden_keys_too(self) -> None:
        emitted = _teatree(tomllib.loads(self._export("--include-defaults")))
        assert "provision_max_concurrency" in emitted

    def test_both_flags_produce_the_shipped_file_shape(self) -> None:
        dump = self._export("--default-keys-only", "--include-defaults")
        assert dump.startswith("# teatree shipped defaults")
        assert set(tomllib.loads(dump)) == {"teatree", "loops", "loop_presets", "modes", "schedules"}


class TestConfigSettingImport(TestCase):
    """``config_setting import`` — the inverse of ``export`` over the CLI (TOML round-trip)."""

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def _write_toml(self, text: str) -> Path:
        path = self.tmp_path / "dump.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_import_from_file_writes_rows(self) -> None:
        # 7 DIVERGES from the shipped 10; a value equal to the shipped default writes no row by design.
        path = self._write_toml("[teatree]\nreview_auto_daily_cap = 7\nprovision_max_concurrency = 9\n")
        call_command("config_setting", "import", "--input", str(path), stdout=StringIO())
        assert ConfigSetting.objects.get_effective("review_auto_daily_cap") == 7
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 9

    def test_import_leaves_an_override_the_file_states_at_the_default(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 9)
        path = self._write_toml("[teatree]\nprovision_max_concurrency = 0\n")
        call_command("config_setting", "import", "--input", str(path), stdout=StringIO())
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 9

    def test_import_dry_run_writes_nothing(self) -> None:
        path = self._write_toml('[teatree]\nopenai_compatible_model = "a-model"\n')
        out = StringIO()
        call_command("config_setting", "import", "--input", str(path), "--dry-run", stdout=out)
        assert ConfigSetting.objects.count() == 0
        assert "would import" in out.getvalue()

    def test_import_rejects_unknown_key_and_writes_nothing(self) -> None:
        path = self._write_toml('[teatree]\nnot_a_setting = 1\nopenai_compatible_model = "a-model"\n')
        err = StringIO()
        with pytest.raises(SystemExit):
            call_command("config_setting", "import", "--input", str(path), stdout=StringIO(), stderr=err)
        assert "rejected not_a_setting" in err.getvalue()
        assert ConfigSetting.objects.count() == 0

    def test_import_rejects_a_former_setting_name(self) -> None:
        path = self._write_toml('[teatree]\nspeed = "slow"\n')
        err = StringIO()
        with pytest.raises(SystemExit):
            call_command("config_setting", "import", "--input", str(path), stdout=StringIO(), stderr=err)
        assert "rejected speed" in err.getvalue()
        assert ConfigSetting.objects.get_effective("wip") is None

    def test_import_rejects_invalid_toml_and_writes_nothing(self) -> None:
        path = self._write_toml("[teatree\nmode = broken")  # malformed TOML
        err = StringIO()
        with pytest.raises(SystemExit):
            call_command("config_setting", "import", "--input", str(path), stdout=StringIO(), stderr=err)
        assert "invalid TOML" in err.getvalue()
        assert ConfigSetting.objects.count() == 0


class TestPrivateBackupRoundTripOverTheCli(TestCase):
    """`export --include-private` then `import --restore-private` — the operator's path.

    The flag exists to make a COMPLETE backup, and the rows it adds are the ones an ordinary
    import refuses. So the export SAYS what it wrote and how to restore it, the refusal names
    the flag rather than dribbling out per-key secret rejections, and the flag restores.
    """

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    #: One synthetic row per withhold class — a one-class fixture passes against a one-class fix.
    PRIVATE_ROWS: ClassVar[dict[str, str | list[str] | dict[str, dict[str, str]]]] = {
        "operator_oauth_apps": {
            "gitlab": {
                "client_id": "synthetic-client",
                "client_secret_pass_key": "synthetic/oauth-secret",
                "redirect_uri": "https://factory.example.test/login/oauth/gitlab/callback/",
            }
        },  # private-key
        "anthropic_oauth_pass_paths": ["synthetic/oauth-entry"],  # credential-coordinate
        "admin_card_channel": "synthetic-user-ref",  # personal-identifier
    }

    def setUp(self) -> None:
        for key, value in self.PRIVATE_ROWS.items():
            ConfigSetting.objects.set_value(key, value)
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)

    @staticmethod
    def _private_value_fragments() -> list[str]:
        """Every private VALUE as it would read on screen — what must never appear in stdout."""
        fragments: list[str] = []
        for value in TestPrivateBackupRoundTripOverTheCli.PRIVATE_ROWS.values():
            if isinstance(value, dict):
                fragments.extend(field for app in value.values() for field in app.values())
            else:
                fragments.extend(value if isinstance(value, list) else [value])
        return fragments

    def _backup(self) -> tuple[Path, str]:
        path = self.tmp_path / "backup.toml"
        err = StringIO()
        call_command(
            "config_setting",
            "export",
            "--include-private",
            "--output",
            str(path),
            stderr=err,
        )
        return path, err.getvalue()

    def _import(self, path: Path, *flags: str) -> tuple[str, str]:
        out, err = StringIO(), StringIO()
        call_command("config_setting", "import", "--input", str(path), *flags, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_the_export_says_what_it_wrote_and_how_to_restore_it(self) -> None:
        _, err = self._backup()
        assert "PERSONAL BACKUP" in err
        assert "--restore-private" in err

    def test_a_plain_export_says_none_of_that(self) -> None:
        # Anti-vacuous control: the notice is tied to the flag, not printed on every export.
        err = StringIO()
        call_command("config_setting", "export", "--output", str(self.tmp_path / "plain.toml"), stderr=err)
        assert "PERSONAL BACKUP" not in err.getvalue()

    def test_an_ordinary_import_refuses_it_and_names_the_flag(self) -> None:
        path, _ = self._backup()
        err = StringIO()
        with pytest.raises(SystemExit):
            call_command("config_setting", "import", "--input", str(path), stdout=StringIO(), stderr=err)
        assert "pass --restore-private" in err.getvalue()

    def test_the_flag_restores_the_private_rows(self) -> None:
        path, _ = self._backup()
        ConfigSetting.objects.all().delete()
        self._import(path, "--restore-private")
        for key, value in self.PRIVATE_ROWS.items():
            assert ConfigSetting.objects.get_effective(key) == value
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 4

    def test_the_restore_never_echoes_a_private_value_to_stdout(self) -> None:
        # A CLI an agent runs writes its stdout into transcripts, so the restore names the
        # KEYS it wrote and withholds their values — the same convention the export follows.
        path, _ = self._backup()
        ConfigSetting.objects.all().delete()
        out, _ = self._import(path, "--restore-private")
        for fragment in self._private_value_fragments():
            assert fragment not in out, f"private value {fragment!r} leaked to stdout"
        for key in self.PRIVATE_ROWS:
            assert f"{key} = <withheld: private>" in out, f"the operator was not told {key} was restored"

    def test_the_dry_run_preview_never_echoes_a_private_value_either(self) -> None:
        path, _ = self._backup()
        ConfigSetting.objects.all().delete()
        out, _ = self._import(path, "--restore-private", "--dry-run")
        for fragment in self._private_value_fragments():
            assert fragment not in out, f"private value {fragment!r} leaked to the preview"
        for key in self.PRIVATE_ROWS:
            assert f"{key} = <withheld: private>" in out, f"the preview did not name {key}"

    def test_a_non_private_row_still_renders_its_value(self) -> None:
        # Anti-vacuous control: blanking EVERY value would pass the leak tests trivially.
        path, _ = self._backup()
        ConfigSetting.objects.all().delete()
        out, _ = self._import(path, "--restore-private")
        assert re.search(r"provision_max_concurrency = 4\b", out), out

    def test_the_flag_is_reported_ignored_on_a_file_that_is_not_a_backup(self) -> None:
        path = self.tmp_path / "shared.toml"
        path.write_text("[teatree]\nprovision_max_concurrency = 4\n", encoding="utf-8")
        _, err = self._import(path, "--restore-private")
        assert "--restore-private ignored" in err


class TestGetNamesWhoDecided(TestCase):
    """A recorded decision nothing shows is a column, not an audit.

    Every write stamps `written_by`, and the operator asking "why is this off" was given
    the value and no answer — so the decision sat in a table with no reader.
    """

    def _get(self, key: str) -> str:
        out = StringIO()
        call_command("config_setting", "get", key, stdout=out)
        return out.getvalue()

    def test_a_stored_row_names_its_decider(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 3, authorized_by="the-owner")

        assert "[decided by the-owner]" in self._get("provision_max_concurrency")

    def test_a_value_that_is_not_stored_names_nobody(self) -> None:
        # A code default was decided by the release, not by a person on this box.
        assert "decided by" not in self._get("provision_max_concurrency")

    def test_an_invalid_other_row_does_not_break_single_key_diagnostics(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", scope="", value="garbage")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1000)
        assert "provision_max_concurrency = 1000" in self._get("provision_max_concurrency")

    def test_an_invalid_other_row_does_not_break_an_unset_key_diagnostic(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", scope="", value="garbage")
        assert "provision_max_concurrency = " in self._get("provision_max_concurrency")


class TestConfigSettingSeed(TestCase):
    """`config_setting seed` — the provenance-aware DEPLOY seed.

    Distinct from `set`: it skips a value equal to the code default, preserves an
    operator override, and stamps provenance the doctor autofix reads.
    """

    def _seed(self, key: str, value: str) -> str:
        out = StringIO()
        call_command("config_setting", "seed", key, value, stdout=out)
        return out.getvalue()

    def test_seed_below_default_creates_row(self) -> None:
        # The shipped 600-second default differs from 65, so it seeds.
        text = self._seed("provision_max_concurrency", "65")
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 65
        assert "created" in text
        row = ConfigSetting.objects.get(key="provision_max_concurrency")
        assert row.seeded_by == "entrypoint"
        assert row.seed_value == 65

    def test_seed_equal_to_code_default_writes_nothing(self) -> None:
        # provision_max_concurrency code default is 0; seeding 0 is a documented no-op.
        text = self._seed("provision_max_concurrency", "0")
        assert ConfigSetting.objects.filter(key="provision_max_concurrency").exists() is False
        assert "skipped-equals-default" in text

    def test_seed_preserves_operator_override(self) -> None:
        # 65 differs from the shipped 600, so the seed WOULD write — the override is what
        # stops it, not the equals-default skip.
        call_command("config_setting", "set", "provision_max_concurrency", "90")
        self._seed("provision_max_concurrency", "65")
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 90

    def test_seed_refuses_unknown_key(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "seed", "not_a_setting", "1")

    def test_seed_refuses_invalid_json(self) -> None:
        with pytest.raises(SystemExit):
            call_command("config_setting", "seed", "provision_max_concurrency", "not-json")


class TestCredentialPassKeySetting(TestCase):
    def test_set_stores_the_entry_a_known_credential_reads_on_this_venue(self) -> None:
        call_command("config_setting", "set", "notion_token_pass_key", '"venue/notion"')

        assert ConfigSetting.objects.get_effective("notion_token_pass_key") == "venue/notion"

    def test_set_refuses_a_credential_no_overlay_reads(self) -> None:
        with pytest.raises(SystemExit) as caught:
            call_command("config_setting", "set", "notoin_token_pass_key", '"venue/notion"')

        assert caught.value.code == 2
        assert not ConfigSetting.objects.filter(key="notoin_token_pass_key").exists()

    def test_set_refuses_a_value_that_is_not_an_entry_name(self) -> None:
        for entry in ('""', '"two words"', "3"):
            with self.subTest(entry=entry), pytest.raises(SystemExit):
                call_command("config_setting", "set", "notion_token_pass_key", entry)

        assert not ConfigSetting.objects.filter(key="notion_token_pass_key").exists()

    def test_get_names_the_declared_default_when_no_row_exists(self) -> None:
        out = StringIO()

        call_command("config_setting", "get", "gitlab_token_pass_key", stdout=out)

        assert "gitlab_token_pass_key = 'gitlab/pat'  [source: overlay declared default]" in out.getvalue()

    def test_get_names_the_db_scope_a_row_resolved_from(self) -> None:
        ConfigSetting.objects.set_value("gitlab_token_pass_key", "venue/pat")
        out = StringIO()

        call_command("config_setting", "get", "gitlab_token_pass_key", stdout=out)

        assert "gitlab_token_pass_key = 'venue/pat'  [source: db, global scope]" in out.getvalue()


class _CliCase(TestCase):
    """Drives ``config_setting`` the way an operator does, each stream captured on its own."""

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def _run(self, *args: str, command: str = "config_setting") -> tuple[int, str, str]:
        out, err = StringIO(), StringIO()
        try:
            call_command(command, *args, stdout=out, stderr=err)
        except SystemExit as exc:
            return int(exc.code or 0), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def _set(self, key: str, value: object, *flags: str) -> None:
        assert self._run("set", key, json.dumps(value), *flags)[0] == 0

    def _file(self, name: str, text: str) -> Path:
        path = self.tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path


class TestEveryUnknownKeySaysWhy(_CliCase):
    ANSWERS: ClassVar[dict[str, tuple[str, ...]]] = {
        "speed": ("renamed to wip",),
        "branch_prefix": ("retired:", "the repository row's branch_prefix"),
        "peer_instances": ("retired:", "one factory box"),
        "contribute": ("retired:", "contribute mode"),
        "contribute_plugin_dir": ("retired:", "contribute mode"),
        "agent_route_paid_fallback": ("retired:", "agent_route_order"),
        "banned" + "_term_registry": ("retired:", "no word list", "credential scanning needs none"),
        "not_a_setting_probe": ("not a declared setting",),
    }

    def test_set_and_import_name_the_reason(self) -> None:
        for key, fragments in self.ANSWERS.items():
            path = self._file("f.toml", f'[teatree]\n{key} = "x"\n')
            for args in (("set", key, '"x"'), ("import", "--input", str(path))):
                with self.subTest(key=key, surface=args[0]):
                    code, _, err = self._run(*args)
                    assert code == 2
                    assert all(fragment in err for fragment in fragments), err
                    assert "git " not in err
                    assert not ConfigSetting.objects.filter(key=key).exists()


class TestASharedExportStaysUnmarked(_CliCase):
    def test_the_defaults_shape_is_the_shipped_file_byte_for_byte(self) -> None:
        seed_an_untouched_box()
        code, out, _ = self._run("export", "--default-keys-only", "--include-defaults")
        assert code == 0
        assert out == DEFAULTS_TOML.read_text(encoding="utf-8")

    def test_a_shared_full_export_carries_no_marker(self) -> None:
        self._set("provision_max_concurrency", 4)
        code, out, err = self._run("export")
        assert code == 0
        assert not is_private_backup(tomllib.loads(out))
        assert "PERSONAL BACKUP" not in err


class TestABackupFromABoxWithACustomPresetRestores(_CliCase):
    def test_the_unshipped_preset_is_omitted_by_name_and_the_rest_restores(self) -> None:
        call_command("seed_loops", stdout=StringIO())
        self._run("create", "probe-preset", command="loop_preset")
        self._set("provision_max_concurrency", 4)
        backup = self.tmp_path / "f.toml"
        code, _, err = self._run("export", "--include-private", "--output", str(backup))
        assert code == 0
        assert any("modes.probe-preset" in line and "not shipped" in line for line in err.splitlines())
        self._run("clear", "provision_max_concurrency")
        code, _, err = self._run("import", "--input", str(backup), "--restore-private")
        assert code == 0, err
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 4
