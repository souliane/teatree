# test-path: cross-cutting
"""DB-home settings in the effective-settings resolution chain.

A DB-home field's SOLE source is the ``ConfigSetting`` store (global + overlay
rows) plus the ``T3_*`` env layer (which still wins). An empty table resolves the
dataclass default. Per DB-home field:

    env -> ConfigSetting (overlay then global) -> dataclass default

Example setting: ``worker_quiescing`` (a boolean opt-in gate, default
``False``) so an EMPTY table is a provable no-op and the precedence is observable.

Integration-first: real ``ConfigSetting`` rows against the real DB, the active
overlay set via ``T3_OVERLAY_NAME``.
"""

import os
from unittest import mock

import pytest
from django.core.exceptions import AppRegistryNotReady
from django.db.utils import ProgrammingError
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.config.env_overrides import env_setting_overrides
from teatree.config.override_reader import OverlayRows, load_global_rows, load_overlay_rows
from teatree.config.provenance import resolve_settings
from teatree.config.resolution import read_setting_layers, resolved_overlay_name
from teatree.core.models import ConfigSetting
from teatree.request_cache import request_scope
from tests._db_failure import UNDEFINED_TABLE, database_failure


class TestDbConfigTier(TestCase):
    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.delenv("T3_WORKER_QUIESCING", raising=False)
        self.monkeypatch = monkeypatch

    def test_empty_table_is_a_no_op(self) -> None:
        assert ConfigSetting.objects.count() == 0
        assert get_effective_settings().worker_quiescing is False

    def test_db_is_the_sole_source_for_a_db_home_field(self) -> None:
        assert get_effective_settings().worker_quiescing is False
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        assert get_effective_settings().worker_quiescing is True

    def test_overlay_db_row_is_the_sole_overlay_source(self) -> None:
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        assert get_effective_settings().worker_quiescing is False
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="my-overlay")
        assert get_effective_settings().worker_quiescing is True

    def test_env_wins_over_db_row(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        self.monkeypatch.setenv("T3_WORKER_QUIESCING", "true")
        assert get_effective_settings().worker_quiescing is True

    def test_db_row_for_non_overridable_key_is_ignored(self) -> None:
        # The DB tier is scoped to OVERLAY_OVERRIDABLE_SETTINGS so an unknown /
        # non-overridable key never silently mutates the resolved settings.
        ConfigSetting.objects.set_value("not_a_real_setting", "boom")
        assert get_effective_settings().worker_quiescing is False

    def test_db_row_value_is_coerced_via_registry_parser(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", "5")
        assert get_effective_settings().provision_max_concurrency == 5

    def test_clear_restores_dataclass_default(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        assert get_effective_settings().worker_quiescing is True
        ConfigSetting.objects.clear("worker_quiescing")
        assert get_effective_settings().worker_quiescing is False

    def test_bool_row_false_resolves_false(self) -> None:
        # Blocker 2: a stored real-bool ``False`` for an opt-in safety
        # setting must resolve to Python ``False`` — never truthy-coerced on.
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        assert get_effective_settings().worker_quiescing is False

    def test_quoted_bool_string_row_does_not_silently_enable(self) -> None:
        # Blocker 2 at the READ tier: a row storing the JSON STRING ``"false"``
        # must NOT silently enable the opt-in setting via ``bool("false") == True``.
        ConfigSetting.objects.set_value("worker_quiescing", "false")
        with pytest.raises(ValueError, match="worker_quiescing"):
            get_effective_settings()

    def test_bool_row_for_int_setting_is_rejected_loud(self) -> None:
        # Round 2: a row storing JSON ``true`` for an int-typed setting is
        # raised LOUD with the offending key, never coerced via ``int(True) == 1``.
        ConfigSetting.objects.set_value("provision_max_concurrency", value=True)
        with pytest.raises(ValueError, match="provision_max_concurrency"):
            get_effective_settings()

    def test_scalar_row_for_list_setting_is_rejected_loud(self) -> None:
        # Round 2: a scalar row for a list-typed setting is raised LOUD, never
        # silently degraded to ``[]`` (which would mask a corrupt override).
        ConfigSetting.objects.set_value("review_skill_alternates", value=True)
        with pytest.raises(ValueError, match="review_skill_alternates"):
            get_effective_settings()

    def test_list_row_resolves_canonical_list(self) -> None:
        ConfigSetting.objects.set_value("review_skill_alternates", ["foo", "bar"])
        assert get_effective_settings().review_skill_alternates == ["foo", "bar"]


class TestPerOverlayDbScope(TestCase):
    """Per-overlay scope in the DB override tier — global then overlay (later wins).

    A global ``ConfigSetting`` row (``scope=""``) applies to every overlay; an
    overlay-scoped row applies to that overlay alone and beats the global DB row.
    The active overlay is set via ``T3_OVERLAY_NAME``.
    """

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.delenv("T3_WORKER_QUIESCING", raising=False)
        self.monkeypatch = monkeypatch

    def test_overlay_scoped_db_row_beats_global_db_row(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="my-overlay")
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        assert get_effective_settings().worker_quiescing is True

    def test_overlay_scoped_db_row_ignored_for_a_different_overlay(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="my-overlay")
        assert get_effective_settings().worker_quiescing is False
        assert get_effective_settings("another").worker_quiescing is False

    def test_global_db_row_applies_when_overlay_has_no_row(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True)
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        assert get_effective_settings().worker_quiescing is True

    def test_overlay_scoped_row_resolves_through_named_overlay_path(self) -> None:
        # The loop's per-overlay scanners call get_effective_settings(overlay_name);
        # that path must read the overlay's DB scope too (no env applied there).
        ConfigSetting.objects.set_value("worker_quiescing", value=False)
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="my-overlay")
        assert get_effective_settings("my-overlay").worker_quiescing is True

    def test_env_still_wins_over_overlay_scoped_db_row(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=False, scope="my-overlay")
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        self.monkeypatch.setenv("T3_WORKER_QUIESCING", "true")
        assert get_effective_settings().worker_quiescing is True

    def test_overlay_scope_matches_canonical_alias(self) -> None:
        # A row stored under the t3- entry-point spelling resolves for the short
        # alias active overlay (and vice versa).
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="t3-my-overlay")
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        assert get_effective_settings().worker_quiescing is True

    def test_exact_overlay_row_beats_alias_and_owns_the_scope(self) -> None:
        ConfigSetting.objects.set_value("worker_quiescing", value=True, scope="t3-my-overlay")
        ConfigSetting.objects.set_value("worker_quiescing", value=False, scope="my-overlay")
        resolved = resolve_settings(["worker_quiescing"], scope=resolved_overlay_name("my-overlay"))["worker_quiescing"]
        assert (resolved.value, resolved.scope) == (False, "my-overlay")
        assert get_effective_settings("my-overlay").worker_quiescing is False

    def test_empty_overlay_scope_is_still_a_no_op(self) -> None:
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        assert ConfigSetting.objects.count() == 0
        assert get_effective_settings().worker_quiescing is False


class TestOverrideReadSignalsOnRealFailure(TestCase):
    """The DB override read never SILENTLY empties the tier on a REAL error (P1-B).

     ``load_global_rows`` / ``load_overlay_rows`` return ``({}, False)`` — an EMPTY tier that
     was read cleanly — only for genuine bootstrap states (missing table, DB not ready). A
     real read fault returns ``({}, True)``: the rows are equally empty, but the second
     element says teatree could not determine what the tier held, which is what stops the
     ``autonomy`` / ``require_human_approval_to_merge`` gates resolving to shipped defaults.
    The loud ERROR log + traceback is retained on top, for operator monitoring.
    """

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_bootstrap_missing_table_error_is_a_silent_no_op(self) -> None:
        # A pre-migration / missing-table read while the app registry is NOT ready is the
        # legitimate bootstrap no-op: {} and NO error log. `django_is_ready` is patched
        # False to model the genuine bootstrap state (this TestCase has Django set up).
        with (
            mock.patch("teatree.config.override_reader.django_is_ready", return_value=False),
            mock.patch.object(
                ConfigSetting.objects,
                "overrides_for_scope",
                side_effect=database_failure(UNDEFINED_TABLE, 'relation "teatree_config_setting" does not exist'),
            ),
            self.assertNoLogs("teatree.config", level="ERROR"),
        ):
            assert load_global_rows() == ({}, False)

    def test_app_registry_not_ready_error_is_always_silent(self) -> None:
        # AppRegistryNotReady is an unambiguous bootstrap state — silent regardless of the
        # readiness predicate (it is the very signal the predicate reads as not-ready).
        with (
            mock.patch.object(
                ConfigSetting.objects, "overrides_for_scope", side_effect=AppRegistryNotReady("apps not ready")
            ),
            self.assertNoLogs("teatree.config", level="ERROR"),
        ):
            assert load_global_rows() == ({}, False)

    def test_runtime_operational_error_is_logged_loud_not_silent(self) -> None:
        # THE fix: an OperationalError raised while the app registry IS ready (a lock timeout,
        # a deadlock, a mid-session drop) is a RUNTIME fault, not a bootstrap no-op — it
        # still degrades to {} but MUST be signalled loud, else the operator's DB-override
        # tier (autonomy, per-overlay mode, worker_quiescing) silently reverts to defaults.
        with (
            mock.patch("teatree.config.override_reader.django_is_ready", return_value=True),
            mock.patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=database_failure()),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            # ``({}, True)`` — empty rows AND "this scope could not be read". The
            # loud log is retained; what changed is that the caller can now tell this apart
            # from a healthy read of an empty tier.
            assert load_global_rows() == ({}, True)
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)

    def test_runtime_programming_error_is_logged_loud_not_silent(self) -> None:
        # ProgrammingError shares the runtime-vs-bootstrap distinction with OperationalError.
        with (
            mock.patch("teatree.config.override_reader.django_is_ready", return_value=True),
            mock.patch.object(
                ConfigSetting.objects, "overrides_for_scope", side_effect=ProgrammingError("relation gone")
            ),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            # ``({}, True)`` — empty rows AND "this scope could not be read". The
            # loud log is retained; what changed is that the caller can now tell this apart
            # from a healthy read of an empty tier.
            assert load_global_rows() == ({}, True)
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)

    def test_runtime_operational_error_on_overlay_read_is_logged_loud(self) -> None:
        # The per-overlay reader shares the runtime-vs-bootstrap distinction.
        with (
            mock.patch("teatree.config.override_reader.django_is_ready", return_value=True),
            mock.patch.object(ConfigSetting.objects, "exclude", side_effect=database_failure()),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            assert load_overlay_rows("my-overlay") == (OverlayRows({}, {}), True)
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)

    def test_real_read_error_is_logged_loud_not_silent(self) -> None:
        # A genuine read bug (not a bootstrap state) degrades to {} but is SIGNALLED loud —
        # never a silent empty override tier that fails OPEN on the safety gates.
        with (
            mock.patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=RuntimeError("corrupt read")),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            # ``({}, True)`` — empty rows AND "this scope could not be read". The
            # loud log is retained; what changed is that the caller can now tell this apart
            # from a healthy read of an empty tier.
            assert load_global_rows() == ({}, True)
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)

    def test_real_read_error_signals_through_effective_settings(self) -> None:
        # End to end: a real read failure surfaces loud (ERROR) rather than silently
        # resolving the safety gates to their fail-open defaults with no trace.
        with (
            mock.patch.object(ConfigSetting.objects, "overrides_for_scope", side_effect=RuntimeError("corrupt read")),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            get_effective_settings()
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)

    def test_overlay_read_real_error_is_logged_loud(self) -> None:
        # The per-overlay reader shares the same signal-on-real-failure contract.
        with (
            mock.patch.object(ConfigSetting.objects, "exclude", side_effect=RuntimeError("corrupt read")),
            self.assertLogs("teatree.config", level="ERROR") as captured,
        ):
            assert load_overlay_rows("my-overlay") == (OverlayRows({}, {}), True)
        assert any("FAILED unexpectedly" in r.getMessage() for r in captured.records)


