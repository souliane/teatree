"""Field-value coercers for the config override registries.

The strict TOML/JSON coercers (``_parse_strict_*``), the list coercers, the
``T3_*`` env-tier coercers (``_parse_env_*``), and the handover-path default
helper — the value-parsing layer split out of ``teatree.config.settings`` for
the module-health LOC cap. ``settings`` imports these to build
``OVERLAY_OVERRIDABLE_SETTINGS`` / ``ENV_SETTING_OVERRIDES`` and the
``UserSettings`` defaults, so every ``from teatree.config.settings import
_parse_*`` and ``from teatree.config import _parse_*`` path stays valid.

The strict scalar/list coercion rules themselves live in the Django-free
:mod:`teatree.config.value_coercion` module, shared with the pre-Django
``cold_reader`` (config §3d #5); the ``_parse_*`` wrappers here are the
registry-facing entry points (write-time validation + DB-tier read coercion),
binding the hot-path ``accept_numeric_str=True`` policy.
"""

import os
import re
from pathlib import Path

from teatree.config import value_coercion
from teatree.config.extra_headers import listed_headers


def _parse_str_list(raw: object) -> list[str]:
    """Coerce a list-typed overridable setting to ``list[str]``, strictly.

    The single coercer for every list-typed overridable setting, so the write
    path (validation) and the read path (DB-tier coercion) reject a non-list
    scalar identically. See :func:`value_coercion.strict_str_list`.
    """
    return value_coercion.strict_str_list(raw)


def _parse_str_map(raw: object) -> dict[str, str]:
    """A strict ``dict[str, str]``, its order kept."""
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        msg = "expected a JSON/TOML table of names to string values"
        raise TypeError(msg)
    return dict(raw)


def _parse_header_map(raw: object) -> dict[str, str]:
    """A strict ``dict[str, str]`` header map narrowed to the extra-headers allowlist."""
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        msg = "Invalid header map; expected a JSON/TOML table of header names to string values"
        raise TypeError(msg)
    return listed_headers(raw)


_ENV_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_ENV_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


def _parse_env_bool(raw: str) -> bool:
    """Coerce a ``T3_*`` env string to a bool for ``ENV_SETTING_OVERRIDES``.

    Truthy ``1``/``true``/``yes``/``on``, falsy ``0``/``false``/``no``/``off`` —
    case-insensitive. Anything else RAISES, like the ``Mode.parse`` / ``Wip.parse`` enum
    entries beside it: coercing an unrecognised token to ``False`` let a typo
    (``T3_WORKER_QUIESCING=treu``) silently disable the very control the operator was
    reaching for. An EMPTY var raises here too, and :func:`env_pinned_value` reads that
    refusal as no opinion, so clearing an inherited pin falls through to the next tier.
    """
    token = raw.strip().lower()
    if token in _ENV_BOOL_TRUE:
        return True
    if token in _ENV_BOOL_FALSE:
        return False
    accepted = sorted(_ENV_BOOL_TRUE | _ENV_BOOL_FALSE)
    msg = f"Invalid boolean env value {raw!r}; expected one of {accepted} (or clear it to fall through)"
    raise ValueError(msg)


# A default-ON ``T3_*`` env flag: present-and-off-value disables, anything else
# enables. A typo does not silently disable the feature.
def _parse_env_bool_default_on(raw: str) -> bool:
    return raw.strip().lower() not in _ENV_BOOL_FALSE


def _parse_env_str_list(raw: str) -> list[str]:
    """Coerce a ``T3_*`` comma-separated env string to ``list[str]`` for the env tier.

    Splits on commas and trims each token; an empty string (or a string of only
    separators/whitespace) yields ``[]`` — so an empty ``T3_*`` value
    clears the list rather than reading as one empty entry.
    """
    return [token for token in (part.strip() for part in raw.split(",")) if token]


_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_HOST_NAME = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*")
_BARE_ORIGIN = re.compile(rf"https?://({_HOST_LABEL}(?:\.{_HOST_LABEL})*)(?::([0-9]{{1,5}}))?")
_MAX_PORT = 65535


