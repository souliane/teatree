"""``ConfigSetting`` store -> TOML export service + its leak/secret guards.

The DB-home store is the single source of truth; ``export_db_to_toml`` serialises
it to TOML for a personal, never-shared backup. Integration-first against the real
DB: global rows render under ``[teatree]``, each overlay scope under
``[overlays.<name>]``, and the export guard withholds secret/tainted rows so a
shared export never leaks a codename.
"""

import tomllib

from django.test import TestCase

from teatree.config import effective_default, get_effective_settings
from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.schema import setting_choices, shipped_defaults
from teatree.config.seed_defaults import shipped_seed_table
from teatree.config.setting_annotation import choice_token
from teatree.core.config_interchange.migration import export_db_to_toml, import_toml_to_db
from teatree.core.config_interchange.secret_guard import ExportPrivacy
from teatree.core.models import ConfigSetting, Loop, Mode, ModeSchedule
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts


def _teatree(document: dict[str, object]) -> dict[str, object]:
    """A dump's ``[teatree]`` table, flattened back to the flat key namespace.

    The dump nests the declaration hierarchy as sub-tables; the persisted contract is the
    flat namespace, so every assertion about WHICH keys the dump carries is made there.
    """
    return flatten_settings_table(document.get("teatree", {}))


_OAUTH_APPS = {
    "gitlab": {
        "client_id": "synthetic-client",
        "client_secret_pass_key": "synthetic/oauth-secret",
        "redirect_uri": "https://factory.example.test/login/oauth/gitlab/callback/",
    }
}


_OAUTH_APPS_TOML = (
    "[teatree.operator_oauth_apps.gitlab]\n"
    'client_id = "synthetic-client"\n'
    'client_secret_pass_key = "synthetic/oauth-secret"\n'
    'redirect_uri = "https://factory.example.test/login/oauth/gitlab/callback/"\n'
)


class TestExportDbToToml(TestCase):
    """``ConfigSetting`` store -> TOML export — the precise inverse of import (PR6).

    Serialises the DB override store back to TOML so the import/export pair is a
    full round-trip interchange: global rows -> ``[teatree]``, each overlay scope
    -> ``[overlays.<name>]``, each stored value rendered as its native TOML scalar.
    """

    def test_global_rows_render_under_teatree_table(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "auto")
        ConfigSetting.objects.set_value("provision_max_concurrency", 3)
        doc = tomllib.loads(export_db_to_toml().toml)
        assert _teatree(doc)["review_skill"] == "auto"
        assert _teatree(doc)["provision_max_concurrency"] == 3

    def test_a_section_the_change_must_write_exports_and_imports_back(self) -> None:
        sections = {"Configuration": "This change needs no configuration.", "Release note": ""}
        ConfigSetting.objects.set_value("mr_description_sections", sections)

        dump = export_db_to_toml().toml
        ConfigSetting.objects.all().delete()
        import_toml_to_db(dump)

        assert _teatree(tomllib.loads(dump))["mr_description_sections"] == sections
        assert get_effective_settings().mr_description_sections == sections

    def test_overlay_rows_render_under_overlays_name_table(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "interactive", scope="myproj")
        doc = tomllib.loads(export_db_to_toml().toml)
        assert doc["overlays"]["myproj"]["review_skill"] == "interactive"
        # An overlay-only store carries no global [teatree] table.
        assert "teatree" not in doc

    def test_native_scalar_types_round_trip(self) -> None:
        # Each JSON-stored value decodes to its native TOML scalar, not a string.
        ConfigSetting.objects.set_value("gate_relaxation_gate_enabled", value=False)
        ConfigSetting.objects.set_value("provision_max_concurrency", 5)
        ConfigSetting.objects.set_value("dream_umbrella_url", "ready")
        ConfigSetting.objects.set_value("review_skill_alternates", ["foo", "bar"])
        teatree = _teatree(tomllib.loads(export_db_to_toml().toml))
        assert teatree["gate_relaxation_gate_enabled"] is False
        assert teatree["provision_max_concurrency"] == 5
        assert isinstance(teatree["provision_max_concurrency"], int)
        assert teatree["dream_umbrella_url"] == "ready"
        assert teatree["review_skill_alternates"] == ["foo", "bar"]

    def test_overlay_filter_dumps_only_that_overlay(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "auto")  # global
        ConfigSetting.objects.set_value("review_skill", "interactive", scope="myproj")
        ConfigSetting.objects.set_value("review_skill", "auto", scope="other")
        doc = tomllib.loads(export_db_to_toml(overlay="myproj").toml)
        assert doc["overlays"]["myproj"]["review_skill"] == "interactive"
        assert "teatree" not in doc
        assert "other" not in doc["overlays"]

    def test_empty_store_exports_empty_document(self) -> None:
        seed_default_loops_and_prompts()
        assert export_db_to_toml().toml.strip() == ""


