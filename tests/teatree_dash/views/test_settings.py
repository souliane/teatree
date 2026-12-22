"""The settings page: section nav + detail pane, the POSTs, masking, and the page's size.

The page renders ONE section at a time. Two things follow that a whole-page test cannot
express and are asserted here instead: the nav offers every section and each section's pane
is reachable on its own, and the page's SIZE — form / input / CSRF-token counts — stays down.
"""

import os
import re
from html import unescape
from unittest import mock
from unittest.mock import patch

from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import escape

from teatree.config import get_effective_settings
from teatree.config.agent_enums import AgentHarnessProvider
from teatree.config.cold_defaults import DEFAULTS_TOML
from teatree.config.declared_defaults import declared_defaults
from teatree.config.schema import TeatreeSettingsSchema
from teatree.config.setting_groups import UNGROUPED_PATH, setting_comment, setting_group_path
from teatree.config.setting_help import setting_help
from teatree.core.models import ConfigSetting, Loop, LoopState
from teatree.dash.settings_editor import (
    DriftVerdict,
    SettingsEditorView,
    SettingsGroupView,
    SettingsSection,
    build_setting_row,
    build_settings_editor,
    build_settings_group,
    build_settings_sections,
)
from teatree.dash.settings_readouts import ReadoutsView
from teatree.dash.views import settings_readouts as exported_readouts_view
from teatree.dash.views.base import SAFETY_CONFIRM_PHRASE
from teatree.dash.views.settings import (
    ReadoutsContext,
    SettingsGroupContext,
    SettingsPageContext,
    _page_context,
    _readouts_context,
    settings,
    settings_group,
    settings_readouts,
)
from teatree.loops.loop_table import loop_block_reasons
from tests.teatree_dash.ac_markup import badge_words, badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_ROW_ID = re.compile(r'id="setting-([a-z0-9_]+)"')
_HEADING = re.compile(r"<(?:h2|summary)[^>]*>(.*?)</(?:h2|summary)>", re.DOTALL)


def _said(markup: str) -> str:
    """The words a reader sees, without the tags."""
    return " ".join(unescape(re.sub(r"<[^>]+>", "", markup)).split())


#: The live-readout panels the retired config page contributed, by heading.
_READOUT_HEADINGS = (
    "Models the agents use",
    "How this TeaTree was installed",
    "Logins and keys",
    "Settings TeaTree corrected itself",
)

_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}

_STR_KEY = "dream_umbrella_url"
_ENUM_KEY = "agent_harness_provider"
_OTHER_KEY = "provision_max_concurrency"

#: The page's whole DB cost: the readouts' reads and ONE settings read (the global rows and the
#: active overlay's rows) that every cell resolves from. Constant in the number of SETTINGS — a
#: per-cell read would be exactly the N+1 these pins exist to catch.
#: Three of each are the operator registry's reads for the signed-in person.
_PAGE_QUERIES = 10
_PANE_QUERIES = 7
_READOUTS_QUERIES = 9


def _section_slug(key: str) -> str:
    path = setting_group_path(key)
    return next(section.slug for section in build_settings_sections() if section.path == path)


def _row_html(client, key: str) -> str:
    """One setting's rendered ``<tr>``, fetched through its own section's pane."""
    body = client.get(reverse("dash:settings_group", args=[_section_slug(key)]), **_LOOPBACK).content.decode()
    return body[body.index(f'id="setting-{key}"') :].split("</tr>")[0]


class TestSettingsPage(TestCase):
    def test_page_renders_and_is_in_the_nav(self) -> None:
        response = self.client.get(reverse("dash:settings"), **_LOOPBACK)
        assert response.status_code == 200
        assert "Settings" in response.content.decode()
        # reachable from the pages listed beside it
        other = self.client.get(reverse("dash:loops"), **_LOOPBACK)
        assert reverse("dash:settings") in other.content.decode()

    def test_route_is_registered(self) -> None:
        assert resolve(reverse("dash:settings")).func.__wrapped__ is settings

    def test_the_group_route_is_registered(self) -> None:
        slug = _section_slug(_STR_KEY)
        assert resolve(reverse("dash:settings_group", args=[slug])).func.__wrapped__ is settings_group

    def test_the_readouts_route_is_registered_from_the_views_package_export(self) -> None:
        assert (
            resolve(reverse("dash:settings_readouts")).func.__wrapped__ is settings_readouts is exported_readouts_view
        )


class TestBehaviourSettings(TestCase):
    def test_operator_can_follow_a_behaviour_setting_back_to_its_editable_section(self) -> None:
        url = reverse("dash:settings")
        self.assertContains(self.client.get(url), f'href="{url}?view=basic"')
        key = "review_auto_daily_cap"
        section = _section_slug(key)
        ConfigSetting.objects.set_value(key, 17)
        response = self.client.get(url, {"view": "basic"})
        assert setting_help(key)[1:].replace("`", "") in _said(response.content.decode())
        self.assertContains(response, f'href="{url}?section={section}#setting-{key}"')
        self.assertContains(response, ">Review auto daily cap</a>")
        self.assertContains(response, ">17<")
        self.assertContains(response, "DB global scope")
        self.assertNotContains(response, 'type="password"')
        self.assertContains(self.client.get(url, {"section": section}), f'id="setting-{key}"')

    def test_review_admission_follows_the_live_tick_when_an_operator_pauses_and_resumes_it(self) -> None:
        url = reverse("dash:settings")
        Loop.objects.update_or_create(name="review", defaults={"script": "teatree.loops.review", "delay_seconds": 60})
        Loop.objects.set_manual_override("review", runs=True, reason="on duty")
        LoopState.objects.pause("review")
        reason = loop_block_reasons(timezone.now())["review"]
        assert "pause" in reason
        self.assertContains(self.client.get(url, {"view": "basic"}), escape(reason))
        LoopState.objects.resume("review")
        assert not loop_block_reasons(timezone.now())["review"]
        response = self.client.get(url, {"view": "basic"})
        self.assertNotContains(response, escape(reason))
        self.assertContains(response, "Would start")