class TestTheTierSeamsAreTheOneReader(TestCase):
    """``read_setting_layers`` / ``env_setting_overrides`` are public for ONE reason.

    ``get_effective_settings`` FOLDS the tiers into a ``UserSettings``; ``config.provenance``
    WALKS the same two seams to say which tier supplied a value. A second reader on either
    side would be a second resolution path, and the value shown and the tier credited for it
    could then disagree — so each seam's own answer is pinned here, together with the fold
    agreeing with it.
    """

    def test_the_two_db_scopes_come_back_separately(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        ConfigSetting.objects.set_value("provision_max_concurrency", 7, scope="demo")
        global_rows, overlay_rows = read_setting_layers("demo").db_rows
        assert (global_rows["provision_max_concurrency"], overlay_rows["provision_max_concurrency"]) == (4, 7)

    def test_one_request_reads_the_layers_once(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        with request_scope():
            first = read_setting_layers("")
            with mock.patch("teatree.config.resolution.load_global_rows") as read_again:
                assert read_setting_layers("") is first
        read_again.assert_not_called()

    def test_an_unnamed_overlay_sees_no_overlay_rows(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 7, scope="demo")
        _global_rows, overlay_rows = read_setting_layers("").db_rows
        assert "provision_max_concurrency" not in overlay_rows

    def test_the_fold_serves_what_the_layers_say_wins(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        global_rows, _overlay_rows = read_setting_layers("").db_rows
        assert get_effective_settings().provision_max_concurrency == global_rows["provision_max_concurrency"]

    def test_an_unset_env_contributes_nothing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            assert "provision_max_concurrency" not in env_setting_overrides()

    def test_a_t3_variable_is_read_under_its_flat_key_and_beats_a_stored_row(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "stored-skill")
        with mock.patch.dict(os.environ, {"T3_REVIEW_SKILL": "env-skill"}):
            assert env_setting_overrides()["review_skill"] == get_effective_settings().review_skill == "env-skill"