class TestTheDumpSaysWhatEachKeyAccepts(TestCase):
    """A dumped line answers "what may I put here", not only "what is it now".

    The export is where defaults get reviewed away from the dashboard, so a line reading
    ``agent_harness_provider = "api_key"`` alone leaves the reader unable to tell an open string from one of five
    words. The answer is the schema's own (``setting_choices``, which the dashboard's
    selects are built from) — these pin it reaching the dump intact and still importable.
    """

    def _line(self, key: str) -> str:
        return next(line for line in export_db_to_toml().toml.splitlines() if line.startswith(f"{key} ="))

    def test_a_constrained_keys_line_names_every_value_the_schema_admits(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        offered = self._line("agent_harness_provider").split("one of:", 1)[1]
        for choice in setting_choices("agent_harness_provider"):
            assert choice_token(choice) in offered, f"{choice!r} missing from {offered!r}"

    def test_an_open_typed_keys_line_names_its_type_and_offers_no_list(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 1400)
        line = self._line("provision_max_concurrency")
        assert "# int" in line
        assert "one of:" not in line

    def test_the_annotated_dump_still_imports_back_into_the_store(self) -> None:
        # The annotation lives in a TOML comment, so it must be invisible to the inverse.
        # Both values diverge from their shipped default, so a row is genuinely rewritten
        # (import skips a value equal to the default, which would prove nothing here).
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        ConfigSetting.objects.set_value("provision_max_concurrency", 1400)
        dumped = export_db_to_toml().toml
        ConfigSetting.objects.all().delete()
        result = import_toml_to_db(dumped)
        assert not result.rejected, result.rejected
        assert ConfigSetting.objects.get_effective("agent_harness_provider") == "subscription_oauth"
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 1400


class TestExportSecretGuard(TestCase):
    """The export secret guard withholds private rows from a SHARED config dump.

    Two complementary defenses, BOTH required: the ``SECRET_SETTINGS`` private-key
    denylist AND the credential/personal rules (which catch a
    non-listed key whose VALUE carries a customer term — the case a static keylist
    can never enumerate). ``include_private`` bypasses both for a personal backup.
    All terms here are SYNTHETIC, so this public test leaks nothing.
    """

    def test_private_key_is_withheld_by_default(self) -> None:
        ConfigSetting.objects.set_value("operator_oauth_apps", _OAUTH_APPS)
        ConfigSetting.objects.set_value("review_skill", "auto")
        result = export_db_to_toml()
        doc = tomllib.loads(result.toml)
        assert _teatree(doc)["review_skill"] == "auto"
        assert "operator_oauth_apps" not in _teatree(doc)
        assert [(r.key, r.reason) for r in result.redacted] == [("operator_oauth_apps", "private-key")]

    def test_known_pass_key_rows_are_withheld_from_shared_export_and_kept_in_private_backup(self) -> None:
        ConfigSetting.objects.set_value("gitlab_token_pass_key", "venue/gitlab", scope="acme")

        shared = export_db_to_toml()
        private = export_db_to_toml(privacy=ExportPrivacy.PRIVATE)

        assert "venue/gitlab" not in shared.toml
        assert [(row.scope, row.key, row.reason) for row in shared.redacted] == [
            ("acme", "gitlab_token_pass_key", "credential-coordinate")
        ]
        assert tomllib.loads(private.toml)["overlays"]["acme"]["gitlab_token_pass_key"] == "venue/gitlab"
        assert private.omitted == ()

    def test_clean_rows_are_untouched_by_the_scan(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "auto")
        ConfigSetting.objects.set_value("review_skill_alternates", ["foo"])
        result = export_db_to_toml()
        teatree = _teatree(tomllib.loads(result.toml))
        assert teatree["review_skill"] == "auto"
        assert teatree["review_skill_alternates"] == ["foo"]
        assert result.redacted == ()


class TestImportTomlToDb(TestCase):
    """``import_toml_to_db`` — the precise inverse of ``export_db_to_toml`` (PR: phase 4).

    Loads a ``config_setting export`` dump back into the store: unknown/secret rows
    are rejected wholesale, every value is validated through the
    resolver's own parser, and a value equal to the shipped default writes no row.
    """

    def test_round_trip_writes_values_into_the_store(self) -> None:
        result = import_toml_to_db('[teatree]\nreview_skill = "interactive"\nprovision_max_concurrency = 9\n')
        assert result.rejected == ()
        assert ConfigSetting.objects.get_effective("review_skill") == "interactive"
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 9

    def test_unknown_key_rejects_the_whole_import(self) -> None:
        result = import_toml_to_db('[teatree]\nnot_a_setting = 1\nreview_skill = "auto"\n')
        assert [(r.key, r.reason) for r in result.rejected] == [
            ("not_a_setting", "unknown key; not a declared setting")
        ]
        # Atomic: the clean `review_skill` row is NOT written when a sibling row is rejected.
        assert result.written == ()
        assert ConfigSetting.objects.count() == 0

    def test_secret_key_is_rejected(self) -> None:
        result = import_toml_to_db(_OAUTH_APPS_TOML)
        assert len(result.rejected) == 1
        assert result.rejected[0].key == "operator_oauth_apps"
        assert "private-key" in result.rejected[0].reason
        assert ConfigSetting.objects.count() == 0

    def test_removed_key_is_rejected_with_its_retirement_reason(self) -> None:
        result = import_toml_to_db('[teatree]\nbranch_prefix = "x"\n')
        assert [(row.key, row.reason) for row in result.rejected] == [
            (
                "branch_prefix",
                "unknown key; retired: a branch prefix is the repository row's branch_prefix, else the mode's",
            )
        ]
        assert result.written == ()
        assert ConfigSetting.objects.count() == 0

    def test_unknown_key_without_history_is_still_rejected(self) -> None:
        result = import_toml_to_db('[teatree]\nnot_a_setting = "x"\n')
        assert [(row.key, row.reason) for row in result.rejected] == [
            ("not_a_setting", "unknown key; not a declared setting")
        ]
        assert result.written == ()
        assert ConfigSetting.objects.count() == 0

    def test_a_safety_posture_key_is_rejected_unless_the_caller_allows_it(self) -> None:
        result = import_toml_to_db('[teatree]\nsend_proxy_allowlist = ["synthetic-a"]\n')
        assert [(r.key, r.reason) for r in result.rejected] == [("send_proxy_allowlist", "safety-posture")]
        assert ConfigSetting.objects.count() == 0

    def test_an_allowed_safety_posture_key_writes_and_is_flagged(self) -> None:
        result = import_toml_to_db('[teatree]\nsend_proxy_allowlist = ["synthetic-a"]\n', allow_safety_posture=True)
        assert result.rejected == ()
        assert [(r.key, r.is_safety_posture) for r in result.written] == [("send_proxy_allowlist", True)]
        assert ConfigSetting.objects.get_effective("send_proxy_allowlist") == ["synthetic-a"]

    def test_an_ordinary_key_is_not_flagged_safety_posture(self) -> None:
        result = import_toml_to_db('[teatree]\nreview_skill = "interactive"\n')
        assert [(r.key, r.is_safety_posture) for r in result.written] == [("review_skill", False)]

    def test_a_restored_private_row_is_flagged_and_withholds_its_value(self) -> None:
        text = (
            "[backup]\ninclude_private = true\n[teatree]\n"
            'admin_card_channel = "synthetic-channel-ref"\nprovision_max_concurrency = 4\n'
        )
        result = import_toml_to_db(text, restore_private=True)
        assert [(r.key, r.is_private) for r in result.written] == [
            ("admin_card_channel", True),
            ("provision_max_concurrency", False),
        ]
        rendered = {r.key: r.toml_value for r in result.written}
        assert "synthetic-channel-ref" not in rendered["admin_card_channel"]
        assert rendered["provision_max_concurrency"] == "4"

    def test_private_backup_restores_a_known_overlay_pass_key_row(self) -> None:
        text = '[backup]\ninclude_private = true\n[overlays.acme]\ngitlab_token_pass_key = "venue/gitlab"\n'

        result = import_toml_to_db(text, restore_private=True)

        assert result.rejected == ()
        assert [(row.scope, row.key, row.is_private) for row in result.written] == [
            ("acme", "gitlab_token_pass_key", True)
        ]
        assert ConfigSetting.objects.get_effective("gitlab_token_pass_key", scope="acme") == "venue/gitlab"

    def test_private_backup_rejects_an_invalid_known_pass_key_entry(self) -> None:
        text = '[backup]\ninclude_private = true\n[overlays.acme]\ngitlab_token_pass_key = "not a pass entry"\n'

        result = import_toml_to_db(text, restore_private=True)

        assert len(result.rejected) == 1
        assert result.rejected[0].key == "gitlab_token_pass_key"
        assert result.rejected[0].reason == "invalid (credential-coordinate value; message withheld)"
        assert ConfigSetting.objects.get_effective("gitlab_token_pass_key", scope="acme") is None

    def test_a_safety_posture_value_equal_to_its_default_is_skipped_not_rejected(self) -> None:
        # It writes no row, so there is nothing for the confirm gate to authorize.
        result = import_toml_to_db("[teatree]\nsend_proxy_allowlist = []\n")
        assert result.rejected == ()
        assert [r.key for r in result.skipped_default] == ["send_proxy_allowlist"]

    def test_a_safety_posture_value_the_store_already_holds_is_unchanged_not_rejected(self) -> None:
        # The `unchanged` disposition is evaluated BEFORE the safety-posture refusal, so a box
        # re-importing its own export is not refused over a posture it is already running. The
        # refusal guards a CHANGE of posture, and this row changes nothing there is to authorize.
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["synthetic-a"])
        result = import_toml_to_db('[teatree]\nsend_proxy_allowlist = ["synthetic-a"]\nreview_skill = "interactive"\n')
        assert result.rejected == ()
        assert [r.key for r in result.unchanged] == ["send_proxy_allowlist"]
        assert [r.key for r in result.written] == ["review_skill"]

    def test_a_safety_posture_change_still_refuses_the_whole_file(self) -> None:
        # The anti-vacuous half of the pair above: relaxing the UNCHANGED case must not relax
        # the case the gate exists for. One posture change still costs every clean row.
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["synthetic-a"])
        result = import_toml_to_db('[teatree]\nsend_proxy_allowlist = ["synthetic-b"]\nreview_skill = "interactive"\n')
        assert [(r.key, r.reason) for r in result.rejected] == [("send_proxy_allowlist", "safety-posture")]
        assert result.written == ()
        assert ConfigSetting.objects.get_effective("review_skill") != "interactive"

    def test_old_setting_name_is_rejected_as_unknown(self) -> None:
        result = import_toml_to_db('[teatree]\nspeed = "slow"\n')
        assert [(r.key, r.reason) for r in result.rejected] == [("speed", "unknown key; renamed to wip")]
        assert result.written == ()
        assert ConfigSetting.objects.get_effective("speed") is None

    def test_other_renamed_key_names_its_successor(self) -> None:
        result = import_toml_to_db("[teatree]\nheadless_max_turns = 5\n")
        assert [(r.key, r.reason) for r in result.rejected] == [
            ("headless_max_turns", "unknown key; renamed to agent_max_turns")
        ]

    def test_invalid_value_is_rejected(self) -> None:
        # A quoted "false" for a bool-typed setting fails the strict parser.
        result = import_toml_to_db('[teatree]\ngate_relaxation_gate_enabled = "false"\n')
        assert len(result.rejected) == 1
        assert result.rejected[0].reason.startswith("invalid")
        assert ConfigSetting.objects.count() == 0

    def test_value_equal_to_effective_default_writes_no_row(self) -> None:
        # gate_relaxation_gate_enabled's effective default is True, so a row
        # equal to it is redundant and skipped.
        result = import_toml_to_db("[teatree]\ngate_relaxation_gate_enabled = true\n")
        assert result.rejected == ()
        assert result.written == ()
        assert [(r.scope, r.key) for r in result.skipped_default] == [("", "gate_relaxation_gate_enabled")]
        assert ConfigSetting.objects.count() == 0

    def test_import_of_the_shipped_default_value_writes_no_row(self) -> None:
        # The import-skip authority is the resolver's own default, and the resolver reads
        # defaults.toml — so a value equal to the shipped default is provably redundant:
        # skipping it and writing it resolve to the SAME value. (Before the TOML tier was
        # wired in, a shipped value diverging from the dataclass default had to be written
        # or it silently resolved to the dataclass value instead.)
        toml_default = shipped_defaults().review_auto_daily_cap
        assert effective_default("review_auto_daily_cap") == toml_default
        result = import_toml_to_db(f"[teatree]\nreview_auto_daily_cap = {toml_default}\n")
        assert result.rejected == ()
        assert result.written == ()
        assert [(r.scope, r.key) for r in result.skipped_default] == [("", "review_auto_daily_cap")]
        assert get_effective_settings().review_auto_daily_cap == toml_default

    def test_defaults_toml_imports_to_zero_rows(self) -> None:
        # The zero-row normalization invariant: every key in defaults.toml is by
        # definition equal to the shipped default, so a clean import of the file itself
        # writes NOTHING (preserving zero-seed + `restore = delete row`), and every
        # resolved value still equals what defaults.toml declares.
        result = import_toml_to_db(DEFAULTS_TOML.read_text(encoding="utf-8"))
        assert result.rejected == ()
        assert result.written == ()
        assert len(result.skipped_default) > 0
        assert ConfigSetting.objects.count() == 0
        resolved = get_effective_settings().review_auto_daily_cap
        assert resolved == shipped_defaults().review_auto_daily_cap

    def test_dry_run_classifies_without_writing(self) -> None:
        result = import_toml_to_db('[teatree]\nreview_skill = "interactive"\n', dry_run=True)
        assert result.dry_run is True
        assert [(r.scope, r.key) for r in result.written] == [("", "review_skill")]
        assert ConfigSetting.objects.count() == 0

    def test_overlay_scoped_overridable_key_writes_a_scoped_row(self) -> None:
        # An `[overlays.<name>]` table with an OVERRIDABLE key imports as a scope-tagged row.
        result = import_toml_to_db('[overlays.proj]\nreview_skill = "interactive"\n')
        assert result.rejected == ()
        assert [(r.scope, r.key) for r in result.written] == [("proj", "review_skill")]
        assert ConfigSetting.objects.get_effective("review_skill", scope="proj") == "interactive"

    def test_a_non_dict_overlays_entry_is_skipped_not_fatal(self) -> None:
        # A malformed `overlays.<name>` scalar (not a sub-table) is defensively skipped.
        result = import_toml_to_db('[overlays]\nfoo = "bar"\n')
        assert result.rejected == ()
        assert result.written == ()
        assert ConfigSetting.objects.count() == 0

    def test_overlay_scope_and_registry_definition_keys_split(self) -> None:
        # An `[overlays.<name>]` table splits: a per-overlay SETTING becomes a scope row,
        # a definition key (class/path) folds back into the `overlays` registry row.
        toml = '[overlays.myov]\nreview_skill = "interactive"\nclass = "pkg.settings"\n'
        result = import_toml_to_db(toml)
        assert result.rejected == ()
        assert ConfigSetting.objects.get_effective("review_skill", scope="myov") == "interactive"
        assert ConfigSetting.objects.get_effective("overlays") == {"myov": {"class": "pkg.settings"}}


