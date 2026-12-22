"""``DoctorService`` + ``IntrospectionHelpers`` — TeaTree install management.

Manages a TeaTree installation: skill symlink repair,
Claude-plugin discovery, and package introspection. Re-exported from
:mod:`teatree.cli.doctor.app` so the public ``teatree.cli.doctor`` surface is
unchanged.
"""

import json
import re
import shutil
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

import typer

from teatree.llm.claude_settings_template import PLUGIN_ID as _CLAUDE_PLUGIN_ID
from teatree.paths import SourceTree


def _find_teatree_pyproject_from_cwd() -> Path | None:
    for directory in [Path.cwd(), *Path.cwd().parents]:
        pyproject = directory / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            if re.search(r'^\s*name\s*=\s*"teatree"', pyproject.read_text(), re.MULTILINE):
                return directory
        except OSError:
            pass
        return None
    return None


AGENT_SKILL_RUNTIMES: tuple[str, ...] = ("claude",)
_AGENT_SKILL_DIRECTORIES = {"claude": ".claude"}


def agent_skill_dirs() -> list[tuple[str, Path]]:
    """Return (runtime_label, skills_dir) pairs, resolved against the current HOME."""
    return [(name, Path.home() / _AGENT_SKILL_DIRECTORIES[name] / "skills") for name in AGENT_SKILL_RUNTIMES]


class DoctorService:
    """Health checks and repair for a TeaTree installation."""

    @staticmethod
    def show_info() -> None:
        """Display t3 entry point, teatree/overlay sources, and editable status."""
        from teatree.config import discover_active_overlay, discover_overlays
        from teatree.instance_id import instance_id

        t3_bin = shutil.which("t3") or "not found on PATH"
        teatree_editable, _teatree_url = IntrospectionHelpers.editable_info("teatree")
        editable_label = " (editable)" if teatree_editable else ""
        typer.echo(f"t3 entry point:   {t3_bin}{editable_label}")
        typer.echo(f"Python:           {sys.executable}")
        typer.echo(f"Instance ID:      {instance_id()}")
        typer.echo()

        IntrospectionHelpers.print_package_info("teatree", "teatree")

        active = discover_active_overlay()
        if active:
            typer.echo(f"Active overlay:   {active.name} ({active.overlay_class or '(cwd)'})")
        else:
            typer.echo("Active overlay:   (none)")

        installed = discover_overlays()
        if installed:
            typer.echo()
            typer.echo("Installed overlays:")
            for entry in installed:
                typer.echo(f"  {entry.name:<20}{entry.overlay_class or '(local)'}")
                if entry.project_path:
                    typer.echo(f"  {'':<20}{entry.project_path}")

        plugin = DoctorService.find_installed_claude_plugin()
        typer.echo()
        if plugin:
            typer.echo(f"Claude plugin:    {_CLAUDE_PLUGIN_ID} v{plugin['version']}")
            typer.echo(f"                  {plugin['installPath']} ({plugin['scope']} scope)")
        else:
            typer.echo(f"Claude plugin:    {_CLAUDE_PLUGIN_ID} (not installed)")

        existing = [(label, path) for label, path in agent_skill_dirs() if path.is_dir()]
        if existing:
            typer.echo()
            typer.echo("Skills installed to:")
            for _label, path in existing:
                count = sum(1 for link in path.iterdir() if link.is_symlink())
                typer.echo(f"  {path} ({count} t3-managed)")

    @staticmethod
    def find_installed_claude_plugin() -> dict[str, str] | None:
        """Return plugin version/installPath/scope, or None when not installed."""
        plugins_json = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
        if plugins_json.is_file():
            try:
                data = json.loads(plugins_json.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                data = {}
            entries = (data.get("plugins") or {}).get(_CLAUDE_PLUGIN_ID) or []
            if entries:
                first = entries[0]
                return {
                    "version": first.get("version", ""),
                    "installPath": first.get("installPath", ""),
                    "scope": first.get("scope", ""),
                }
        # Legacy: symlink in plugins dir (pre-marketplace registration).
        link = Path.home() / ".claude" / "plugins" / "t3"
        if link.is_symlink():
            return {
                "version": "(legacy-symlink)",
                "installPath": str(link.resolve()),
                "scope": "symlink",
            }
        return None

    @staticmethod
    def collect_overlay_skills() -> list[tuple[Path, str]]:
        """Discover skill directories from registered overlay projects.

        Returns (target_dir, link_name) pairs for symlink creation.
        """
        from teatree.config import discover_overlays
        from teatree.core.overlay_skills import overlay_skill_metadata, overlay_skills_root

        results: list[tuple[Path, str]] = []
        for entry in discover_overlays():
            project_path = entry.project_path.expanduser() if entry.project_path is not None else None
            skills_root = overlay_skills_root(overlay_skill_metadata(entry.name), project_path)
            if skills_root is not None and skills_root.is_dir():
                results.extend(
                    (skill, skill.name) for skill in sorted(skills_root.iterdir()) if (skill / "SKILL.md").is_file()
                )

        return results

    @staticmethod
    def find_teatree_repo() -> Path | None:
        cwd_worktree = _find_teatree_pyproject_from_cwd()
        if cwd_worktree:
            return cwd_worktree
        if (configured := SourceTree.configured()) and (configured / "pyproject.toml").is_file():
            return configured
        from teatree import find_project_root

        return find_project_root()


class IntrospectionHelpers:
    """Package introspection — editable info, version display."""

    @staticmethod
    def print_package_info(dist_name: str, import_name: str, *, label: str = "") -> None:
        label = label or dist_name

        try:
            import importlib

            mod = importlib.import_module(import_name)
            source_path = getattr(mod, "__file__", None) or ""
            source_dir = str(Path(source_path).parent) if source_path else "(unknown)"
        except ImportError:
            typer.echo(f"{label + ':':<18}not installed")
            typer.echo()
            return

        editable, url = IntrospectionHelpers.editable_info(dist_name)
        mode = "editable" if editable else "installed"
        typer.echo(f"{label + ':':<18}{source_dir}  ({mode})")
        if editable and url:  # pragma: no branch
            typer.echo(f"{'':18}{url}")
        typer.echo()

    @staticmethod
    def editable_info(dist_name: str) -> tuple[bool, str]:
        """Return (is_editable, source_url) for a distribution."""
        try:
            dist = distribution(dist_name)
        except PackageNotFoundError:
            return False, ""

        direct_url = dist.read_text("direct_url.json")
        if not direct_url:
            return False, ""

        try:
            data = json.loads(direct_url)
        except (json.JSONDecodeError, AttributeError):
            return False, ""
        else:
            editable = data.get("dir_info", {}).get("editable", False)
            url = data.get("url", "")
            return editable, url
