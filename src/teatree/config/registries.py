"""DB-home registry + cold-setting config keys (the non-``UserSettings`` DB tier).

Three families of DB-home config that live OUTSIDE the ``UserSettings`` dataclass
partition (``config/homes.py``), each declared beside the ``GROUP_PATH`` it renders
under:

*   :data:`REGISTRY_SETTINGS` — the ``overlays`` definition registry (consumed by
    ``discover_overlays`` and every ``raw["overlays"]`` reader), the ``e2e_repos``
    registry (``load_e2e_repos``). Each is stored as ONE JSON-dict ``ConfigSetting``
    row and injected into ``config.raw`` by ``loader._inject_db_registries``, so every
    existing ``config.raw[...]`` reader is untouched.

*   :data:`COLD_SETTINGS` — the customer/brand codename lists, the ``[agent]`` spawn
    tables, and a handful of tunables that the pre-Django hook layer reads DIRECTLY
    from the canonical config DB via ``config.cold_reader.read_setting`` (never
    injected into ``config.raw``, never a ``UserSettings`` field). These carry
    customer codenames; the DB store is PRIVATE to the operator, so they belong in
    the DB exactly like every other setting — the leak surface is the ``export``
    path (``SECRET_SETTINGS`` guards it), not the storage.

*   :data:`COLD_HOOK_SETTINGS` — the hook-leaf gate kill-switches and integer budgets
    the cold layer reads through ``cold_reader`` BEFORE any Django bootstrap. No
    dataclass field either.

All three share ONE entry shape, :class:`ColdHookSetting`, so every key with no
``UserSettings`` field declares its parser AND its shipped default in the same place:
the ``defaults.toml`` renderer reads one declaration rather than three.

``config_setting set`` / ``get`` resolve key-ness through ``known_settings``, which
unions these three with ``OVERLAY_OVERRIDABLE_SETTINGS``, so an admin cannot stash a
row no reader would consult. These keys are deliberately NOT in
``OVERLAY_OVERRIDABLE_SETTINGS`` (the ``UserSettings`` partition), so the resolver's
``_coerce_setting_rows`` ignores them and they never masquerade as a settings field.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from teatree.config.agent_enums import AgentHarness
from teatree.config.agent_spawn import InvalidAgentConfigError, parse_phase_harness_entry, parse_skill_models
from teatree.config.declaration import Category
from teatree.config.operator_oauth_apps import parse_operator_oauth_apps
from teatree.config.repos_row import REPOS_SETTING, parse_row
from teatree.config.setting_parsers import _parse_strict_bool, _parse_strict_str

#: What a cold setting stores — the JSON/TOML shapes its parser accepts and returns.
#: Element types stay open so a default is assignable to the renderer's own stored-value
#: union; ``dict`` and ``list`` are invariant, and no reader consumes the narrower form.
type ColdSettingValue = bool | int | str | list[object] | dict[str, Any]

VERIFICATION_PHASES: frozenset[str] = frozenset({"reviewing", "requesting_review", "testing"})

# The verification phases stay on the trusted harness even when the configured one is another.
_VERIFIER = AgentHarness.CLAUDE_SDK.value
_SHIPPED_STAGE_MODELS = {
    "planning": "frontier",
    "debugging": "frontier",
    "reviewing": "frontier",
    "architectural_review": "frontier",
    "coding": "balanced",
    "retro": "balanced",
    "testing": "balanced",
    "shipping": "balanced",
    "coordinating": "balanced",
    "requesting_review": "cheap",
    "ticket_assessing": "cheap",
    "docs_refresh": "cheap",
}


def _parse_registry_dict(raw: object) -> dict[str, Any]:
    """Validate a registry value is a table and return it (stored verbatim as JSON)."""
    if not isinstance(raw, dict):
        msg = f"Invalid registry value {raw!r}; expected a JSON/TOML table"
        raise TypeError(msg)
    return cast("dict[str, Any]", raw)


def _parse_repos_row(raw: object) -> dict[str, Any]:
    value = _parse_registry_dict(raw)
    parse_row(value)
    return value


def _parse_agent_skill_models(raw: object) -> dict[str, list[object]]:
    value = _parse_registry_dict(raw)
    parse_skill_models(value)
    return cast("dict[str, list[object]]", value)


def _parse_agent_stage_models(raw: object) -> dict[str, Any]:
    value = _parse_registry_dict(raw)
    for phase, choice in value.items():
        if not isinstance(choice, dict) or not choice or set(choice) - {"model", "harness"}:
            message = f"agent_stage_models[{phase!r}] must be an object with a model, a harness or both"
            raise InvalidAgentConfigError(message)
        if "model" in choice and not isinstance(choice["model"], str):
            message = f"agent_stage_models[{phase!r}].model must be a string"
            raise InvalidAgentConfigError(message)
        if "harness" in choice:
            parse_phase_harness_entry(str(phase), choice["harness"])
    return value


@dataclass(frozen=True)
class ColdHookSetting:
    """Contract for a pre-Django, DB-home setting with NO ``UserSettings`` field.

    ``parse`` coerces a stored value exactly as the read-side parser does, and
    ``default`` is what the settings tier serves when no row is stored — the SHIPPED
    default, which ``defaults.toml`` renders for a ``Category.DEFAULT`` key. A consumer may narrow that
    further in its own vocabulary, but that reading belongs
    to the call site, never to this tier. ``scope`` is the GLOBAL store scope every one of these resolves from:
    they are NOT per-overlay overridable.
    """

    parse: Callable[[Any], Any]
    default: ColdSettingValue
    scope: str = ""
    help: str = ""
    category: Category = Category.DEFAULT
    stored: object = None


#: Where these keys render in the settings hierarchy — declared HERE, beside the keys
#: they group, so adding one below needs no edit in ``setting_groups``.
REGISTRY_SETTINGS_GROUP_PATH: tuple[str, ...] = ("Registries", "Definitions")

#: The registry whose unreadability makes every configured overlay vanish, so a consumer
#: reading an empty overlay set can tell "unconfigured" from "could not be read".
REGISTRY_OVERLAYS: str = "overlays"


REGISTRY_SETTINGS: dict[str, ColdHookSetting] = {
    REGISTRY_OVERLAYS: ColdHookSetting(
        _parse_registry_dict,
        default={},
        help="per-overlay settings, keyed by overlay name",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "e2e_repos": ColdHookSetting(
        _parse_registry_dict,
        default={},
        help="external repositories containing Playwright test specs and their clone locations",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    REPOS_SETTING: ColdHookSetting(
        _parse_repos_row,
        default={},
        help="the repositories the instance works on, with what it knows about each",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
}

REGISTRY_KEYS: tuple[str, ...] = tuple(REGISTRY_SETTINGS)


# The cold-read DB keys: read straight from the canonical config DB by the hook /
# CLI layer via ``cold_reader.read_setting`` (Django-free), so they are set with
# ``config_setting set`` (validated through the parser here) and never touch a file.
COLD_SETTINGS_GROUP_PATH: tuple[str, ...] = ("Registries", "Agent tables & cold reads")

COLD_SETTINGS: dict[str, ColdHookSetting] = {
    "operator_oauth_apps": ColdHookSetting(
        parse_operator_oauth_apps,
        default={},
        help="each forge people sign in with: its app's client id, callback URL and client-secret entry name",
        stored=dict[str, Any],
        category=Category.SECRET,
    ),
    # ``[agent]`` spawn tables (str->str/bool/int maps) + scalars, read by the
    # dispatch paths (``config.agent_spawn`` / ``model_tiering``) via ``cold_reader``.
    "agent_stage_models": ColdHookSetting(
        _parse_agent_stage_models,
        default={
            phase: {"model": model, **({"harness": _VERIFIER} if phase in VERIFICATION_PHASES else {})}
            for phase, model in _SHIPPED_STAGE_MODELS.items()
        },
        help="per-stage model (a tier or model id) and harness, keyed by lifecycle phase name",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "agent_skill_models": ColdHookSetting(
        _parse_agent_skill_models,
        default={},
        help="per-skill model floor, or an ordered route list of {harness, model, provider?, tier?} fallbacks",
        stored=dict[str, list[object]],
        category=Category.PERSONAL,
    ),
    "agent_tier_models": ColdHookSetting(
        _parse_registry_dict,
        default={
            "frontier": "claude-opus-5-5",
            "balanced": "claude-sonnet-5-5",
            "cheap": "claude-haiku-5-5",
        },
        help="which model each cost tier resolves to",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "agent_pydantic_ai_tier_models": ColdHookSetting(
        _parse_registry_dict,
        default={},
        help="model per tier for the pydantic-ai lane",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "agent_model_context_windows": ColdHookSetting(
        _parse_registry_dict,
        default={},
        help="context window tokens by exact model id for the pydantic-ai lane",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "agent_tier_effort": ColdHookSetting(
        _parse_registry_dict,
        default={"frontier": "xhigh", "balanced": "xhigh", "cheap": "xhigh"},
        help="reasoning effort per cost tier",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    # Per-model price overrides for ``t3 cost`` (model-id substring -> in/out rates).
    "cost_model_prices": ColdHookSetting(
        _parse_registry_dict,
        default={},
        help="price per model, used to cost a run",
        stored=dict[str, Any],
        category=Category.PERSONAL,
    ),
    "agent_honesty_model": ColdHookSetting(
        _parse_strict_str,
        default="",
        help="model used for honesty-critical verification, where over-claiming costs most",
        stored=str,
        category=Category.PERSONAL,
    ),
    "admin_card_channel": ColdHookSetting(
        _parse_strict_str,
        default="",
        help="Slack channel factory-wide admin cards are posted in; empty keeps them in a private chat",
        stored=str,
        category=Category.PERSONAL,
    ),
    # Loop preset + schedule layer: the active weekly-schedule selector and
    # the token-outage auto-engage setting + its re-pointable target preset.
    "active_loop_schedule": ColdHookSetting(
        _parse_strict_str,
        default="",
        help="name of the weekly schedule deciding when the autonomous loops may run",
        stored=str,
    ),
}


def tier_models() -> dict[str, str]:
    return dict(cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default))


def pydantic_ai_tier_models() -> dict[str, str]:
    return dict(cast("dict[str, str]", COLD_SETTINGS["agent_pydantic_ai_tier_models"].default))


def tier_effort() -> dict[str, str]:
    return dict(cast("dict[str, str]", COLD_SETTINGS["agent_tier_effort"].default))


def phase_models() -> dict[str, str]:
    stages = cast("dict[str, dict[str, str]]", COLD_SETTINGS["agent_stage_models"].default)
    return {phase: choice["model"] for phase, choice in stages.items() if "model" in choice}


def phase_harness_defaults() -> dict[str, str]:
    stages = cast("dict[str, dict[str, str]]", COLD_SETTINGS["agent_stage_models"].default)
    return {phase: choice["harness"] for phase, choice in stages.items() if "harness" in choice}


# Disjoint from ``OVERLAY_OVERRIDABLE_SETTINGS`` and from every ``UserSettings``
# field. These keys are read cold from the canonical config DB (via ``cold_reader``)
# by the pre-Django hook leaves; ``config_setting`` get/set/clear handle them as
# part of the unified known-key set (each is folded into ``_ALLOWED_SETTINGS`` by its
# parser), resolving to this in-code default when no DB row exists. A fitness test
# enumerates the live cold-read sites and asserts every one is registered here, so a
# new hook gate flag added without an entry turns the suite red.
COLD_HOOK_SETTINGS_GROUP_PATH: tuple[str, ...] = ("Gates", "Pre-Django hooks")

COLD_HOOK_SETTINGS: dict[str, ColdHookSetting] = {
    "foreign_branch_push_gate_enabled": ColdHookSetting(
        _parse_strict_bool, default=True, help="refuse a push onto a branch another author owns", stored=bool
    ),
    "skill_loading_gate_enabled": ColdHookSetting(
        _parse_strict_bool, default=True, help="refuse a turn that skipped a skill the loader required", stored=bool
    ),
    "out_of_band_merge_gate_enabled": ColdHookSetting(
        _parse_strict_bool, default=True, help="refuse a merge that skipped the recorded review path", stored=bool
    ),
    "raw_pid_kill_gate_enabled": ColdHookSetting(
        _parse_strict_bool, default=True, help="refuse a kill that names a process by a raw pid", stored=bool
    ),
}
