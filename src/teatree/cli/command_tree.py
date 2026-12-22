"""Typer/Click command-tree introspection — the SSOT for "is ``t3 …`` real".

Walks a Typer app's command tree in-process (no subprocess). Lives INSIDE the
``teatree.cli`` module (beside the app and the overlay proxies it resolves)
because both consumers need it from here:

*   ``teatree.cli`` itself registers the skill-command-validity registry
    provider — it must build the ``(command_paths, command_groups)`` registry
    from its own assembled app, and a lower CLI submodule importing back up into
    ``teatree.cli`` would be a cycle. Housing the introspection here keeps that
    an intra-module call.
*   ``teatree.cli_reference`` re-exports these on a forward edge for the docs
    checker, the CLI-reference generator and the tests.

"""

import contextlib
import importlib
import io
import os
import re
from collections.abc import Generator, Iterator

import click
import typer
from typer.main import get_command

from teatree.cli.proxy_resolution import iter_resolved_subtree, resolve_click_command, resolve_proxy_leaf
from teatree.mcp.command_catalogue import CommandRecord

# A fixed console width and no inherited tty or COLUMNS, so the help boxes wrap the same on every machine.
_RENDER_WIDTH = 80


def build_cli_reference_from_app(app: typer.Typer, *, base_name: str = "t3") -> str:
    """Walk *app* and return a CLI reference in markdown."""
    with _pinned_render_environment():
        return _build_cli_reference_from_command(get_command(app), base_name=base_name)


def _build_cli_reference_from_command(click_app: click.Command, *, base_name: str = "t3") -> str:
    lines = [
        "# CLI Reference",
        "",
        f"Generated from `{base_name}` command tree.",
        "",
    ]
    for parts, cmd, ctx in _iter_command_tree(click_app, base_name=base_name):
        help_text = _get_help_text(cmd, ctx)
        name = " ".join(parts)
        heading = "#" * min(len(parts) + 1, 6)
        lines.extend([f"{heading} `{name}`", "", "```", help_text, "```", ""])
    return "\n".join(lines) + "\n"


def _iter_command_tree(
    root: click.Command, *, base_name: str = "t3"
) -> Iterator[tuple[list[str], click.Command, click.Context]]:
    """Pre-order walk of *root*'s command tree, resolving overlay proxies.

    Yields ``(parts, cmd, ctx)`` for every node — the root, each group, and each
    leaf — in depth-first order. *cmd* is the proxy-resolved click command (an
    overlay proxy is swapped for its real TyperCommand leaf) and *ctx* is its
    context, its ``info_name`` chain set so ``--help`` renders under the right
    ``t3 <sub> …`` program name. The public projections — :func:`command_paths`,
    :func:`command_groups` and :func:`command_catalogue` — each filter or shape
    this one traversal rather than re-implementing it.
    """
    real = resolve_proxy_leaf(root)
    if real is not None:
        root = real
    yield from iter_resolved_subtree(root, [base_name], parent_ctx=None)


