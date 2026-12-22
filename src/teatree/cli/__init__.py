"""TeaTree CLI — single ``t3`` entry point for all commands.

DB-touching commands are django-typer management commands, exposed here after
``django.setup()``.  Django-free commands live as plain Typer groups.

Each command (or small related cluster) lives in its own ``cli/<name>.py``
module.  This file holds only the Typer app construction, root callback,
sub-app registration, ``main`` entry point, and the project-root helpers
shared across modules.
"""

from importlib import import_module
from pathlib import Path

import typer

import teatree.cli.admin as _admin
import teatree.cli.agent as _agent
import teatree.cli.capabilities as _capabilities
import teatree.cli.cost as _cost
import teatree.cli.fast_push as _fast_push
import teatree.cli.info as _info
import teatree.cli.login as _login
import teatree.cli.push as _push
import teatree.cli.sessions as _sessions
import teatree.cli.tokens as _tokens
import teatree.cli.ui as _ui
from teatree.cli import (
    affected_tests_tools,
    comment_density_tools,
    dependency_audit_tools,
    enforcement_tools,
    push_gate_tools,
    reap_orphan_groups,
    ref_baseline_tools,
    revert_sweep_tools,
    review_evidence_tools,
    rule_clauses_tools,
    skill_ref_tools,
    test_path_mirror_tools,
    test_shape_tools,
    verify_gates,
)
from teatree.cli.assess import assess_app
from teatree.cli.browser import browser_app
from teatree.cli.ci import ci_app
from teatree.cli.command_tree import command_catalogue
from teatree.cli.config import config_app
from teatree.cli.directive import directive_app
from teatree.cli.dogfood import dogfood_app
from teatree.cli.dream import dream_app
from teatree.cli.goal import goal_app
from teatree.cli.hook import hook_app
from teatree.cli.lazy_group import DOCTOR_HELP, LOOP_HELP, NOTION_HELP, SETUP_HELP, lazy_sub_app
from teatree.cli.loops import loops_app
from teatree.cli.mcp import mcp_app
from teatree.cli.mutation import mutation_app
from teatree.cli.overlay import OverlayAppBuilder
from teatree.cli.prompts import prompts_app
from teatree.cli.recover import recover_app
from teatree.cli.review import mcp_seam as _review_mcp_seam
from teatree.cli.review import review_app, review_request_app
from teatree.cli.slack.listen import slack_app
from teatree.cli.task_alias import task_app
from teatree.cli.tools import tool_app
from teatree.cli.worker import worker_app
from teatree.mcp.command_catalogue import CommandRecord, register_command_catalogue_provider
from teatree.mcp.shared_server_seams import provide_shared_server_seam
from teatree.utils.django_bootstrap import SETTINGS_MODULE

__all__ = ["app", "main"]

# ── Standalone-tool registration (explicit; #3g-3) ────────────────────
# Each ``*_tools`` module exposes ``register(tool_app)`` and adds its
# ``t3 tool <cmd>`` commands. Replaces the former register-by-import-side-effect
# (a per-module F401-suppressed import) — the list is now the visible, ordered
# source of truth, and the help-output order is this iteration order.
_TOOL_MODULES = (
    affected_tests_tools,
    comment_density_tools,
    dependency_audit_tools,
    enforcement_tools,
    push_gate_tools,
    reap_orphan_groups,
    ref_baseline_tools,
    review_evidence_tools,
    rule_clauses_tools,
    revert_sweep_tools,
    skill_ref_tools,
    test_path_mirror_tools,
    test_shape_tools,
    verify_gates,
)
for _tool_module in _TOOL_MODULES:
    _tool_module.register(tool_app)

# The gated review-post seam the MCP write tools consume — explicit
# provider injection, mirroring the two ``register_*_provider`` calls below.
_review_mcp_seam.register()


def _register_notion_write_seam() -> None:
    from teatree.cli import notion_mcp_seam

    notion_mcp_seam.register()


