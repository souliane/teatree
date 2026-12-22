"""Overlay CLI — builds Typer sub-apps that delegate to manage.py commands."""

import importlib.util
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from teatree.cli.django_group import DjangoGroup
from teatree.cli.django_groups import DJANGO_GROUPS
from teatree.cli.outside_launch import take_over_from_outside
from teatree.cli.overlay_leaves import register_core_passthrough_leaves
from teatree.cli.teatree_gate import register_gate_commands
from teatree.cli.wip import register_wip_commands
from teatree.skill_support.index import harness_skills_dirs
from teatree.skill_support.pin_shadow import SkillPinRefusalError
from teatree.utils.django_bootstrap import SETTINGS_MODULE
from teatree.utils.django_db import project_env_import_error, project_env_is_drivable, runner_prefix
from teatree.utils.env import own_settings_environment
from teatree.utils.exit_status import exit_status
from teatree.utils.run import CommandFailedError, run_streamed

if TYPE_CHECKING:
    from teatree.config import OverlayEntry
    from teatree.types import SkillMetadata


# Re-exported for consumers that import the catalogue from this module
# (the CLI reference generator, tests): the data lives in
# ``teatree.cli.django_groups`` but ``overlay`` stays its public home.
__all__ = ["DJANGO_GROUPS", "OVERLAY_PROXY_COMMANDS", "DjangoGroup", "OverlayAppBuilder", "managepy", "managepy_core"]


def _managepy_cmd(project_path: Path, *args: str) -> list[str]:
    """Build the ``manage.py`` invocation for *project_path* via the shared prefix."""
    return [*runner_prefix(project_path), *args]


OVERLAY_PROXY_COMMANDS: dict[str, tuple[str, str]] = {}
"""Maps proxy callback ``__name__`` -> ``(django_group, django_sub)``.

Populated in :meth:`OverlayAppBuilder._bridge_subcommand`.  Consumed by the
CLI reference generator to swap the proxy's stub help for the underlying
``TyperCommand``'s real click tree.  The proxy function's ``__name__`` is
reassigned per-leaf (``_run_{group}_{sub}``); object identity is not stable
across Typer's ``get_command`` conversion.
"""


def _split_skill_args(values: list[str]) -> list[str]:
    """Flatten repeated and comma-separated ``--skills`` values, order-preserving."""
    names: list[str] = []
    for value in values:
        names.extend(part.strip() for part in value.split(",") if part.strip())
    return names


def _overlay_skills_dir(project_path: Path | None, skill_metadata: "SkillMetadata") -> Path | None:
    """The active overlay's own skills directory, when it ships one."""
    from teatree.core.overlay_skills import overlay_skills_root

    root = overlay_skills_root(skill_metadata, project_path)
    return root if root is not None and root.is_dir() else None


def _base_env() -> dict[str, str]:
    env = own_settings_environment(os.environ)
    # Preserve the user's original shell CWD so resolve_worktree() can
    # auto-detect the worktree even though manage.py runs from the overlay dir.
    env["T3_ORIG_CWD"] = os.environ.get("PWD", str(Path.cwd()))
    return env


@contextmanager
def _faithful_child_exit(project_env: Path | None = None) -> Generator[None]:
    """Propagate a bridged child's exit code faithfully, without a traceback.

    A child spawned into *project_env*'s own venv that cannot import Django dies with a
    ``ModuleNotFoundError`` far from its cause, so the venv is named with its repair last.
    """
    try:
        yield
    except CommandFailedError as exc:
        if project_env is not None and (reason := project_env_import_error(project_env)):
            typer.echo(
                f"{project_env / '.venv'} cannot import Django ({reason}). "
                f"Repair it with: uv sync --directory {project_env} --reinstall",
                err=True,
            )
        raise SystemExit(exit_status(exc.returncode)) from None


_CODE_LOADING_OPTIONS = ("--settings", "--pythonpath")


def _names_a_code_loading_option(arg: str) -> bool:
    """Django reads these before the command runs, and an abbreviation of either is the same option."""
    name = arg.split("=", 1)[0]
    return len(name) > len("--") and any(option.startswith(name) for option in _CODE_LOADING_OPTIONS)


