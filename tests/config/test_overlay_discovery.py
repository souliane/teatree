"""Overlay discovery from the DB ``overlays`` registry and the overlay entry points core finds.

Covers ``discover_overlays`` (DB registry path/class, tilde expansion, entry-point
fallback, registry-wins precedence), ``discover_active_overlay`` (cwd manage.py,
single/multiple declared overlays) and ``_resolve_ep_project_path``.

Integration-first per the Test-Writing Doctrine: the ``overlays`` registry is
seeded into the committed control store (``control_store``) with a
real on-disk ``manage.py`` under ``tmp_path``. The overlay entry points core finds
are answered through ``tests._overlay_answer``.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.config import OverlayEntry, _resolve_ep_project_path, discover_active_overlay, discover_overlays
from teatree.request_cache import request_scope
from tests._control_store import ControlStore
from tests._overlay_answer import answering_overlays, overlay_entry_point

from ._shared import _installed, _write_manage_py


def test_discover_overlays_from_db_path(tmp_path: Path, control_store: ControlStore) -> None:
    project = tmp_path / "my-overlay"
    _write_manage_py(project, "myoverlay.settings")
    control_store.set_setting("overlays", {"my-overlay": {"path": str(project)}})

    with _installed("my-overlay"):
        by_name = {e.name: e for e in discover_overlays()}
    assert by_name["my-overlay"].overlay_class == "myoverlay.settings"
    assert by_name["my-overlay"].project_path == project


def test_discover_overlays_with_explicit_class(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"my-overlay": {"class": "my_overlay.overlay:MyOverlay"}})

    with _installed("my-overlay"):
        by_name = {e.name: e for e in discover_overlays()}
    assert by_name["my-overlay"].overlay_class == "my_overlay.overlay:MyOverlay"
    assert by_name["my-overlay"].project_path is None


@pytest.mark.usefixtures("no_installed_overlays")
def test_discover_overlays_empty_registry() -> None:
    assert discover_overlays() == []


def test_a_request_scope_answers_a_repeated_discovery_with_its_first_read(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"my-overlay": {"class": "my_overlay.overlay:MyOverlay"}})

    with _installed("my-overlay"), request_scope():
        first = discover_overlays()
        second = discover_overlays()

    assert second is first
    assert "my-overlay" in {entry.name for entry in first}


def test_discover_overlays_path_without_manage_py(tmp_path: Path, control_store: ControlStore) -> None:
    project = tmp_path / "empty-overlay"
    project.mkdir()
    control_store.set_setting("overlays", {"empty-overlay": {"path": str(project)}})

    with _installed("empty-overlay"):
        by_name = {e.name: e for e in discover_overlays()}
    assert by_name["empty-overlay"].overlay_class == ""


def test_discover_overlays_tilde_expansion(
    tmp_path: Path, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "home" / "workspace" / "my-project"
    _write_manage_py(project, "myproj.settings")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    control_store.set_setting("overlays", {"my-project": {"path": "~/workspace/my-project"}})

    with _installed("my-project"):
        by_name = {e.name: e for e in discover_overlays()}
    assert by_name["my-project"].project_path == project
    assert by_name["my-project"].overlay_class == "myproj.settings"


def test_discover_active_overlay_canonicalizes_clone_dir_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkout with one installed overlay resolves to that registered name."""
    project = tmp_path / "teatree"
    _write_manage_py(project, "active.settings")
    monkeypatch.chdir(project)

    ep = overlay_entry_point("t3-teatree", "t3_teatree.overlay:TeatreeOverlay")

    with answering_overlays(ep):
        result = discover_active_overlay()

    assert result is not None
    assert result.name == "t3-teatree"
    assert result.project_path == project


