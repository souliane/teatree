"""Django-free reader for the DB-home `teatree_config_setting` store (config-unify PR1).

A cold path that reads the `ConfigSetting` override store
(`src/teatree/core/models/config_setting.py`) without booting Django — for the
bash/statusline path that cannot afford a Django import. It imports nothing of
Django (its sibling `cold_db` holds the PostgreSQL plumbing) and nothing of
`teatree.paths`' lazy data-dir resolution.

The typed `ConfigSetting` value readers (`read_setting` + the `bool`/`str`/
`list`/`mapping` coercions + scope-chain reads) live here; the read-only session,
single-row fetch and existence probe live in `cold_db` and the URL in its home, all
re-exported so every existing `cold_reader.<name>` reference keeps resolving here.

Every read fails OPEN to `None` / the setting's declared default — no URL, a fresh
install with no table, a refused connection, or a corrupt value never raises.
"""

import contextlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import import_module
from typing import cast

from teatree.config.cold_db import fetch_one_confirmed, row_exists
from teatree.config.control_database import control_db_url

__all__ = [
    "SettingRead",
    "bool_setting",
    "control_db_url",
    "list_setting",
    "main",
    "mapping_setting",
    "read_setting",
    "read_setting_confirmed",
    "row_exists",
    "str_setting",
]

_GLOBAL_SCOPE = ""


@dataclass(frozen=True)
class SettingRead:
    """One cold read's outcome: the decoded `value`, and whether the store could be READ.

    `readable` is `False` when the read itself failed against a configured store. Confirmed
    ABSENCE — no URL at all, no row — is `readable=True` with a `None`
    value: there was nothing to read, which is a legitimate answer rather than a failure.
    """

    value: object | None
    readable: bool


def read_setting(
    key: str,
    *,
    scope: str = _GLOBAL_SCOPE,
    env: Mapping[str, str] = os.environ,
    db_url: str | None = None,
) -> object | None:
    """Return the decoded value of `(scope, key)`, or `None` on any failure or absence.

    Fails open to `None` for every path: no URL, absent table (fresh
    install), a refused connection, corrupt JSON, and a missing row. A caller that must
    NOT fail open reads through `read_setting_confirmed`, of which this is the value half.
    """
    return read_setting_confirmed(key, scope=scope, env=env, db_url=db_url).value


def read_setting_confirmed(
    key: str,
    *,
    scope: str = _GLOBAL_SCOPE,
    env: Mapping[str, str] = os.environ,
    db_url: str | None = None,
) -> SettingRead:
    """The `(scope, key)` read as a value PLUS whether the store was readable at all.

    The one read both views share, so a fail-open caller and a fail-closed one can never
    disagree about what the store said. Readability travels WITH the value rather than being
    a second probe a caller runs afterwards: under contention, a probe fired microseconds
    after a failed read can succeed and mask it.
    """
    url = db_url if db_url is not None else control_db_url(env)
    if not url:
        return SettingRead(None, readable=True)
    row, ran = fetch_one_confirmed(
        url,
        "SELECT value FROM teatree_config_setting WHERE scope=%s AND key=%s",
        (scope, key),
    )
    if not ran:
        return SettingRead(None, readable=False)
    return SettingRead(None if row is None else row[0], readable=True)


def _read_chain(name: str, scope_chain: Sequence[str], *, db_url: str | None) -> object | None:
    """First scope in `scope_chain` with a stored value wins; `None` if none do."""
    for scope in scope_chain:
        value = read_setting(name, scope=scope, db_url=db_url)
        if value is not None:
            return value
    return None


def _declared_default(name: str) -> object:
    with contextlib.suppress(Exception):
        resolution = import_module("teatree.config.resolution")
        default = resolution.effective_default(name)
        return None if default is resolution.NO_EFFECTIVE_DEFAULT else default
    return None


def bool_setting(
    name: str,
    *,
    scope_chain: Sequence[str] = (_GLOBAL_SCOPE,),
    db_url: str | None = None,
) -> bool:
    """The stored value only when it is a real bool, else its declared default.

    Mirrors `hooks/scripts/teatree_settings.section_bool_setting`: a quoted
    `"false"` is a `str`, not a bool, so it never disables a default-on flag.
    """
    value = _read_chain(name, scope_chain, db_url=db_url)
    declared = _declared_default(name)
    fallback = declared if isinstance(declared, bool) else name.endswith("_gate_enabled")
    return value if isinstance(value, bool) else fallback


def str_setting(
    name: str,
    *,
    scope_chain: Sequence[str] = (_GLOBAL_SCOPE,),
    db_url: str | None = None,
) -> str:
    """The stored value only when it is a real str, else its declared default (no stringifying)."""
    value = _read_chain(name, scope_chain, db_url=db_url)
    declared = _declared_default(name)
    return value if isinstance(value, str) else declared if isinstance(declared, str) else ""


def list_setting(
    name: str,
    *,
    scope_chain: Sequence[str] = (_GLOBAL_SCOPE,),
    db_url: str | None = None,
) -> list[object]:
    """The stored value only when it is a real list, else its declared default."""
    value = _read_chain(name, scope_chain, db_url=db_url)
    if isinstance(value, list):
        return cast("list[object]", value)
    declared = _declared_default(name)
    return cast("list[object]", declared.copy()) if isinstance(declared, list) else []


def mapping_setting(
    name: str,
    *,
    scope_chain: Sequence[str] = (_GLOBAL_SCOPE,),
    db_url: str | None = None,
) -> dict[str, object]:
    """The stored value as a typed mapping when it is a real dict, else an empty dict."""
    value = _read_chain(name, scope_chain, db_url=db_url)
    if isinstance(value, dict):
        return cast("dict[str, object]", value)
    return {}


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 0
    value = read_setting(args[0])
    if value is not None:
        text = value if isinstance(value, str) else json.dumps(value)
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
