import logging
import time
from pathlib import Path

from teatree.core import hook_quarantine, prek_hook
from teatree.core.gates.git_hooks_preflight import expects_hooks, probe_git_hooks
from teatree.core.gates.schema_guard import SelfDbMigrationError, require_current_schema
from teatree.core.models import Worktree
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay_for_worktree
from teatree.core.provision.provision_report import ProvisionReport, StepResult
from teatree.core.provision.provision_timebox import ProgressAlert, alert_provision_user, run_timeboxed_db_import
from teatree.core.provision.step_runner import code_steps_refusal, run_provision_steps, run_step
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.worktree.health import default_health_checks
from teatree.core.worktree.worktree_env import (
    CACHE_DIRNAME,
    CACHE_FILENAME,
    EnvrcProvenance,
    worktree_pg_connection,
    write_env_cache,
)
from teatree.types import ProvisionStep
from teatree.utils.env import scoped_environ
from teatree.utils.git_containment.checkout_content import checkout_content_refusal
from teatree.utils.run_database import built_in_run_pods, held_by_run_pods, project_database_refusal

logger = logging.getLogger(__name__)

PROVISION_SLOW_THRESHOLD_SECONDS = 600


def heal_missing_provisioned_db(worktree: Worktree, overlay: OverlayBase) -> bool:
    """Re-provision the DB when a ``provisioned`` worktree's DB is gone.

    An interrupted provision (killed between the FSM flip to PROVISIONED and the
    DB import) leaves a worktree whose ``db_name`` is set, whose overlay declares
    a DB import strategy, but whose Postgres DB was never created — so a later
    ``start`` fails its runtime probe with "database does not exist". This detects
    that exact gap and re-runs the idempotent provision runner to recreate the DB.

    Returns ``True`` when a re-provision ran and succeeded, ``False`` when nothing
    needed healing (not ``PROVISIONED``, no DB strategy, no ``db_name``, DB already
    present, or an unresolvable connection probe — fail-safe: an ambiguous probe
    never triggers a needless re-import). Raises ``RuntimeError`` when the
    re-provision itself fails, so the caller can surface a hard failure rather than
    start a broken stack.

    The ``PROVISIONED`` guard is load-bearing, not a restatement of the name. The
    repair is a DB import — it DROPS the database and rebuilds it from a snapshot —
    and the trigger is only ever "the name on the row resolves to nothing". On a
    ``SERVICES_UP``/``READY`` row those two facts combine badly: a stack is serving
    from a database whose name has drifted away from the row (a re-bound ticket
    re-derives ``db_name``), so the missing-DB probe is really evidence the ROW is
    stale, and healing it silently replaces the live data with a snapshot. An
    interrupted provision cannot be in either state — it died before
    ``start_services`` — so nothing is lost by scoping it here.
    """
    from teatree.utils.db import db_exists

    if worktree.state != Worktree.State.PROVISIONED:
        return False
    if not worktree.db_name or (strategy := overlay.db_import_strategy(worktree)) is None or held_by_run_pods(strategy):
        return False
    try:
        user, host, env = worktree_pg_connection(worktree, overlay=overlay)
        if db_exists(worktree.db_name, user=user, host=host, env=env or None):
            return False
    except Exception:  # noqa: BLE001 — fail-safe: an unresolvable probe must never trigger a re-import
        logger.debug("DB existence probe inconclusive for %s — skipping heal", worktree.db_name)
        return False
    logger.info("DB %s missing for provisioned worktree — re-provisioning before start", worktree.db_name)
    result = WorktreeProvisionRunner(worktree, overlay=overlay).run()
    worktree.refresh_from_db()
    if not result.ok:
        msg = f"DB re-provision failed for {worktree.repo_path}: {result.detail}"
        raise RuntimeError(msg)
    return True


def _append_envrc_lines(wt_path: str, lines: list[str]) -> None:
    """Idempotently add missing direnv lines to the worktree's ``.envrc``."""
    envrc = Path(wt_path) / ".envrc"
    existing = envrc.read_text() if envrc.is_file() else ""
    missing = [ln for ln in lines if ln not in existing]
    if missing:
        envrc.write_text(existing.rstrip() + "\n" + "\n".join(missing) + "\n")
    EnvrcProvenance.record(Path(wt_path), lines)


