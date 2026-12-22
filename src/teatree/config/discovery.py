"""Overlay discovery — the one built-in overlay, refined by its DB ``overlays`` registry row.

``discover_overlays`` / ``discover_active_overlay`` plus the entry-point /
manage.py resolution helpers. Split out of the package module for the
module-health LOC cap; re-exported from ``teatree.config``.
"""

import importlib.util
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import EntryPoint
from pathlib import Path

import teatree.config as _facade
from teatree.config.setting_registries import OVERLAY_OVERRIDABLE_SETTINGS
from teatree.config.settings import OverlayEntry
from teatree.request_cache import cached_per_request
from teatree.utils.env import scope_directory
from teatree.utils.overlay_pin import pinned_overlay_name

BUILT_IN_OVERLAY = EntryPoint(
    name="t3-teatree", value="teatree.seam_default.overlay:DefaultOverlay", group="teatree.overlays"
)
_ANSWER: list[EntryPoint] = [BUILT_IN_OVERLAY]


def overlay_entry_points() -> tuple[EntryPoint, ...]:
    """The one overlay: the built-in default, unless the test suite overrides it."""
    return (_ANSWER[-1],)


@contextmanager
def default_overlay_override(value: str) -> Generator[None]:
    """Tests only: answer the ``module:Class`` path *value* under the built-in name for the block."""
    _ANSWER.append(EntryPoint(name=BUILT_IN_OVERLAY.name, value=value, group=BUILT_IN_OVERLAY.group))
    try:
        yield
    finally:
        _ANSWER.pop()


@cached_per_request
def discover_overlays() -> list[OverlayEntry]:
    """The overlay, carrying the definition and overrides of its DB ``overlays`` row.

    A registry row only refines the overlay of its name; a row naming another name is not an overlay.
    A registry ``path`` is read through :func:`_registry_project_path`,
    so a path stored on one side of a container boundary never names a directory on the other.
    """
    registry = _facade.load_config().raw.get("overlays", {})
    entries: list[OverlayEntry] = []
    for ep in overlay_entry_points():
        row = registry.get(ep.name)
        if not isinstance(row, dict):
            entries.append(OverlayEntry(ep.name, ep.value, _resolve_ep_project_path(ep.value)))
            continue
        overlay_class = row.get("class", "")
        project_path = _registry_project_path(row.get("path", ""), ep.value)
        overrides = {key: parser(row[key]) for key, parser in OVERLAY_OVERRIDABLE_SETTINGS.items() if key in row}
        if not overlay_class and project_path:
            manage_py = project_path / "manage.py"
            overlay_class = _extract_settings_module(manage_py) if manage_py.is_file() else ""
        entries.append(OverlayEntry(ep.name, overlay_class, project_path, overrides))
    return entries


def _registry_project_path(path_str: str, module_locator: str) -> Path | None:
    """The overlay root a registry ``path`` names on THIS side of the container boundary.

    The ``overlays`` registry lives in the DB-home config store, which host and
    container both read — so one stored ``path`` is interpreted under two different
    filesystem layouts. ``~/workspace/<org>/<fork>`` resolves under the operator's
    home on the host and under ``/home/teatree`` in the container, where the fork is
    bind-mounted somewhere else entirely. The stored value therefore cannot be taken
    as the overlay root unconditionally: on the far side it names nothing, which
    silently degrades every consumer that asks the registry where the overlay lives —
    ``t3 info`` prints a path that does not exist, ``overlay_class`` falls back to
    ``""`` because no ``manage.py`` is found to read the settings module out of, the
    overlay's skills root resolves nowhere, and PR-slug / dev-repo resolution loses the
    overlay's clone.

    A path that resolves is always authoritative — the host, and the deployment box
    where host and container paths coincide, are byte-for-byte unchanged. Only when
    it does not does the INSTALLED package answer instead: *module_locator* is the
    overlay's ``teatree.overlays`` entry-point value (or its registry ``class``), and
    :func:`_resolve_ep_project_path` walks from where that package actually sits on
    this filesystem up to its ``manage.py``. That is boundary-neutral by
    construction — the import system already resolved it here.

    ``None`` when the registry declares no path at all (an entry-point overlay
    configured only for its overrides); the stored path unchanged when nothing else
    resolves — including when a malformed ``class`` makes the locator unresolvable —
    so the failure still names what the operator configured rather than taking down
    discovery, which nearly every CLI path runs through.
    """
    stored = Path(path_str).expanduser() if path_str else None
    if stored is None or stored.is_dir() or not module_locator:
        return stored
    try:
        return _resolve_ep_project_path(module_locator) or stored
    except (ImportError, ValueError):
        return stored


