"""What a run's inputs resolve to before any runner is chosen.

Five decisions the ``e2e`` command makes before it dispatches: which dual-env
target was asked for, which backend ticket a run is linked to, where its
artifacts belong, which frontend port serves it, and the per-target trio the
environment is built from. They share one shape — read the user's input, refuse
with an exit code the caller cannot mistake for a value, or return the resolved
answer — so they live together and the command keeps only the dispatch.

Each takes ``write`` rather than a command, so nothing here needs Django's
management plumbing to be exercised.
"""

import os
import socket
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from teatree import visual_qa
from teatree.config import E2ERepo
from teatree.core.e2e_scenario import E2E_TENANT_ENV, ServedFrontend
from teatree.core.intake.resolve import resolve_worktree
from teatree.core.management.commands import _e2e_discovery as _disc
from teatree.core.management.commands import _e2e_runners as _runners
from teatree.core.management.commands import _e2e_specs_checkout as _specs
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.worktree_env import compose_project
from teatree.utils.ports import host_published_port_host

#: Bound at module level under the names the command re-exports, so a caller can
#: patch one attribute here and reach the call this module actually makes.
_discover_frontend_port = _disc.discover_frontend_port
_ticket_frontend_projects = _disc.ticket_frontend_projects
_resolve_linked_worktree = _disc.resolve_linked_worktree
_linked_env_cache = _disc.linked_env_cache

Write = Callable[[str], None]
RequirePort = Callable[[Worktree, "Ticket | None"], int]
ServeFrontend = Callable[[Worktree], ServedFrontend | None]


class TargetEnv(NamedTuple):
    """Where a run points: the frontend, its compose project and env cache, the spec mode, the specs to run."""

    frontend_url: str | None
    compose_project: str | None
    env_cache: dict[str, str] | None
    spec_target: str
    specs_dir: str = ""

    @staticmethod
    def local_url(port: int) -> str:
        """The page a local run opens, which a container serves itself (a run pod) or its Docker host publishes.

        A native run says ``localhost``, the name a page's sign-in and cookies are set up for.
        """
        published = host_published_port_host()
        host = published if published == "localhost" else _disc.detect_local_address(port) or published
        return f"http://{host}:{port}"


_REMOTE_TARGETS = frozenset({"dev", "qa"})
_TARGETS = frozenset({"dev", "qa", "local", "stack"})
_MAX_PORT = 65535


def resolve_spec_target(resolved_target: str) -> str:
    """Return the environment mode specs should use for an execution target."""
    return "local" if resolved_target == "stack" else resolved_target


def resolve_visual_qa_base_url(worktree: Worktree) -> str:
    try:
        port = _disc.compose_frontend_port(compose_project(worktree))
    except FileNotFoundError as exc:
        message = "nothing here can serve the branch's pages: this machine has no Docker, and no page server is set up"
        raise visual_qa.NoPageServerError(message) from exc
    if port is None:
        message = "no server for this branch"
        raise RuntimeError(message)
    host = _disc.detect_local_address(port) or host_published_port_host()
    return f"http://{host}:{port}"


def _stack_frontend_url(e2e_config: Mapping[str, str], *, write: Write) -> str:
    """Resolve and probe an overlay-declared host-published stack frontend."""
    raw_port = e2e_config.get("stack_frontend_port", "")
    try:
        port = int(raw_port)
    except ValueError:
        port = 0
    if not 1 <= port <= _MAX_PORT:
        write(
            "--target stack requires get_e2e_config() to declare a valid 'stack_frontend_port'.",
        )
        raise SystemExit(2) from None

    host = host_published_port_host()
    url = f"http://{host}:{port}"
    try:
        with socket.create_connection((host, port), timeout=1):
            pass
    except OSError as exc:
        remedy = e2e_config.get("stack_start_command", "").strip()
        suffix = f" Run `{remedy}` first." if remedy else " Start the overlay's stack tunnel first."
        write(f"Stack frontend is not reachable at {url}.{suffix}")
        raise SystemExit(1) from exc
    return url


def require_frontend_port(worktree: Worktree, linked_ticket: "Ticket | None", *, write: Write) -> int:
    port = _discover_frontend_port(worktree, linked_ticket=linked_ticket)
    if port is None:
        probed = ", ".join(_ticket_frontend_projects(worktree, linked_ticket=linked_ticket)) or "none"
        write(
            f"Frontend not running (no docker `frontend` service in [{probed}], "
            "no local process on 4200). Run `t3 <overlay> worktree start` first.",
        )
        raise SystemExit(1)
    return port


@dataclass(frozen=True)
class FrontendConfig:
    e2e: Mapping[str, str]
    serve: ServeFrontend | None = None


_DEFAULT_FRONTEND_CONFIG = FrontendConfig({})