# The worker's shared MCP server needs the Notion write seam ``t3 mcp serve`` registers for itself.
provide_shared_server_seam("notion writes", _register_notion_write_seam)

app = typer.Typer(name="t3", no_args_is_help=True, add_completion=False)


@app.callback()
def _root_callback(ctx: typer.Context) -> None:
    ctx.ensure_object(dict)


def _find_project_root() -> Path:
    """Walk up from cwd to find the project root (contains pyproject.toml)."""
    for directory in [Path.cwd(), *Path.cwd().parents]:
        if (directory / "pyproject.toml").is_file():
            return directory
    return Path.cwd()


# ── Command registration (preserves original help-output order) ───────

app.command()(_capabilities.capabilities)
app.command()(_agent.agent)
app.command()(_sessions.sessions)
app.command()(_cost.cost)
app.command()(_cost.cost_profile)
app.command()(_tokens.tokens)
app.command()(_push.push)
app.command(name="fast-push")(_fast_push.fast_push)
app.add_typer(_info.info_app, name="info")
app.command()(_ui.ui)
app.command()(_admin.admin)
app.command()(_admin.dashboard)
app.command()(_login.login)
app.command()(_login.logout)
app.add_typer(config_app, name="config")
app.add_typer(ci_app, name="ci")
app.add_typer(review_app, name="review")
app.add_typer(review_request_app, name="review-request")


def _load_eval_app() -> "typer.Typer":
    """Import the real ``t3 eval`` app, and register the seam it owns on the way.

    ``register_command_registry_provider`` used to be called at this module's import
    time, which is what made the eval package a startup dependency in the first
    place. Moving the call here keeps the seam filled for every consumer that can
    reach it - the provider is read by ``build_command_registry``, and the only route
    to that is the ``skill-command-validity`` lane, which is itself an ``eval``
    subcommand and therefore cannot run without this loader having run first.
    """
    from teatree.cli.eval import eval_app
    from teatree.cli.eval.skill_command_lane import register_command_registry_provider

    register_command_registry_provider(_build_skill_command_registry)
    return eval_app


# The help line is duplicated from ``teatree.cli.eval.app``: reading it from there would import what this defers.
app.add_typer(
    lazy_sub_app(
        _load_eval_app,
        "Behavioral eval harness — bare `t3 eval` runs the whole suite; subcommands target one lane.",
    ),
    name="eval",
)
app.add_typer(lazy_sub_app(lambda: import_module("teatree.cli.doctor").doctor_app, DOCTOR_HELP), name="doctor")
app.add_typer(tool_app, name="tool")
app.add_typer(lazy_sub_app(lambda: import_module("teatree.cli.setup").setup_app, SETUP_HELP), name="setup")
app.add_typer(assess_app, name="assess")
app.add_typer(lazy_sub_app(lambda: import_module("teatree.cli.loop").loop_app, LOOP_HELP), name="loop")
app.add_typer(goal_app, name="goal")
app.add_typer(worker_app, name="worker")
app.add_typer(loops_app, name="loops")
app.add_typer(mcp_app, name="mcp")
app.add_typer(browser_app, name="browser")
app.add_typer(lazy_sub_app(lambda: import_module("teatree.cli.notion").notion_app, NOTION_HELP), name="notion")
app.add_typer(prompts_app, name="prompts")
app.add_typer(slack_app, name="slack")
app.add_typer(task_app, name="task")
app.add_typer(recover_app, name="recover")
app.add_typer(dogfood_app, name="dogfood")
app.add_typer(dream_app, name="dream")
app.add_typer(mutation_app, name="mutation")
app.add_typer(directive_app, name="directive")
app.add_typer(hook_app, name="hook")


# ── Django-dependent overlay command groups ───────────────────────────