def test_discover_active_overlay_folds_deploy_dirname_to_sole_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout with an arbitrary directory name uses its sole installed overlay."""
    project = tmp_path / "teatree-deploy"
    _write_manage_py(project, "active.settings")
    monkeypatch.chdir(project)

    ep = overlay_entry_point("t3-teatree", "t3_teatree.overlay:TeatreeOverlay")

    with answering_overlays(ep):
        result = discover_active_overlay()

    assert result is not None
    assert result.name == "t3-teatree"
    assert result.project_path == project


def test_discover_active_overlay_single_declared(
    control_store: ControlStore,
    elsewhere: Path,
    no_installed_overlays: None,
) -> None:
    """A single installed overlay (no manage.py in cwd ancestors) is picked as active."""
    del elsewhere, no_installed_overlays
    control_store.set_setting("overlays", {"acme": {"class": "acme.settings"}})

    with _installed("acme"):
        result = discover_active_overlay()

    assert result is not None
    assert result.name == "acme"


def test_discover_active_overlay_none_when_no_overlays(
    elsewhere: Path,
    no_installed_overlays: None,
) -> None:
    """No declared overlays + no entry points + no manage.py -> None."""
    del elsewhere, no_installed_overlays

    assert discover_active_overlay() is None


def test_discover_overlays_entry_points() -> None:
    """Overlays can be discovered from installed entry points."""
    mock_ep = overlay_entry_point("ep-overlay", "ep_overlay.settings")

    with (
        answering_overlays(mock_ep),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=None),
    ):
        result = discover_overlays()
        assert len(result) == 1
        assert result[0].name == "ep-overlay"
        assert result[0].overlay_class == "ep_overlay.settings"


def test_db_registry_wins_over_entry_point(tmp_path: Path, control_store: ControlStore) -> None:
    """The DB registry takes precedence over an entry point with the same name."""
    project = tmp_path / "my-overlay"
    _write_manage_py(project, "myoverlay.settings")
    control_store.set_setting("overlays", {"my-overlay": {"path": str(project)}})

    mock_ep = overlay_entry_point("my-overlay", "other.settings")

    with answering_overlays(mock_ep):
        result = discover_overlays()
        assert len(result) == 1
        assert result[0].overlay_class == "myoverlay.settings"


# ── registry paths across a container boundary ───────────────────────


def test_registry_path_from_the_other_side_resolves_through_the_installed_package(
    tmp_path: Path,
    control_store: ControlStore,
) -> None:
    """A stored ``path`` that names nothing here falls back to where the package really is.

    The DB-home ``overlays`` registry is shared by host and container, so a
    ``~``-rooted path written on the host names nothing inside the container (the
    fork is bind-mounted elsewhere). Left unresolved it degrades every consumer:
    ``t3 info`` prints a dead path and ``overlay_class`` stays blank because no
    ``manage.py`` is found to read the settings module out of.
    """
    fork_root = tmp_path / "container" / "teatree"
    _write_manage_py(fork_root, "fork.settings")
    control_store.set_setting("overlays", {"t3-fork": {"path": "/home/other-side/workspace/org/fork"}})

    with (
        answering_overlays(overlay_entry_point("t3-fork", "fork_overlay:Fork")),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=fork_root),
    ):
        by_name = {e.name: e for e in discover_overlays()}

    assert by_name["t3-fork"].project_path == fork_root
    assert by_name["t3-fork"].overlay_class == "fork.settings"


def test_registry_path_that_resolves_is_never_replaced(tmp_path: Path, control_store: ControlStore) -> None:
    """Host and the deployment box (paths coincide) keep the configured path verbatim."""
    project = tmp_path / "my-overlay"
    _write_manage_py(project, "myoverlay.settings")
    control_store.set_setting("overlays", {"my-overlay": {"path": str(project)}})

    with (
        answering_overlays(overlay_entry_point("my-overlay", "my_overlay:MyOverlay")),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=tmp_path / "decoy"),
    ):
        by_name = {e.name: e for e in discover_overlays()}

    assert by_name["my-overlay"].project_path == project


def test_unresolvable_registry_path_is_reported_as_configured(tmp_path: Path, control_store: ControlStore) -> None:
    """With nothing installed to resolve against, the operator's own path is preserved."""
    del tmp_path
    control_store.set_setting("overlays", {"my-overlay": {"path": "/nowhere/my-overlay"}})

    with _installed("my-overlay"):
        by_name = {e.name: e for e in discover_overlays()}

    assert by_name["my-overlay"].project_path == Path("/nowhere/my-overlay")


def test_malformed_class_does_not_take_discovery_down(control_store: ControlStore) -> None:
    """Discovery runs on nearly every CLI path — bad operator config must not lock it out."""
    control_store.set_setting("overlays", {"my-overlay": {"path": "/nowhere/my-overlay", "class": ":Broken"}})

    with _installed("my-overlay"):
        by_name = {e.name: e for e in discover_overlays()}

    assert by_name["my-overlay"].project_path == Path("/nowhere/my-overlay")