class TestSettingsPageContext(TestCase):
    """The page context declares its shape — one typed dict, not a bag of strings."""

    def test_the_readouts_context_carries_only_the_readouts_view(self) -> None:
        assert ReadoutsContext.__annotations__ == {"readouts": ReadoutsView}
        ctx = _readouts_context()
        assert set(ctx) == {"readouts"}
        assert isinstance(ctx["readouts"], ReadoutsView)

    def test_the_page_context_carries_the_editor_beside_the_readouts_and_the_nav(self) -> None:
        assert SettingsPageContext.__annotations__["editor"] is SettingsEditorView
        ctx = _page_context()
        assert set(ctx) == {
            "nav_places",
            "nav_active",
            "instance_label",
            "brand_logo",
            "readouts",
            "editor",
            "confirm_phrase",
            "skills_collision_count",
        }
        assert ctx["nav_active"] == "dash:settings"
        assert ctx["confirm_phrase"] == SAFETY_CONFIRM_PHRASE

    def test_the_group_context_carries_the_pane_alone_without_the_page_frame(self) -> None:
        # The right pane answers a section swap, so it must NOT rebuild the nav or the
        # readouts — that is what makes switching sections one small fragment.
        assert SettingsGroupContext.__annotations__["group"] is SettingsGroupView
        assert set(SettingsGroupContext.__annotations__) == {"group", "confirm_phrase"}

    def test_a_configured_secret_value_never_appears_in_the_response_bytes(self) -> None:
        # THE critical guarantee: a stored secret is masked before the context is built.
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
        section = _section_slug("operator_oauth_apps")
        response = self.client.get(f"{reverse('dash:settings')}?section={section}", **_LOOPBACK)
        body = response.content.decode()
        assert response.status_code == 200
        assert "supersecretcodename" not in body
        # the row is still present, masked
        assert "operator_oauth_apps" in body


class TestTheLeftNavAndRightPane(TestCase):
    """Sections on the LEFT, the selected section's rows on the RIGHT."""

    def _body(self, query: str = "") -> str:
        return self.client.get(f"{reverse('dash:settings')}{query}", **_LOOPBACK).content.decode()

    def test_the_nav_offers_every_section_and_the_pane_holds_one(self) -> None:
        body = self._body()
        sections = build_settings_sections()
        for section in sections:
            assert f'href="?section={section.slug}"' in body, section.slug
        rendered = set(_ROW_ID.findall(body))
        assert rendered == set(_pane_keys(sections[0].slug))

    def test_the_nav_targets_the_detail_pane_never_the_document(self) -> None:
        body = self._body()
        assert 'hx-target="#settings-pane"' in body
        assert 'id="settings-pane"' in body

    def test_an_htmx_section_request_answers_the_pane_alone(self) -> None:
        slug = build_settings_sections()[0].slug
        pane = self.client.get(
            f"{reverse('dash:settings')}?section={slug}", HTTP_HX_REQUEST="true", **_LOOPBACK
        ).content.decode()
        assert "<!doctype html>" not in pane.lower()
        assert f'data-group-slug="{slug}"' in pane

    def test_selecting_a_section_answers_that_section_alone(self) -> None:
        slug = _section_slug(_OTHER_KEY)
        body = self.client.get(reverse("dash:settings_group", args=[slug]), **_LOOPBACK).content.decode()
        assert "<html" not in body
        assert set(_ROW_ID.findall(body)) == set(_pane_keys(slug))
        assert _STR_KEY not in set(_ROW_ID.findall(body))

    def test_every_schema_key_is_reachable_through_exactly_one_section(self) -> None:
        # The regression guard for the 130-of-184 keys the retired band classifier dropped,
        # held across sections now that the page renders one at a time.
        reachable = [key for section in build_settings_sections() for key in _pane_keys(section.slug)]
        assert sorted(reachable) == sorted(TeatreeSettingsSchema.model_fields)
        assert len(reachable) == len(set(reachable))

    def test_the_section_query_parameter_selects_the_pane(self) -> None:
        slug = _section_slug(_OTHER_KEY)
        body = self._body(f"?section={slug}")
        assert set(_ROW_ID.findall(body)) == set(_pane_keys(slug))

    def test_the_grid_has_one_value_column_and_every_edit_posts_unscoped(self) -> None:
        # A stored overlay row adds no column: settings have one scope, so the edit url carries none.
        ConfigSetting.objects.create(scope="proj", key=_STR_KEY, value="scoped")
        body = self._body(f"?section={_section_slug(_STR_KEY)}")
        set_url = reverse("dash:settings_set", args=[_STR_KEY])
        assert f'hx-post="{set_url}"' in body
        assert "?scope=" not in body
        assert self._row_of(body, _STR_KEY).count('name="value"') == 1
        assert ">proj<" not in body
        assert ">global<" not in body

    @staticmethod
    def _row_of(body: str, key: str) -> str:
        return body[body.index(f'id="setting-{key}"') :].split("</li>", 1)[0]

    def test_a_key_no_group_declares_gets_a_visible_leftovers_section(self) -> None:
        declared = setting_group_path
        with patch(
            "teatree.config.setting_groups.setting_group_path",
            side_effect=lambda key: UNGROUPED_PATH if key == _STR_KEY else declared(key),
        ):
            leftovers = next(s for s in build_settings_sections() if s.path == UNGROUPED_PATH)
            body = self.client.get(reverse("dash:settings_group", args=[leftovers.slug]), **_LOOPBACK).content.decode()
        assert f'id="setting-{_STR_KEY}"' in body
        assert "no declared group" in body

    def test_the_page_absorbs_the_config_pages_live_readouts(self) -> None:
        body = self._body()
        for heading in _READOUT_HEADINGS:
            assert heading in body, heading
        assert "honesty_model" in body

    def test_the_readouts_keep_their_own_poll_so_live_values_stay_fresh(self) -> None:
        body = self._body()
        assert reverse("dash:settings_readouts") in body
        assert 'hx-trigger="every 15s"' in body

    def test_no_section_heading_repeats_a_readout_heading(self) -> None:
        headings = [_said(heading) for heading in _HEADING.findall(self._body())]
        for readout in _READOUT_HEADINGS:
            assert sum(heading.startswith(readout) for heading in headings) == 1, (readout, headings)

    def test_the_readouts_fragment_is_pollable_on_its_own(self) -> None:
        response = self.client.get(reverse("dash:settings_readouts"), **_LOOPBACK)
        body = response.content.decode()
        assert response.status_code == 200
        assert "Settings TeaTree corrected itself" in body
        assert "<html" not in body

    def test_the_two_masking_questions_stay_separate_now_they_share_one_page(self) -> None:
        # A credential coordinate answers two different questions, and merging the surfaces
        # must not collapse them: the READOUT shows which account and whether it resolves
        # (masked only when the coordinate NAME can carry an internal namespace), while the
        # editable ROW for the same key masks its VALUE under the is_secret taxonomy.
        key = "openai_compatible_credential_entry"
        ConfigSetting.objects.set_value(key, "router/key")
        body = self._body(f"?section={_section_slug(key)}")
        rows, _, readout = body.partition('id="setup"')
        assert "router/key" in readout
        assert "router/key" not in rows
        assert "***" in body.split(f'id="setting-{key}"', 1)[1].split("</li>", 1)[0]


