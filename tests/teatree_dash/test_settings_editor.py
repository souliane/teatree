"""The model-driven settings-editor surface — sections, masking and provenance.

The page renders ONE section at a time, so the never-drop guarantee moved from "every key
is on the page" to "every key is in exactly one section, and every section has a pane".
That is asserted here over the whole section list, which is the same partition the old
single-page assertion made — just held across requests instead of within one.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.config.declared_defaults import declared_defaults
from teatree.config.provenance import ValueSource
from teatree.config.schema import TeatreeSettingsSchema
from teatree.config.setting_groups import UNGROUPED_PATH, setting_group_path
from teatree.config.setting_help import setting_help
from teatree.core.config_display import MASKED, NO_SHIPPED_DEFAULT, render_value
from teatree.core.models import ConfigSetting
from teatree.dash.settings_editor import (
    DriftVerdict,
    build_setting_row,
    build_settings_editor,
    build_settings_group,
    build_settings_sections,
)


def _section_of(key: str) -> str:
    """The slug of the section *key* belongs to — the one request that renders its row."""
    path = setting_group_path(key)
    return next(section.slug for section in build_settings_sections() if section.path == path)


def _row(key: str):
    return next(s for s in build_settings_group(_section_of(key)).settings if s.name == key)


def _cell(key: str):
    return _row(key).cell


class TestSectionsPartitionTheSchema:
    """The guard against the 130-of-184 drop returning, now held across sections."""

    def test_every_schema_key_lands_in_exactly_one_section(self) -> None:
        rendered = [key for section in build_settings_sections() for key in _keys(section.slug)]
        assert sorted(rendered) == sorted(TeatreeSettingsSchema.model_fields)
        assert len(rendered) == len(set(rendered)), "a key landed in two sections"

    def test_no_section_is_empty(self) -> None:
        assert all(section.key_count for section in build_settings_sections())

    def test_the_nav_count_is_the_pane_it_opens(self) -> None:
        for section in build_settings_sections():
            assert section.key_count == len(build_settings_group(section.slug).settings), section.slug

    def test_each_top_level_area_lists_contiguously(self) -> None:
        # The nav is a flat list of leaves, so the hierarchy is only legible if a parent's
        # sections sit together — a scattered subtree reads as unrelated sections.
        areas = [section.path[0] for section in build_settings_sections()]
        assert _run_starts(areas) == list(dict.fromkeys(areas))

    def test_the_ungrouped_bucket_is_listed_last_when_it_has_members(self) -> None:
        declared = setting_group_path
        with patch(
            "teatree.config.setting_groups.setting_group_path",
            side_effect=lambda key: UNGROUPED_PATH if key == "provision_max_concurrency" else declared(key),
        ):
            assert build_settings_sections()[-1].path == UNGROUPED_PATH

    def test_a_key_no_group_declares_gets_a_section_of_its_own(self) -> None:
        declared = setting_group_path
        with patch(
            "teatree.config.setting_groups.setting_group_path",
            side_effect=lambda key: UNGROUPED_PATH if key == "provision_max_concurrency" else declared(key),
        ):
            leftovers = next(s for s in build_settings_sections() if s.path == UNGROUPED_PATH)
            assert [row.name for row in build_settings_group(leftovers.slug).settings] == ["provision_max_concurrency"]

    def test_a_slug_naming_no_section_falls_back_rather_than_erroring(self) -> None:
        view = build_settings_group("no-such-section")
        assert view.section is not None
        assert view.settings
        assert view.error == ""


def _keys(slug: str) -> list[str]:
    return [row.name for row in build_settings_group(slug).settings]


def _run_starts(labels: list[str]) -> list[str]:
    """Each position where *labels* changes value — equal to the distinct labels iff contiguous."""
    return [label for index, label in enumerate(labels) if index == 0 or labels[index - 1] != label]


class TestMaskingAndOverrideState(TestCase):
    def test_a_stored_secret_value_is_masked_not_shown(self) -> None:
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "supersecretcodename",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        row = _row("operator_oauth_apps")
        assert row.is_secret is True
        assert _cell("operator_oauth_apps").value == MASKED
        assert "supersecretcodename" not in str(row)

    def test_a_secret_cell_masks_its_wire_value_too_not_only_its_display_text(self) -> None:
        # A cell carries the stored value TWICE — once as display text, once as the JSON a
        # control holds and posts. Masking only the first leaves the real secret in the view
        # context, one template read away from the page.
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "supersecretcodename",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        assert _row("operator_oauth_apps").cell.selected == MASKED
        assert "supersecretcodename" not in str(_row("operator_oauth_apps"))

    def test_a_secret_default_is_also_masked(self) -> None:
        # No override — the secret still renders MASKED, never its (empty) default.
        assert _cell("operator_oauth_apps").value == MASKED

    def test_a_personal_identifier_not_on_the_denylist_is_masked(self) -> None:
        # admin_card_channel is a personal identifier (NOT in SECRET_SETTINGS) — the exact
        # drift class the shared is_secret taxonomy closed (cluster 9).
        ConfigSetting.objects.set_value("admin_card_channel", "U-OWNER-SECRET")
        row = _row("admin_card_channel")
        assert row.is_secret is True
        assert _cell("admin_card_channel").value == MASKED
        assert "U-OWNER-SECRET" not in str(row)

    def test_a_non_secret_override_shows_its_value(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 7)
        assert _cell("provision_max_concurrency").value == "7"
        assert _cell("provision_max_concurrency").verdict is DriftVerdict.DRIFTED

    def test_an_unset_key_reads_as_its_default(self) -> None:
        assert _cell("provision_max_concurrency").verdict is DriftVerdict.AT_DEFAULT

    def test_safety_posture_keys_are_flagged(self) -> None:
        assert _row("renovate_author_logins").is_safety_posture is True
        assert _row("provision_max_concurrency").is_safety_posture is False


class TestValueProvenance(TestCase):
    """Each row names the TIER its effective value came from, not the setting's kind.

    The retired ``category`` column showed ``default`` for hundreds of consecutive rows —
    the setting's KIND — while sitting beside a shipped-default column, so it read as
    "this value came from the default" even on a row that said it differs from one.
    """

    def test_an_unset_key_comes_from_the_shipped_file(self) -> None:
        assert _cell("provision_max_concurrency").source == ValueSource.CODE_DEFAULT.value

    def test_a_global_row_says_so(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 3)
        assert _cell("provision_max_concurrency").source == ValueSource.DB_GLOBAL.value

    def test_an_env_override_is_named_rather_than_hidden(self) -> None:
        with patch.dict("os.environ", {"T3_REVIEW_SKILL": "demo-review"}):
            cell = _cell("review_skill")
        assert cell.source == ValueSource.ENV.value
        assert cell.value == "demo-review"

    def test_the_value_and_its_source_never_disagree(self) -> None:
        # One resolution, so a row cannot show a DB value while naming the shipped file.
        ConfigSetting.objects.set_value("provision_max_concurrency", 7)
        cell = _cell("provision_max_concurrency")
        assert (cell.value, cell.source, cell.drifts) == ("7", ValueSource.DB_GLOBAL.value, True)


class TestARefusedEnvValueIsReported(TestCase):
    """The page exists to surface exactly this misconfiguration, and used to die on it.

    A `T3_*` value the setting's parser refuses made `env_setting_overrides` raise, which
    the pane caught as an unnamed read failure — so the whole section rendered zero rows
    and named neither the var nor the value.
    """

    def test_the_pane_still_renders_its_rows(self) -> None:
        with patch.dict("os.environ", {"T3_WORKER_QUIESCING": "maybe"}):
            view = build_settings_group(_section_of("worker_quiescing"))
        assert view.error == ""
        assert view.settings

    def test_the_row_shows_the_refused_value_and_says_the_parser_refused_it(self) -> None:
        with patch.dict("os.environ", {"T3_WORKER_QUIESCING": "maybe"}):
            cell = _cell("worker_quiescing")
        assert cell.value == "maybe"
        assert cell.source == ValueSource.INVALID_ENV.value

    def test_the_cell_stays_unwritable_because_the_var_still_pins(self) -> None:
        with patch.dict("os.environ", {"T3_WORKER_QUIESCING": "maybe"}):
            cell = _cell("worker_quiescing")
        assert "T3_WORKER_QUIESCING" in cell.unwritable_reason


class TestBuildSettingRow(TestCase):
    """The single-row rebuild the htmx swap answers with — same policy as the whole pane."""

    def test_it_matches_the_row_the_pane_builds(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 3)
        assert build_setting_row("provision_max_concurrency") == _row("provision_max_concurrency")

    def test_a_secret_row_is_masked(self) -> None:
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "supersecretcodename",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        row = build_setting_row("operator_oauth_apps")
        assert row.is_secret is True
        assert row.cell.value == MASKED


class TestReadFailureDegrades(TestCase):
    def test_a_pane_read_failure_degrades_to_a_visible_error(self) -> None:
        with patch("teatree.dash.settings_editor.resolve_settings", side_effect=RuntimeError("db down")):
            view = build_settings_group(_section_of("provision_max_concurrency"))
        assert view.settings == ()
        assert "read failed" in view.error

    def test_a_page_read_failure_degrades_to_a_visible_error(self) -> None:
        with patch("teatree.dash.settings_editor.resolve_settings", side_effect=RuntimeError("db down")):
            view = build_settings_editor()
        assert view.sections == ()
        assert "read failed" in view.error


class TestShippedDefaultComparison(TestCase):
    """Each row shows the shipped default and whether the effective value matches it."""

    def test_a_key_with_a_toml_default_carries_it_on_the_row(self) -> None:
        row = _row("provision_max_concurrency")
        assert row.has_shipped_default is True
        assert row.shipped_default == render_value(declared_defaults()["provision_max_concurrency"])

    def test_an_unset_key_reads_as_matching_its_shipped_default(self) -> None:
        key = "provision_max_concurrency"
        assert _cell(key).source == ValueSource.CODE_DEFAULT.value
        assert _cell(key).verdict is DriftVerdict.AT_DEFAULT
        assert _row(key).drifts is False

    def test_an_override_equal_to_the_shipped_default_still_reads_as_matching(self) -> None:
        key = "provision_max_concurrency"
        ConfigSetting.objects.set_value(key, declared_defaults()[key])
        assert _cell(key).source == ValueSource.DB_GLOBAL.value
        assert _cell(key).verdict is DriftVerdict.AT_DEFAULT
        assert _row(key).drifts is False

    def test_an_override_away_from_the_shipped_default_reads_as_differing(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 42)
        assert _cell("provision_max_concurrency").verdict is DriftVerdict.DRIFTED
        assert _row("provision_max_concurrency").drifts is True

    def test_a_key_with_no_toml_default_offers_no_comparison(self) -> None:
        # Personal/Secret keys are absent from the shipped file by construction, so there is
        # nothing to compare against — the row shows no default and no verdict.
        row = _row("openai_compatible_model")
        assert row.is_secret is False
        assert row.has_shipped_default is False
        assert row.shipped_default == NO_SHIPPED_DEFAULT
        assert row.drifts is False

    def test_no_shipped_default_reads_differently_from_a_default_that_is_empty(self) -> None:
        # "the shipped file carries no entry for this key" and "the shipped default IS
        # an empty value" are different facts, and both used to reach the page as the same
        # muted word. A reader setting defaults has to be able to tell them apart.
        absent = _row("openai_compatible_model")  # no entry in defaults.toml at all
        with patch("teatree.dash.settings_editor.declared_defaults", return_value={"provision_max_concurrency": []}):
            empty = _row("provision_max_concurrency")  # an entry that IS present and IS empty
        assert absent.has_shipped_default is False
        assert empty.has_shipped_default is True
        assert absent.shipped_default == NO_SHIPPED_DEFAULT
        assert absent.shipped_default != empty.shipped_default

    def test_an_unset_cell_does_not_put_the_json_word_null_on_the_page(self) -> None:
        # The owner's report names `null` first: the control holds the JSON literal it would
        # POST, so a `None` value was rendered to a human as the four letters `null`. Nobody
        # setting a default should have to know the wire encoding to read the current state.
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")  # the harness that reads no provider
        with patch("teatree.dash.settings_editor.declared_defaults", return_value={}):
            row = _row("agent_harness_provider")
        assert row.cell.editable == ""
        # The select still matches its own `null` option against the real value.
        assert row.cell.selected == "null"

    def test_a_secret_key_offers_no_comparison_and_still_masks(self) -> None:
        row = _row("operator_oauth_apps")
        assert row.has_shipped_default is False
        assert row.shipped_default == MASKED
        assert row.drifts is False

    def test_a_secret_default_is_masked_before_it_reaches_the_row(self) -> None:
        # Belt and braces: a secret key that ever gained a shipped default still masks.
        with patch(
            "teatree.dash.settings_editor.declared_defaults",
            return_value={
                "operator_oauth_apps": {
                    "gitlab": {
                        "client_id": "leaky",
                        "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                        "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                    }
                }
            },
        ):
            row = _row("operator_oauth_apps")
        assert row.shipped_default == MASKED
        assert "leaky" not in row.shipped_default

    def test_every_key_carries_the_sentence_that_explains_it(self) -> None:
        # Authored once and rendered as the tooltip; the shipped file comments the same key
        # with the same sentence, so the two surfaces cannot drift apart.
        assert _row("provision_max_concurrency").help_text == setting_help("provision_max_concurrency")
        assert _row("openai_compatible_model").help_text