def _parse_env_allowed_hosts(raw: str) -> list[str]:
    """Extra ``ALLOWED_HOSTS`` names from ``FACTORY_ALLOWED_HOSTS``; a wildcard, port, scheme or path is refused."""
    hosts = _parse_env_str_list(raw)
    for host in hosts:
        if not _HOST_NAME.fullmatch(host):
            msg = f"FACTORY_ALLOWED_HOSTS entry {host!r} must be a bare host name (no wildcard, port, scheme or path)"
            raise ValueError(msg)
    return hosts


def _is_bare_origin(origin: str) -> bool:
    match = _BARE_ORIGIN.fullmatch(origin)
    return match is not None and (match.group(2) is None or int(match.group(2)) <= _MAX_PORT)


def _parse_env_csrf_origins(raw: str) -> list[str]:
    """``CSRF_TRUSTED_ORIGINS`` from ``FACTORY_CSRF_TRUSTED_ORIGINS``: each entry exactly ``http(s)://host[:port]``."""
    origins = _parse_env_str_list(raw)
    for origin in origins:
        if not _is_bare_origin(origin):
            msg = (
                f"FACTORY_CSRF_TRUSTED_ORIGINS entry {origin!r} must be http(s)://host[:port] with no wildcard or path"
            )
            raise ValueError(msg)
    return origins


def _parse_env_bool_default_off(raw: str) -> bool:
    """A default-OFF ``T3_*`` env flag: blank is off, a recognised token is honoured, a typo raises."""
    return bool(raw.strip()) and _parse_env_bool(raw)


SESSION_HOURS_DEFAULT = 12


def _parse_env_session_hours(raw: str) -> int:
    """Hours a sign-in lasts, from ``FACTORY_SESSION_HOURS``: blank is the default, else a whole number from 1."""
    token = raw.strip() or str(SESSION_HOURS_DEFAULT)
    if not token.isdecimal() or int(token) < 1:
        msg = f"FACTORY_SESSION_HOURS must be a whole number of hours, at least 1; got {raw!r}"
        raise ValueError(msg)
    return int(token)


def _parse_strict_bool(raw: object) -> bool:
    """Coerce a TOML/JSON value for a bool-typed overridable setting, strictly.

    The single coercer for every bool-typed overridable setting: a quoted
    ``"false"`` / a number / a list raises rather than truthy-coercing via
    ``bool(...)`` (``bool("false") == True``). See
    :func:`value_coercion.strict_bool`.
    """
    return value_coercion.strict_bool(raw)


def _parse_strict_int(raw: object) -> int:
    """Coerce a TOML/JSON value for an int-typed overridable setting, strictly.

    Accepts a real ``int`` and a numeric ``str`` (the hot read tier may store
    ``"5"`` — ``accept_numeric_str=True``); REJECTS a ``bool`` (``int(True) ==
    1``) and a ``float`` rather than truncating. See
    :func:`value_coercion.strict_int`.
    """
    return value_coercion.strict_int(raw, accept_numeric_str=True)


def _parse_strict_float(raw: object) -> float:
    """Coerce a TOML/JSON value for a float-typed overridable setting, strictly.

    Accepts a real ``float``, an ``int`` (a TOML ``25`` for a float setting is
    legitimate), and a numeric ``str``; REJECTS a ``bool`` (``float(True) ==
    1.0``). See :func:`value_coercion.strict_float`.
    """
    return value_coercion.strict_float(raw)


def _parse_strict_str(raw: object) -> str:
    """Coerce a TOML/JSON value for a str-typed overridable setting, strictly.

    Accepts only a real ``str``; REJECTS a ``bool``/``int``/``float``/``list``
    rather than stringifying it via ``str(...)`` (``str(True) == "True"``).
    See :func:`value_coercion.strict_str`.
    """
    return value_coercion.strict_str(raw)


def handover_mirror_path() -> Path:
    """The latest hand-off's mirror, under the data dir the worker container and the host share."""
    explicit = os.environ.get("T3_DATA_DIR")
    if explicit:
        return Path(explicit) / "handover" / "latest.md"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "teatree" / "handover" / "latest.md"
