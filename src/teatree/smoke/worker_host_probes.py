"""The smoke checks a slot can never pass: the worker answers each from its own database, credentials and probe rows.

The setting the control database check writes is written in a transaction that is rolled back, so nothing stays.
"""

import datetime as dt
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Self

from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.db import connection, transaction
from django.test import Client, RequestFactory
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone

from teatree.box_probe.box_probe_model import route_rows
from teatree.box_probe.box_probe_rows import Row, State
from teatree.config import get_effective_settings
from teatree.config.control_storage import server_summary
from teatree.core.models import ConfigSetting
from teatree.core.models.config_setting import GLOBAL_SCOPE
from teatree.loops.live import LoopStatusReport, build_report
from teatree.loops.preset_status import PresetSummary, active_summary
from teatree.ops.models.operator import unsaved_site_admin
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.smoke.smoke_worker_checks import CONTROL_DB_KEY, DASHBOARD_PAGES
from teatree.smoke.worker_probes import RunContext

logger = logging.getLogger(__name__)

ADMIN_INDEX, ADMIN_SIGN_IN = "/admin/", "/admin/login/"
_RESULT_OF: dict[State, str] = {State.OK: WORKED, State.WARN: BLOCKED, State.RED: FAILED}
_WORST = (FAILED, BLOCKED, WORKED)


def from_rows(rows: Sequence[Row]) -> ProbeResult:
    """Box probe rows as one result: any red fails, any warning blocks; the details stay on the worker."""
    results = {_RESULT_OF[row.state] for row in rows}
    result = next(worst for worst in _WORST if worst in results)
    evidence = ", ".join(f"{row.check} {row.state}" for row in rows)
    fix = "" if result == WORKED else f"Run t3 teatree box probe on the worker and read the rows {evidence}."
    return ProbeResult(result, evidence, fix)


@dataclass(frozen=True, slots=True)
class LoopsView:
    preset: str
    overrides: int
    overdue: int
    loops: int
    stalled: bool

    @classmethod
    def of(cls, report: LoopStatusReport, preset: PresetSummary | None, now: dt.datetime) -> Self:
        loops = report.mini_loops
        return cls(
            preset=preset.name if preset is not None else "none",
            overrides=sum(loop.enabled is not None for loop in loops),
            overdue=sum(loop.overdue(now) for loop in loops),
            loops=len(loops),
            stalled=report.stalled,
        )

    def __str__(self) -> str:
        return f"preset {self.preset}, {self.overrides} overrides, {self.overdue} of {self.loops} loops overdue"


def _status_line(statuses: Sequence[int]) -> str:
    return f"{len(statuses)} pages asked: {', '.join(map(str, statuses))}"


def _signed_in_status(path: str) -> int:
    """The page as a signed-in admin sees it, rendered in this process with no session row written."""
    try:
        match = resolve(path)
    except Resolver404:
        return HTTPStatus.NOT_FOUND
    request = RequestFactory().get(path)
    request.user = unsaved_site_admin("smoke-probe")
    request.session = SessionStore()
    try:
        response = match.func(request, *match.args, **match.kwargs)
        if hasattr(response, "render"):
            response.render()
    except Exception:  # a page that raises is the failure this check looks for
        logger.warning("smoke: the page %s raised", path, exc_info=True)
        return HTTPStatus.INTERNAL_SERVER_ERROR
    return response.status_code


def control_db(_context: RunContext) -> ProbeResult:
    value = getattr(get_effective_settings(), CONTROL_DB_KEY)
    with transaction.atomic():
        ConfigSetting.objects.set_value(CONTROL_DB_KEY, value)
        read = (
            ConfigSetting.objects.filter(scope=GLOBAL_SCOPE, key=CONTROL_DB_KEY).values_list("value", flat=True).first()
        )
        transaction.set_rollback(True)
    kept = "written and read back" if read == value else "written and not read back"
    with connection.cursor() as cursor:
        evidence = f"{CONTROL_DB_KEY} {kept}, then rolled back; {server_summary(cursor)}"
    if read != value:
        return ProbeResult(FAILED, evidence, "Read the worker log: the control database lost a write.")
    return ProbeResult(WORKED, evidence)


def _agent_sandbox_rows() -> list[Row]:
    from teatree.agent_sandbox.probe import agent_sandbox_rows

    return agent_sandbox_rows()


@dataclass(frozen=True, slots=True)
class WorkerHostProbes:
    loop_report: Callable[[], LoopStatusReport] = build_report
    active_preset: Callable[[], PresetSummary | None] = active_summary
    model_route_rows: Callable[[], list[Row]] = route_rows
    sandbox_rows: Callable[[], list[Row]] = _agent_sandbox_rows
    client: Callable[[], Client] = field(default=Client)

    def loops(self, _context: RunContext) -> ProbeResult:
        view = LoopsView.of(self.loop_report(), self.active_preset(), timezone.now())
        if view.stalled:
            fix = "Read t3 loop status on the worker: the tick has not run for longer than its cadence allows."
            return ProbeResult(FAILED, f"tick stalled: {view}", fix)
        return ProbeResult(WORKED, str(view))

    def slot_ready(self, _context: RunContext) -> ProbeResult:
        return from_rows(self.sandbox_rows())

    def model_routes(self, _context: RunContext) -> ProbeResult:
        rows = self.model_route_rows()
        if rows:
            return from_rows(rows)
        return ProbeResult(
            NOT_TESTABLE, "no credential lane configured", "Configure an existing subscription login or owned API key."
        )

    def pages(self, *, signed_in: Sequence[str] = (), signed_out: Sequence[str] = ()) -> ProbeResult:
        client = self.client()
        statuses = [*map(_signed_in_status, signed_in), *(client.get(path).status_code for path in signed_out)]
        line = _status_line(statuses)
        if any(status == HTTPStatus.NOT_FOUND or status >= HTTPStatus.INTERNAL_SERVER_ERROR for status in statuses):
            return ProbeResult(FAILED, line, "Read the worker log for the page that answered with an error.")
        return ProbeResult(WORKED, line)

    def admin_pages(self, _context: RunContext) -> ProbeResult:
        return self.pages(signed_in=(ADMIN_INDEX,), signed_out=(ADMIN_SIGN_IN,))

    def dashboard(self, _context: RunContext) -> ProbeResult:
        return self.pages(signed_in=[reverse(f"dash:{name}") for name in DASHBOARD_PAGES])
