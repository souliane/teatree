"""Run the scheduled behavioral evals the ``evals`` loop queued: the full baseline once per commit, the smoke otherwise.

A commit no full run reached yet gets one at once; Monday retries an incomplete one and skips a measured one.
"""

import datetime as dt
import os
import signal
import time
from contextlib import suppress
from itertools import groupby
from operator import itemgetter

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from teatree.agents.credential_policy import metered_route_allowed
from teatree.config import get_effective_settings
from teatree.core.deterministic_phases import DeterministicPhaseRefusedError
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.loop_runs import LOOP_RUN_KIND_ENV, periodic_loop_kind
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.task_failure_taxonomy import EVAL_MEASUREMENT_ABSENT_MARKER
from teatree.core.models import EvalRunRecord, EvalVerdict, KnownIssue, Task
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions
from teatree.generation import current_generation, short_sha
from teatree.token_report import local_eval_reserve_decision
from teatree.utils.run import DEVNULL, PIPE, TimeoutExpired, redact_secrets, run_allowed_to_fail, spawn_session_leader

FULL_RUN_WEEKDAY = 0
FULL_RUN_ARGS: tuple[str, ...] = ("--preset", "baseline", "--parallel", "1")
SMOKE_RUN_ARGS: tuple[str, ...] = ("--lane", "clean_room", "--shard", "rotate/16", "--trials", "3", "--require", "any")
RED_FINGERPRINT = "evals-red"
_HEARTBEAT_SECONDS = 60
_CONTROL_TIMEOUT_SECONDS = 30
_SECONDS_PER_SCENARIO = 15 * 60
_DETAIL_CHARS = 1000


def lane_args(today: dt.date, sha: str) -> tuple[str, ...] | None:
    """The run image commit *sha* is owed today; ``None`` on a Monday whose commit was already measured whole.

    A source checkout has no image commit and keeps the weekday rule.
    """
    monday = today.weekday() == FULL_RUN_WEEKDAY
    if not sha:
        return FULL_RUN_ARGS if monday else SMOKE_RUN_ARGS
    if EvalRunRecord.objects.complete_full_run_on(sha) is not None:
        return None if monday else SMOKE_RUN_ARGS
    return FULL_RUN_ARGS if monday or not EvalRunRecord.objects.full_runs_on(sha).exists() else SMOKE_RUN_ARGS


def credential_args(task: Task) -> tuple[str, ...]:
    if local_eval_reserve_decision().met or not metered_route_allowed(get_effective_settings(), task=task):
        return ()
    return ("--credential", "api_key")


def _selection_args(args: tuple[str, ...]) -> list[str]:
    selecting = {"--lane", "--shard"}
    return [token for pair in zip(args[::2], args[1::2], strict=True) if pair[0] in selecting for token in pair]


def _selected_scenarios(args: tuple[str, ...]) -> list[str]:
    result = run_allowed_to_fail(
        ["t3", "eval", "list", "--names-only", *_selection_args(args)],
        expected_codes=None,
        timeout=_CONTROL_TIMEOUT_SECONDS,
    )
    if result.returncode:
        detail = redact_secrets(result.stderr.strip())[-_DETAIL_CHARS:]
        msg = f"scenario catalog unavailable: {detail}"
        raise RuntimeError(msg)
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not names:
        msg = "the selected scenario set is empty"
        raise RuntimeError(msg)
    return names


def _run_child(task: Task, args: tuple[str, ...], selected: list[str], env: dict[str, str]) -> tuple[int, str]:
    child = spawn_session_leader(
        ["t3", "eval", "run", "--backend", "api", "--local", "--persist", "--judge", *args],
        env=env,
        stdio=(DEVNULL, PIPE, PIPE),
    )
    deadline = time.monotonic() + len(selected) * _SECONDS_PER_SCENARIO
    try:
        while True:
            try:
                stdout, stderr = child.communicate(
                    timeout=min(_HEARTBEAT_SECONDS, max(0.01, deadline - time.monotonic()))
                )
            except TimeoutExpired:
                if time.monotonic() >= deadline:
                    os.killpg(child.pid, signal.SIGKILL)
                    stdout, stderr = child.communicate()
                    return 124, stderr or stdout or ""
                task.renew_lease(lease_seconds=3 * _HEARTBEAT_SECONDS)
            else:
                return child.returncode, stderr or stdout or ""
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.communicate()


def _record_unmeasured(selected: list[str], *, reason: str, suite: str, sha: str) -> EvalRunRecord:
    run = EvalRunRecord.objects.create(model="", suite=suite, git_sha=sha)
    _record_unreached(run, selected, reason=reason)
    return run


def _record_unreached(run: EvalRunRecord, selected: list[str], *, reason: str) -> None:
    """Record each selected scenario the run holds no row for as skipped, so the run never reads as complete."""
    recorded = set(run.results.values_list("scenario_name", flat=True))
    for name in selected:
        if name not in recorded:
            run.record_scenario(scenario_name=name, verdict=EvalVerdict.SKIP, terminal_reason=reason)


def _run_link(run_id: int) -> str:
    return reverse("admin:core_evalrunrecord_change", args=[run_id])


def _alert(run: EvalRunRecord, line: str) -> None:
    with transaction.atomic():
        KnownIssue.objects.filter(fingerprint=RED_FINGERPRINT, resolved_at__isnull=False).update(dismissed_at=None)
        issue = KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint=RED_FINGERPRINT,
                severity=KnownIssue.Severity.CRITICAL,
                kind="evals",
                summary=line,
                overlay=run.overlay,
                evidence_url=_run_link(run.pk),
            )
        )
    if issue.is_open:
        _tell_the_admins(line, key=f"evals-red:{run.pk}")


