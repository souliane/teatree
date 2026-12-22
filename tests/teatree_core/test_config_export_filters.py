# test-path: cross-cutting
"""The two export filters, and the byte-identical ``defaults.toml`` round trip they buy.

``config/defaults.toml`` is the shipped-default FLOOR and the ``ConfigSetting`` store holds
only DELTAS from it, so a dump of the store and the shipped file were never inverses: a
value equal to the shipped default writes no row, which means importing ``defaults.toml``
yields zero rows and exporting them again emits no ``[teatree]`` table at all.

Two independent filters close that. *default keys only* chooses which keys are ELIGIBLE
(the ``Category.DEFAULT`` set the file carries); *include defaults* chooses divergent-only
versus ALL of them. Ticking both is the defaults shape, and the round trip below is the
guarantee it exists for — asserted on the emitted key set with EQUALITY, because a subset
check still lets a key vanish silently, which is exactly what makes "export, then drop the
file over ``config/defaults.toml``" dangerous.
"""

import os
import tomllib
from unittest import mock

from django.test import TestCase

from teatree.config import defaults_snapshot
from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.defaults_snapshot import default_category_keys
from teatree.config.setting_groups import setting_comment
from teatree.config.setting_help import setting_help
from teatree.core.config_interchange import migration as config_migration
from teatree.core.config_interchange.migration import export_db_to_toml, import_toml_to_db
from teatree.core.config_interchange.secret_guard import ExportPrivacy
from teatree.core.models import ConfigSetting
from tests._untouched_box import seed_an_untouched_box

_SHIPPED_TEXT = DEFAULTS_TOML.read_text(encoding="utf-8")


def _teatree(text: str) -> dict[str, object]:
    return flatten_settings_table(tomllib.loads(text).get("teatree", {}))


class TestBothFiltersOffChangesNothing(TestCase):
    """Both unticked reproduces the dump's CONTENT exactly — the filters are additive.

    Content, not bytes: nesting the ``[teatree]`` table is a separate deliverable of the
    same change and it re-shapes every TOML surface, so the pre-change dump's banner
    comments are gone from an unfiltered dump too. What "unticked changes nothing" means
    is what the filters themselves govern — the emitted KEY SET is still the DB deltas
    alone, with no shipped-default filler and every sibling table the dump has always had.
    """

    def setUp(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 3)
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        ConfigSetting.objects.set_value("dream_umbrella_url", "scoped", scope="demo")

    def test_the_filters_default_to_off(self) -> None:
        assert export_db_to_toml().toml == export_db_to_toml(default_keys_only=False, include_defaults=False).toml

    def test_the_unfiltered_dump_is_exactly_the_overridden_rows(self) -> None:
        # The golden: an unfiltered dump carries the DB deltas and nothing else — no
        # shipped-default filler, and every sibling table the dump has always emitted.
        dump = export_db_to_toml().toml
        assert _teatree(dump) == {"provision_max_concurrency": 4, "review_auto_daily_cap": 3}
        assert tomllib.loads(dump)["overlays"] == {"demo": {"dream_umbrella_url": "scoped"}}

    def test_the_unfiltered_dump_renders_the_deltas_in_the_nested_shape(self) -> None:
        # Each `[teatree]` key carries what it ACCEPTS and then what it means, as a trailing
        # comment. Both halves are read from `setting_comment` — the one renderer the file is
        # written by — never re-typed here: spelling the sentence out a second time is what let
        # this assertion keep asserting the help half alone after the type/choices half shipped.
        dump = export_db_to_toml().toml
        assert dump.split("\n[loops.", 1)[0] == (
            "[teatree.Gates.Quality.Review]\n"
            f"review_auto_daily_cap = 3 # {setting_comment('review_auto_daily_cap')}\n"
            "\n"
            "[teatree.Infrastructure.Provisioning]\n"
            f"provision_max_concurrency = 4 # {setting_comment('provision_max_concurrency')}\n"
            "\n"
            "[overlays.demo]\n"
            'dream_umbrella_url = "scoped"\n'
        )

    def test_the_comment_names_what_the_key_accepts_before_what_it_means(self) -> None:
        # The regression guard for the line above: it would still pass if `setting_comment`
        # collapsed back to the bare help sentence on both sides. The comment must lead with
        # the type, and only then the help.
        dump = export_db_to_toml().toml
        line = next(line for line in dump.splitlines() if line.startswith("provision_max_concurrency = "))
        assert line == f"provision_max_concurrency = 4 # int — {setting_help('provision_max_concurrency')}"


class TestFilterOneRestrictsTheEligibleKeys(TestCase):
    """*Export default keys only* drops registries, secrets, identifiers and overlay scopes."""

    def test_a_secret_row_is_out_of_scope_even_with_include_private(self) -> None:
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "synthetic",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        ConfigSetting.objects.set_value("review_auto_daily_cap", 3)
        dump = export_db_to_toml(privacy=ExportPrivacy.PRIVATE, default_keys_only=True).toml
        assert "operator_oauth_apps" not in _teatree(dump)
        assert _teatree(dump)["review_auto_daily_cap"] == 3

    def test_an_overlay_scope_is_dropped(self) -> None:
        ConfigSetting.objects.set_value("dream_umbrella_url", "scoped", scope="demo")
        ConfigSetting.objects.set_value("review_auto_daily_cap", 3)
        assert "overlays" not in tomllib.loads(export_db_to_toml(default_keys_only=True).toml)

    def test_a_registry_key_is_dropped(self) -> None:
        ConfigSetting.objects.set_value("e2e_repos", {"demo": {"url": "https://example.invalid/x"}})
        ConfigSetting.objects.set_value("review_auto_daily_cap", 3)
        assert "e2e_repos" not in tomllib.loads(export_db_to_toml(default_keys_only=True).toml)

    def test_the_filter_alone_still_emits_only_the_divergent_keys(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 3)
        assert set(_teatree(export_db_to_toml(default_keys_only=True).toml)) == {"review_auto_daily_cap"}