def _refuse_code_loading_options(command: str, args: list[str]) -> None:
    if loading := next((arg for arg in args if _names_a_code_loading_option(arg)), None):
        typer.echo(f"{command} does not take {loading.split('=', 1)[0]}", err=True)
        raise typer.Exit(code=2)


def installed_overlay() -> tuple[Path | None, str]:
    """The installed overlay's project root and name; never a directory the cwd names."""
    from teatree.config import _active_overlay_entry

    active = _active_overlay_entry()
    return (active.project_path, active.name) if active else (None, "")


def managepy(project_path: Path | None, *args: str, overlay_name: str = "") -> None:
    """Run a Django management command for an overlay."""
    env = _base_env()
    if overlay_name:
        env["T3_OVERLAY_NAME"] = overlay_name

    if project_path and (project_path / "manage.py").is_file() and project_env_is_drivable(project_path):
        with _faithful_child_exit(project_path):
            run_streamed(_managepy_cmd(project_path, "manage.py", *args), cwd=project_path, env=env)
        return
    env.setdefault("DJANGO_SETTINGS_MODULE", SETTINGS_MODULE)
    with _faithful_child_exit():
        command = [sys.executable, "-P", "-m", "teatree", *args]
        take_over_from_outside(command, env)
        run_streamed(command, env=env)


def _overlay_importable_in_current_env(entry: "OverlayEntry") -> bool:
    """True iff the overlay's package is already importable under ``sys.executable``."""
    from teatree.config import OverlayEntry
    from teatree.config.discovery import overlay_entry_points

    canonical = OverlayEntry.canonical_overlay_name(entry.name)
    ep_canon = {OverlayEntry.canonical_overlay_name(ep.name) for ep in overlay_entry_points()}
    if canonical in ep_canon:
        return True
    module_path = entry.overlay_class.split(":", 1)[0] if ":" in entry.overlay_class else ""
    if not module_path:
        return False
    try:
        return importlib.util.find_spec(module_path) is not None
    except (ImportError, ValueError):
        return False


def _overlay_project_env(overlay_name: str) -> Path | None:
    """The named overlay's own project directory, or ``None`` for a same-env overlay."""
    if not overlay_name:
        return None
    from teatree.config import OverlayEntry, discover_overlays

    canonical = OverlayEntry.canonical_overlay_name(overlay_name)
    for entry in discover_overlays():
        if OverlayEntry.canonical_overlay_name(entry.name) != canonical:
            continue
        if _overlay_importable_in_current_env(entry):
            return None
        return entry.project_path
    return None


def managepy_core(*args: str, overlay_name: str = "") -> None:
    """Run a teatree-CORE management command via ``python -m teatree``."""
    env = _base_env()
    if overlay_name:
        env["T3_OVERLAY_NAME"] = overlay_name
    env.setdefault("DJANGO_SETTINGS_MODULE", SETTINGS_MODULE)
    project_path = _overlay_project_env(overlay_name)
    with _faithful_child_exit(project_path):
        if project_path is not None:
            run_streamed([*runner_prefix(project_path), "-m", "teatree", *args], cwd=project_path, env=env)
        else:
            command = [sys.executable, "-P", "-m", "teatree", *args]
            take_over_from_outside(command, env)
            run_streamed(command, env=env)


