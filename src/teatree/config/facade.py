"""The names of the ``teatree.config`` package: the DB-home config facade + overlay discovery.

Config concerns are split by cohesion — ``enums`` (the config enums), ``settings`` (dataclasses + override
registries), ``loader`` (``load_config`` + the logging/dir entry points), ``discovery`` (overlay discovery), and
``resolution`` (effective-settings + the per-setting resolvers) — and re-exported here, in this one list. The
package serves them as ``teatree.config.<name>``, so every import and ``patch`` target resolves against that
stable namespace. The submodules reach each other's ``load_config`` / ``discover_*`` through the package at
call-time, which both breaks the import cycle and keeps a single ``patch("teatree.config.<name>")`` honoured by
every internal caller.
"""

from typing import TYPE_CHECKING

from teatree import paths
from teatree.config.agent_enums import AccessRoute, AgentHarness, AgentHarnessProvider
from teatree.config.discovery import (
    _active_overlay_entry,
    _canonical_active_overlay_name,
    _discover_from_manage_py,
    _extract_settings_module,
    _resolve_ep_project_path,
    discover_active_overlay,
    discover_overlays,
)
from teatree.config.e2e_repo import E2ERepo
from teatree.config.feature_flags import DURABLE_GATE_SETTINGS, FEATURE_FLAGS, FeatureFlag, FlagStage, dark_flags
from teatree.config.homes import BOOTSTRAP_ENV_ONLY_SETTINGS, DERIVED_FIELDS, SETTING_HOMES, SettingHome
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.loader import clone_root, default_logging, load_config, load_e2e_repos, worktree_root
from teatree.config.mr_reminder import MrReminderConfig, mr_reminder_from_table, resolve_mr_reminder
from teatree.config.registries import COLD_HOOK_SETTINGS, COLD_SETTINGS, REGISTRY_SETTINGS, ColdHookSetting
from teatree.config.resolution import (
    LOOP_CADENCE_SECONDS,
    _active_overlay_overrides,
    _overlay_overrides_by_name,
    effective_default,
    get_effective_settings,
    worker_is_quiescing,
)
from teatree.config.reviewer_identities import effective_independent_reviewer_identities
from teatree.config.setting_parsers import _parse_env_bool, _parse_str_list, handover_mirror_path
from teatree.config.setting_registries import ENV_SETTING_OVERRIDES, OVERLAY_OVERRIDABLE_SETTINGS, SAFETY_POSTURE_KEYS
from teatree.config.settings import OverlayEntry, TeaTreeConfig, UserSettings
from teatree.path_helpers import get_data_dir

if TYPE_CHECKING:
    from pathlib import Path

    # ``DATA_DIR`` is a PEP 562 lazy re-export below — never bound at runtime, so
    # ``__getattr__`` still runs; see ``teatree.paths`` for why it is lazy.
    DATA_DIR: Path


def __getattr__(name: str) -> object:
    if name == "DATA_DIR":
        return paths.DATA_DIR
    message = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(message)


__all__ = [
    "ALL_KNOWN_CONFIG_SETTINGS",
    "BOOTSTRAP_ENV_ONLY_SETTINGS",
    "COLD_HOOK_SETTINGS",
    "COLD_SETTINGS",
    "DATA_DIR",
    "DERIVED_FIELDS",
    "DURABLE_GATE_SETTINGS",
    "ENV_SETTING_OVERRIDES",
    "FEATURE_FLAGS",
    "LOOP_CADENCE_SECONDS",
    "OVERLAY_OVERRIDABLE_SETTINGS",
    "REGISTRY_SETTINGS",
    "SAFETY_POSTURE_KEYS",
    "SETTING_HOMES",
    "AccessRoute",
    "AgentHarness",
    "AgentHarnessProvider",
    "ColdHookSetting",
    "E2ERepo",
    "FeatureFlag",
    "FlagStage",
    "MrReminderConfig",
    "OverlayEntry",
    "SettingHome",
    "TeaTreeConfig",
    "UserSettings",
    "_active_overlay_entry",
    "_active_overlay_overrides",
    "_canonical_active_overlay_name",
    "_discover_from_manage_py",
    "_extract_settings_module",
    "_overlay_overrides_by_name",
    "_parse_env_bool",
    "_parse_str_list",
    "_resolve_ep_project_path",
    "clone_root",
    "dark_flags",
    "default_logging",
    "discover_active_overlay",
    "discover_overlays",
    "effective_default",
    "effective_independent_reviewer_identities",
    "get_data_dir",
    "get_effective_settings",
    "handover_mirror_path",
    "load_config",
    "load_e2e_repos",
    "mr_reminder_from_table",
    "resolve_mr_reminder",
    "worker_is_quiescing",
    "worktree_root",
]