class TestFilterTwoEmitsTheUnchangedKeysToo(TestCase):
    """*Include values that are the same as default* fills every key with no DB row."""

    def test_a_key_with_no_row_is_emitted_at_its_shipped_value(self) -> None:
        emitted = _teatree(export_db_to_toml(include_defaults=True).toml)
        assert (
            emitted["provision_max_concurrency"]
            == flatten_settings_table(tomllib.loads(_SHIPPED_TEXT)["teatree"])["provision_max_concurrency"]
        )

    def test_a_db_row_still_wins_over_the_shipped_value(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        assert _teatree(export_db_to_toml(include_defaults=True).toml)["provision_max_concurrency"] == 4

    def test_the_filter_alone_keeps_the_wider_eligible_key_set(self) -> None:
        # Without filter 1 the eligible set is every ``[teatree]``-emittable key, so a
        # Secret key carrying a row still rides along under ``include_private``.
        ConfigSetting.objects.set_value("openai_compatible_base_url", "https://router.example.test")
        export = export_db_to_toml(privacy=ExportPrivacy.PRIVATE, include_defaults=True)
        emitted = set(_teatree(export.toml))
        assert emitted == set(default_category_keys()) | {"openai_compatible_base_url"}

    def test_a_key_no_persisted_tier_reaches_is_left_out_never_invented(self) -> None:
        # A Secret/Personal key with no row and no shipped value has only an in-code
        # dataclass default, which is not in stored form and was never in this table.
        export = export_db_to_toml(privacy=ExportPrivacy.PRIVATE, include_defaults=True)
        emitted = set(_teatree(export.toml))
        assert "openai_compatible_extra_headers" not in emitted

    def test_a_process_env_override_is_never_baked_into_the_file(self) -> None:
        # ``T3_*`` is machine-local state. A file every fresh install reads must not carry
        # it, so the fill walks only the tiers a file can express.
        shipped = flatten_settings_table(tomllib.loads(_SHIPPED_TEXT)["teatree"])
        with mock.patch.dict(os.environ, {"T3_REVIEW_SKILL": "env-skill"}):
            emitted = _teatree(export_db_to_toml(include_defaults=True).toml)
        assert emitted["review_skill"] == shipped["review_skill"] != "env-skill"


class TestBothFiltersAreTheDefaultsShape(TestCase):
    def test_the_emitted_key_set_equals_the_default_category_set(self) -> None:
        # EQUALITY, not a subset: a subset check still passes while a key vanishes, and a
        # vanished key is what makes replacing the shipped file destructive.
        dump = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        assert set(_teatree(dump)) == set(default_category_keys())

    def test_a_live_override_reaches_the_shape(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        dump = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        assert _teatree(dump)["provision_max_concurrency"] == 4


class TestTheByteIdenticalRoundTrip(TestCase):
    """``export(defaults-shape)`` after ``import(defaults.toml)`` reproduces the file exactly."""

    def setUp(self) -> None:
        seed_an_untouched_box()

    def test_importing_the_shipped_file_writes_no_row(self) -> None:
        # The premise the round trip rests on, stated: every shipped value IS the effective
        # default, so importing the file is a no-op on the store.
        result = import_toml_to_db(_SHIPPED_TEXT, allow_safety_posture=True)
        assert result.rejected == ()
        assert result.written == ()
        assert ConfigSetting.objects.count() == 0

    def test_the_round_trip_is_byte_for_byte(self) -> None:
        import_toml_to_db(_SHIPPED_TEXT, allow_safety_posture=True)
        exported = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        assert exported == _SHIPPED_TEXT

    def test_the_round_trip_carries_the_header_and_every_seed_table(self) -> None:
        exported = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        assert set(tomllib.loads(exported)) == {"teatree", "loops", "loop_presets", "modes", "schedules"}
        assert exported.startswith("# teatree shipped defaults")
        assert exported.endswith("\n")

    def test_a_live_override_is_the_only_thing_that_moves(self) -> None:
        # The control for the assertion above: with a row in the store the round trip is
        # NOT byte-identical, and the single differing line is that row's.
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        exported = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        differing = [
            line
            for line, shipped in zip(exported.splitlines(), _SHIPPED_TEXT.splitlines(), strict=True)
            if line != shipped
        ]
        assert differing == [f"provision_max_concurrency = 4 # {setting_comment('provision_max_concurrency')}"]


class TestOneEmitterForBothWriters(TestCase):
    """The shipped file and the defaults-shape export come from ONE writer, not two."""

    def test_the_export_renders_through_the_snapshot_emitter(self) -> None:
        assert config_migration.render_shipped_file is defaults_snapshot.render_toml

    def test_the_two_callers_produce_identical_text_for_the_same_values(self) -> None:
        seed_an_untouched_box()
        shipped = flatten_settings_table(tomllib.loads(_SHIPPED_TEXT)["teatree"])
        exported = export_db_to_toml(default_keys_only=True, include_defaults=True).toml
        assert exported == defaults_snapshot.render_toml(shipped, base_text=_SHIPPED_TEXT)

    def test_private_defaults_shape_is_marked_and_restorable(self) -> None:
        export = export_db_to_toml(
            default_keys_only=True,
            include_defaults=True,
            privacy=ExportPrivacy.PRIVATE,
        )
        assert export.private_backup is True
        assert tomllib.loads(export.toml)["backup"]["include_private"] is True
        restored = import_toml_to_db(export.toml, restore_private=True)
        assert restored.rejected == ()