def _pane_keys(slug: str) -> list[str]:
    from teatree.dash.settings_editor import build_settings_group

    return [row.name for row in build_settings_group(slug).settings]


class TestThePageIsSmall(TestCase):
    """One page for every section means hundreds of forms and a CSRF token in each.

    Rendering one section at a time, moving ``key`` into the ``hx-post`` URL and
    letting the body's ``hx-headers`` carry the CSRF token is what takes those down. The
    numbers are asserted as ceilings so a regression toward the old page turns this red.
    """

    def _body(self) -> str:
        ConfigSetting.objects.set_value(_STR_KEY, "auto")  # an override → a Restore control too
        url = f"{reverse('dash:settings')}?section={_section_slug(_STR_KEY)}"
        return self.client.get(url, **_LOOPBACK).content.decode()

    def _pane(self) -> str:
        body = self._body()
        return body[body.index('id="settings-pane"') :]

    def test_no_setting_row_carries_a_csrf_token(self) -> None:
        # The one real form left was the import upload, and that moved to its own page;
        # every write here is an htmx POST riding the body's hx-headers.
        assert self._body().count("csrfmiddlewaretoken") == 1, "the one token is the sign-out button's"

    def test_no_row_carries_a_hidden_input(self) -> None:
        assert 'type="hidden"' not in self._pane()

    def test_the_row_urls_carry_the_key_so_the_row_needs_no_field(self) -> None:
        body = self._body()
        assert reverse("dash:settings_set", args=[_STR_KEY]) in body
        assert 'name="key"' not in body

    def test_no_row_offers_a_restore_control(self) -> None:
        # Click-to-edit made restoring the same gesture as editing — emptying the cell — so
        # a control of its own would be a second way to do one thing.
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        assert reverse("dash:settings_restore", args=[_STR_KEY]) not in self._body()
        assert "Restore default" not in self._body()

    def test_the_page_stays_far_below_the_measured_wall(self) -> None:
        body = self._body()
        assert body.count("<form") <= 40
        assert body.count("<input") <= 80
        assert len(body.encode()) <= 80_000