def test_discover_from_manage_py_no_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_installed_overlays: None,
) -> None:
    """discover_active_overlay returns None when manage.py has no settings module and no overlays installed."""
    del no_installed_overlays
    (tmp_path / "manage.py").write_text("#!/usr/bin/env python\npass\n")
    monkeypatch.chdir(tmp_path)

    assert discover_active_overlay() is None


# ── _resolve_ep_project_path ─────────────────────────────────────────


def test_resolve_ep_project_path_finds_manage_py(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolves project root by walking up from the package to manage.py."""
    project_root = tmp_path / "myproject"
    pkg_dir = project_root / "src" / "mypkg_resolve_finds"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("")
    _write_manage_py(project_root, "mypkg_resolve_finds.settings")

    monkeypatch.syspath_prepend(str(project_root / "src"))
    monkeypatch.delitem(sys.modules, "mypkg_resolve_finds", raising=False)

    result = _resolve_ep_project_path("mypkg_resolve_finds.settings")

    assert result == project_root


def test_resolve_ep_project_path_no_manage_py(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Returns None when no manage.py exists in any ancestor."""
    pkg_dir = tmp_path / "site-packages" / "mypkg_resolve_no_manage"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("")

    monkeypatch.syspath_prepend(str(tmp_path / "site-packages"))
    monkeypatch.delitem(sys.modules, "mypkg_resolve_no_manage", raising=False)

    assert _resolve_ep_project_path("mypkg_resolve_no_manage.settings") is None


def test_resolve_ep_project_path_unknown_package() -> None:
    """Returns None for a package that cannot be found."""
    assert _resolve_ep_project_path("nonexistent_pkg_xyz.settings") is None


def test_discover_overlays_entry_point_with_project_path(tmp_path: Path) -> None:
    """Entry-point overlay gets project_path resolved from package location."""
    project_root = tmp_path / "myproject"
    _write_manage_py(project_root, "mypkg.contrib.settings")

    mock_ep = overlay_entry_point("my-overlay", "mypkg.contrib.settings")

    with (
        answering_overlays(mock_ep),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=project_root),
    ):
        result = discover_overlays()
        assert len(result) == 1
        assert result[0].project_path == project_root


def test_definitionless_unregistered_overlay_is_not_discovered(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"teatree": {"openai_compatible_model": "a-model"}})

    with _installed("t3-teatree"):
        result = discover_overlays()

    assert [entry.name for entry in result] == ["t3-teatree"]


# ── canonical_overlay_name (CLI route/dedup key) ─────────────────────


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("t3-acme", "acme"),
        ("acme", "acme"),
        ("t3-beta", "beta"),
        ("beta", "beta"),
    ],
)
def test_canonical_overlay_name_strips_t3_prefix(name: str, expected: str) -> None:
    assert OverlayEntry.canonical_overlay_name(name) == expected


def test_short_registry_entry_is_ignored_when_only_canonical_entry_point_exists(control_store: ControlStore) -> None:
    """Discovery admits the installed canonical name without using a short registry key."""
    control_store.set_setting("overlays", {"beta": {"openai_compatible_model": "a-model"}})

    entry_point = overlay_entry_point("t3-beta", "beta_pkg.overlay:BetaOverlay")

    with (
        answering_overlays(entry_point),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=None),
    ):
        result = discover_overlays()

    assert [entry.name for entry in result] == ["t3-beta"]
    assert result[0].overrides == {}


def test_a_registry_row_naming_no_installed_overlay_is_not_an_overlay(
    tmp_path: Path, control_store: ControlStore
) -> None:
    project = tmp_path / "old-core"
    _write_manage_py(project, "oldcore.settings")
    control_store.set_setting(
        "overlays",
        {
            "t3-teatree": {"class": "tests._core_test_overlay:TeatreeOverlay", "path": str(project)},
            "t3-acme": {"openai_compatible_model": "a-model"},
        },
    )

    with (
        answering_overlays(overlay_entry_point("t3-acme", "acme.overlay:Acme")),
        patch("teatree.config.discovery._resolve_ep_project_path", return_value=None),
    ):
        result = discover_overlays()

    assert [entry.name for entry in result] == ["t3-acme"]
    assert result[0].overrides == {"openai_compatible_model": "a-model"}
