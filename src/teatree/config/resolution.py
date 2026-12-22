"""Effective-settings resolution — the DB-home partition + env.

``get_effective_settings`` (the single resolver both the active-overlay and
named-overlay paths share) and ``LOOP_CADENCE_SECONDS``. Split out of the package module
for the module-health LOC cap; re-exported from ``teatree.config``.

The partition: every ``UserSettings`` field has exactly one home (see
``config/homes.py``). The per-install file config tier was removed, so every field
is DB-home. A DB-home field's OVERRIDE tiers are the ``ConfigSetting`` store
(``_db_setting_overrides``:
global rows then the active overlay's rows on top) + ``T3_*`` env ONLY. A DB-home
key mistakenly placed in the DB overlays-registry entry (the ``[overlays.<name>]``
table in ``config.raw``) is NOT one of its homes, so it is dropped on read
(``drop_db_home_overlay_keys``). The DB read is fail-safe (an absent/empty table or
unconfigured Django yields no overrides) so an empty table resolves every DB-home
field to its shipped default.

Beneath every override sits the DEFAULTS base: the DECLARATION itself — the
``UserSettings`` dataclass default, or the registry entry for a key with no field.
``config/defaults.toml`` is not a tier: it is RENDERED from those declarations
(``config/declared_defaults.py``), so reading it back would be a second authority that
can only agree or be a bug. Nothing here imports ``schema``: ``teatree.config``'s package
init imports this module and the cold hook path imports that package, so a pydantic read
would put ~110ms on every hook invocation.
"""

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import teatree.config as _facade
from teatree.config.cross_key_consistency import HARNESS_KEY, PROVIDER_KEY, shipped_provider_under
from teatree.config.declaration import stored_form
from teatree.config.derived_fields import derived_fields
from teatree.config.discovery import _active_overlay_entry
from teatree.config.env_overrides import env_setting_overrides
from teatree.config.homes import DERIVED_FIELDS
from teatree.config.known_settings import SETTING_ENTRIES
from teatree.config.overlay_code_defaults import overlay_code_defaults
from teatree.config.override_reader import GLOBAL_SCOPE_LABEL, OVERLAY_SCOPE_LABEL, load_global_rows, load_overlay_rows
from teatree.config.setting_layers import SettingLayers, apply_structured_settings, drop_db_home_overlay_keys
from teatree.config.setting_registries import OVERLAY_OVERRIDABLE_SETTINGS
from teatree.config.settings import OverlayEntry, UserSettings
from teatree.request_cache import cached_per_request
from teatree.utils.overlay_pin import pinned_overlay_name

_logger = logging.getLogger("teatree.config")

LOOP_CADENCE_SECONDS = 720

# The structured nested settings: stored as a JSON
# dict ConfigSetting, NOT a scalar. ``_coerce_setting_rows`` SKIPS them — a bare dict
# cannot flat-replace the dataclass field — and ``get_effective_settings`` resolves
# them bespoke from the raw row layers (``setting_layers.apply_structured_settings``):
# ``mr_reminder`` highest-layer-wins.
_BESPOKE_STRUCTURED_FIELDS: frozenset[str] = frozenset({"mr_reminder"})

#: Sentinel for "no declaration owns this key at all" — never equals a real value, so a
#: seed/import of such a key is always written, and a provenance walk can tell a key whose
#: declared default IS ``None`` from one that has no declared default.
NO_EFFECTIVE_DEFAULT: object = object()


def effective_default(key: str) -> object:
    """The value *key* resolves to with NO DB row / env override — the ONE default authority.

    The single source the seed-skip (``config_setting seed``), the import-skip
    (``config_interchange.migration``), and the resolver all agree on, so a row equal to it is
    provably redundant: writing it and clearing it resolve to the SAME value.

    Answered from the DECLARATION that states it: a ``UserSettings`` field from the
    dataclass (the two structured fields in the stored dict form a row holds), every other
    key from its registry entry. ``defaults.toml`` is not consulted — it is RENDERED from
    these same declarations (``config/declared_defaults.py``), so reading it back would be
    a second authority that can only ever agree or be a bug.

    Returns a never-equal sentinel for a key no declaration owns, so its seed/import is
    always written.
    """
    field_default = getattr(UserSettings(), key, NO_EFFECTIVE_DEFAULT)
    if field_default is not NO_EFFECTIVE_DEFAULT:
        return stored_form(field_default)
    entry = SETTING_ENTRIES.get(key)
    return NO_EFFECTIVE_DEFAULT if entry is None else entry.default