class TestThePageCostsNoQueryPerRow(TestCase):
    """The page is polled, so a per-row query would multiply with every tick.

    Pinned as an EQUALITY between the smallest and the largest section rather than a
    ceiling: a ceiling generous enough to survive a schema growing keys is generous
    enough to hide the N+1 it exists to catch.
    """

    def _sections(self) -> tuple[SettingsSection, SettingsSection]:
        by_size = sorted(build_settings_sections(), key=lambda section: section.key_count)
        smallest, largest = by_size[0], by_size[-1]
        # The control: without a real size spread the equality below proves nothing.
        assert largest.key_count >= smallest.key_count * 2
        return smallest, largest

    def test_the_page_costs_the_same_whatever_the_section_size(self) -> None:
        smallest, largest = self._sections()
        with self.assertNumQueries(_PAGE_QUERIES):
            self.client.get(f"{reverse('dash:settings')}?section={smallest.slug}", **_LOOPBACK)
        with self.assertNumQueries(_PAGE_QUERIES):
            self.client.get(f"{reverse('dash:settings')}?section={largest.slug}", **_LOOPBACK)

    def test_a_section_swap_costs_one_query_whatever_its_size(self) -> None:
        smallest, largest = self._sections()
        for section in (smallest, largest):
            with self.assertNumQueries(_PANE_QUERIES):
                self.client.get(reverse("dash:settings_group", args=[section.slug]), **_LOOPBACK)

    def test_the_polled_readouts_fragment_costs_a_fixed_number(self) -> None:
        # The 15s poll — the one request that repeats for as long as the page is open.
        with self.assertNumQueries(_READOUTS_QUERIES):
            self.client.get(reverse("dash:settings_readouts"), **_LOOPBACK)

    def test_an_override_row_does_not_add_a_query(self) -> None:
        _, largest = self._sections()
        url = f"{reverse('dash:settings')}?section={largest.slug}"
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        with self.assertNumQueries(_PAGE_QUERIES):
            self.client.get(url, **_LOOPBACK)


class TestConfigPageIsRetired(TestCase):
    def test_the_old_config_url_redirects_to_the_one_settings_page(self) -> None:
        response = self.client.get(reverse("dash:config"), **_LOOPBACK)
        assert response.status_code == 302
        assert response["Location"] == reverse("dash:settings")

    def test_the_nav_no_longer_offers_a_separate_config_page(self) -> None:
        body = self.client.get(reverse("dash:health"), **_LOOPBACK).content.decode()
        assert ">Config<" not in body


class TestTheInstanceComparisonIsGone(TestCase):
    """The settings page stands alone: no peer-comparison page, no snapshot export, no link to either."""

    def test_the_comparison_and_snapshot_urls_answer_not_found(self) -> None:
        settings_url = reverse("dash:settings")
        for path in (f"{settings_url}compare/", f"{settings_url}snapshot.json"):
            assert self.client.get(path, **_LOOPBACK).status_code == 404, path

    def test_the_settings_page_links_to_neither(self) -> None:
        response = self.client.get(reverse("dash:settings"), **_LOOPBACK)
        assert response.status_code == 200
        body = response.content.decode()
        assert "settings/compare" not in body
        assert "snapshot.json" not in body


class TestSettingsSet(TestCase):
    def _set(self, key: str, data: dict[str, str], scope: str = ""):
        url = reverse("dash:settings_set", args=[key])
        return self.client.post(f"{url}?scope={scope}" if scope else url, data, **_LOOPBACK)

    def test_set_writes_the_canonical_value_to_the_db(self) -> None:
        self._set(_STR_KEY, {"value": '"auto"'})
        assert ConfigSetting.objects.get_effective(_STR_KEY) == "auto"

    def test_set_rejects_an_unknown_key(self) -> None:
        response = self._set("not_a_setting", {"value": "1"})
        assert response.status_code == 400
        assert ConfigSetting.objects.count() == 0

    def test_set_names_the_retirement_reason(self) -> None:
        response = self._set("branch_prefix", {"value": '"ac"'})
        assert response.status_code == 400
        assert b"retired: a branch prefix is the repository row's branch_prefix" in response.content

    def test_set_rejects_an_invalid_value(self) -> None:
        response = self._set("worker_quiescing", {"value": '"false"'})
        assert response.status_code == 400
        assert ConfigSetting.objects.count() == 0

    def test_a_secret_is_settable_but_its_value_stays_off_the_page(self) -> None:
        self._set(
            "operator_oauth_apps",
            {
                "value": (
                    '{"gitlab": {"client_id": "hushword", '
                    '"client_secret_pass_key": "gitlab/operator-oauth-client-secret", '
                    '"redirect_uri": "https://factory.example/login/oauth/gitlab/callback/"}}'
                )
            },
        )
        assert ConfigSetting.objects.get_effective("operator_oauth_apps") == {
            "gitlab": {
                "client_id": "hushword",
                "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
            }
        }
        section = _section_slug("operator_oauth_apps")
        body = self.client.get(f"{reverse('dash:settings')}?section={section}", **_LOOPBACK).content.decode()
        assert "hushword" not in body

    def test_set_rejects_a_non_json_value(self) -> None:
        response = self._set(_STR_KEY, {"value": "not-json"})
        assert response.status_code == 400
        assert "invalid JSON" in response.content.decode()
        assert ConfigSetting.objects.count() == 0

    def test_set_rejects_a_cross_field_inconsistent_value(self) -> None:
        # Coerces fine, but set_value's consistency check refuses the pair.
        response = self._set("agent_harness_provider", {"value": '"openai_compatible"'})
        assert response.status_code == 400
        assert "inconsistent config" in response.content.decode()
        assert ConfigSetting.objects.count() == 0

    def test_set_refuses_an_overlay_scope(self) -> None:
        response = self._set(_STR_KEY, {"value": '"auto"'}, scope="proj")
        assert response.status_code == 400
        assert "global scope only" in response.content.decode()
        assert ConfigSetting.objects.count() == 0

    def test_an_emptied_cell_clears_its_row_so_the_default_resolves_again(self) -> None:
        # The click-to-edit restore gesture: there is no restore button, so an empty value
        # IS the way back to the default.
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        assert self._set(_STR_KEY, {"value": ""}).status_code == 302
        assert ConfigSetting.objects.get_effective(_STR_KEY) is None

    def test_clearing_removes_the_overlay_row_that_still_shadows_the_default(self) -> None:
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        ConfigSetting.objects.create(scope="t3-teatree", key=_OTHER_KEY, value=9)
        assert self._set(_OTHER_KEY, {"value": ""}).status_code == 302
        assert not ConfigSetting.objects.filter(key=_OTHER_KEY).exists()

    def test_clearing_a_key_held_only_by_an_overlay_row_is_audited_as_a_restore(self) -> None:
        ConfigSetting.objects.create(scope="t3-teatree", key=_OTHER_KEY, value=9)
        with self.assertLogs("teatree.dash.audit", level="INFO") as logs:
            assert self._set(_OTHER_KEY, {"value": ""}).status_code == 302
        assert f"action=settings:restore target={_OTHER_KEY}" in logs.output[0]
        assert not ConfigSetting.objects.filter(key=_OTHER_KEY).exists()

    def test_an_edit_folds_the_overlay_row_so_the_posted_value_is_the_one_in_force(self) -> None:
        ConfigSetting.objects.create(scope="t3-teatree", key=_OTHER_KEY, value=9)
        assert self._set(_OTHER_KEY, {"value": "5"}).status_code == 302
        assert get_effective_settings("t3-teatree").provision_max_concurrency == 5
        assert ConfigSetting.objects.get_effective(_OTHER_KEY, scope="t3-teatree") is None