class TestExportImportRoundTripIsByteStable(TestCase):
    """``export -> import -> export`` is a fixed point at the byte level (phase 4 golden).

    A shared export withholds Secret values but INCLUDES Personal ones; feeding it back
    through import rebuilds the identical store, so the second export is byte-for-byte the
    first. All values are non-default (a default value imports to no row) and span every
    section: global settings, a Personal key, per-overlay scope rows, the overlays
    definition registry, and the e2e-repos registry.
    """

    def _seed_representative_store(self) -> None:
        ConfigSetting.objects.set_value("gate_relaxation_gate_enabled", value=False)
        ConfigSetting.objects.set_value("provision_max_concurrency", 9)
        ConfigSetting.objects.set_value("review_skill_alternates", ["zzz"])
        ConfigSetting.objects.set_value("openai_compatible_model", "a-model")  # Personal — included in a shared export
        ConfigSetting.objects.set_value("review_skill", "interactive", scope="myov")
        ConfigSetting.objects.set_value("provision_max_concurrency", 5, scope="myov")
        ConfigSetting.objects.set_value("overlays", {"myov": {"class": "pkg.settings"}})
        ConfigSetting.objects.set_value("e2e_repos", {"myrepo": {"branch": "dev", "url": "git@x:r.git"}})

    def test_export_import_export_is_byte_identical(self) -> None:
        self._seed_representative_store()
        export1 = export_db_to_toml().toml
        ConfigSetting.objects.all().delete()

        result = import_toml_to_db(export1)
        assert result.rejected == ()

        export2 = export_db_to_toml().toml
        assert export2 == export1

    def test_secret_value_is_withheld_from_export_and_personal_is_kept(self) -> None:
        self._seed_representative_store()
        ConfigSetting.objects.set_value("operator_oauth_apps", _OAUTH_APPS)  # Secret
        dump = export_db_to_toml().toml
        assert "operator_oauth_apps" not in dump  # Secret withheld
        assert 'openai_compatible_model = "a-model"' in dump  # Personal kept
        # And the withheld Secret never round-trips back in.
        assert import_toml_to_db(dump).rejected == ()


