import json
import logging
from pathlib import Path

from django_fsm import can_proceed

from teatree.core.models import Worktree
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay_for_worktree
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.runners.service_launch import ServiceLauncher
from teatree.core.worktree.stack_probe import running_container_ids
from teatree.core.worktree.venue import unusable_path_reason
from teatree.core.worktree.worktree_env import compose_project, write_env_cache
from teatree.timeouts import CORE_DEFAULTS, DOCKER_COMPOSE_BUILD, DOCKER_COMPOSE_DOWN, DOCKER_COMPOSE_UP, TimeoutConfig
from teatree.utils.env import environ
from teatree.utils.git_containment.checkout_content import checkout_content_refusal
from teatree.utils.ports import get_worktree_ports
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

logger = logging.getLogger(__name__)


def _compose_files(compose_file: str) -> list[str]:
    flags = ["-f", compose_file]
    override = Path(compose_file).parent / "docker-compose.override.yml"
    if override.is_file():
        flags.extend(["-f", str(override)])
    return flags


def _run_compose_shutdown(project: str, operation: str, *flags: str, timeout: int | None) -> str | None:
    ceiling = CORE_DEFAULTS[DOCKER_COMPOSE_DOWN] if timeout is None else timeout
    try:
        result = run_allowed_to_fail(
            ["docker", "compose", "-p", project, operation, *flags], expected_codes=None, timeout=ceiling
        )
    except TimeoutExpired:
        failure = f"compose {operation} timed out after {ceiling}s"
    except OSError as exc:
        failure = f"could not run docker compose {operation}: {exc}"
    else:
        if result.returncode == 0:
            return None
        stderr = result.stderr.strip()
        failure = f"exit {result.returncode}: {stderr.splitlines()[-1] if stderr else '(no stderr)'}"
    logger.warning("docker compose %s for %s: %s", operation, project, failure[:300])
    return failure


def docker_compose_down(project: str, *, timeout: int | None = None, remove_volumes: bool = False) -> str | None:
    """Remove the project and its orphans. Only a final wipe requests volume removal."""
    flags = ["--remove-orphans"]
    if remove_volumes:
        flags.append("--volumes")
    return _run_compose_shutdown(project, "down", *flags, timeout=timeout)