class EffectiveSettingsUnreadError(RuntimeError):
    """A scope needed to resolve effective settings could not be read."""


def get_effective_settings(
    overlay_name: str | None = None,
    *,
    apply_env: bool = False,
    only_keys: frozenset[str] | None = None,
    confirmed: bool = False,
) -> UserSettings:
    """Return the user settings under the DB-home partition + env.

    Every ``UserSettings`` field has exactly ONE home (see ``config/homes.py``).
    The per-install file config tier was removed, so every field is DB-home. A
    DB-home field resolves, first match wins:

        env -> DB(overlay scope) -> DB(global scope) -> overlay code default -> declared default.

    ``T3_*`` env var, then the ``ConfigSetting`` store (overlay-scope row, then
    global-scope row), then — for a key promoted to an overlay code default
    (``overlay_code_defaults``) — the active overlay's ``OverlayConfig`` value, and
    finally the dataclass default the field DECLARES, which is the resolver base. A
    value for the field in the DB overlays-registry entry (its ``[overlays.<name>]``
    table in ``config.raw``) is NOT one of its homes and is dropped on read. Both
    default tiers are DEFAULTS, so they sit below every DB / env override.

    The per-overlay overlays-registry override layer is filtered by home
    (``setting_layers.drop_db_home_overlay_keys`` / ``toml_home``) so a ``[overlays.<name>]``
    value for a DB-home key never leaks in: every such key is dropped with a loud
    WARN. That home filter governs a field's OVERRIDE tier and is orthogonal to the
    TOML default tier, which is a shipped base under every field. The DB read fails
    safe to ``{}`` whenever Django is not
    configured or the table does not exist yet, so an empty table resolves every
    DB-home field to its shipped default.

    The DB tier has TWO scopes: a GLOBAL ``ConfigSetting`` row (``scope=""``)
    applies to every overlay, and an OVERLAY-scoped row (``scope=<overlay name>``)
    applies to that overlay alone. The resolver layers global rows first, then the
    active overlay's rows on top — so an overlay-scoped DB row beats a global DB
    row.

    The active overlay is resolved via ``T3_OVERLAY_NAME`` first (matches
    ``get_overlay()``), then cwd-based discovery, then the single
    installed overlay.

    ``overlay_name`` resolves a SPECIFIC named overlay instead of the active
    one — the loop's scanner-builders fan out over every registered overlay,
    not just the session's, and a per-session ``T3_*`` opinion must not be
    smeared across all of them, so that mode drops the env layer by default; the
    DB tier and the per-overlay ``[overlays.<name>]`` overrides run identically. This is
    the single resolver both paths share.

    ``apply_env`` re-arms the env layer for a named overlay. A caller that named
    the overlay because the WORK named it — not because it is fanning out — is
    still the operator's one session, and dropping the layer there silently
    retires every ``T3_*`` override for that read, in the permissive direction as
    readily as the restrictive one.

    To make an additional setting DB-overridable, add it to
    ``OVERLAY_OVERRIDABLE_SETTINGS`` (the DB-home registry) or
    ``ENV_SETTING_OVERRIDES`` (env); the resolver picks it up generically via
    ``dataclasses.replace``. The one non-generic field is the nested structured
    table ``mr_reminder`` (``_BESPOKE_STRUCTURED_FIELDS``): it is
    stored as a JSON dict, so ``_coerce_setting_rows`` skips it and
    ``setting_layers.apply_structured_settings`` rebuilds the dataclass from the raw row
    layers (TOML default, DB global, DB overlay) — ``mr_reminder`` highest-layer-wins.
    """
    resolved, degraded = _effective_settings(overlay_name, apply_env=apply_env, only_keys=only_keys)
    if confirmed and degraded:
        msg = f"settings could not be read for the {', '.join(sorted(degraded))} scope"
        raise EffectiveSettingsUnreadError(msg)
    return resolved