def _setup_worktree_dir(wt_path: str, worktree: Worktree, overlay: OverlayBase) -> str | None:
    """Configure direnv + prek for the worktree directory.

    Returns ``None`` on success or a short failure detail when ``prek
    install`` cannot install the hook scripts. A non-``None`` return is the
    caller's signal to refuse to mark the worktree provisioned — without an
    installed pre-commit hook the worktree is a silent-bypass surface for
    every gate the project enforces at commit time.

    ``direnv allow`` failures are kept warning-only — direnv is a developer
    convenience, not a correctness gate. ``prek install`` is upgraded to an
    error because a missing pre-commit hook is a hard correctness regression
    (migration-scoping, privacy guard all rely on it firing).

    A checkout whose shared git dir cannot be resolved now fails provisioning
    outright rather than half-installing: the install refuses there, because a
    hook it would destroy has nowhere to be parked.
    """
    if not wt_path or not Path(wt_path).is_dir():
        return None
    checkout_dir = Path(wt_path).resolve().name
    core_lines = [f"dotenv ../{CACHE_DIRNAME}/{checkout_dir}/{CACHE_FILENAME}"]
    _append_envrc_lines(wt_path, core_lines + overlay.envrc_lines(worktree))
    if refused := checkout_content_refusal(f"`direnv allow` of {wt_path}"):
        logger.warning("direnv allow skipped: %s", refused)
    elif not (result := run_step("direnv-allow", ["direnv", "allow", wt_path])).success:
        logger.warning("direnv allow failed: %s", result.error)
    try:
        managed = expects_hooks(Path(wt_path))
    except OSError as exc:
        return f"could not locate the hook config: {exc}"
    if managed:
        result = prek_hook.install(wt_path)
        _warn_on_parked_hooks(wt_path)
        if not result.success:
            logger.error("prek install failed: %s", result.error)
            return f"prek install failed: {result.error}"
    return None


def _warn_on_parked_hooks(wt_path: str) -> None:
    """Provisioning is the second consumer of the install.

    It reads the same probe the
    installer line and ``t3 doctor check`` read, so the three can never disagree about
    whether a pre-existing gate is still parked — and read on the FAILING path too, which
    is exactly where a hook this run destroyed is still parked.
    """
    probe = probe_git_hooks(Path(wt_path))
    finding = hook_quarantine.parked_finding(probe.parked, probe.common_dir)
    if finding is not None:
        logger.warning("%s Run `t3 doctor check`.", finding)