def _mask_toml(mode: str, entries: dict[str, bool]) -> str:
    rows = "\n".join(f"{loop} = {str(state).lower()}" for loop, state in sorted(entries.items()))
    return f"[modes.{mode}.entries]\n{rows}\n"


class _SeedRowsTestCase(TestCase):
    """The install seed upgrades migration loops and creates modes/schedules."""

    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()


class TestSeedTableExport(_SeedRowsTestCase):
    """The loop / mode / schedule rows export as DIVERGENCES from the shipped seed.

    A ``ConfigSetting`` row exists only where an operator moved a value off its default, so
    the seed families follow the same rule: a box running the shipped seed exports no seed
    table at all, and a returned object exports exactly the fields it was tuned away from.
    """

    def test_an_untouched_box_exports_no_seed_table(self) -> None:
        doc = tomllib.loads(export_db_to_toml().toml)
        assert not {"loops", "modes", "schedules"} & set(doc)

    def test_a_retuned_loop_exports_only_the_diverging_field(self) -> None:
        Loop.objects.filter(name="inbox").update(delay_seconds=90)
        doc = tomllib.loads(export_db_to_toml().toml)
        assert doc["loops"] == {"inbox": {"delay_seconds": 90}}

    def test_a_manual_override_is_an_incident_state_and_never_exports(self) -> None:
        # `Loop.enabled` is the manual override layer, not the shipped posture: carrying one
        # box's incident hold into another box's config would silently disable a loop there.
        Loop.objects.filter(name="inbox").update(enabled=False)
        doc = tomllib.loads(export_db_to_toml().toml)
        assert "loops" not in doc

    def test_a_retuned_mode_and_schedule_export_their_diverging_fields(self) -> None:
        Mode.objects.filter(name="off").update(description="my own words")
        ModeSchedule.objects.filter(name="standard").update(timezone="UTC")
        doc = tomllib.loads(export_db_to_toml().toml)
        assert doc["modes"] == {"off": {"description": "my own words"}}
        assert doc["schedules"] == {"standard": {"timezone": "UTC"}}

    def test_an_overlay_scoped_export_carries_no_seed_table(self) -> None:
        # The seed objects are global; an `--overlay` dump is scoped to that overlay's rows.
        Loop.objects.filter(name="inbox").update(delay_seconds=90)
        ConfigSetting.objects.set_value("review_skill", "auto", scope="myproj")
        doc = tomllib.loads(export_db_to_toml(overlay="myproj").toml)
        assert "loops" not in doc