def register_overlay_commands(allowlist: set[str] | None = None) -> None:
    """Register all installed overlays as subcommand groups.

    No Django bootstrap needed — commands delegate to manage.py via subprocess.
    Pass *allowlist* of entry names (e.g. ``{"t3-teatree"}``) to register a subset.
    """
    from teatree.config import OverlayEntry, discover_overlays

    installed = discover_overlays()

    # Idempotent across calls: an overlay group already on ``app`` (from an
    # earlier call — the reference builder, the registry, and the
    # command-catalogue provider each register the ``teatree`` overlay lazily)
    # must not be re-added, or Typer would carry a duplicate group.
    registered: set[str] = {info.name for info in app.registered_groups if info.name}
    for entry in installed:
        if allowlist is not None and entry.name not in allowlist:
            continue
        short_name = OverlayEntry.canonical_overlay_name(entry.name)
        if short_name in registered:
            continue
        registered.add(short_name)
        project_path = entry.project_path
        # Entry-point overlays use teatree base settings; TOML overlays with their own
        # project dir may have a settings module stored in overlay_class as fallback.
        if project_path and ":" not in entry.overlay_class and entry.overlay_class:
            settings_module = entry.overlay_class
        else:
            settings_module = SETTINGS_MODULE
        overlay_app = OverlayAppBuilder(entry.name, project_path, settings_module).build()
        app.add_typer(overlay_app, name=short_name)


def _front_door_overlay_names() -> set[str]:
    """The overlay the front-door lanes introspect: ``t3-teatree`` where installed, else the one overlay there is."""
    from teatree.config import discover_overlays

    names = {entry.name for entry in discover_overlays()}
    return names if names and "t3-teatree" not in names else {"t3-teatree"}


def assemble_front_door_app() -> typer.Typer:
    """Register the front-door overlay group onto the root app and return it.

    Both inverted lanes below need the ``t3 <overlay> …`` leaves present on the
    assembled app before they introspect it: ``t3 teatree …`` where that overlay is
    installed, else the group of the one overlay the install registers. The registration
    is idempotent (``register_overlay_commands`` skips an already-registered group), so
    the two callers share this one bootstrap instead of each open-coding the allowlisted
    ``register_overlay_commands`` call.
    """
    register_overlay_commands(allowlist=_front_door_overlay_names())
    return app


def _build_skill_command_registry() -> tuple[set[str], set[str], dict[str, frozenset[str] | None]]:
    """The live ``(valid_paths, group_paths, options)`` for the Tier-1 lane.

    Assembles the ``teatree`` overlay group so the ``t3 teatree …`` invocations
    skill docs cite resolve, then introspects the assembled root app. Lives here
    (the root CLI module) because the lane's dependency is inverted —
    ``teatree.cli.eval`` cannot import ``teatree.cli`` (cycle), so the parent
    injects this builder via ``register_command_registry_provider``.
    """
    from teatree.cli.command_tree import command_groups, command_options, command_paths

    teatree_app = assemble_front_door_app()
    return command_paths(teatree_app), command_groups(teatree_app), command_options(teatree_app)


def _build_command_catalogue() -> list[CommandRecord]:
    """The live command catalogue for the MCP ``command_search`` tool.

    Assembles the ``teatree`` overlay group (so ``t3 teatree …`` leaves are
    discoverable), then projects the assembled root app to one record per leaf.
    Inverted for the same reason as the registry — ``teatree.mcp``
    (integration) cannot import ``teatree.cli`` (interface), so the parent injects
    this builder via ``register_command_catalogue_provider``.
    """
    return command_catalogue(assemble_front_door_app())


# The eval-owned seam is filled by `_load_eval_app` instead: registering it here is
# what forced the eval package to be a startup import. The catalogue seam stays eager
# because `teatree.mcp.command_catalogue` is cheap and outside that package.
register_command_catalogue_provider(_build_command_catalogue)


# ── Entry point ──────────────────────────────────────────────────────


def main() -> None:  # pragma: no cover — console-script entry point (Typer dispatch glue)
    """Entry point for the ``t3`` console script."""
    register_overlay_commands()
    app(standalone_mode=True)
