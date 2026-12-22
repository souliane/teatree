import os
import shlex
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

if TYPE_CHECKING:
    from teatree.core.models import Worktree

import typer
from django_typer.management import TyperCommand, command

from teatree.config import OverlayEntry
from teatree.core.intake.resolve import resolve_worktree
from teatree.core.management.commands.e2e import Command as E2eCommand
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlay_name_resolution import overlay_name_of
from teatree.core.overlays.runtime import command_argv, command_cwd, command_env
from teatree.core.runners.service_launch import ServiceLauncher
from teatree.core.runners.testing_evidence import NO_TEST_COMMAND, head_under_test, record_test_command_head
from teatree.core.worktree.worktree_env import compose_project
from teatree.types import RunCommand, RunCommands
from teatree.utils.env import environ
from teatree.utils.git_containment.checkout_content import checkout_content_refusal
from teatree.utils.ports import get_worktree_ports
from teatree.utils.run import CommandFailedError, run_streamed

# uv's own error PREFIX when the project environment holds no such executable — anchored on
# `error:` so a suite that merely prints the phrase is not mistaken for one that never ran.
_UNSPAWNABLE_MARKER = "error: failed to spawn"

# A task leaf forwards everything after ``--`` verbatim, including a LEADING option, so
# `run tests -- --collect-only` is not parsed as the leaf's own flag.
_TASK_CONTEXT_SETTINGS = {
    "allow_extra_args": True,
    "allow_interspersed_args": False,
    "ignore_unknown_options": True,
}


def _unspawnable_message(label: str, runner: str, cwd: str, detail: str) -> str:
    """Name the command that provisions *cwd*, rather than restate the spawn failure."""
    fix = OverlayEntry.t3_command(overlay_name_of(get_overlay()), f"worktree provision --path {cwd}")
    return f"{label} could not start {runner!r} in {cwd} ({detail}).\nFix: {fix}"