class TestSeedTableImport(_SeedRowsTestCase):
    """``[loops]`` / ``[modes]`` / ``[schedules]`` import back onto the rows they name.

    Understood PER TABLE, not ignored: an unknown entry, an unknown field or a wrong-typed
    value refuses the whole import, and a value equal to the shipped seed writes nothing.
    """

    def test_a_diverging_loop_field_writes_onto_the_row(self) -> None:
        result = import_toml_to_db("[loops.inbox]\ndelay_seconds = 90\n")
        assert result.rejected == ()
        assert [(r.scope, r.key, r.value) for r in result.written] == [("loops.inbox", "delay_seconds", 90)]
        assert Loop.objects.get(name="inbox").delay_seconds == 90

    def test_a_mode_and_a_schedule_field_write_onto_their_rows(self) -> None:
        toml = '[modes.off]\ndescription = "my own words"\n\n[schedules.standard]\ntimezone = "UTC"\n'
        assert import_toml_to_db(toml).rejected == ()
        assert Mode.objects.get(name="off").description == "my own words"
        assert ModeSchedule.objects.get(name="standard").timezone == "UTC"

    def test_a_shipped_entry_with_no_row_yet_is_rejected_not_raised(self) -> None:
        # A box that never ran the install seed carries no Mode rows, so the write has
        # nothing to land on. Refuse the whole import and say so, rather than raise
        # DoesNotExist halfway through and leave a partly-written store behind.
        Mode.objects.all().delete()
        result = import_toml_to_db('[modes.off]\ndescription = "my own words"\n')
        assert [(r.scope, r.reason) for r in result.rejected] == [
            ("modes.off", "no modes row yet — run `t3 setup` to seed it")
        ]
        assert result.written == ()

    def test_a_value_equal_to_the_shipped_seed_writes_nothing(self) -> None:
        result = import_toml_to_db("[loops.inbox]\ndelay_seconds = 60\n")
        assert result.written == ()
        assert [(r.scope, r.key) for r in result.skipped_default] == [("loops.inbox", "delay_seconds")]

    def test_an_unknown_entry_rejects_the_whole_import(self) -> None:
        result = import_toml_to_db("[loops.inbox]\ndelay_seconds = 90\n\n[loops.nope]\ndelay_seconds = 1\n")
        assert [(r.scope, r.reason) for r in result.rejected] == [("loops.nope", "unknown loops entry")]
        assert result.written == ()
        assert Loop.objects.get(name="inbox").delay_seconds == 60

    def test_an_unknown_field_is_rejected(self) -> None:
        result = import_toml_to_db("[loops.inbox]\nlast_run_at = 1\n")
        assert [(r.key, r.reason) for r in result.rejected] == [("last_run_at", "unknown field")]

    def test_a_diverging_shipped_only_field_is_rejected(self) -> None:
        # `prompt_body` seeds a separate Prompt row and `slots` are child rows with their
        # own editor — neither has a row to write onto, so moving one means editing the file.
        result = import_toml_to_db('[loops.arch_review]\nprompt_body = "x"\n')
        assert [(r.key, r.reason) for r in result.rejected] == [
            ("prompt_body", "shipped-only field — tune it in config/defaults.toml")
        ]

    def test_a_shipped_only_field_at_its_shipped_value_is_a_no_op(self) -> None:
        body = shipped_seed_table("loops")["arch_review"]["prompt_body"]
        result = import_toml_to_db(f"[loops.arch_review]\nprompt_body = {body!r}\n")
        assert result.rejected == ()
        assert result.written == ()
        assert [(r.scope, r.key) for r in result.skipped_default] == [("loops.arch_review", "prompt_body")]

    def test_a_wrong_typed_value_is_rejected(self) -> None:
        result = import_toml_to_db("[loops.inbox]\ndelay_seconds = true\n")
        assert [(r.key, r.reason) for r in result.rejected] == [("delay_seconds", "invalid: expected int")]

    def test_a_partial_mode_mask_is_rejected_not_written(self) -> None:
        # Unnamed loops would read OFF by accident, not by an operator's choice (B1 totality).
        before = dict(Mode.objects.get(name="present").entries)
        result = import_toml_to_db("[modes.present.entries]\ninbox = false\n")
        assert [(r.scope, r.key) for r in result.rejected] == [("modes.present", "entries")]
        assert "must hold a true/false opinion on every loop" in result.rejected[0].reason
        assert Mode.objects.get(name="present").entries == before

    def test_a_mode_mask_that_only_consumes_disk_is_rejected(self) -> None:
        entries = {**Mode.objects.get(name="off").entries, "db_backup": True}
        result = import_toml_to_db(_mask_toml("off", entries))
        assert [(r.scope, r.key) for r in result.rejected] == [("modes.off", "entries")]
        assert "keeps db_backup admitted while every reclaim loop is quiet" in result.rejected[0].reason
        assert Mode.objects.get(name="off").entries["db_backup"] is False

    def test_a_total_mode_mask_that_can_free_disk_imports(self) -> None:
        entries = {**Mode.objects.get(name="off").entries, "db_backup": True, "resource_pressure": True}
        result = import_toml_to_db(_mask_toml("off", entries))
        assert result.rejected == ()
        assert Mode.objects.get(name="off").entries == entries

    def test_a_non_table_seed_entry_is_skipped_not_fatal(self) -> None:
        result = import_toml_to_db('[loops]\ninbox = "bogus"\n')
        assert result.rejected == ()
        assert result.written == ()

    def test_dry_run_classifies_a_seed_row_without_writing(self) -> None:
        result = import_toml_to_db("[loops.inbox]\ndelay_seconds = 90\n", dry_run=True)
        assert [(r.scope, r.key) for r in result.written] == [("loops.inbox", "delay_seconds")]
        assert Loop.objects.get(name="inbox").delay_seconds == 60

    def test_the_shipped_file_imports_to_zero_writes_per_seed_table(self) -> None:
        # The zero-write invariant now holds per-table rather than by silent exclusion: the
        # importer UNDERSTANDS every seed entry in the file and finds each equal to what is
        # shipped. The control is the reject cases above — an entry the file does not carry
        # is refused, so "no writes" cannot be an artefact of the tables being ignored.
        result = import_toml_to_db(DEFAULTS_TOML.read_text(encoding="utf-8"))
        assert result.rejected == ()
        assert result.written == ()
        seeded = {row.scope.split(".", 1)[0] for row in result.skipped_default if "." in row.scope}
        assert seeded == {"loops", "modes", "schedules"}