@contextlib.contextmanager
def _pinned_render_environment() -> Generator[None]:
    """Force a fixed render width and strip env-derived sizing for the duration.

    rich resolves the console width from ``os.get_terminal_size`` (a tty),
    then ``$COLUMNS``, then a fallback. typer's rich help console honours the
    module-level ``MAX_WIDTH``/``FORCE_TERMINAL`` knobs. Pinning all of these
    makes the help boxes wrap deterministically; the originals are restored on
    exit so this never leaks into the surrounding process.
    """
    rich_utils = importlib.import_module("typer.rich_utils")

    saved_max_width = rich_utils.MAX_WIDTH
    saved_force_terminal = rich_utils.FORCE_TERMINAL
    saved_columns = os.environ.get("COLUMNS")
    saved_lines = os.environ.get("LINES")
    rich_utils.MAX_WIDTH = _RENDER_WIDTH
    rich_utils.FORCE_TERMINAL = False
    os.environ["COLUMNS"] = str(_RENDER_WIDTH)
    os.environ.pop("LINES", None)
    try:
        yield
    finally:
        rich_utils.MAX_WIDTH = saved_max_width
        rich_utils.FORCE_TERMINAL = saved_force_terminal
        for key, value in (("COLUMNS", saved_columns), ("LINES", saved_lines)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


_HOME_ROOTED_PATH = re.compile(r"^(?:/[^/]+)+/(\.[^/]+)$")
_ABS_HOME_PATH = re.compile(r"/(?:Users|home|root|private|var|tmp)/[^\s\]│]*/(\.[A-Za-z0-9._-]+)")


def _tilde_display(value: object) -> str | None:
    """Return the ``~/<name>`` display for a home-rooted dotfile default, else ``None``.

    Only a path of the shape ``<abs-home-dir>/.<name>`` qualifies — e.g.
    ``Path.home() / ".gitconfig"``. Folding it to a short ``~/<name>`` string
    BEFORE rich renders it keeps the help box from wrapping/truncating on the
    absolute path's length (which varies by host), so the bytes are stable.
    """
    if not isinstance(value, os.PathLike):
        return None
    match = _HOME_ROOTED_PATH.match(str(value))
    return f"~/{match.group(1)}" if match else None


@contextlib.contextmanager
def _tilde_path_defaults(root: click.Command) -> Generator[None]:
    """Temporarily render home-rooted dotfile param defaults as ``~/<name>``.

    rich wraps and truncates the ``[default: …]`` cell to the (pinned) box width,
    so an absolute home path that is short on one host but long on another
    produces different bytes — the truncation is baked in at render time, too
    late for a post-render string fold. Rewriting the click param default to a
    short ``~``-prefixed string before rendering makes the cell identical
    everywhere. Originals are restored on exit.
    """
    patched: list[tuple[click.Parameter, object]] = []

    def _visit(cmd: click.Command, ctx: click.Context | None) -> None:
        real = resolve_proxy_leaf(cmd)
        target = real if real is not None else cmd
        for param in target.params:
            display = _tilde_display(getattr(param, "default", None))
            if display is not None:
                patched.append((param, param.default))
                param.default = display
        if isinstance(target, click.Group):
            sub_ctx = click.Context(target, info_name="t3", parent=ctx)
            for name in target.list_commands(sub_ctx):
                sub = target.get_command(sub_ctx, name)
                if sub is not None:
                    _visit(sub, sub_ctx)

    _visit(root, None)
    try:
        yield
    finally:
        for param, original in patched:
            param.default = original


def _normalize_home_paths(markdown: str) -> str:
    """Backstop fold of any residual absolute home path to ``~``.

    ``_tilde_path_defaults`` handles the known home-rooted Option defaults before
    rich can wrap them; this catches any home-rooted dotfile path that slips into
    free-form help prose, so an absolute home path never reaches the public doc.
    """
    return _ABS_HOME_PATH.sub(r"~/\1", markdown)


def render_cli_reference_deterministic(app: typer.Typer, *, base_name: str = "t3") -> str:
    """Render the CLI reference so the bytes are identical across environments.

    The one seam every generator path uses: pin the render width,
    drop env-derived sizing, fold home-rooted defaults to ``~`` before rich wraps
    them, and backstop-normalize any residual absolute home path.
    """
    click_app = get_command(app)
    with _pinned_render_environment(), _tilde_path_defaults(click_app):
        markdown = _build_cli_reference_from_command(click_app, base_name=base_name)
    markdown = _normalize_home_paths(markdown)
    return "\n".join(line.rstrip() for line in markdown.splitlines()).rstrip("\n") + "\n"


def render_help_blocks(app: typer.Typer, paths: list[list[str]], *, base_name: str = "t3") -> str:
    """Render the ``--help`` output of each command path in *paths* deterministically.

    The CLI analog of :func:`render_cli_reference_deterministic` for a CURATED set
    of commands rather than the whole tree: each entry of *paths* is the token list
    under *base_name* (``[]`` → ``t3``, ``["loop"]`` → ``t3 loop``). The bytes are
    identical across environments — the same seam (pinned width, no env-derived
    sizing, home-rooted dotfile defaults folded to ``~``) the full reference uses.
    """
    click_app = get_command(app)
    sections: list[str] = []
    with _pinned_render_environment(), _tilde_path_defaults(click_app):
        for parts in paths:
            cmd, ctx = resolve_click_command(click_app, parts, base_name=base_name)
            name = " ".join([base_name, *parts])
            sections.append(f"## `{name}`\n\n```\n{_get_help_text(cmd, ctx)}\n```")
    doc = _normalize_home_paths("\n\n".join(sections))
    return "\n".join(line.rstrip() for line in doc.splitlines()).rstrip("\n") + "\n"


def command_paths(app: typer.Typer, *, base_name: str = "t3") -> set[str]:
    """Every resolvable command path in *app*, e.g. ``{"t3 loop status", …}``.

    The SSOT for "is ``t3 <sub> …`` a real command" — used by the skill
    static-invocation validator so a renamed/removed subcommand
    cited in a SKILL.md fails CI instead of misleading an agent. Includes
    every group node too (a bare ``t3 loop`` is a valid no-args-is-help
    invocation).
    """
    return {" ".join(parts) for parts, _cmd, _ctx in _iter_command_tree(get_command(app), base_name=base_name)}


def _emits_json(cmd: click.Command) -> bool:
    """Whether *cmd* exposes a machine-readable ``--json`` / ``--format`` output.

    Both output shapes in the tree signal parseable output: a boolean ``--json``
    flag and a ``--format`` selector (text|json). The catalogue carries the flag
    so ``command_search`` can tell an agent a command it can parse from one it
    must scrape.
    """
    for param in getattr(cmd, "params", []):
        opts = [*getattr(param, "opts", []), *getattr(param, "secondary_opts", [])]
        if "--json" in opts or "--format" in opts:
            return True
    return False


def command_catalogue(app: typer.Typer, *, base_name: str = "t3") -> list[CommandRecord]:
    """Every command in *app* an agent can run, as a ``CommandRecord`` for ``command_search``.

    Walks the tree exactly like :func:`command_paths` — resolving overlay proxies
    to their real click leaf so the summary and ``--json`` detection see the true
    command — but emits one record per leaf, or per group that runs its own callback with no
    subcommand (``t3 recover``), never per group that only lists its children, carrying the full
    ``path``, its short help ``summary``, and whether it ``emits_json``. This is
    the CLI-side of the inverted ``command_search`` dependency: ``teatree.cli``
    builds it from its own assembled app and registers it into the mcp seam.
    """
    return [
        CommandRecord(
            path=" ".join(parts),
            summary=cmd.get_short_help_str(limit=200),
            emits_json=_emits_json(cmd),
        )
        for parts, cmd, _ctx in _iter_command_tree(get_command(app), base_name=base_name)
        if not isinstance(cmd, click.Group) or (cmd.invoke_without_command and not cmd.commands)
    ]


def _passes_unknown_options(cmd: click.Command) -> bool:
    return bool(cmd.ignore_unknown_options or cmd.context_settings.get("ignore_unknown_options"))


def command_options(app: typer.Typer, *, base_name: str = "t3") -> dict[str, frozenset[str] | None]:
    """The option strings each path of :func:`command_paths` takes; ``None`` for one that passes unknown ones on."""
    return {
        " ".join(parts): None
        if _passes_unknown_options(cmd)
        else frozenset(
            opt for param in cmd.get_params(ctx) for opt in (*param.opts, *param.secondary_opts) if opt.startswith("-")
        )
        for parts, cmd, ctx in _iter_command_tree(get_command(app), base_name=base_name)
    }


def command_groups(app: typer.Typer, *, base_name: str = "t3") -> set[str]:
    """Subset of :func:`command_paths` whose nodes are click groups.

    A token after a group must be one of the group's children (else it
    is a typo'd subcommand, not an argument). Leaf commands take free
    args, so anything after a leaf is not drift. The validator needs the
    group/leaf distinction to tell ``t3 loop status <arg>`` (fine) from
    ``t3 loop statuss`` (drift) — ``loop`` is a group, ``statuss`` is not its
    child, so it must fail.
    """
    return {
        " ".join(parts)
        for parts, cmd, _ctx in _iter_command_tree(get_command(app), base_name=base_name)
        if isinstance(cmd, click.Group)
    }


def _get_help_text(cmd: click.Command, ctx: click.Context) -> str:
    """Get help text, capturing stdout for Typer/Rich commands."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cmd.get_help(ctx)
    captured = buf.getvalue().strip()
    return result if result and result.strip() else captured