class TestSafetyPostureConfirm(TestCase):
    def _set(self, key: str, data: dict[str, str]):
        return self.client.post(reverse("dash:settings_set", args=[key]), data, **_LOOPBACK)

    def test_a_safety_posture_key_is_refused_without_the_confirm_phrase(self) -> None:
        response = self._set("renovate_author_logins", {"value": '["renovate-bot"]'})
        assert response.status_code == 400
        assert ConfigSetting.objects.get_effective("renovate_author_logins") is None

    def test_a_safety_posture_key_writes_with_the_confirm_phrase(self) -> None:
        self._set("renovate_author_logins", {"value": '["renovate-bot"]', "confirm": SAFETY_CONFIRM_PHRASE})
        assert ConfigSetting.objects.get_effective("renovate_author_logins") == ["renovate-bot"]


class TestSettingsRestore(TestCase):
    def _restore(self, key: str, data: dict[str, str] | None = None):
        return self.client.post(reverse("dash:settings_restore", args=[key]), data or {}, **_LOOPBACK)

    def test_restore_refuses_a_safety_posture_key_without_the_confirm_phrase(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", value=["renovate-bot"])
        assert self._restore("renovate_author_logins").status_code == 400
        assert ConfigSetting.objects.get_effective("renovate_author_logins") == ["renovate-bot"]

    def test_restore_deletes_a_safety_posture_key_with_the_confirm_phrase(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", value=["renovate-bot"])
        self._restore("renovate_author_logins", {"confirm": SAFETY_CONFIRM_PHRASE})
        assert ConfigSetting.objects.get_effective("renovate_author_logins") is None

    def test_restore_deletes_the_db_row(self) -> None:
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        assert ConfigSetting.objects.get_effective(_STR_KEY) == "auto"
        self._restore(_STR_KEY)
        assert ConfigSetting.objects.get_effective(_STR_KEY) is None

    def test_restore_rejects_an_unknown_key_instead_of_silently_no_opping(self) -> None:
        assert self._restore("not_a_setting").status_code == 400

    def test_set_and_restore_say_why_a_key_is_unknown(self) -> None:
        answers = {
            "speed": ("renamed to wip",),
            "branch_prefix": ("retired:", "the repository row's branch_prefix"),
            "not_a_setting_probe": ("not a declared setting",),
        }
        for route in ("dash:settings_set", "dash:settings_restore"):
            for key, fragments in answers.items():
                with self.subTest(route=route, key=key):
                    response = self.client.post(reverse(route, args=[key]), {"value": '"x"'}, **_LOOPBACK)
                    body = response.content.decode()
                    assert response.status_code == 400
                    assert all(fragment in body for fragment in fragments), body
                    assert "git " not in body

    def test_restoring_an_unset_key_audits_nothing_but_still_answers(self) -> None:
        # Nothing was deleted, so there is no action to record — the page still answers.
        with self.assertNoLogs("teatree.dash.audit", level="INFO"):
            assert self._restore(_STR_KEY).status_code == 302


class TestNoShippedDefaultDrift(TestCase):
    """A no-shipped-default key still has a real default: its code default.

    A Secret/Personal key `defaults.toml` does not carry, so an operator's own tier
    outranking that IS a drift, not a free pass. Regression for a cell that read "same as
    default" whenever the shipped file carried no entry at all, whatever the DB held.
    """

    def test_an_unset_no_default_key_reads_as_having_no_default(self) -> None:
        row = build_setting_row("openai_compatible_model")
        assert not row.has_shipped_default
        assert row.cell.verdict is DriftVerdict.NO_DEFAULT
        assert not row.drifts

    def test_an_unset_no_default_cell_never_claims_to_match_a_default(self) -> None:
        body = _row_html(self.client, "openai_compatible_model")
        assert "no shipped default" in body
        assert "TeaTree ships" not in body

    def test_an_overridden_no_default_key_reads_as_drifted(self) -> None:
        ConfigSetting.objects.set_value("openai_compatible_model", "custom-model")
        row = build_setting_row("openai_compatible_model")
        assert row.cell.verdict is DriftVerdict.DRIFTED
        assert row.drifts

    def test_the_rendered_row_shows_the_drift_for_a_no_default_key(self) -> None:
        ConfigSetting.objects.set_value("openai_compatible_model", "custom-model")
        assert "Changed" in badge_words(_row_html(self.client, "openai_compatible_model"))


class TestSelectOffersRestoreOnlyWhenDrifted(TestCase):
    """A drifted select carries its own restore option, offered only once drifted.

    A <select> cannot be "emptied" by typing, so the click-to-edit restore gesture needs
    its own option once a select-rendered setting has drifted — and only then, mirroring
    the old page's restore button appearing only on an overridden row.
    """

    def test_a_select_at_its_default_offers_no_restore_option(self) -> None:
        body = _row_html(self.client, _ENUM_KEY)
        assert "Back to the default" not in body

    def test_a_drifted_select_offers_a_restore_option(self) -> None:
        ConfigSetting.objects.set_value(_ENUM_KEY, "api_key")
        body = _row_html(self.client, _ENUM_KEY)
        assert '<option value="">' in body
        assert "Back to the default" in body

    def test_choosing_the_restore_option_clears_the_row(self) -> None:
        ConfigSetting.objects.set_value(_ENUM_KEY, "api_key")
        url = reverse("dash:settings_set", args=[_ENUM_KEY])
        response = self.client.post(url, {"value": ""}, HTTP_HX_REQUEST="true", **_LOOPBACK)
        assert response.status_code == 200
        assert ConfigSetting.objects.get_effective(_ENUM_KEY) is None
        assert "restore default" not in response.content.decode()


class TestHtmxRowSwap(TestCase):
    """A toggle swaps its own row — no redirect, no second full-page render, no scroll jump."""

    def _post(self, route: str, key: str, data: dict[str, str] | None = None, scope: str = ""):
        url = reverse(route, args=[key])
        return self.client.post(
            f"{url}?scope={scope}" if scope else url, data or {}, HTTP_HX_REQUEST="true", **_LOOPBACK
        )

    def test_the_page_wires_each_cell_to_swap_only_its_own_row(self) -> None:
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        url = f"{reverse('dash:settings')}?section={_section_slug(_STR_KEY)}"
        body = self.client.get(url, **_LOOPBACK).content.decode()
        assert f'hx-post="{reverse("dash:settings_set", args=[_STR_KEY])}"' in body
        assert 'hx-target="closest li"' in body
        # No save button and no form: the control posts itself the moment it changes.
        assert 'hx-trigger="change"' in body
        assert "<form" not in body[body.index(f'id="setting-{_STR_KEY}"') :][:2000]

    def test_an_htmx_set_answers_the_row_alone_never_a_redirect_or_a_full_page(self) -> None:
        response = self._post("dash:settings_set", _STR_KEY, {"value": '"auto"'})
        body = response.content.decode()
        assert response.status_code == 200
        assert body.lstrip().startswith("<li")
        assert "<html" not in body
        assert "dash-nav" not in body

    def test_the_swapped_row_reflects_the_value_just_written(self) -> None:
        # No provider ships by default, so the swapped row comes back with the written option
        # preselected AND the cell's verdict flipped to the drifted one.
        body = self._post("dash:settings_set", _ENUM_KEY, {"value": '"api_key"'}).content.decode()
        assert "&quot;api_key&quot;" in body
        assert "selected" in body
        assert "Changed" in badge_words(body)

    def test_an_htmx_restore_answers_the_row_back_at_its_default(self) -> None:
        ConfigSetting.objects.set_value(_STR_KEY, "auto")
        body = self._post("dash:settings_restore", _STR_KEY).content.decode()
        assert ConfigSetting.objects.get_effective(_STR_KEY) is None
        assert body.lstrip().startswith("<li")
        assert reverse("dash:settings_restore", args=[_STR_KEY]) not in body  # no row left to delete

    def test_a_secret_never_reaches_the_swapped_fragment(self) -> None:
        body = self._post(
            "dash:settings_set",
            "operator_oauth_apps",
            {
                "value": (
                    '{"gitlab": {"client_id": "hushword", '
                    '"client_secret_pass_key": "gitlab/operator-oauth-client-secret", '
                    '"redirect_uri": "https://factory.example/login/oauth/gitlab/callback/"}}'
                )
            },
        ).content.decode()
        assert ConfigSetting.objects.get_effective("operator_oauth_apps") == {
            "gitlab": {
                "client_id": "hushword",
                "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
            }
        }
        assert "hushword" not in body
        assert "***" in body

    def test_a_refused_write_answers_the_row_carrying_the_reason(self) -> None:
        response = self._post("dash:settings_set", _STR_KEY, {"value": "not-json"})
        body = response.content.decode()
        assert response.status_code == 400
        assert body.lstrip().startswith("<li")
        assert "invalid JSON" in body
        assert ConfigSetting.objects.count() == 0

    def test_a_safety_posture_key_still_needs_the_confirm_phrase_over_htmx(self) -> None:
        response = self._post("dash:settings_set", "renovate_author_logins", {"value": '["renovate-bot"]'})
        assert response.status_code == 400
        assert SAFETY_CONFIRM_PHRASE in response.content.decode()
        assert ConfigSetting.objects.get_effective("renovate_author_logins") is None

    def test_an_htmx_write_to_an_overlay_scope_is_refused_and_stores_nothing(self) -> None:
        response = self._post("dash:settings_set", _STR_KEY, {"value": '"auto"'}, scope="proj")
        assert response.status_code == 400
        assert ConfigSetting.objects.count() == 0

    def test_a_non_htmx_post_still_redirects_rather_than_answering_a_fragment(self) -> None:
        response = self.client.post(reverse("dash:settings_set", args=[_STR_KEY]), {"value": '"auto"'}, **_LOOPBACK)
        assert response.status_code == 302
        assert response["Location"] == reverse("dash:settings")


class TestShippedDefaultColumn(TestCase):
    """The pane shows each key's shipped default and where the effective value came from."""

    def _body(self, key: str = _STR_KEY) -> str:
        url = f"{reverse('dash:settings')}?section={_section_slug(key)}"
        return self.client.get(url, **_LOOPBACK).content.decode()

    def _row(self, key: str = _STR_KEY) -> str:
        return self._body(key).split(f'id="setting-{key}"', 1)[1].split("</li>", 1)[0]

    def test_a_setting_at_its_default_names_what_ships_and_where_its_value_came_from(self) -> None:
        row = self._row()
        assert "TeaTree ships <code>" in row
        assert "value came from" in row
        assert "Changed" not in badge_words(row)

    def test_the_provenance_names_the_tier_that_actually_supplied_the_value(self) -> None:
        ConfigSetting.objects.set_value(_STR_KEY, "interactive")
        row = self._row()
        assert "DB global scope" in row
        assert "Changed" in badge_words(row)

    def test_an_override_renders_the_differing_verdict(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 42)
        assert ("Changed", "info") in [
            (word, tone) for word, _v, tone, _t in badges(self._row("provision_max_concurrency"))
        ]

    def test_the_verdict_is_never_colour_alone(self) -> None:
        # The badge carries a glyph and its word, so the verdict survives greyscale, colour blindness and a screen
        # reader.
        ConfigSetting.objects.set_value("provision_max_concurrency", 42)
        assert '<span class="ac-glyph" aria-hidden="true">i</span><span>Changed</span>' in self._row(
            "provision_max_concurrency"
        )

    def test_a_secret_shipped_default_never_reaches_the_response_bytes(self) -> None:
        # The masking contract extends to this column. The shipped table is forced to carry
        # a value for a secret key, so an unmasked column would serialise it.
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
        leaky = {
            **declared_defaults(),
            "operator_oauth_apps": {
                "gitlab": {
                    "client_id": "anotherhushword",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        }
        with patch("teatree.dash.settings_editor.declared_defaults", return_value=leaky):
            body = self._body("operator_oauth_apps")
        assert "supersecretcodename" not in body
        assert "anotherhushword" not in body
        assert "operator_oauth_apps" in body


class TestTheGridIsOneRowPerSetting(TestCase):
    """One row per setting with one value cell, drift coloured against the default."""

    def _pane(self, key: str) -> str:
        url = reverse("dash:settings_group", args=[_section_slug(key)])
        return self.client.get(url, **_LOOPBACK).content.decode()

    def _row(self, key: str) -> str:
        body = self._pane(key)
        return body[body.index(f'id="setting-{key}"') :].split("</tr>")[0]

    def test_a_stored_overlay_row_adds_no_column_and_no_second_row(self) -> None:
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        ConfigSetting.objects.create(scope="alpha", key=_OTHER_KEY, value=7)
        pane = self._pane(_OTHER_KEY)
        assert pane.count(f'id="setting-{_OTHER_KEY}"') == 1
        assert self._row(_OTHER_KEY).count('data-test="setting-value"') == 1

    def test_the_cell_shows_the_overlay_row_that_is_in_force_and_says_where_it_came_from(self) -> None:
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        ConfigSetting.objects.create(scope="t3-teatree", key=_OTHER_KEY, value=7)
        with patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-teatree"}):
            row = self._row(_OTHER_KEY)
        assert "value came from DB overlay scope" in row
        assert 'name="value" value="7"' in row

    def test_the_cell_posts_to_the_unscoped_write_url(self) -> None:
        row = self._row(_OTHER_KEY)
        assert f'hx-post="/dash/settings/set/{_OTHER_KEY}/"' in row

    def test_a_cell_equal_to_the_default_is_green_and_one_that_differs_is_brown(self) -> None:
        assert "Changed" not in badge_words(self._row(_OTHER_KEY))
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        assert "Changed" in badge_words(self._row(_OTHER_KEY))

    def test_the_provenance_is_a_tooltip_not_a_column_of_its_own(self) -> None:
        ConfigSetting.objects.set_value(_OTHER_KEY, 4)
        body = self._pane(_OTHER_KEY)
        assert "value came from DB global scope" in self._row(_OTHER_KEY)
        assert ">value came from" not in body


class TestHelpTextIsAuthoredOnceAndRenderedHere(TestCase):
    def test_the_setting_shows_its_authored_sentence_beside_its_field(self) -> None:
        url = reverse("dash:settings_group", args=[_section_slug("provision_max_concurrency")])
        body = self.client.get(url, **_LOOPBACK).content.decode()
        sentence = setting_help("provision_max_concurrency")
        assert f"<p>{escape(sentence[:1].upper() + sentence[1:])}</p>" in body

    def test_every_rendered_row_carries_help_text(self) -> None:
        # The table is total over the schema, so no row can render with an empty tooltip.
        for section in build_settings_sections():
            group = build_settings_group(section.slug)
            assert all(row.help_text for row in group.settings), section.slug

    def test_the_tooltip_is_the_same_sentence_the_shipped_file_comments_the_key_with(self) -> None:
        # The file's comment is composed by `setting_comment` — what the key accepts, then what
        # it means — so the expectation is read from that one renderer rather than re-typed. The
        # tooltip is the help HALF of it, which is what this class is about.
        shipped = DEFAULTS_TOML.read_text(encoding="utf-8")
        assert f"provision_max_concurrency = 0 # {setting_comment('provision_max_concurrency')}" in shipped
        assert setting_help("provision_max_concurrency") in setting_comment("provision_max_concurrency")


class TestConstrainedTypesRenderAsSelects(TestCase):
    def test_an_enum_setting_renders_a_select_of_the_schema_s_own_members(self) -> None:
        row = _row_html(self.client, _ENUM_KEY)
        assert "<select" in row
        for member in AgentHarnessProvider:
            assert f'value="&quot;{member.value}&quot;"' in row

    def test_a_boolean_setting_renders_a_select_never_a_text_box(self) -> None:
        row = _row_html(self.client, "worker_quiescing")
        assert "<select" in row
        assert 'value="true"' in row
        assert 'value="false"' in row
        assert 'type="text"' not in row

    def test_an_open_typed_setting_still_renders_free_text(self) -> None:
        # The control for the two above: a select is derived, not applied to everything.
        row = _row_html(self.client, "provision_max_concurrency")
        assert "<select" not in row
        assert 'type="text"' in row

    def test_the_options_come_from_the_schema_rather_than_a_list_kept_beside_it(self) -> None:
        # Patched at the ONE derivation the grid composes, so the row cannot be offering a
        # second list of its own: teatree.core.setting_control is the only source of options.
        # Read inside the patch because a row's options are derived on access, not stored.
        with patch("teatree.core.setting_control.setting_choices", return_value=("only-this",)):
            assert [choice.label for choice in build_setting_row(_ENUM_KEY).choices] == ["only-this"]


class TestTheNavCountsDriftedSettings(TestCase):
    def _section_of(self, key: str) -> SettingsSection:
        slug = _section_slug(key)
        return next(s for s in build_settings_editor(slug).sections if s.slug == slug)

    def test_a_section_with_nothing_changed_counts_zero(self) -> None:
        assert self._section_of("provision_max_concurrency").drift_count == 0

    def test_a_changed_setting_adds_one_to_its_section(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        assert self._section_of("provision_max_concurrency").drift_count == 1

    def test_two_changed_settings_in_one_section_count_two(self) -> None:
        section = _section_slug("provision_max_concurrency")
        keys = {"provision_max_concurrency", "factory_commit_identity"}
        assert keys <= set(_pane_keys(section)), "the fixture needs two keys in one section"
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        ConfigSetting.objects.set_value("factory_commit_identity", "Bot <bot@example.org>")
        assert self._section_of("provision_max_concurrency").drift_count == 2

    def test_the_count_renders_in_the_nav(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        body = self.client.get(reverse("dash:settings"), **_LOOPBACK).content.decode()
        assert "1 changed" in body.split('aria-label="Settings sections"', 1)[1].split("</nav>", 1)[0]


class TestEnvPinnedCellIsNotOfferedAsEditable(TestCase):
    """An env var outranks every stored tier, so a stored write there changes nothing.

    Rendering such a cell as an editable control, and accepting its POST, produced a write
    that reported success and was never read back — a wrong-layer write. The cell is read-only
    and the endpoint refuses by name instead.
    """

    def test_the_cell_is_read_only_and_names_the_pinning_variable(self) -> None:
        with mock.patch.dict(os.environ, {"T3_REVIEW_SKILL": "demo-review"}):
            cell = build_setting_row("review_skill").cell
            assert cell.unwritable_reason == "pinned by T3_REVIEW_SKILL"
            assert not cell.writable
            body = _row_html(self.client, "review_skill")
        assert "T3_REVIEW_SKILL" in body
        assert "cannot take effect" in body

    def test_a_cell_with_no_env_var_set_stays_editable(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T3_REVIEW_SKILL", None)
            cell = build_setting_row("review_skill").cell
        assert cell.unwritable_reason == ""
        assert cell.writable

    def test_the_behaviour_view_names_the_pinning_variable_too(self) -> None:
        with mock.patch.dict(os.environ, {"T3_REVIEW_SKILL": "demo-review"}):
            body = self.client.get(reverse("dash:settings"), {"view": "basic"}, **_LOOPBACK).content.decode()

        assert "demo-review" in body
        assert "pinned by T3_REVIEW_SKILL" in body

    def test_the_setter_refuses_a_pinned_key_rather_than_writing_the_wrong_layer(self) -> None:
        with mock.patch.dict(os.environ, {"T3_REVIEW_SKILL": "demo-review"}):
            response = self.client.post(
                reverse("dash:settings_set", args=["review_skill"]),
                {"value": '"other-review"'},
                headers={"hx-request": "true"},
            )
        assert response.status_code == 400
        assert "T3_REVIEW_SKILL" in response.content.decode()
        assert not ConfigSetting.objects.filter(key="review_skill").exists()


class TheSettingsPageLinksNoImportExportSectionTestCase(TestCase):
    def test_import_and_export_live_only_behind_their_own_navigation_entry(self) -> None:
        body = self.client.get(reverse("dash:settings"), **_LOOPBACK).content.decode()

        assert "<h2>Import / export</h2>" not in body