class Command(TyperCommand):
    @command()
    def verify(
        self,
        path: str = typer.Option("", help="Worktree path (auto-detects from PWD if empty)."),
    ) -> dict[str, object]:
        """Check that dev services respond via HTTP, then advance FSM.

        Discovers ports from running docker-compose containers via
        ``docker compose port``.

        A failed probe exits 1 — the same contract ``workspace ready`` already holds. A
        report at exit 0 would tell CI and the loop that an unreachable service was
        verified.
        """
        worktree = resolve_worktree(path)
        project = compose_project(worktree)
        ports = get_worktree_ports(project)
        results: dict[str, dict[str, object]] = {}

        overlay = get_overlay()
        health_paths = dict(overlay.verify_endpoints(worktree))
        # Merge T3_HEALTH_ENDPOINTS env var (format: "service:path,service:path")
        for entry in os.environ.get("T3_HEALTH_ENDPOINTS", "").split(","):
            if ":" in entry:
                svc, path = entry.split(":", 1)
                health_paths[svc.strip()] = path.strip()
        urls = {name: f"http://localhost:{port}" for name, port in ports.items() if name not in {"postgres", "redis"}}
        if not urls:
            self.stderr.write(f"Verification did not run because no HTTP service port was discovered for {project}.")
            raise SystemExit(1)

        for name, base in urls.items():
            url = base + health_paths.get(name, "/")
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 — fixed http://localhost URL built from local ports
                    results[name] = {"url": url, "status": resp.status, "ok": True}
                    self.stdout.write(f"  {name}: {url} → {resp.status}")
            except Exception as exc:  # noqa: BLE001 — an endpoint probe failure is recorded as a failed check, never aborts the verify loop
                results[name] = {"url": url, "status": 0, "ok": False, "error": str(exc)}
                self.stderr.write(f"  {name}: {url} → FAILED ({exc})")

        if failed := sum(1 for check in results.values() if not check["ok"]):
            self.stderr.write(f"  {failed} of {len(results)} probe(s) failed")
            raise SystemExit(1)

        worktree.verify(urls=urls)
        worktree.save()
        return {
            "state": worktree.state,
            "urls": urls,
            "checks": results,
        }

    @command()
    def services(
        self,
        path: str = typer.Option("", help="Worktree path (auto-detects from PWD if empty)."),
    ) -> RunCommands:
        worktree = resolve_worktree(path)
        return get_overlay().run_commands(worktree)

    @command()
    def backend(self, path: str = typer.Option("", help="Worktree path (auto-detects from PWD if empty).")) -> str:
        """Start the backend via docker-compose. Host port is auto-mapped."""
        worktree = resolve_worktree(path)
        if refused := checkout_content_refusal(f"starting the backend of {worktree.worktree_path}"):
            self.stderr.write(refused)
            raise SystemExit(1)
        overlay = get_overlay()
        project = compose_project(worktree)
        compose_file = overlay.compose_file(worktree)
        if not compose_file:
            return "No docker-compose file found."

        env: dict[str, str] = {**environ(), **overlay.env_extra(worktree)}
        env.pop("VIRTUAL_ENV", None)

        cmd = ["docker", "compose", "-p", project, "-f", compose_file, "up", "-d", "web"]
        rc = run_streamed(cmd, env=env, check=False)
        if rc != 0:
            self.stderr.write(f"Backend start failed (docker compose up exit {rc}).")
            raise SystemExit(1)
        return "Backend started via docker-compose."

    @command(name="build-frontend")
    def build_frontend(
        self,
        *,
        path: Annotated[str, typer.Option(help="Worktree path (auto-detects from PWD if empty).")] = "",
        prod: Annotated[bool, typer.Option("--prod", help="Run the overlay's CI production build.")] = False,
    ) -> str:
        """Build the frontend app for production/testing.

        Every ``ok=False`` the launcher reports — no command configured, a build already
        in flight, a non-zero build exit — means nothing was built, so it stops the
        caller with exit 1 exactly as ``run tests`` / ``run lint`` do. Discarding ``ok``
        here would report a green gate over a build that never ran.

        ``--prod`` launches the overlay's ``build-frontend-prod`` command instead,
        so "does the production build pass?" has an answer that needs no raw build
        tool; an overlay declaring no such command fails loud rather than quietly
        building the dev configuration and reporting it as the production one.
        """
        service = "build-frontend-prod" if prod else "build-frontend"
        result = ServiceLauncher(resolve_worktree(path), service).run()
        if not result.ok:
            self.stderr.write(result.detail)
            raise SystemExit(1)
        return result.detail

    @command(context_settings=_TASK_CONTEXT_SETTINGS)
    def tests(
        self,
        ctx: typer.Context,
        path: str = typer.Option("", help="Worktree path (auto-detects from PWD if empty)."),
    ) -> str:
        """Run the project test suite.

        Extra arguments after ``--`` are appended to the test command
        (e.g. ``t3 <overlay> run tests -- path/to/test.py -k name``).

        The overlay's ``runtime.pre_run_steps(worktree, "tests")`` run first —
        the same prerequisite seam every service launch uses — so an overlay
        can keep its test environment fast and correct (e.g. clone/refresh a
        reusable test DB) without every caller re-deciding the prerequisites.
        """
        worktree = resolve_worktree(path)
        overlay = get_overlay()
        ServiceLauncher(worktree, "tests", overlay=overlay).prepare()
        command = overlay.test_command(worktree)
        head = head_under_test(worktree, command)
        try:
            result = self._dispatch_task(
                worktree, command, extra_args=ctx.args, label="Tests", missing_message=NO_TEST_COMMAND
            )
        except SystemExit:
            record_test_command_head(worktree)
            raise
        record_test_command_head(worktree, head)
        return result

    @command()
    def e2e(
        self,
        test_path: Annotated[str, typer.Argument(help="Targeted E2E spec path.")],
        target: Annotated[
            str, typer.Option(help="Spec target: dev, qa, local or stack; empty keeps the default.")
        ] = "",
    ) -> str:
        """Run one targeted E2E spec through the overlay's configured runner."""
        return E2eCommand().run(
            work_item="",
            test_path=test_path,
            at="",
            target=target,
            update_snapshots=False,
            docker=True,
            linked_to=0,
            branch="",
        )

    @command(context_settings=_TASK_CONTEXT_SETTINGS)
    def lint(
        self,
        ctx: typer.Context,
        path: str = typer.Option("", help="Worktree path (auto-detects from PWD if empty)."),
    ) -> str:
        """Run the overlay's lint pipeline on this worktree.

        Extra arguments after ``--`` are appended to the lint command
        (e.g. ``t3 <overlay> run lint -- --files <path>``).
        """
        worktree = resolve_worktree(path)
        overlay = get_overlay()
        return self._dispatch_task(
            worktree,
            overlay.lint_command(worktree),
            extra_args=ctx.args,
            label="Lint",
            missing_message="No lint command configured in the overlay.",
        )

    def _dispatch_task(
        self,
        worktree: "Worktree",
        cmd: list[str] | RunCommand,
        *,
        extra_args: list[str],
        label: str,
        missing_message: str,
    ) -> str:
        """Stream a worktree task command, surfacing a non-zero exit as ``SystemExit(1)``.

        Shared by ``run tests`` and ``run lint``: an overlay that cannot run
        the task explicitly asked for must stop the caller (CI/loop), not
        exit 0. The ``label`` names the task in the success/failure
        message; ``missing_message`` is shown when the overlay declares no
        command.
        """
        if refused := checkout_content_refusal(f"run {label} in {worktree.worktree_path}"):
            self.stderr.write(refused)
            raise SystemExit(1)
        args = list(command_argv(cmd))
        if not args:
            self.stderr.write(missing_message)
            raise SystemExit(1)

        # A plain-list command otherwise inherits whatever cwd the outer ``uv --directory``
        # hop chose, so ``--path`` resolved the row while the runner measured another
        # checkout — measured reporting the main clone's rootdir for a worktree.
        cwd: Path | str | None = command_cwd(cmd) or worktree.worktree_path or None

        args.extend(extra_args)
        env: dict[str, str] = {**environ(), **get_overlay().env_extra(worktree), **command_env(cmd)}
        env.pop("VIRTUAL_ENV", None)

        spawn_cwd = str(cwd) if cwd is not None else str(Path.cwd())
        self.stderr.write(f"{label}: {shlex.join(args)} (cwd={spawn_cwd})")

        try:
            run_streamed(args, cwd=cwd, env=env, check=True)
        except OSError as exc:
            self.stderr.write(_unspawnable_message(label, args[0], spawn_cwd, str(exc)))
            raise SystemExit(1) from None
        except CommandFailedError as exc:
            if _UNSPAWNABLE_MARKER in exc.stderr.lower():
                self.stderr.write(_unspawnable_message(label, args[0], spawn_cwd, f"exit {exc.returncode}"))
                raise SystemExit(1) from None
            self.stderr.write(f"{label} failed (exit {exc.returncode}).")
            raise SystemExit(1) from None
        return f"{label} completed."