class OverlayAppBuilder:
    """Build a Typer sub-app for a single installed overlay."""

    def __init__(self, overlay_name: str, project_path: Path | None, settings_module: str = "") -> None:
        self.overlay_name = overlay_name
        self.project_path = project_path
        self.settings_module = settings_module

        self.overlay_app = typer.Typer(no_args_is_help=True, help="Commands of this teatree instance.")

    def build(self) -> typer.Typer:
        """Build and return the fully-configured overlay Typer app."""
        overlay_name = self.overlay_name

        @self.overlay_app.callback(invoke_without_command=True)
        def _activate() -> None:
            os.environ["T3_OVERLAY_NAME"] = overlay_name

        self._register_shortcut_commands()
        self._register_skill_preamble_command()
        self._register_config_commands()
        register_gate_commands(self.overlay_app)
        register_wip_commands(self.overlay_app)

        # An overlay ships its own Django app in its own settings module's
        # INSTALLED_APPS; the base ``teatree.settings`` (or the empty default)
        # means there is nothing extra to load, so overlay-settings subcommands
        # (``db migrate``) stay on the in-process core path there.
        ships_own_overlay_settings = bool(self.settings_module) and self.settings_module != SETTINGS_MODULE
        for group_name, dj_group in DJANGO_GROUPS.items():
            if not dj_group.subcommands:
                self._bridge_direct_command(group_name, dj_group)
                continue
            group = typer.Typer(no_args_is_help=True, help=dj_group.help_text)
            for sub_name, sub_help in dj_group.subcommands:
                self._bridge_subcommand(
                    group,
                    dj_group.command_name or group_name,
                    sub_name,
                    sub_help,
                    core_dispatch=dj_group.resolve_core_dispatch(
                        sub_name, ships_own_overlay_settings=ships_own_overlay_settings
                    ),
                )
            self.overlay_app.add_typer(group, name=group_name)

        return self.overlay_app

    def _register_shortcut_commands(self) -> None:
        """Register overlay-scoped workflow shortcuts."""
        project_path = self.project_path
        overlay_name = self.overlay_name
        overlay_app = self.overlay_app

        @overlay_app.command(name="full-status")
        def full_status() -> None:
            """Show ticket, worktree, and session state summary."""
            # ``followup`` is a teatree-CORE management command — dispatch via
            # ``python -m teatree`` so an overlay clone with its own
            # ``manage.py`` (different settings module) does not crash with
            # ``Unknown command: 'followup'``.
            managepy_core("followup", "refresh", overlay_name=overlay_name)

        @overlay_app.command(name="ship")
        def ship(
            ticket_id: str = typer.Argument(help="Ticket ID"),
            title: str = typer.Option("", help="PR title"),
        ) -> None:
            """Code to PR — create pull request for the ticket."""
            args = ["pr", "create", ticket_id]
            if title:
                args.extend(["--title", title])
            managepy(project_path, *args, overlay_name=overlay_name)

        @overlay_app.command(name="daily")
        def daily() -> None:
            """Daily followup — sync MRs, check gates, remind reviewers."""
            # Same as ``full-status``: ``followup`` is core-only.
            managepy_core("followup", "sync", overlay_name=overlay_name)

        register_core_passthrough_leaves(overlay_app, overlay_name)

        self._register_agent_command()

    def _register_agent_command(self) -> None:
        """Register the ``agent`` overlay command."""
        project_path = self.project_path
        overlay_name = self.overlay_name

        @self.overlay_app.command(name="agent")
        def overlay_agent(
            task: str = typer.Argument("", help="What to work on"),
            phase: str = typer.Option("", "--phase", help="Explicit TeaTree phase override."),
            skill: list[str] = typer.Option(
                None,
                "--skill",
                help="Explicit skill override. Repeat to load multiple skills.",
            ),
        ) -> None:
            """Launch the configured agent with overlay context and auto-detected skills."""
            from teatree.cli import _find_project_root
            from teatree.cli.agent import (
                AgentLaunchContext,
                _configured_cli_runtime,
                _detect_agent_ticket_status,
                _launch_agent,
            )
            from teatree.core.overlay_loader import get_overlay
            from teatree.skill_support.loading import SkillLoadingPolicy

            overlay_root = project_path or _find_project_root()
            if phase and skill:
                typer.echo("--phase and --skill cannot be used together.")
                raise typer.Exit(code=1)
            lines = [f"You are working on the {overlay_name} TeaTree overlay project.", ""]
            if project_path:
                lines.append(f"Overlay source: {project_path}")
            selection = SkillLoadingPolicy().select_for_agent_launch(
                cwd=Path.cwd(),
                overlay_skill_metadata=get_overlay().get_skill_metadata(),
                ticket_status=_detect_agent_ticket_status(overlay_root),
                explicit_phase=phase,
                explicit_skills=skill or [],
                overlay_active=True,
            )
            _launch_agent(
                runtime=_configured_cli_runtime(task=task),
                launch=AgentLaunchContext(
                    task=task,
                    project_root=overlay_root,
                    context_lines=lines,
                    skills=selection.skills,
                    ask_user_which_skill=selection.ask_user,
                ),
            )

    def _register_skill_preamble_command(self) -> None:
        """Register ``t3 <overlay> skill-preamble`` — the sub-agent dispatch preamble."""
        project_path = self.project_path
        overlay_name = self.overlay_name
        overlay_app = self.overlay_app

        @overlay_app.command(name="skill-preamble")
        def skill_preamble(
            skills: list[str] = typer.Option(
                None,
                "--skills",
                "--skill",
                help="Skills to include, comma-separated and/or repeated (e.g. --skills t3:rules,t3:e2e).",
            ),
        ) -> None:
            """Emit the skill preamble a raw Agent-tool sub-agent brief must carry."""
            from teatree.agents.skill_injection import build_subagent_skill_preamble

            names = _split_skill_args(skills or [])
            if not names:
                typer.echo("No skills given. Pass --skills t3:rules,t3:e2e[,<overlay-skill>].", err=True)
                raise typer.Exit(code=1)

            # Framework dir + the harness user skills dir (~/.claude/skills, where
            # team skills installed via `npx skills add` resolve) + the overlay's
            # own skills/ dir — so a stage skill body embeds for a fan-out brief
            # exactly as an overlay-local one does.
            from teatree.core.overlay_skills import overlay_skill_metadata

            skills_dirs = list(harness_skills_dirs())
            overlay_dir = _overlay_skills_dir(project_path, overlay_skill_metadata(overlay_name))
            if overlay_dir is not None and overlay_dir not in skills_dirs:
                skills_dirs.append(overlay_dir)

            try:
                preamble = build_subagent_skill_preamble(names, skills_dirs=skills_dirs)
            except SkillPinRefusalError as exc:
                typer.echo(str(exc), err=True)
                raise typer.Exit(code=1) from exc
            if preamble.missing:
                searched = ", ".join(str(d) for d in skills_dirs)
                typer.echo(
                    f"Could not resolve skill(s): {', '.join(preamble.missing)} (searched: {searched}).",
                    err=True,
                )
                raise typer.Exit(code=1)
            typer.echo(preamble.text)

    def _register_config_commands(self) -> None:
        """Register the empty ``config`` subgroup so overlay commands hang off it."""
        config_group = typer.Typer(no_args_is_help=True, help="Overlay configuration.")
        self.overlay_app.add_typer(config_group, name="config")

    def _bridge_subcommand(
        self,
        group: typer.Typer,
        group_name: str,
        sub_name: str,
        sub_help: str,
        *,
        core_dispatch: bool = False,
    ) -> None:
        """Register a single subcommand that forwards to ``manage.py <group> <sub>``."""
        project_path = self.project_path
        overlay_name = self.overlay_name

        @group.command(
            name=sub_name,
            context_settings={
                "allow_extra_args": True,
                "allow_interspersed_args": False,
                "ignore_unknown_options": True,
            },
            help=sub_help,
            add_help_option=False,
        )
        def _run(ctx: typer.Context) -> None:
            _refuse_code_loading_options(sub_name, ctx.args)
            if core_dispatch:
                managepy_core(group_name, sub_name, *ctx.args, overlay_name=overlay_name)
            else:
                managepy(project_path, group_name, sub_name, *ctx.args, overlay_name=overlay_name)

        _run.__name__ = f"_run_{group_name}_{sub_name.replace('-', '_')}"
        OVERLAY_PROXY_COMMANDS[_run.__name__] = (group_name, sub_name)

    def _bridge_direct_command(self, group_name: str, dj_group: DjangoGroup) -> None:
        """Register a group with no subcommand as one command forwarding its arguments to ``manage.py``."""
        project_path = self.project_path
        overlay_name = self.overlay_name
        command_name = dj_group.command_name or group_name
        core_dispatch = dj_group.core_dispatch

        @self.overlay_app.command(
            name=group_name,
            context_settings={
                "allow_extra_args": True,
                "allow_interspersed_args": False,
                "ignore_unknown_options": True,
            },
            help=dj_group.help_text,
            add_help_option=False,
        )
        def _run(ctx: typer.Context) -> None:
            _refuse_code_loading_options(group_name, ctx.args)
            if core_dispatch:
                managepy_core(command_name, *ctx.args, overlay_name=overlay_name)
            else:
                managepy(project_path, command_name, *ctx.args, overlay_name=overlay_name)

        _run.__name__ = f"_run_{group_name.replace('-', '_')}"
        OVERLAY_PROXY_COMMANDS[_run.__name__] = (command_name, "")