def resolve_target_env(
    resolved_target: str,
    linked_ticket: "Ticket | None",
    *,
    write: Write,
    require_port: RequirePort,
    frontend: FrontendConfig = _DEFAULT_FRONTEND_CONFIG,
) -> TargetEnv:
    """Resolve where the run points, for ``build_e2e_env`` and the specs source.

    ``serve_frontend`` is the overlay's way to supply a local frontend where no docker stack runs: a
    :class:`ServedFrontend`, or ``None`` to fall through to the worktree's own stack. Its spec mode and specs
    directory win over the defaults. A ``RuntimeError`` from it refuses the run.
    """
    spec_target = resolve_spec_target(resolved_target)
    if resolved_target in _REMOTE_TARGETS:
        return TargetEnv(None, None, None, spec_target)

    if resolved_target == "stack":
        return TargetEnv(_stack_frontend_url(frontend.e2e, write=write), None, None, spec_target)

    if linked_ticket is not None:
        linked_wt = _resolve_linked_worktree(linked_ticket)
        if linked_wt is not None:
            port = require_port(linked_wt, linked_ticket)
            return TargetEnv(
                TargetEnv.local_url(port), compose_project(linked_wt), _linked_env_cache(linked_wt), spec_target
            )

    worktree = resolve_worktree()
    if frontend.serve is not None:
        try:
            if served := frontend.serve(worktree):
                return TargetEnv(served.url, None, None, served.spec_target, served.specs_dir)
        except RuntimeError as exc:
            write(f"--target local: {exc}")
            raise SystemExit(1) from exc
    port = require_port(worktree, linked_ticket)
    return TargetEnv(TargetEnv.local_url(port), compose_project(worktree), None, spec_target)


@contextmanager
def resolve_specs_path(
    repo: str, branch: str, specs_dir: str, *, overlay_repo: E2ERepo | None, write: Write
) -> Generator[Path]:
    try:
        if specs_dir:
            path = Path(specs_dir)
            with _specs.hold_existing_suite(_runners.get_data_dir(_specs.SPECS_NAMESPACE), path):
                _runners.ensure_external_e2e_dependencies(path)
                yield path
        else:
            with _runners.resolve_external_specs_path(repo, branch, overlay_repo=overlay_repo) as path:
                yield path
    except _runners.E2eSpecsResolutionError as exc:
        write(str(exc))
        raise SystemExit(exc.exit_code) from exc
    except _runners.SpecsCheckoutBusyError as exc:
        write(str(exc))
        raise SystemExit(1) from exc


def require_remote_base_url(env: Mapping[str, str], resolved_target: str, *, write: Write) -> None:
    """Refuse a remote run that neither the caller nor the overlay pointed at a deployed URL."""
    if resolved_target in _REMOTE_TARGETS and not env.get("BASE_URL"):
        write(
            f"--target {resolved_target} requires BASE_URL (the deployed environment URL) to be set — "
            f"export it, or run from a ticket worktree / with {E2E_TENANT_ENV}=<tenant> so the overlay can derive it."
        )
        raise SystemExit(1)


def run_banner(specs_path: Path, resolved_target: str, env: Mapping[str, str]) -> str:
    """The lines an external run prints before Playwright starts: where, against what, for whom."""
    lines = [f"  Running from: {specs_path}", f"  Target: {resolved_target}", f"  BASE_URL: {env['BASE_URL']}"]
    if env.get(E2E_TENANT_ENV):
        lines.append(f"  {E2E_TENANT_ENV}: {env[E2E_TENANT_ENV]}")
    return "\n".join(lines)


def resolve_linked_ticket(linked_to: int, *, write: Write) -> "Ticket | None":
    """Resolve ``--linked-to <pk>`` to a Ticket or exit on misconfig.

    ``0`` means "no link" — return None. A non-zero pk that misses must fail fast:
    silently falling through would mask the user's intent to route at a specific backend
    stack.
    """
    if not linked_to:
        return None
    try:
        return Ticket.objects.get(pk=linked_to)
    except Ticket.DoesNotExist:
        write(
            f"--linked-to ticket pk={linked_to} not found. "
            "Pass the backend ticket's pk (see `t3 <overlay> ticket list`).",
        )
        raise SystemExit(2) from None


def resolve_artifacts_dir(explicit: str, *, write: Write) -> str:
    """Resolve the out-of-repo E2E artifacts root the runner exports.

    An explicit ``--artifacts-dir`` is honoured but REFUSED when it resolves
    inside a repo working tree (captures never live in a source tree). Empty
    derives ``<ticket_dir>/.t3-cache/artifacts`` from the resolved worktree; an
    unresolvable worktree yields ``""`` (the var is simply not exported).
    """
    if explicit:
        try:
            _runners.refuse_artifacts_dir_in_repo(Path(explicit))
        except _runners.ArtifactsDirInRepoError as exc:
            write(str(exc))
            raise SystemExit(2) from exc
        return str(Path(explicit).expanduser())
    try:
        worktree = resolve_worktree()
    except Exception:  # noqa: BLE001 — an unresolvable worktree degrades to no artifacts dir, never aborts
        return ""
    wt_path = worktree.worktree_path if worktree else ""
    return str(_runners.e2e_artifacts_root(wt_path)) if wt_path else ""


def resolve_target(target: str, *, write: Write) -> str:
    """Resolve the dual-env target deterministically.

    Explicit values are ``dev`` / ``qa`` / ``local`` / ``stack``. Empty infers it:
    ``BASE_URL`` means remote ``dev``, else ``local``.
    """
    normalized = target.strip().lower()
    if normalized in _TARGETS:
        return normalized
    if normalized:
        write(f"--target must be 'dev', 'qa', 'local', or 'stack', got {target!r}.")
        raise SystemExit(2)
    return "dev" if os.environ.get("BASE_URL") else "local"
