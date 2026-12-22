"""A t3 command path resolved to the click node behind it, through the Django TyperCommand proxies."""

import importlib
import importlib.util
from collections.abc import Iterator

import click
from django.apps import apps
from django.core.exceptions import AppRegistryNotReady, ImproperlyConfigured
from django.core.management import get_commands
from typer.main import get_command

from teatree.cli.overlay import OVERLAY_PROXY_COMMANDS


def iter_resolved_subtree(
    cmd: click.Command, parts: list[str], parent_ctx: click.Context | None
) -> Iterator[tuple[list[str], click.Command, click.Context]]:
    ctx = click.Context(cmd, info_name=parts[-1], parent=parent_ctx)
    yield parts, cmd, ctx
    if isinstance(cmd, click.Group):
        for sub_name in cmd.list_commands(ctx):
            sub_cmd = cmd.get_command(ctx, sub_name)
            if sub_cmd is None:
                continue
            real = resolve_proxy_leaf(sub_cmd)
            if real is not None:
                sub_cmd = real
            yield from iter_resolved_subtree(sub_cmd, [*parts, sub_name], parent_ctx=ctx)


def resolve_click_command(
    click_app: click.Command, parts: list[str], *, base_name: str
) -> tuple[click.Command, click.Context]:
    """Navigate from the app root to the command named by *parts*.

    Returns the command plus its context chain (each ``info_name`` set) so help
    renders under the right ``t3 <sub> …`` program name. Mirrors the traversal in
    :func:`_iter_command_tree`, resolving overlay proxies to their real leaf at each hop.
    """
    path = " ".join([base_name, *parts])
    cmd = resolve_proxy_leaf(click_app) or click_app
    ctx = click.Context(cmd, info_name=base_name)
    for part in parts:
        if not isinstance(cmd, click.Group):
            msg = f"{path}: '{part}' has no subcommands"
            raise KeyError(msg)
        sub = cmd.get_command(ctx, part)
        if sub is None:
            msg = f"{path}: unknown command '{part}'"
            raise KeyError(msg)
        cmd = resolve_proxy_leaf(sub) or sub
        ctx = click.Context(cmd, info_name=part, parent=ctx)
    return cmd, ctx


def command_module_path(name: str) -> str:
    """The module of management command *name*: a core command, else wherever Django's command registry finds it."""
    core = f"teatree.core.management.commands.{name}"
    if importlib.util.find_spec(core) is not None:
        return core
    # get_commands caches its first answer: read before the apps load, it would hide every app's commands for good.
    apps.check_apps_ready()
    return f"{get_commands()[name]}.management.commands.{name}"


def resolve_proxy_leaf(cmd: click.Command) -> click.Command | None:
    """Return the underlying Django TyperCommand's click leaf for an overlay proxy.

    Overlay leaves (``t3 teatree worktree provision`` etc.) are proxies that forward
    ``--help`` to ``manage.py``; their click object has no real options.  When
    the proxy marker is present, swap it for the TyperCommand's own click tree
    so the doc renders the real flags.  Returns ``None`` on any import failure,
    including a command module that needs Django configured when it is not (the
    standalone docs checker) — the walker falls back to the proxy's stub help.
    """
    callback = getattr(cmd, "callback", None)
    name = getattr(callback, "__name__", "")
    proxy = OVERLAY_PROXY_COMMANDS.get(name) if name else None
    if proxy is None:
        return None
    group_name, sub_name = proxy
    try:
        module = importlib.import_module(command_module_path(group_name))
        real_root = get_command(module.Command.typer_app)
    except (ImportError, AttributeError, KeyError, ImproperlyConfigured, AppRegistryNotReady):
        return None
    if not isinstance(real_root, click.Group):
        return real_root
    real_ctx = click.Context(real_root, info_name=group_name)
    return real_root.get_command(real_ctx, sub_name)
