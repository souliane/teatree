"""The one start of a factory smoke run, the run of each version this worker starts running, and the nightly short tier.

A smoke run starts at once: its ticket and planning are made with no start card and no intake slot, the admins'
decision. A smoke run before the new version runs would test the old code, so the worker files that one itself, and
wakes the evals loop so the new commit's full eval baseline starts with it. Boxes can share a project and image.
Only this box's issues, tickets and scores count as evidence that its deployment was exercised.
"""

import logging
import re
from dataclasses import dataclass, field

from django.core.management.base import CommandError
from django.utils import timezone

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, IssueClose, IssueCloseReason
from teatree.core.forge_host_factory import host_serving
from teatree.core.intake.forge_payload import body_of, web_url_of
from teatree.core.issue_hygiene import IssueWriteConflictError, close_with_rationale
from teatree.core.issue_writes.issue_origin import may_open_an_issue
from teatree.core.models.ticket_start_record import StartSource
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.base import Scanner, ScanSignal
from teatree.loops.apps import wake_loop_now
from teatree.loops.evals.loop import EVALS_LOOP_NAME
from teatree.ops.models import SmokeRunScore
from teatree.ops.models.smoke_run_score import SCHEDULED, VERSION_LENGTH
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.smoke.smoke_short_tier import run_and_file, short_run, summary
from teatree.smoke.smoke_ticket import file_issue, open_runs, run_id, run_of, run_prefix, smoke_ticket, unfiled_reason
from teatree.smoke.worker_probes import SMOKE_RUN_KEY, smoke_runs
from teatree.ticket_intake.factory_instance import box_name, valid_box_name
from teatree.ticket_intake.intake_start_gate import StartNotCreatedError, StartRefusedError, start_issue
from teatree.types import RawAPIDict
from teatree.utils.env import environ

logger = logging.getLogger(__name__)

RUNNING_IMAGE_ENV = "FACTORY_IMAGE_REF"
SMOKE_START_DECISION = "admin decision: a factory smoke run starts at once, with no start card and no intake slot"
SUPERSEDED = "A newer version of the factory is running, and its own smoke run replaces this one."
_COMMIT_TAG = re.compile(r":([0-9a-f]{40})$")


def running_version() -> str:
    """The short commit the running image was built from, or "" when its reference names no commit."""
    found = _COMMIT_TAG.search(environ().get(RUNNING_IMAGE_ENV, ""))
    return found[1][:VERSION_LENGTH] if found else ""


def run_for(target: str, version: str) -> str:
    return f"{run_id(target, timezone.localdate())}-{version}"


def _run_id(issue: RawAPIDict) -> str:
    return run_of(body_of(issue))


def _deployment_run_pattern(target: str, version: str = "") -> re.Pattern[str]:
    """Match this box's dated run IDs, including unversioned runs from earlier releases."""
    suffix = f"-{re.escape(version)}" if version else rf"(?:-[0-9a-f]{{{VERSION_LENGTH}}})?"
    return re.compile(rf"^{re.escape(run_prefix(target))}[0-9]{{8}}{suffix}$")


def _already_run(pattern: re.Pattern[str], overlay: str) -> bool:
    return (
        smoke_runs(overlay).filter(**{f"extra__{SMOKE_RUN_KEY}__regex": pattern.pattern}).exists()
        or SmokeRunScore.objects.filter(run__regex=pattern.pattern).exists()
    )


def _close_superseded(host: CodeHostBackend, issues: list[RawAPIDict]) -> int:
    closed = 0
    for issue in issues:
        try:
            close_with_rationale(
                host=host,
                issue_url=web_url_of(issue),
                close=IssueClose(SUPERSEDED, IssueCloseReason.NOT_PLANNED, action="smoke_issue_close"),
            )
        except IssueWriteConflictError as held:
            logger.info("smoke: the earlier run %s stays open for now: %s", web_url_of(issue), held)
            continue
        except Exception:
            logger.warning("smoke: the earlier run %s could not be closed", web_url_of(issue), exc_info=True)
            continue
        closed += 1
    return closed


def start_smoke_run(host: CodeHostBackend, run: str, target: str) -> str:
    """File the run's issue and start it; a refused filing or start raises ``CommandError`` naming what was done."""
    repos = declared_repos()
    if not repos.factory_repo:
        msg = "declare the factory repository before starting a smoke run"
        raise CommandError(msg)
    ticket = smoke_ticket(run, target)
    description = f"{ticket.description}\n\nReturn `{repos.factory_repo}` as the work repository in the plan."
    url = file_issue(host, ticket.title, description, ticket.labels)
    if not url:
        msg = f"the smoke run {run} was not filed: {unfiled_reason()}"
        raise CommandError(msg)
    try:
        start_issue(url, approved_by=SMOKE_START_DECISION, source=StartSource.SMOKE_RUN)
    except (StartRefusedError, StartNotCreatedError) as refused:
        msg = f"filed {url} but it did not start: {refused}"
        raise CommandError(msg) from refused
    return url


def start_smoke_for_running_version(host: CodeHostBackend, overlay: str) -> ScanSignal | None:
    """File and start this version's run unless it has one, closing this box's earlier open runs first."""
    version = running_version()
    target = box_name(get_overlay(FACTORY_OVERLAY).config)
    if not version or not valid_box_name(target) or not may_open_an_issue():
        return None
    current = _deployment_run_pattern(target, version)
    own = _deployment_run_pattern(target)
    open_issues = [issue for issue in open_runs(host) if own.fullmatch(_run_id(issue))]
    if any(current.fullmatch(_run_id(issue)) for issue in open_issues) or _already_run(current, overlay):
        return None
    closed = _close_superseded(host, open_issues)
    run = run_for(target, version)
    try:
        start_smoke_run(host, run, target)
    except CommandError as refused:
        return ScanSignal("smoke_not_started", f"smoke run {run} for the running version did not start: {refused}")
    wake_loop_now(EVALS_LOOP_NAME)
    steps, filed = run_and_file(host, short_run(target, started_by=version), target, version)
    return ScanSignal(
        "smoke_started",
        f"smoke run {run} started for the running version; {closed} earlier closed; the evals loop woken for its "
        f"full baseline; its short tier: {summary(steps, filed)}",
    )


@dataclass(slots=True)
class ScheduledShortTierScanner:
    """The short tier each time the ``smoke_short`` loop row fires; that row is its only timer."""

    host: CodeHostBackend
    name: str = field(default="factory_smoke_short", init=False)

    def scan(self) -> list[ScanSignal]:
        target = box_name(get_overlay(FACTORY_OVERLAY).config)
        if not valid_box_name(target):
            return []
        run = short_run(target, started_by=SCHEDULED)
        steps, filed = run_and_file(self.host, run, target, running_version())
        return [ScanSignal("smoke_short_ran", f"the short smoke tier {run}: {summary(steps, filed)}")]


def scheduled_scanners(backend: OverlayBackends) -> list[Scanner]:
    """The scheduled short tier of the factory overlay, on the host serving its project."""
    if backend.name != FACTORY_OVERLAY:
        return []
    host = host_serving(declared_repos().factory_project, backend.hosts)
    return [ScheduledShortTierScanner(host=host)] if host is not None else []
