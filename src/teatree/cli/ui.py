"""``t3 ui`` — a trogon-backed terminal browser for the whole command tree.

Requires the optional ``ui`` dependency group (``uv sync --group ui``).
"""

import typer

from teatree.utils.django_bootstrap import ensure_django


def ui() -> None:
    """Browse and run every t3 command in an interactive terminal UI.

    Requires the ``ui`` dependency group: ``uv sync --group ui``
    """
    try:
        from trogon.trogon import Trogon
    except ImportError:
        typer.echo("ui browser requires the 'ui' extra: uv sync --group ui")
        raise typer.Exit(code=1) from None

    ensure_django()

    from typer.main import get_group

    from teatree.cli import app, register_overlay_commands

    register_overlay_commands()
    Trogon(get_group(app), app_name="t3").run()