class WorktreeProvisionRunner(RunnerBase):
    """Run the heavy provisioning side-effects of ``Worktree.provision()``.

    Executes after the FSM has flipped CREATED → PROVISIONED. Writes the env
    cache, configures direnv + prek, runs the overlay's DB import and
    provision/post-db/pre-run steps, and finally invokes the overlay's
    health checks. Idempotent: ``write_env_cache`` rewrites cleanly, every
    overlay step is expected to be re-runnable, and ``db_import`` no-ops
    when the DB already exists.
    """

    def __init__(
        self,
        worktree: Worktree,
        *,
        overlay: OverlayBase | None = None,
        slow_import: bool = False,
    ) -> None:
        self.worktree = worktree
        self.overlay = overlay or get_overlay_for_worktree(worktree)
        self.slow_import = slow_import

    def run(self) -> RunnerResult:
        worktree = self.worktree
        overlay = self.overlay

        # An auto-isolated per-worktree self-DB (teatree.paths) is seeded
        # once from a canonical snapshot and never re-migrated on its own — a
        # provision step below reads settings (e.g. provision_timebox's
        # get_effective_settings()), and a stored ConfigSetting row that predates
        # a since-added migration crashes that read with a raw ValueError. Self-heal
        # the self-DB schema first, exactly like the sanctioned merge path.
        try:
            require_current_schema()
        except SelfDbMigrationError as exc:
            return RunnerResult(ok=False, detail=str(exc))

        spec = write_env_cache(worktree, overlay=overlay)
        if spec:
            logger.info("Wrote env cache: %s", spec.path)

        wt_path = worktree.worktree_path
        setup_failure = _setup_worktree_dir(wt_path, worktree, overlay) or self._checkout_work_refusal(wt_path)
        if setup_failure:
            return RunnerResult(ok=False, detail=setup_failure)

        report = ProvisionReport()
        in_run_pods = self._database_in_run_pods()
        if in_run_pods:
            report.steps.append(self._database_left_to_run_pods(wt_path))
        elif worktree.db_name and overlay.db_import_strategy(worktree) is not None:
            db_step = self._run_db_import_timed()
            report.steps.append(db_step)
            if not db_step.success:
                self._persist_report(report)
                return RunnerResult(ok=False, detail="db import failed")

        step_report = run_provision_steps(overlay.get_provision_steps(worktree))
        post_db_report = ProvisionReport() if in_run_pods else self._run_post_db_steps()
        pre_run_report = self._run_pre_run_steps()
        report.steps.extend(step_report.steps + post_db_report.steps + pre_run_report.steps)

        health_failures = self._run_health_checks()

        self._persist_report(report)

        if not report.success:
            failed = report.failed_required_step or "unknown"
            return RunnerResult(ok=False, detail=f"step '{failed}' failed")
        if health_failures:
            return RunnerResult(ok=False, detail=f"health checks failed: {', '.join(health_failures)}")
        return RunnerResult(ok=True, detail=f"{len(report.steps)} step(s) ok")

    def _checkout_work_refusal(self, wt_path: str) -> str:
        """Why the overlay's DB import, checks or steps do not run in this role; ``""`` when they may, or are none."""
        if not (refused := checkout_content_refusal(f"provisioning {wt_path}")):
            return ""
        worktree, overlay = self.worktree, self.overlay
        strategy = overlay.db_import_strategy(worktree) if worktree.db_name else None
        if database_refused := project_database_refusal(f"provisioning {wt_path}", strategy):
            return database_refused
        in_run_pods = self._database_in_run_pods()
        own_checks = {check.name for check in default_health_checks(overlay, worktree)}
        if (not in_run_pods and overlay.reset_passwords_command(worktree)) or any(
            check.name not in own_checks for check in overlay.health_checks(worktree)
        ):
            return refused
        database_steps = [] if in_run_pods else overlay.post_db_steps(worktree)
        steps = [*overlay.get_provision_steps(worktree), *database_steps, *self._pre_run_steps()]
        return code_steps_refusal(steps, f"provisioning {wt_path}")

    def _database_in_run_pods(self) -> bool:
        worktree = self.worktree
        return bool(worktree.db_name) and held_by_run_pods(self.overlay.db_import_strategy(worktree))

    @staticmethod
    def _database_left_to_run_pods(wt_path: str) -> StepResult:
        """The import, post-DB steps and password reset a role skips, said aloud: the run pods build the database."""
        where = built_in_run_pods(f"the database of {wt_path}")
        logger.info("db import skipped: %s", where)
        return StepResult(name="db_import", success=True, required=True, skipped=True, stdout=where)

    def _persist_report(self, report: ProvisionReport) -> None:
        """Persist *report* to ``Worktree.extra['provision_report']`` and log/alert.

        No schema change — ``Worktree.extra`` is existing JSON. A one-line
        summary always logs; a total exceeding :data:`PROVISION_SLOW_THRESHOLD_SECONDS`
        additionally fires the best-effort out-of-band user alert so a
        provisioning-speed regression is never silently absorbed.
        """
        self.worktree.merge_extra(set_keys={"provision_report": report.to_dict()})
        logger.info(
            "provision(%s): %d step(s), %.1fs total, %s",
            self.worktree.repo_path,
            len(report.steps),
            report.total_duration,
            "OK" if report.success else f"FAILED at {report.failed_required_step}",
        )
        if report.total_duration > PROVISION_SLOW_THRESHOLD_SECONDS:
            alert_provision_user(
                step="provision",
                repo=self.worktree.repo_path,
                detail=(
                    f"total duration {report.total_duration:.0f}s exceeded the {PROVISION_SLOW_THRESHOLD_SECONDS}s "
                    "threshold"
                ),
            )

    def _run_db_import_timed(self) -> StepResult:
        start = time.monotonic()
        ok = self._run_db_import()
        duration = time.monotonic() - start
        return StepResult(name="db_import", success=ok, duration=duration, required=True)

    def _run_db_import(self) -> bool:
        from teatree.utils.db import db_exists
        from teatree.utils.run import CommandFailedError

        worktree = self.worktree
        overlay = self.overlay

        # Fail loud before importing into a db_name another ticket's live
        # worktree already owns — never clobber a foreign database (#WT-PR-D).
        worktree.assert_db_name_unclaimed()

        if worktree.db_name:
            user, host, env = worktree_pg_connection(worktree, overlay=overlay)
            try:
                if db_exists(worktree.db_name, user=user, host=host, env=env or None):
                    logger.info("DB exists: %s — skipping import", worktree.db_name)
                    return True
            except (FileNotFoundError, CommandFailedError):
                # Existence is unknown (psql binary missing, or the server was
                # unreachable) — fall through to the import attempt, which fails
                # loud on its own if the server is genuinely down.
                pass

        # The overlay env (and the VIRTUAL_ENV drop that keeps host pg tools off the
        # loop's venv) is scoped to the import so it never bleeds into the next
        # provision of the long-lived loop process.
        # A child blocked on its PIPE (no DSLR snapshot) must abort loud, never hang the provision.
        with scoped_environ(overlay.env_extra(worktree), remove=("VIRTUAL_ENV",)):
            imported = run_timeboxed_db_import(
                lambda: overlay.db_import(worktree, slow_import=self.slow_import),
                progress=ProgressAlert(repo=worktree.repo_path),
            )
        if imported:
            worktree.merge_extra(pop_keys=["db_import_failures"])
            return True
        logger.error("DB import failed for %s — aborting provision", worktree.repo_path)
        return False

    def _run_post_db_steps(self) -> ProvisionReport:
        steps: list[ProvisionStep] = list(self.overlay.post_db_steps(self.worktree))
        reset_step = self.overlay.reset_passwords_command(self.worktree)
        if reset_step:
            steps.append(reset_step)
        return run_provision_steps(steps, stop_on_required_failure=False)

    def _pre_run_steps(self) -> list[ProvisionStep]:
        return [
            step
            for service in self.overlay.run_commands(self.worktree)
            for step in self.overlay.pre_run_steps(self.worktree, service)
        ]

    def _run_pre_run_steps(self) -> ProvisionReport:
        return run_provision_steps(self._pre_run_steps(), stop_on_required_failure=False)

    def _run_health_checks(self) -> list[str]:
        checks = self.overlay.health_checks(self.worktree)
        failures: list[str] = []
        for check in checks:
            try:
                if not check.check():
                    failures.append(check.name)
                    logger.warning("Health check failed: %s — %s", check.name, check.description)
            except Exception:
                failures.append(check.name)
                logger.exception("Health check error: %s", check.name)
        return failures