@cached_per_request
def discover_active_overlay() -> OverlayEntry | None:
    """Find the overlay to use: a manage.py in a cwd ancestor (developer workflow), else the installed one."""
    local = _discover_from_manage_py()
    if local:
        return local

    installed = _facade.discover_overlays()
    return installed[0] if installed else None


def _discover_from_manage_py() -> OverlayEntry | None:
    """Walk up from cwd to find a manage.py and extract its settings module.

    A manage.py checkout stands for the installed overlay, whatever its directory is called.
    """
    standing = scope_directory() or Path.cwd()
    for directory in [standing, *standing.parents]:
        manage_py = directory / "manage.py"
        if manage_py.is_file():
            settings_module = _extract_settings_module(manage_py)
            if settings_module:
                name = _canonical_active_overlay_name(directory.name)
                if name is not None:
                    return OverlayEntry(name=name, overlay_class="", project_path=directory)
    return None


def _canonical_active_overlay_name(directory_name: str) -> str | None:
    """The overlay's name; the directory name when the overlay cannot be read.

    Stays inside the ``platform`` layer (``config``): reads the entry-point
    names directly rather than calling into the ``core`` overlay loader. A clone
    or deploy directory never leaks its own basename as the overlay anchor.
    """
    try:
        names = [ep.name for ep in overlay_entry_points()]
    except Exception:  # noqa: BLE001 — discovery must not crash before django.setup()
        return None
    return names[0] if names else directory_name


def _resolve_ep_project_path(overlay_class: str) -> Path | None:
    """Resolve the project root for an entry-point overlay from its class path.

    ``overlay_class`` is e.g. ``"teatree.seam_default.overlay:DefaultOverlay"``.
    Parses the module part (before the ``:``) to find the top-level package on disk,
    then walks up to find a ``manage.py`` — the same marker used by the registry and
    cwd-based discovery.
    """
    module_path = overlay_class.split(":", maxsplit=1)[0]
    top_package = module_path.split(".", maxsplit=1)[0]
    spec = importlib.util.find_spec(top_package)
    if spec is None or not spec.submodule_search_locations:
        return None
    pkg_dir = Path(spec.submodule_search_locations[0])
    for parent in [pkg_dir, *pkg_dir.parents]:
        if (parent / "manage.py").is_file():
            return parent
    return None


def _extract_settings_module(manage_py: Path) -> str:
    text = manage_py.read_text(encoding="utf-8")
    for line in text.splitlines():
        if "DJANGO_SETTINGS_MODULE" in line and '"' in line:
            return line.split('"')[-2]
    return ""


def _active_overlay_entry() -> OverlayEntry | None:
    """Find the active overlay's registry entry (carrying any overrides).

    Prefers ``T3_OVERLAY_NAME`` (the same env var ``get_overlay()`` uses)
    to avoid worktree-dir/overlay-name mismatch.
    """
    overlays = _facade.discover_overlays()
    by_name = {entry.name: entry for entry in overlays}

    name = pinned_overlay_name()
    if name and name in by_name:
        return by_name[name]

    fallback = _facade.discover_active_overlay()
    if fallback is not None and fallback.name in by_name:
        # The cwd-based lookup returns a bare OverlayEntry without overrides;
        # swap in the registry entry so override parsing applies.
        return by_name[fallback.name]

    if len(overlays) == 1:
        return overlays[0]

    return None