class WorktreeStartRunner(RunnerBase):
    """Run the docker side-effects of ``Worktree.start_services()``.

    Executes after the FSM advances to ``SERVICES_UP``. Validates the worktree,
    runs overlay pre-run steps, writes the env cache and builds any missing
    image; only then replaces the containers (``down`` → ``up``) and records the
    auto-mapped host ports in ``Worktree.extra["ports"]``. Idempotent: re-firing
    replays the down/up cycle so a partially-failed previous run gets a clean
    retry.

    DESTROY LAST. Every fallible step runs BEFORE the ``down``, so a failure anywhere in
    preparation leaves the previous stack exactly as it was. In the reverse order an
    ordinary preparation error would leave the worktree with no stack. The ``down``
    makes a re-fire a clean retry of a partially-failed stack; it runs one statement
    before the ``up`` that replaces it, so the window in which the worktree has no
    containers is as short as the operation itself.
    """

    def __init__(
        self,
        worktree: Worktree,
        *,
        overlay: OverlayBase | None = None,
        timeouts: TimeoutConfig | None = None,
    ) -> None:
        self.worktree = worktree
        self.overlay = overlay or get_overlay_for_worktree(worktree)
        self.timeouts = timeouts or TimeoutConfig()

    def run(self) -> RunnerResult:
        worktree = self.worktree
        overlay = self.overlay
        if refused := checkout_content_refusal(f"starting the services of {worktree.worktree_path}"):
            return RunnerResult(ok=False, detail=refused)
        # Fail loud BEFORE any docker call: if another live, foreign-ticket worktree
        # already owns this compose project, the `down` below would tear down ITS
        # running stack — never clobber a foreign stack.
        worktree.assert_compose_project_unclaimed()
        project = compose_project(worktree)

        unusable = unusable_path_reason(Path(worktree.worktree_path), subject=f"worktree #{worktree.pk}")
        if unusable:
            # Refused before anything ran, so the row still describes the live
            # stack — no reconciliation, and nothing to undo.
            return RunnerResult(ok=False, detail=unusable)

        commands = overlay.run_commands(worktree)
        ServiceLauncher.prepare_all(worktree, list(commands), overlay=overlay)
        write_env_cache(worktree, overlay=overlay)

        compose_file = overlay.compose_file(worktree)
        if not compose_file:
            return RunnerResult(ok=True, detail=f"no compose file for {worktree.repo_path}")

        env: dict[str, str] = {**environ(), **overlay.env_extra(worktree)}
        env.pop("VIRTUAL_ENV", None)
        # The build is the last fallible step, so it belongs on this side of the
        # down: a missing base image is an ordinary, recoverable condition and
        # must not cost the operator a running stack.
        build_error = self._ensure_images_built(project, compose_file, env)
        if build_error:
            return self._failed(f"docker compose up failed for {worktree.repo_path}: {build_error}", project)

        docker_compose_down(project, timeout=self.timeouts.get(DOCKER_COMPOSE_DOWN))
        ok, reason = self._compose_up(project, compose_file, env)
        if not ok:
            return self._failed(f"docker compose up failed for {worktree.repo_path}: {reason}", project)

        ports = get_worktree_ports(project, compose_file=compose_file)
        worktree.merge_extra(set_keys={"services": list(commands), "ports": ports})
        return RunnerResult(ok=True, detail=f"started {len(commands)} service(s)")

    def _failed(self, detail: str, project: str) -> RunnerResult:
        """Report the failure after making the recorded state match the stack.

        ``SERVICES_UP`` is committed before this runner is reached, so without this a
        failed start would leave the row asserting a stack that does not exist. The row
        is reconciled against the daemon instead of assumed: demoted only when the
        project is PROVEN to have no running container, kept when containers survive or
        when docker cannot answer.

        ``can_proceed`` because reporting a failure must never itself raise: a
        caller may hold a row that has already moved on, and a
        ``TransitionNotAllowed`` here would replace a legible failure detail with
        a traceback.
        """
        if running_container_ids(project) == [] and can_proceed(self.worktree.start_failed):
            self.worktree.start_failed()
            self.worktree.save(update_fields=["state"])
        return RunnerResult(ok=False, detail=detail)

    def _compose_up(self, project: str, compose_file: str, env: dict[str, str]) -> tuple[bool, str]:
        """Bring the stack up.

        Returns ``(ok, reason)`` — *reason* carries the real failure cause
        (timeout, or compose stderr) so the caller can surface it instead of a
        generic "failed" message.
        """
        cmd = [
            "docker",
            "compose",
            "-p",
            project,
            *_compose_files(compose_file),
            "up",
            "-d",
            "--no-build",
            "--pull=never",
        ]
        timeout = self.timeouts.get(DOCKER_COMPOSE_UP)
        try:
            result = run_allowed_to_fail(cmd, env=env, expected_codes=None, timeout=timeout)
        except TimeoutExpired:
            msg = f"compose up timed out after {timeout}s"
            logger.warning(msg)
            return False, msg
        if result.returncode != 0:
            stderr = result.stderr.strip()
            logger.warning("docker compose up failed (exit %s): %s", result.returncode, stderr[:500])
            tail = stderr.splitlines()[-1] if stderr else "(no stderr)"
            return False, f"exit {result.returncode}: {tail}"
        return True, ""

    def _ensure_images_built(self, project: str, compose_file: str, env: dict[str, str]) -> str | None:
        """Build any compose service whose ``build:`` image is missing locally.

        ``up --no-build --pull=never`` fails the first time a worktree's
        compose override references a service that builds from a Dockerfile
        (e.g. an overlay's locally-built sidecar) — neither pull nor build runs, so
        the missing image is a hard error. Pre-flight per service, build the
        missing ones once, then let the subsequent ``up`` reuse the local
        images on every later start.

        Returns ``None`` on success, or a short error string when the build
        fails or times out so the caller surfaces the real cause instead of a
        generic "docker compose up failed".
        """
        services = self._enumerate_buildable_services(project, compose_file, env)
        if not services:
            return None
        missing = sorted(name for name, image in services.items() if not self._image_exists(image, env))
        if not missing:
            return None
        logger.info("Building missing compose images for services: %s", missing)
        cmd = [
            "docker",
            "compose",
            "-p",
            project,
            *_compose_files(compose_file),
            "build",
            *missing,
        ]
        timeout = self.timeouts.get(DOCKER_COMPOSE_BUILD)
        try:
            result = run_allowed_to_fail(cmd, env=env, expected_codes=None, timeout=timeout)
        except TimeoutExpired:
            msg = f"image build for {missing} timed out after {timeout}s"
            logger.warning(msg)
            return msg
        if result.returncode != 0:
            stderr = result.stderr.strip()
            logger.warning("docker compose build failed (exit %s): %s", result.returncode, stderr[:500])
            tail = stderr.splitlines()[-1] if stderr else "(no stderr)"
            return f"image build for {missing} failed (exit {result.returncode}): {tail}"
        return None

    @staticmethod
    def _enumerate_buildable_services(project: str, compose_file: str, env: dict[str, str]) -> dict[str, str]:
        """Return ``{service_name: resolved_image_tag}`` for services with a ``build:`` section.

        Returns an empty dict on any failure — older compose versions without
        ``--format json``, unreachable daemons, malformed configs. The caller
        treats an empty dict as "nothing to preflight" and lets ``up`` proceed
        naturally; if ``up`` then fails on a missing image, the existing
        warning path surfaces the cause.
        """
        cmd = [
            "docker",
            "compose",
            "-p",
            project,
            *_compose_files(compose_file),
            "config",
            "--format",
            "json",
        ]
        try:
            result = run_allowed_to_fail(cmd, env=env, expected_codes=None, timeout=30)
        except TimeoutExpired:
            logger.warning("docker compose config timed out — skipping image preflight")
            return {}
        if result.returncode != 0:
            logger.info(
                "docker compose config failed (exit %s) — skipping image preflight",
                result.returncode,
            )
            return {}
        try:
            config = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.info("docker compose config returned non-JSON — skipping image preflight")
            return {}
        if not isinstance(config, dict):
            return {}
        services: dict[str, str] = {}
        for name, spec in (config.get("services") or {}).items():
            if isinstance(spec, dict) and "build" in spec and isinstance(spec.get("image"), str):
                services[name] = spec["image"]
        return services

    @staticmethod
    def _image_exists(image: str, env: dict[str, str]) -> bool:
        cmd = ["docker", "image", "inspect", image]
        try:
            result = run_allowed_to_fail(cmd, env=env, expected_codes=None, timeout=10)
        except TimeoutExpired:
            return False
        return result.returncode == 0