def _eval_coverage_recovered(run: EvalRunRecord, issue: KnownIssue) -> bool:
    """A later pass covers the same scenario and model. A whole green baseline covers its overlay."""
    scheduled = EvalRunRecord.objects.filter(suite__startswith=EvalRunRecord.LOCAL_SUITE_PREFIX, pk__lte=run.pk)
    overlays = set(scheduled.order_by().values_list("overlay", flat=True).distinct())
    rows = scheduled.order_by("-pk").values_list(
        "pk",
        "overlay",
        "suite",
        "started_at",
        "scenario_results__scenario_name",
        "scenario_results__model",
        "scenario_results__verdict",
    )
    passed: set[tuple[str, str, str]] = set()
    alert_covered = False
    for (run_id, overlay, suite, started), results in groupby(rows.iterator(), key=itemgetter(0, 1, 2, 3)):
        if overlay not in overlays:
            continue
        grades = [(name, model, verdict) for _, _, _, _, name, model, verdict in results]
        outstanding = {(overlay, name, model) for name, model, verdict in grades if verdict != EvalVerdict.PASS}
        if outstanding - passed:
            return False
        if outstanding and issue.evidence_url == _run_link(run_id):
            alert_covered = True
        if not outstanding and suite.startswith(EvalRunRecord.FULL_SUITE_PREFIX):
            alert_covered |= overlay == issue.overlay and started > issue.last_seen
            overlays.remove(overlay)
            if not overlays:
                break
        for name, model, verdict in grades:
            if verdict == EvalVerdict.PASS:
                passed.update(((overlay, name, model), (overlay, name, "")))
    return alert_covered


def _recover_or_remind(run: EvalRunRecord) -> bool:
    with transaction.atomic():
        issue = KnownIssue.objects.select_for_update().filter(fingerprint=RED_FINGERPRINT, resolved_at=None).first()
        if issue is None:
            return True
        if issue.last_seen <= run.started_at and _eval_coverage_recovered(run, issue):
            KnownIssue.objects.resolve_fingerprint(RED_FINGERPRINT)
            return True
    if issue.is_open:
        _tell_the_admins(issue.summary, key=f"evals-red:{run.pk}")
    return False


def _tell_the_admins(line: str, *, key: str) -> None:
    notify_user_outcome(
        line,
        kind=NotifyKind.INFO,
        idempotency_key=key,
        audience=NotifyAudience.ADMIN_ESCALATION,
        options=NotifyOptions(factory_wide=True, linkify=False),
    )


def _skipped(sha: str, task: Task) -> str:
    if issue := KnownIssue.objects.open().filter(fingerprint=RED_FINGERPRINT).first():
        _tell_the_admins(issue.summary, key=f"evals-red:task:{task.pk}")
    measured = EvalRunRecord.objects.complete_full_run_on(sha)
    run = f"eval run #{measured.pk}" if measured is not None else "an earlier run"
    return f"full baseline skipped: commit {short_sha(sha)} was already measured whole by {run}"


def run_evals(task: Task) -> str:
    sha = current_generation()
    lane = lane_args(timezone.now().date(), sha)
    if lane is None:
        return _skipped(sha, task)
    full = lane == FULL_RUN_ARGS
    suite = f"{EvalRunRecord.FULL_SUITE_PREFIX if full else EvalRunRecord.LOCAL_SUITE_PREFIX}{task.pk}"
    kind = periodic_loop_kind(task.phase)
    if kind is None:
        msg = f"scheduled eval task {task.pk} has no registered loop duty"
        raise ValueError(msg)
    env = {**os.environ, EvalRunRecord.RECORD_SUITE_ENV: suite, LOOP_RUN_KIND_ENV: kind}
    args = (*lane, *credential_args(task))
    prior_pk = EvalRunRecord.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
    try:
        selected = _selected_scenarios(args)
    except (OSError, RuntimeError, TimeoutExpired) as exc:
        selected, child_exit, output = [], 127, str(exc)
    else:
        try:
            child_exit, output = _run_child(task, args, selected, env)
        except OSError as exc:
            child_exit, output = 127, str(exc)
    run = EvalRunRecord.objects.filter(pk__gt=prior_pk, suite=suite).order_by("-pk").first()
    if run is None:
        reason = f"not reached: eval run exited {child_exit} without a recorded run"
        run = _record_unmeasured(selected, reason=reason, suite=suite, sha=sha)
    else:
        _record_unreached(run, selected, reason=f"not reached: eval run exited {child_exit}")
    return _report(run, full=full, child_exit=child_exit, output=output)


def _report(run: EvalRunRecord, *, full: bool, child_exit: int, output: str) -> str:
    shape = "full baseline" if full else "smoke"
    if run.measured_nothing:
        line = f"Behavioral evals ({shape}) measured nothing: 0 of {run.total} scenarios graded, exit {child_exit}."
        _alert(run, line)
        detail = redact_secrets(output.strip())[-_DETAIL_CHARS:]
        msg = f"{EVAL_MEASUREMENT_ABSENT_MARKER} {line} {detail}".rstrip()
        raise DeterministicPhaseRefusedError(msg)
    summary = (
        f"eval run #{run.pk} ({shape}): {run.passed} passed, {run.failed} failed, {run.errored} errors, "
        f"{run.skipped} skipped"
    )
    if run.failed or run.errored:
        _alert(run, f"Behavioral evals red: {summary}.")
    elif not run.is_complete:
        _alert(run, f"Behavioral evals incomplete: {summary}; the {shape} did not grade every selected scenario.")
    elif _recover_or_remind(run) and full:
        _tell_the_admins(f"Behavioral evals green: {summary}.", key=f"evals-weekly:{run.pk}")
    return summary


__all__ = ["credential_args", "lane_args", "run_evals"]