class TestSeedTableRoundTripIsByteStable(_SeedRowsTestCase):
    def test_export_import_export_is_byte_identical_for_a_retuned_box(self) -> None:
        Loop.objects.filter(name="inbox").update(delay_seconds=90, colleague_facing=True)
        Mode.objects.filter(name="off").update(description="my own words")
        ModeSchedule.objects.filter(name="standard").update(timezone="UTC")
        export1 = export_db_to_toml().toml

        Loop.objects.filter(name="inbox").update(delay_seconds=60, colleague_facing=False)
        Mode.objects.filter(name="off").update(description="the shipped words")
        ModeSchedule.objects.filter(name="standard").update(timezone="Europe/Berlin")
        assert import_toml_to_db(export1).rejected == ()

        assert export_db_to_toml().toml == export1


class TestExportCarriesTheSettingsHierarchy(TestCase):
    """The TOML dump nests ``[teatree]`` by the same tree the dashboard renders.

    The hierarchy is real sub-tables; the KEY NAMESPACE stays flat, because that namespace
    is the persisted contract every reader, env override and cold sqlite3 read depends on.
    ``flatten_settings_table`` is what closes the two, on every read and on import.
    """

    def _dump(self) -> str:
        ConfigSetting.objects.set_value("send_proxy_allowlist", value=["acme/tool"])
        ConfigSetting.objects.set_value("review_auto_daily_cap", value=7)
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        return export_db_to_toml(privacy=ExportPrivacy.PRIVATE).toml

    def test_each_level_of_the_path_is_a_real_table_above_its_keys(self) -> None:
        dump = self._dump()
        assert '[teatree.Gates.Quality."Critic & send proxy"]' in dump
        assert "[teatree.Gates.Quality.Review]" in dump
        assert dump.index('[teatree.Gates.Quality."Critic & send proxy"]') < dump.index("send_proxy_allowlist")

    def test_a_shared_parent_level_is_a_path_prefix_not_a_repeated_section(self) -> None:
        dump = self._dump()
        assert "\n[teatree.Gates]\n" not in dump, "an intermediate level printed a header of its own"
        quality = [line for line in dump.splitlines() if line.startswith("[teatree.Gates.Quality")]
        assert quality == ["[teatree.Gates.Quality.Review]", '[teatree.Gates.Quality."Critic & send proxy"]']

    def test_keys_are_ordered_by_the_hierarchy_not_alphabetically(self) -> None:
        dump = self._dump()
        # ``worker_quiescing`` sorts LAST of the three alphabetically but its group renders before the
        # gates, so hierarchy order and alphabetical order are distinguishable here.
        assert dump.index("worker_quiescing") < dump.index("review_auto_daily_cap")

    def test_the_grouped_dump_still_re_imports_exactly(self) -> None:
        dump = self._dump()
        ConfigSetting.objects.all().delete()
        result = import_toml_to_db(dump, allow_safety_posture=True)
        assert not result.rejected, result.rejected
        assert ConfigSetting.objects.get_effective("send_proxy_allowlist", scope="") == ["acme/tool"]
        assert ConfigSetting.objects.get_effective("review_auto_daily_cap", scope="") == 7

    def test_the_dump_is_a_deterministic_function_of_the_store(self) -> None:
        assert self._dump() == export_db_to_toml(privacy=ExportPrivacy.PRIVATE).toml


class TestAnInvalidValueRefusal(TestCase):
    def test_an_ordinary_invalid_value_quotes_the_parser_message(self) -> None:
        result = import_toml_to_db('[teatree]\nprovision_max_concurrency = "not-a-number"\n')
        [row] = result.rejected
        assert row.reason.startswith("invalid: "), row.reason

    def test_an_invalid_private_value_withholds_the_parser_message(self) -> None:
        text = "[backup]\ninclude_private = true\n[teatree]\nadmin_card_channel = 12\n"
        result = import_toml_to_db(text, restore_private=True)
        assert [row.reason for row in result.rejected] == ["invalid (personal-identifier value; message withheld)"]
