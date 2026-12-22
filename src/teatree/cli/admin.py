"""``t3 admin`` — run the Django admin for the teatree project.

Teatree IS the Django project, so the admin binds to the canonical teatree
database (the same control database every other ``t3`` command reads) — no overlay
or per-worktree DB context. ``core/admin.py`` registers the Ticket / Worktree /
Session / Task / TaskAttempt / PullRequest models, and ``urls.py`` mounts
``/admin/`` unconditionally (independent of ``DEBUG``).

The command makes the admin immediately usable from a cold checkout: it applies
migrations, collects static into ``STATIC_ROOT`` (so WhiteNoise serves the admin
and dashboard assets under gunicorn with DEBUG off), ensures a superuser exists
(creating one with no password, named by ``T3_ADMIN_USER``, when absent), opens
the browser, then serves ``teatree.wsgi:application`` under
gunicorn (a production WSGI server, not Django's dev ``runserver``) in the
foreground until interrupted. It is DEBUG-agnostic — nothing here reads or sets
``DEBUG``.

``admin`` and ``dashboard`` are the same command against two entry paths —
the admin index and the dashboard's landing page. On a host running the Docker stack, the URL
opened is the :mod:`teatree.utils.loopback_forward` one: the admin gunicorn binds
the CONTAINER's loopback, which a host browser cannot otherwise reach.

RUN FROM THE CONTAINERIZED CLI (the host launcher) THIS SERVES NOTHING. The stack's
``teatree-admin`` is already serving, so a second gunicorn would bind a loopback
no browser can reach — or collide outright with the first. The command instead
publishes the forward, records the resulting HOST url for the wrapper to open,
and exits; the host launcher is the only layer that runs on the host, so it owns both
the reachability probe and the browser.
"""

import os
import threading
import webbrowser
from urllib.parse import urlencode

import typer
from django.urls import reverse

from teatree import admin_gunicorn
from teatree.core.operator_auth.landing import DASHBOARD_ROUTES, LANDING_ROUTE
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.paths import data_dir_root
from teatree.utils import host_os
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.loopback_forward import FORWARD_PORT, ensure_admin_forward

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = admin_gunicorn.DEFAULT_PORT
ADMIN_ROUTE = "admin:index"
#: Where the containerized CLI leaves the resolved HOST url. Under ``data_dir_root()``,
#: which is bind-mounted, so the host launcher reads the same file on the host — the port the
#: wrapper opens is therefore the one the CLI resolved, never a second hardcoded copy.
BROWSE_URL_FILE = "admin-browse-url"
#: The role whose whole job IS to serve; every other container venue is an operator CLI.
# Which port the flag names depends on which venue answers it — gunicorn's bind when
# this process serves, the published HOST port when the stack's admin already does.
_PORT_HELP = (
    f"Port for the admin: gunicorn's bind when serving (default {_DEFAULT_PORT}), "
    f"else the published host port for the forward (default {FORWARD_PORT})."
)
_DEFAULT_ADMIN_USER = "admin"
_BROWSER_OPEN_DELAY_SECONDS = 1.5


def admin(
    *,
    host: str = typer.Option(_DEFAULT_HOST, "--host", help="Host interface for the admin gunicorn server."),
    port: int | None = typer.Option(None, "--port", help=_PORT_HELP),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open the browser at /admin/."),
) -> None:
    """Run the Django admin for the teatree project under a local gunicorn server."""
    _serve(host=host, port=port, no_browser=no_browser, route=ADMIN_ROUTE)


def dashboard(
    *,
    host: str = typer.Option(_DEFAULT_HOST, "--host", help="Host interface for the admin gunicorn server."),
    port: int | None = typer.Option(None, "--port", help=_PORT_HELP),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not open the browser at the dashboard."),
) -> None:
    """Open the teatree dashboard, served by the same local gunicorn as the admin."""
    _serve(host=host, port=port, no_browser=no_browser, route=LANDING_ROUTE)


def serving_here() -> bool:
    """Whether THIS process is the one that must run gunicorn.

    False only for the containerized operator CLI, where the stack's ``teatree-admin``
    already serves: binding a second gunicorn there reaches no browser at best and
    collides with the first at worst.
    """
    return not host_os.running_in_a_container() or os.environ.get(ROLE_SETTING) == Role.ADMIN