@cached_per_request
def _effective_settings(
    overlay_name: str | None, *, apply_env: bool, only_keys: frozenset[str] | None
) -> tuple[UserSettings, frozenset[str]]:
    config = _facade.load_config()
    base = config.user
    if overlay_name is not None:
        overrides = _overlay_overrides_by_name(overlay_name)
    else:
        active = _active_overlay_entry()
        overrides = dict(active.overrides) if active is not None else {}
    # The partition: every ``[overlays.<name>]`` value for a DB-home key is dropped
    # on read (that field's authoritative override tier is the DB store below). The drop
    # is LOUD (never silent) so an operator who set a DB-home key in their
    # overlays-registry entry is told the value had no effect.
    resolved_overlay = resolved_overlay_name(overlay_name)
    overrides = drop_db_home_overlay_keys(overrides, resolved_overlay)
    layers = read_setting_layers(resolved_overlay, only_keys=only_keys)
    # The overlay-code-default tier: promoted constants the active overlay
    # supplies, layered BELOW every DB / env override (a row overrides) and ABOVE the
    # shipped TOML default (with no row the code default wins).
    code_defaults = overlay_code_defaults(resolved_overlay)
    overrides.update(layers.global_db)
    overrides.update(layers.overlay_db)
    if overlay_name is None or apply_env:
        overrides.update(env_setting_overrides())
    defaults_base = base
    layered = {**code_defaults, **overrides}
    settings = defaults_base if not layered else replace(defaults_base, **layered)
    resolved = apply_structured_settings(settings, layers.db_rows)
    if PROVIDER_KEY not in layered:
        provider = shipped_provider_under(resolved.agent_harness, resolved.agent_harness_provider)
        resolved = replace(resolved, agent_harness_provider=provider)
    derived = derived_fields(resolved_overlay) if only_keys is None or only_keys & DERIVED_FIELDS else {}
    return (replace(resolved, **derived) if derived else resolved), layers.degraded_scopes


def get_effective_setting(key: str, overlay_name: str | None = None) -> object:
    """Resolve one key without parsing unrelated stored rows."""
    dependencies = {key}
    if key == PROVIDER_KEY:
        dependencies.add(HARNESS_KEY)
    return getattr(get_effective_settings(overlay_name, only_keys=frozenset(dependencies)), key, None)


@cached_per_request
def read_setting_layers(overlay_name: str, *, only_keys: frozenset[str] | None = None) -> SettingLayers:
    """Read both persisted tiers and their source scopes once.

    Public because it is the ONE place the persisted tiers are read: the resolver folds
    them into a ``UserSettings``, and ``config.provenance`` walks the same tiers to say
    WHICH one supplied a value. A second reader would be a second resolution path.
    """
    global_rows, global_degraded = load_global_rows()
    overlay, overlay_degraded = load_overlay_rows(overlay_name)
    if only_keys is not None:
        global_rows = {key: value for key, value in global_rows.items() if key in only_keys}
        overlay = replace(overlay, rows={key: value for key, value in overlay.rows.items() if key in only_keys})
    db_rows = (global_rows, overlay.rows)
    global_db, overlay_db = (_coerce_setting_rows(rows) for rows in db_rows)
    degraded = frozenset(
        label
        for label, failed in ((GLOBAL_SCOPE_LABEL, global_degraded), (OVERLAY_SCOPE_LABEL, overlay_degraded))
        if failed
    )
    return SettingLayers(db_rows, global_db, overlay_db, overlay_scopes=overlay.scopes, degraded_scopes=degraded)


def _active_overlay_overrides() -> dict[str, Any]:
    """Per-overlay overrides for the active overlay, with the DB + env layers applied.

    Precedence (later wins): per-overlay overlays-registry override -> DB tier ->
    env. Retained as the composed helper for the public re-export;
    :func:`get_effective_settings` layers the same tiers inline so the
    named-overlay path can skip the env layer.
    """
    active = _active_overlay_entry()
    overrides: dict[str, Any] = dict(active.overrides) if active is not None else {}
    overrides = drop_db_home_overlay_keys(overrides, resolved_overlay_name(None))
    overrides.update(_db_setting_overrides(resolved_overlay_name(None)))
    overrides.update(env_setting_overrides())
    return overrides


def resolved_overlay_name(overlay_name: str | None) -> str:
    """The overlay name whose per-overlay DB rows the resolver should layer.

    For the named-overlay path this is the explicit ``overlay_name``; for the
    active-overlay path it is ``T3_OVERLAY_NAME`` if set, then the cwd/single
    discovered overlay — the same active-overlay resolution the per-overlay
    overlays-registry layer uses, so the DB scope and the overlays-registry layer
    always agree on which overlay is active. ``""`` (no resolvable overlay) means
    only the global DB scope applies.
    """
    if overlay_name is not None:
        return overlay_name
    env_name = pinned_overlay_name()
    if env_name:
        return env_name
    active = _active_overlay_entry()
    return active.name if active is not None else ""


