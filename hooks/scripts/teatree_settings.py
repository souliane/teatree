"""Shared ``[teatree] <flag>`` boolean + integer setting readers for the hook leaves.

Every gate reads its own kill-switch from here. It imports nothing first-party at load: the DB read
delegates to ``teatree.config.cold_reader`` via a LAZY import, so the leaf stays
import-light for the fast-hook budget.

The readers are DB-only: a gate flag resolves from the canonical ``ConfigSetting``
store via the Django-free ``teatree.config.cold_reader``, else the per-setting
default. There is no config file, so a WRITE that
steers a cold-hook gate targets the DB tier: ``config_setting set`` for the
overridable keys, and ``t3 <overlay> gate <name> disable/enable`` for the cold-hook
gate keys (it writes the canonical DB via
:func:`teatree.config.cold_writer.write_setting`). A missing/unreadable DB row
resolves to the per-setting default, so a gate never silently flips its verdict
(never-lockout).
"""

import contextlib
import sys
from collections.abc import Generator
from importlib import import_module
from pathlib import Path

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("teatree_settings", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.teatree_settings", sys.modules[__name__])

_GLOBAL_SCOPE = ""

# ``read_cold_setting_status`` second-element vocabulary.
COLD_READ_OK = "ok"
COLD_READ_UNREADABLE = "unreadable"


def read_cold_setting_status(name: str) -> tuple[object | None, str]:
    """The stored GLOBAL-scope value for ``[teatree] <name>``, un-coerced, plus HOW it resolved.

     Returns ``(value, status)``. ``status`` is :data:`COLD_READ_UNREADABLE` when the
     read MACHINERY itself failed — ``teatree`` not importable, the reader raising, or
     the STORE itself unreadable — and :data:`COLD_READ_OK` otherwise, INCLUDING when the
     row is simply absent (``value`` is then ``None``).

     The store's own readability arrives through ``read_setting_confirmed``, never the
     value half: ``read_setting`` collapses a database that could not be opened into the
     same ``None`` an absent row yields, so reading through it made this status a report
     on the IMPORT alone and the unreadable branch below unreachable from a read fault.

     The status exists because the value alone cannot express the difference between
     "the operator never opted in" and "this install cannot read its own settings"
     — the two resolve identically to the setting's declared default, so a
     total DB-read outage would stay invisible. Readers that only need the
     value ignore the status; the engagement advisory and the ``t3 doctor``
     cold-hook probe branch on it.

     THE single seam through which every reader below reaches the canonical
     ``ConfigSetting`` store, so the ``sys.path`` bootstrap can never be applied to
     one reader and forgotten on its siblings.

     It puts the sibling ``src/`` on ``sys.path`` for the duration of the import.
    ``run-hook.sh`` execs the first ``python3.13|3.12|3.11|python3`` on
     PATH — on a host where that is a bare system interpreter, ``teatree`` is not
     installed in it, so an unbootstrapped ``from teatree.config.cold_reader import
     read_setting`` raises ``ModuleNotFoundError``. The blanket ``except`` below then
     swallows it and EVERY DB-home flag in this module silently resolves to its
     compiled-in default — a total DB-read outage indistinguishable from "the
     operator never opted in". ``hook_router`` puts only the PLUGIN ROOT on
     ``sys.path``; ``src/`` is a separate entry every other leaf that imports
     ``teatree`` bootstraps for itself.

     The bootstrap is inlined rather than reusing ``managed_repo.teatree_src_on_path``
     on purpose: this module is reachable with only the *scripts* dir on ``sys.path``,
     where the ``hooks.scripts.managed_repo`` import would not resolve — and the module contract
     is to import nothing first-party at load.

     Fails open to ``None`` on ANY error — ``teatree`` still not importable, an
     unreadable/locked DB, a missing row — so each setting's declared default still
     stands (never-lockout). The path entry is always removed again, so a hook process
     that imports us never leaks a mutated ``sys.path`` into later handlers.
    """
    with _teatree_src_on_path():
        read = None
        with contextlib.suppress(Exception):
            reader = import_module("teatree.config.cold_reader")
            read = reader.read_setting_confirmed(name, scope=_GLOBAL_SCOPE)
        if read is None:
            return None, COLD_READ_UNREADABLE
        return read.value, (COLD_READ_OK if read.readable else COLD_READ_UNREADABLE)


@contextlib.contextmanager
def _teatree_src_on_path() -> Generator[None]:
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    added = src_dir not in sys.path
    if added:
        sys.path.insert(0, src_dir)
    try:
        yield
    finally:
        if added:
            with contextlib.suppress(ValueError):
                sys.path.remove(src_dir)


def _declared_default(name: str) -> object | None:
    resolution = None
    value = None
    with _teatree_src_on_path(), contextlib.suppress(Exception):
        registries = import_module("teatree.config.registries")
        entry = registries.COLD_HOOK_SETTINGS.get(name) or registries.COLD_SETTINGS.get(name)
        if entry is not None:
            return entry.default
        resolution = import_module("teatree.config.resolution")
        value = resolution.effective_default(name)
    return None if resolution is None or value is resolution.NO_EFFECTIVE_DEFAULT else value


def _cold_db_bool(name: str) -> bool | None:
    """The stored GLOBAL-scope DB bool for ``[teatree] <name>``; ``None`` on absence/failure.

    Delegates to the Django-free ``teatree.config.cold_reader`` via
    :func:`read_cold_setting_status`, lazily imported so this leaf stays import-light at
    load. Fails open to ``None`` on ANY error — ``teatree`` not importable, an
    unreadable/locked DB, a missing row, a non-bool value — so the caller's
    declared default still stands (never-lockout).
    """
    value, _ = read_cold_setting_status(name)
    return value if isinstance(value, bool) else None


def section_bool_setting(section: str, name: str) -> bool:
    """DB-only read of a ``[section] <flag>`` boolean.

    Resolves the gate flag from the DB ``ConfigSetting`` store — ``section``
    ``teatree`` maps to the GLOBAL scope, the only section the cold flags use — else
    the declared default. Only a real DB bool is honoured: a quoted ``"false"``
    never disables a default-on flag and a quoted ``"true"`` never enables a
    default-off one. A missing/unreadable DB row resolves to the declared default, so a
    gate never silently changes its verdict (never-lockout). A non-``teatree``
    section has no DB scope and always resolves to the declared default.
    """
    if section == "teatree":
        db_value = _cold_db_bool(name)
        if db_value is not None:
            return db_value
    declared = _declared_default(name)
    return declared if isinstance(declared, bool) else name.endswith("_gate_enabled")


def teatree_bool_setting(name: str) -> bool:
    """Best-effort read of a ``[teatree] <name>`` boolean flag (see :func:`section_bool_setting`)."""
    return section_bool_setting("teatree", name)