def _serve(*, host: str, port: int | None, no_browser: bool, route: str) -> None:
    ensure_django()
    path = reverse(route, urlconf=DASHBOARD_ROUTES)

    if not serving_here():
        _publish_running_admin(port=port, path=path)
        return

    _ensure_migrated()
    _collectstatic()
    superuser = _ensure_superuser()
    bound_port = port if port is not None else _DEFAULT_PORT
    forward = ensure_admin_forward()
    base_url = forward.url or f"http://{host}:{bound_port}"
    browse_url = (
        f"{base_url}{path}"
        if no_browser and os.environ.get(ROLE_SETTING) == Role.ADMIN
        else _operator_login_url(base_url, superuser, path)
    )

    typer.echo(f"teatree admin → {browse_url}")
    if forward.error:
        typer.echo(f"no loopback forward: {forward.error}")
    typer.echo(f"superuser '{superuser}'" if superuser else "choose an operator at sign-in")

    browser_timer = None if no_browser else _open_browser_when_ready(browse_url)

    try:
        _run_server(host, bound_port)
    finally:
        forward.close()
        if browser_timer is not None:
            browser_timer.join()


def _publish_running_admin(*, port: int | None, path: str) -> None:
    """Make the already-serving stack admin reachable from the host, and say where.

    ``--port`` here selects the HOST port the forward is published on, so the flag and
    the published mapping are one value. Unset it defaults to the documented forward
    port rather than gunicorn's, which is the container's and not ours to choose.
    """
    forward = ensure_admin_forward(port=port if port is not None else FORWARD_PORT)
    if not forward.url:
        _record_browse_url("")
        typer.echo(f"cannot reach the admin from the host: {forward.error}", err=True)
        raise typer.Exit(code=1)
    browse_url = _operator_login_url(forward.url, _ensure_superuser(), path)
    _record_browse_url(browse_url)
    typer.echo(f"teatree admin → {browse_url}")


def _operator_login_url(base_url: str, username: str | None, path: str) -> str:
    if username is None:
        return f"{base_url}/login/?{urlencode({'next': path})}"
    from django.contrib.auth import get_user_model

    from teatree.core.operator_auth.operator_login import create_local_login_link

    user = get_user_model().objects.get(username=username)
    return f"{base_url}{create_local_login_link(user, path)}"


def _record_browse_url(url: str) -> None:
    """Leave the resolved url where the host launcher reads it on the host; never fatal."""
    target = data_dir_root() / BROWSE_URL_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        with os.fdopen(os.open(target, flags, 0o600), "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(f"{url}\n")
    except OSError as exc:
        typer.echo(f"could not record the browse url at {target}: {exc}", err=True)


def _ensure_migrated() -> None:
    from django.core.management import call_command

    from teatree.core.gates.schema_guard import migrate_self_db

    migrate_self_db()
    call_command("migrate", run_syncdb=True, verbosity=0)


def _collectstatic() -> None:
    """Populate ``STATIC_ROOT`` so WhiteNoise serves the dashboard assets under gunicorn.

    Runs on every admin boot (before gunicorn spawns and scans ``STATIC_ROOT``) so a
    cold checkout serves ``/static/`` with DEBUG off — without it the dashboard CSS
    and vendored JS 404 wholesale.
    """
    from django.core.management import call_command

    call_command("collectstatic", interactive=False, verbosity=0)


def _ensure_superuser() -> str | None:
    """The sole superuser's name, creating one with no password when none exists; ``None`` when there are several."""
    from django.contrib.auth import get_user_model

    user_model = get_user_model()
    existing = list(user_model.objects.filter(is_superuser=True).order_by("pk")[:2])
    if len(existing) > 1:
        return None
    if existing:
        return existing[0].get_username()

    username = os.environ.get("T3_ADMIN_USER") or _DEFAULT_ADMIN_USER
    user_model.objects.create_superuser(username=username, email="", password=None)
    return username


def _open_browser_when_ready(url: str) -> threading.Timer:
    """Open the browser shortly after the server has had time to bind.

    Returns the started timer so the caller can join it once the server exits
    (and so the timer is not garbage-collected while still pending).
    """
    timer = threading.Timer(_BROWSER_OPEN_DELAY_SECONDS, webbrowser.open, args=(url,))
    timer.daemon = True
    timer.start()
    return timer


def _run_server(host: str, port: int) -> None:
    import sys

    from teatree.utils.run import CommandFailedError, run_streamed

    # gunicorn (a production WSGI server) against teatree's WSGI app — not
    # Django's dev ``runserver``, which is single-threaded, unfit for a
    # long-running process, and DEBUG-coupled. ``sys.executable -m gunicorn``
    # pins the tool-venv interpreter that has teatree + gunicorn on its path (a
    # bare ``gunicorn`` shim could resolve to a different environment with no
    # teatree, the same failure mode the old runserver invocation guarded).
    cmd = [
        sys.executable,
        "-m",
        "gunicorn",
        "teatree.wsgi:application",
        "--config",
        admin_gunicorn.CONFIG,
        "--bind",
        f"{host}:{port}",
    ]
    try:
        run_streamed(cmd)
    except KeyboardInterrupt:
        return
    except CommandFailedError as exc:
        raise SystemExit(exc.returncode) from exc