def _db_setting_overrides(overlay_name: str = "") -> dict[str, Any]:
    """The ``ConfigSetting`` DB-home tier — global then per-overlay, layered.

    The composed reader (global then *overlay_name* on top, later wins). Kept for
    callers that want the merged value without distinguishing the scope.
    See :func:`_db_global_overrides` / :func:`_db_overlay_overrides`.
    """
    return {**_db_global_overrides(), **_db_overlay_overrides(overlay_name)}


def _db_global_overrides() -> dict[str, Any]:
    """Coerced ``{field: value}`` for every GLOBAL-scope (``scope=""``) DB-home row.

    The DB twin of the global ``[teatree]`` table: applies to every overlay. See
    :func:`_coerce_setting_rows` for the type coercion and the loud-on-corruption rule.
    """
    return _coerce_setting_rows(load_global_rows()[0])


def _db_overlay_overrides(overlay_name: str = "") -> dict[str, Any]:
    """Coerced ``{field: value}`` for the active overlay's DB-home rows.

    The DB twin of a per-overlay ``[overlays.<name>]`` override: a deliberate
    per-overlay opinion that beats the global DB row. The overlay scope is matched canonical-alias-tolerantly (a
    request for ``teatree`` also reads the ``t3-teatree`` entry-point overlay's
    rows and vice versa) so a row written under either spelling resolves.
    """
    return _coerce_setting_rows(load_overlay_rows(overlay_name)[0].rows)


def _coerce_setting_rows(rows: Mapping[str, Any]) -> dict[str, Any]:
    """Coerce a ``{key: stored value}`` table via the DB-home parser registry.

    Shared by every tier that arrives in stored form: the ``ConfigSetting`` rows of
    both scopes AND the shipped ``defaults.toml`` table — ``defaults.toml`` is written
    in exactly the ``config_setting export``/``import`` shape, so one coercer keeps the
    defaults tier and the override tiers provably type-identical.

    Returns ``{field: coerced}`` for every key that is a registered
    ``OVERLAY_OVERRIDABLE_SETTINGS`` (= DB-home) field; unknown / non-DB keys are
    dropped so neither a stray row nor a cold-hook-only ``defaults.toml`` key ever
    mutates the resolved settings.

    A per-row parser failure means a stored value is invalid for its setting's
    type (an out-of-enum value, a quoted ``"false"`` for a bool). Write-time
    validation (``config_setting set``) means such a row can only exist via
    out-of-band corruption — so it is raised LOUD with the offending key named,
    never swallowed back to the default with no signal.
    """
    overrides: dict[str, Any] = {}
    for key, value in rows.items():
        if key in _BESPOKE_STRUCTURED_FIELDS:
            continue  # resolved bespoke in get_effective_settings (dict -> dataclass + merge)
        parser = OVERLAY_OVERRIDABLE_SETTINGS.get(key)
        if parser is None:
            continue
        try:
            coerced = parser(value)
        except (ValueError, TypeError, AttributeError) as exc:
            msg = f"Invalid stored ConfigSetting value for {key!r}: {exc}"
            raise ValueError(msg) from exc
        overrides[key] = coerced
    return overrides


def _overlay_overrides_by_name(overlay_name: str) -> dict[str, Any]:
    """Per-overlay overrides for a NAMED overlay (no env layer — see caller).

    The match is canonical-alias-tolerant: a request for the short alias
    ``teatree`` resolves the ``t3-``-prefixed entry-point overlay's
    ``[overlays.t3-teatree]`` overrides, and vice versa. ``ticket.overlay``
    and ``infer_overlay_for_url`` return the entry-point name while older
    rows / configs may carry the bare alias; an exact-name-only match would
    silently drop the per-overlay values (and an autonomous overlay would
    resolve to ``babysit``).
    """
    canonical = OverlayEntry.canonical_overlay_name(overlay_name)
    for entry in _facade.discover_overlays():
        if not entry.overrides:
            continue
        if entry.name == overlay_name or OverlayEntry.canonical_overlay_name(entry.name) == canonical:
            return dict(entry.overrides)
    return {}


def worker_is_quiescing() -> bool:
    """True when the worker is draining for a deploy — admit NO new claims (read at the claim chokepoint only)."""
    return get_effective_settings().worker_quiescing
