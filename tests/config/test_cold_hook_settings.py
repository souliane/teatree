# test-path: cross-cutting
"""``COLD_HOOK_SETTINGS`` registers every pre-Django cold-hook setting (config-unify PR2).

The no-silent-drop fitness guard. The cold hook layer reads a set of global
``[teatree]`` keys before any Django bootstrap — gate kill-switches via
``teatree_settings.teatree_bool_setting`` (config-unify PR3/PR4 flipped it onto
the DB store, TOML-fallback). The TOML->DB import used to walk only
``OVERLAY_OVERRIDABLE_SETTINGS``, so these keys were dropped on import and would
reset to their in-code defaults the moment the cold reader is flipped onto the DB
store. These tests MECHANICALLY enumerate the live cold-read sites and assert each
key has a registered home, so a new hook gate flag or budget added without a
``COLD_HOOK_SETTINGS`` entry turns the suite red — the guard against the lossy
cutover recurring.
"""

import dataclasses
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import teatree_settings
from teatree.config import (
    COLD_HOOK_SETTINGS,
    COLD_SETTINGS,
    OVERLAY_OVERRIDABLE_SETTINGS,
    SETTING_HOMES,
    ColdHookSetting,
    SettingHome,
    UserSettings,
)
from teatree.config.setting_parsers import _parse_strict_bool, _parse_strict_int

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOK_SCRIPTS = _REPO_ROOT / "hooks" / "scripts"

# ``teatree_bool_setting("x")`` / ``_teatree_bool_setting("x")`` / the fail-loud
# ``_loud`` variant — the shared cold ``[teatree] <flag>`` boolean adapters. A call
# captures the flag's exact key. The ``_loud`` suffix is part of the pattern because a
# name-then-``(`` shape silently excluded the only reader using it, and an excluded
# reader's key reads here as no reader at all.
_BOOL_FLAG_CALL = re.compile(r"(?:_)?teatree_bool_setting(?:_loud)?\(\s*[\"']([a-z0-9_]+)[\"']")


def _toml_home_user_settings_fields() -> set[str]:
    """The TOML-home ``UserSettings`` fields (e.g. ``mr_reminder``).

    Cold readers consult these too, but they have a recognised TOML home under the
    partition, so they are intentionally NOT in ``COLD_HOOK_SETTINGS``.
    """
    return {key for key, home in SETTING_HOMES.items() if home is SettingHome.TOML}


def _recognised_homes() -> set[str]:
    """Every registry a cold-read ``[teatree]`` key may legitimately live in.

    ``COLD_SETTINGS`` holds the cold keys the CLI reads as well as the hooks, so it is a home as much
    as ``COLD_HOOK_SETTINGS``.
    """
    return (
        set(COLD_HOOK_SETTINGS)
        | set(COLD_SETTINGS)
        | set(OVERLAY_OVERRIDABLE_SETTINGS)
        | _toml_home_user_settings_fields()
    )


def _enumerate_cold_bool_flags() -> set[str]:
    """Every ``[teatree]`` gate flag read cold via the bool adapter, across the hook leaves."""
    keys: set[str] = set()
    for script in _HOOK_SCRIPTS.rglob("*.py"):
        keys.update(_BOOL_FLAG_CALL.findall(script.read_text(encoding="utf-8")))
    return keys


def test_enumeration_is_not_vacuous() -> None:
    flags = _enumerate_cold_bool_flags()
    assert _HOOK_SCRIPTS.is_dir()
    assert "skill_loading_gate_enabled" in flags
    assert flags


def test_every_cold_bool_flag_has_a_registered_home() -> None:
    # The recurrence guard: a new ``teatree_bool_setting("new_gate_enabled")`` added
    # without a COLD_HOOK_SETTINGS entry (and not a recognised TOML-home field) is
    # an unregistered cold-hook key that the import would silently drop.
    unregistered = sorted(_enumerate_cold_bool_flags() - _recognised_homes())
    assert unregistered == [], f"cold-hook gate flags with no registered home: {unregistered}"


def test_cold_bool_flag_defaults_match_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(teatree_settings, "_cold_db_bool", lambda _name: None)
    for key, entry in {**COLD_SETTINGS, **COLD_HOOK_SETTINGS}.items():
        if isinstance(entry.default, bool) and key in _enumerate_cold_bool_flags():
            assert teatree_settings.teatree_bool_setting(key) is entry.default, key


def test_every_gate_stays_armed_when_the_registry_cannot_import() -> None:
    real_import = teatree_settings.import_module

    def unreadable_registry(name: str) -> object:
        if name == "teatree.config.registries":
            raise ModuleNotFoundError(name)
        return real_import(name)

    names = sorted(key for key in COLD_HOOK_SETTINGS if key.endswith("_gate_enabled"))
    assert names == [
        "foreign_branch_push_gate_enabled",
        "out_of_band_merge_gate_enabled",
        "raw_pid_kill_gate_enabled",
        "skill_loading_gate_enabled",
    ]
    with (
        patch.object(teatree_settings, "_cold_db_bool", return_value=None),
        patch.object(teatree_settings, "import_module", side_effect=unreadable_registry),
    ):
        assert all(teatree_settings.teatree_bool_setting(name) for name in names)


def test_cold_hook_settings_disjoint_from_overridable_registry() -> None:
    # A key cannot have two homes: the cold-hook keys are exactly the ones the
    # overridable (DB-home) registry does NOT carry.
    overlap = set(COLD_HOOK_SETTINGS) & set(OVERLAY_OVERRIDABLE_SETTINGS)
    assert overlap == set(), f"cold-hook keys must not also be overridable settings: {sorted(overlap)}"


def test_cold_hook_keys_are_not_user_settings_fields() -> None:
    # These are hook-leaf gate flags / budgets with no dataclass field — distinct
    # from the TOML-home ``UserSettings`` fields the cold readers also consult.
    fields = {f.name for f in dataclasses.fields(UserSettings)}
    overlap = sorted(set(COLD_HOOK_SETTINGS) & fields)
    assert overlap == [], f"cold-hook keys must not be UserSettings fields: {overlap}"


def test_every_cold_hook_setting_is_global_scope() -> None:
    non_global = sorted(k for k, s in COLD_HOOK_SETTINGS.items() if s.scope != "")
    assert non_global == [], f"cold-hook settings must resolve from the GLOBAL scope: {non_global}"


def test_each_default_round_trips_through_its_parser() -> None:
    # The registered default must be a valid, type-correct value for its parser —
    # the same parser the import coerces a stored value through.
    for key, setting in COLD_HOOK_SETTINGS.items():
        assert setting.parse(setting.default) == setting.default, key


def test_parsers_match_the_declared_default_type() -> None:
    for key, setting in COLD_HOOK_SETTINGS.items():
        if isinstance(setting.default, bool):
            assert setting.parse is _parse_strict_bool, f"{key} bool default needs the strict bool parser"
        else:
            assert isinstance(setting.default, int)
            assert setting.parse is _parse_strict_int, f"{key} int default needs the strict int parser"


def test_dataclass_is_frozen() -> None:
    setting = COLD_HOOK_SETTINGS["foreign_branch_push_gate_enabled"]
    assert isinstance(setting, ColdHookSetting)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setting.default = False  # ty: ignore[invalid-assignment] — assert the assignment raises.
