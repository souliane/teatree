"""One severity table and one reporting surface: the only module that imports Sentry, owns its limiter and ``report``.

A kind has one severity in :data:`SEVERITY_OF`. Reach notices announce when their durable finding opens. Other error
and critical reports send the first event immediately and batch repeats. Events carry names, ids and recovery guidance.
"""

import atexit
import hashlib
import logging
import os
import socket
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, TypedDict, Unpack

from django.apps import apps
from django.db import DatabaseError
from django.db.models import Model, TextChoices

from teatree.core.factory.event_scrub import before_breadcrumb, event_fingerprint, traces_sampler, without_text
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.paths import control_state_dir_in, primary_data_dir

if TYPE_CHECKING:
    from sentry_sdk.types import Event

logger = logging.getLogger(__name__)
SUMMARY_CHARS = 500
_ACCESS_FINGERPRINT_PREFIX = "access-refused:"


class Severity(TextChoices):
    CRITICAL = "critical", "Critical"
    ERROR = "error", "Error"
    WARNING = "warning", "Warning"
    INFO = "info", "Info"

    @classmethod
    def parse(cls, value: object) -> Self | None:
        if not isinstance(value, str):
            return None
        try:
            return cls(value)
        except ValueError:
            return None

    @classmethod
    def _missing_(cls, value: object) -> "Severity | None":
        return cls.WARNING if value == "warn" else None


class ReportKind(StrEnum):
    ACCESS_REFUSED = "access_refused"
    ADMIN_ALERT_UNDELIVERED = "admin_alert_undelivered"
    ADMIN_CARD_UNDELIVERABLE = "admin_card_undeliverable"
    ADMIN_ALERT_UNROUTABLE = "admin_alert_unroutable"
    CLAIM_REFUSED = "claim_refused"
    SANDBOX_SLOT_EXHAUSTED = "sandbox_slot_exhausted"
    SEAT_STUCK = "seat_stuck"
    ADMISSION_UNMEASURED = "admission_unmeasured"
    DISK_UNMEASURED = "disk_unmeasured"
    INTAKE_REQUESTER_UNREADABLE = "intake_requester_unreadable"
    CARD_KIND_REFUSED = "card_kind_refused"
    CARD_TEXT_REFUSED = "card_text_refused"
    CARD_SENT_AS_WRITTEN = "card_sent_as_written"
    START_CARD_NOT_RAISED = "start_card_not_raised"
    DEFAULT_APPLIED = "default_applied"
    REPORTING_CAP_REACHED = "reporting_cap_reached"
    RECLAIM_UNSIGHTED = "reclaim_unsighted"
    RECLAIM_ALL_REFUSED = "reclaim_all_refused"
    FORGE_PR_UNREADABLE = "forge_pr_unreadable"
    FORGE_PR_AUTHORING_UNAVAILABLE = "forge_pr_authoring_unavailable"
    CONNECTOR_UNVERIFIED = "connector_unverified"
    CONTROL_DB_UNREACHABLE = "control_db_unreachable"
    STALE_ITEMS_LEFT = "stale_items_left"
    OWN_TRAIN_CAR_UNKNOWN = "own_train_car_unknown"

    def reach_notice_text(self, display_subject: str = "") -> str:
        return _REACH_NOTICES[self].summary(display_subject)


_I, _W, _E, _C = Severity.INFO, Severity.WARNING, Severity.ERROR, Severity.CRITICAL

#: The one table. Critical: the next task meets the same wall, or the factory cannot tell a person. Error: one unit of
#: work stopped and needs a person, or a reading that protects the box is missing. Warning: it heals by itself, or a
#: refusal is doing its job. Info: a known wait or an inconclusive observation.
SEVERITY_OF: Mapping[str, Severity] = {
    FailureKind.CREDENTIAL_MISSING: _C,
    FailureKind.CLI_TOO_OLD_FOR_MODEL: _C,
    FailureKind.OVERLAY_UNKNOWN: _C,
    FailureKind.CAPABILITY_MISSING: _C,
    FailureKind.TEST_LOGIN_REFUSED: _C,
    FailureKind.UNRECORDED: _E,
    FailureKind.UNCLASSIFIED: _E,
    FailureKind.RUNTIME_CEILING: _E,
    FailureKind.USAGE_LIMIT_PARKED: _I,
    FailureKind.NO_SANDBOX_SLOT: _E,
    FailureKind.CREDENTIAL_EXHAUSTED: _E,
    FailureKind.LEASE_EXPIRED: _E,
    FailureKind.AGENT_ABANDONED: _E,
    FailureKind.REVIEW_UNRECORDABLE: _E,
    FailureKind.HARNESS_CONTROL_TIMEOUT: _E,
    FailureKind.HARNESS_REFUSED: _E,
    FailureKind.LEASE_LOST: _W,
    FailureKind.CHECKPOINT_INTERRUPTED: _W,
    FailureKind.HARNESS_CONFIG_INVALID: _W,
    FailureKind.HARNESS_CRASH: _W,
    FailureKind.OUTAGE: _W,
    FailureKind.RESULT_ERROR: _W,
    FailureKind.RESUME_REFUSED: _W,
    FailureKind.RESULT_SCHEMA_INVALID: _W,
    FailureKind.PROVISION_FAILED: _W,
    FailureKind.LANDING_UNVERIFIED: _W,
    FailureKind.NO_RESULT_ENVELOPE: _W,
    FailureKind.EVIDENCE_MISSING: _W,
    FailureKind.RECORDING_REFUSED: _W,
    FailureKind.VENUE_LIMIT: _W,
    FailureKind.PLAN_MISSING: _W,
    FailureKind.ISSUE_CLOSED: _W,
    FailureKind.CANCELLED: _W,
    FailureKind.SUPERSEDED: _W,
    FailureKind.HEAD_SUPERSEDED: _W,
    FailureKind.PLAN_STALE: _W,
    FailureKind.DATABASE_LOCKED: _W,
    FailureKind.CONTEXT_EXHAUSTED: _W,
    FailureKind.INTERRUPTED: _W,
    FailureKind.ADMISSION_HELD: _I,
    FailureKind.CHECKOUT_PARKED: _I,
    FailureKind.OPERATOR_PAUSED: _I,
    FailureKind.REVIEW_HELD: _I,
    FailureKind.WINDOW_HELD: _I,
    ReportKind.ACCESS_REFUSED: _C,
    ReportKind.ADMIN_ALERT_UNDELIVERED: _C,
    ReportKind.ADMIN_CARD_UNDELIVERABLE: _C,
    ReportKind.ADMIN_ALERT_UNROUTABLE: _C,
    ReportKind.CLAIM_REFUSED: _C,
    ReportKind.SANDBOX_SLOT_EXHAUSTED: _C,
    ReportKind.SEAT_STUCK: _C,
    ReportKind.ADMISSION_UNMEASURED: _E,
    ReportKind.DISK_UNMEASURED: _E,
    ReportKind.INTAKE_REQUESTER_UNREADABLE: _E,
    ReportKind.CARD_KIND_REFUSED: _E,
    ReportKind.CARD_TEXT_REFUSED: _E,
    ReportKind.CARD_SENT_AS_WRITTEN: _W,
    ReportKind.START_CARD_NOT_RAISED: _E,
    ReportKind.DEFAULT_APPLIED: _W,
    ReportKind.REPORTING_CAP_REACHED: _E,
    ReportKind.RECLAIM_UNSIGHTED: _E,
    ReportKind.RECLAIM_ALL_REFUSED: _E,
    ReportKind.FORGE_PR_UNREADABLE: _E,
    ReportKind.FORGE_PR_AUTHORING_UNAVAILABLE: _E,
    ReportKind.CONNECTOR_UNVERIFIED: _I,
    ReportKind.CONTROL_DB_UNREACHABLE: _C,
    ReportKind.STALE_ITEMS_LEFT: _E,
    ReportKind.OWN_TRAIN_CAR_UNKNOWN: _E,
}


def notice_text(problem: str, effect: str, fix: str, *, limit: int | None = None) -> str:
    tail = f". Effect: {effect}. Fix: {fix}."
    if limit is not None:
        room = max(limit - len(tail), 0)
        if len(problem) > room:
            problem = f"{problem[: max(room - 1, 0)]}…"
    return f"{problem}{tail}"[:limit]


class AccessKind(StrEnum):
    FORGE = "forge"
    SLACK = "slack"
    MODEL_PROVIDER = "model provider"
    CONNECTOR = "connector"
    CREDENTIAL = "credential"
    FILE = "file"
    DATABASE = "database"
    WEB = "web"


@dataclass(frozen=True, slots=True)
class AccessFailure:
    kind: AccessKind
    refused: str
    effect: str
    fix: str
    subject: str = ""
    resumes_at: datetime | None = None

    @property
    def fingerprint(self) -> str:
        named = f"{self.kind}\n{self.subject or self.refused}"
        return f"{_ACCESS_FINGERPRINT_PREFIX}{hashlib.sha256(named.encode()).hexdigest()[:12]}"

    def text(self, *, limit: int | None = None) -> str:
        return notice_text(self.refused, self.effect, self.fix, limit=limit)

    def record(self) -> Model:
        return self._record(confirmed=True)

    def note_inconclusive(self) -> None:
        try:
            self._record(confirmed=False)
        except DatabaseError:
            logger.warning("report could not record the connector reading", exc_info=True)

    def _record(self, *, confirmed: bool) -> Model:
        kind = ReportKind.ACCESS_REFUSED if confirmed else ReportKind.CONNECTOR_UNVERIFIED
        severity = Severity.INFO if self.resumes_at else SEVERITY_OF[kind]
        summary = self.text(limit=SUMMARY_CHARS) if confirmed else kind.reach_notice_text(self.subject)
        signal = HealthSignal(self.fingerprint, severity, summary, kind=kind)
        return _known_issue().objects.record_reactive(signal, preserve_critical=not confirmed)

    @staticmethod
    def digest_from_fingerprint(fingerprint: str) -> str:
        return fingerprint.removeprefix(_ACCESS_FINGERPRINT_PREFIX)

    def resolve(self) -> int:
        return _known_issue().objects.resolve_fingerprint(self.fingerprint)


@dataclass(frozen=True, slots=True)
class _ReachNotice:
    problem: str
    effect: str
    fix: str

    def summary(self, subject: str) -> str:
        problem = f"{self.problem} ({subject})" if subject else self.problem
        return notice_text(problem, self.effect, self.fix)


_REACH_NOTICES: Mapping[str, _ReachNotice] = {
    ReportKind.FORGE_PR_UNREADABLE: _ReachNotice(
        "The forge did not return the open pull request state",
        "the factory cannot tell whether to open a pull request or reclaim the checkout",
        "restore the forge connection or the repository's read access, then retry",
    ),
    ReportKind.FORGE_PR_AUTHORING_UNAVAILABLE: _ReachNotice(
        "The pull request author could not be verified",
        "the factory cannot open a pull request on this repository",
        "check the configured authoring identity, then retry opening the pull request",
    ),
    ReportKind.CONNECTOR_UNVERIFIED: _ReachNotice(
        "The connector check could not confirm access",
        "the loop continues without a confirmed connector reading",
        "check the service endpoint and its access configuration if the next check still cannot confirm access",
    ),
    ReportKind.CONTROL_DB_UNREACHABLE: _ReachNotice(
        "The control database could not be opened",
        "the factory cannot read or record work",
        "check the control database configuration and restore the connection before retrying",
    ),
    ReportKind.DISK_UNMEASURED: _ReachNotice(
        "The storage volume could not be measured",
        "the factory cannot determine capacity at this path",
        "restore the volume mount or the worker's read access",
    ),
}


REPEAT_WINDOW_SECONDS = 3600
PER_FINGERPRINT_PER_DAY = 6
PER_PROCESS_PER_DAY = 60
_DAY_SECONDS = 86400

_SENTRY_LEVEL: Mapping[Severity, Literal["fatal", "error"]] = {Severity.CRITICAL: "fatal", Severity.ERROR: "error"}


class UnreportedError(Exception):
    """An error its caller handles and retries on every tick, so Sentry drops it instead of filing an event."""


@dataclass(slots=True)
class _Seen:
    day: int = -1
    sent_today: int = 0
    last_sent: float = float("-inf")
    suppressed: int = 0


@dataclass(slots=True)
class Limiter:
    """First occurrence at once, repeats as one counted hourly summary, then a daily cap per fingerprint and process."""

    clock: Callable[[], float] = time.time
    seen: dict[tuple[str, ...], _Seen] = field(default_factory=dict)
    day: int = -1
    sent_today: int = 0

    def admit(self, fingerprint: tuple[str, ...], *, repeatable: bool = True) -> tuple[bool, int]:
        """Whether an event with *fingerprint* is sent now, and how many earlier repeats it summarises."""
        now = self.clock()
        today = int(now // _DAY_SECONDS)
        if today != self.day:
            self.day, self.sent_today = today, 0
        if not repeatable:
            if self.at_process_cap():
                return False, 0
            self.sent_today += 1
            return True, 0
        entry = self.seen.setdefault(fingerprint, _Seen())
        if entry.day != today:
            entry.day, entry.sent_today = today, 0
        held = entry.sent_today and now - entry.last_sent < REPEAT_WINDOW_SECONDS
        if held or entry.sent_today >= PER_FINGERPRINT_PER_DAY or self.sent_today >= PER_PROCESS_PER_DAY:
            entry.suppressed += 1
            return False, 0
        repeats, entry.suppressed = entry.suppressed, 0
        entry.sent_today += 1
        entry.last_sent = now
        self.sent_today += 1
        return True, repeats

    def at_process_cap(self) -> bool:
        return self.sent_today >= PER_PROCESS_PER_DAY

    def take_pending(self) -> list[tuple[tuple[str, ...], int]]:
        pending = [(fingerprint, entry.suppressed) for fingerprint, entry in self.seen.items() if entry.suppressed]
        for fingerprint, _count in pending:
            self.seen[fingerprint].suppressed = 0
        return pending


@dataclass(slots=True)
class _State:
    limiter: Limiter = field(default_factory=Limiter)
    instance: str = ""
    send_failures: int = 0
    worker_checkin: Callable[[], str] | None = None
    next_worker_checkin: float = 0.0


_STATE = _State()


def send_failures() -> int:
    return _STATE.send_failures


def before_send(event: dict[str, Any], hint: Mapping[str, Any]) -> dict[str, Any] | None:
    del hint
    if event.get("type") == "check_in":
        return without_text(event)
    tags = event.get("tags") or {}
    if tags.get("summary") == "true":
        return event
    limiter = _STATE.limiter
    sent, repeats = limiter.admit(event_fingerprint(event), repeatable=tags.get("reach_notice") != "true")
    if not sent:
        return None
    if limiter.at_process_cap():
        _send_cap_reached()
    if repeats:
        event.setdefault("tags", {})["repeats"] = str(repeats)
    return event if "kind" in tags else without_text(event)


def _send_cap_reached() -> None:
    kind = ReportKind.REPORTING_CAP_REACHED.value
    _send(
        {
            "message": kind,
            "level": _SENTRY_LEVEL[Severity.ERROR],
            "fingerprint": [kind],
            "tags": {"kind": kind, "severity": Severity.ERROR.value, "summary": "true", "instance": _STATE.instance},
        }
    )


def flush_summaries() -> None:
    """Send the repeats still counted, once each; registered to run when the process exits."""
    if _STATE.limiter.at_process_cap():
        return
    for fingerprint, count in _STATE.limiter.take_pending():
        kind = fingerprint[0]
        _send(
            {
                "message": kind,
                "level": "error",
                "fingerprint": list(fingerprint),
                "tags": {"kind": kind, "summary": "true", "repeats": str(count), "instance": _STATE.instance},
            }
        )


def check_in_ready_worker(ready: Callable[[], bool]) -> None:
    """Check a configured monitor once a minute, using the deployed worker's liveness probe."""
    send = _STATE.worker_checkin
    if send is None or (now := time.monotonic()) < _STATE.next_worker_checkin:
        return
    _STATE.next_worker_checkin = now + 60
    try:
        if ready():
            send()
    except Exception:
        _STATE.send_failures += 1
        logger.warning("Could not check in the worker monitor", exc_info=True)


def _finish_reporting(flush: Callable[[], None]) -> None:
    try:
        flush_summaries()
    finally:
        flush()


def configure_reporting() -> None:
    """Initialise Sentry when ``FACTORY_ERROR_REPORT_DSN`` is set; a checkout with no DSN stays a no-op.

    The log records of this process become breadcrumbs from a warning and events from an error. No local variables, no
    default personal data and no request bodies leave the process.
    """
    dsn = os.environ.get("FACTORY_ERROR_REPORT_DSN")
    if not dsn:
        _STATE.worker_checkin = None
        return
    import sentry_sdk.crons  # the client loads at its first use, never at the import of this module
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    parameters: dict[str, Any] = {
        "dsn": dsn,
        "traces_sampler": traces_sampler,
        "environment": os.environ.get("FACTORY_ERROR_REPORT_ENVIRONMENT", "factory-prod"),
        "integrations": [DjangoIntegration(), LoggingIntegration(level=logging.WARNING, event_level=logging.ERROR)],
        "ignore_errors": [UnreportedError],
        "include_local_variables": False,
        "send_default_pii": False,
        "max_request_body_size": "never",
        "before_send": before_send,
        "before_breadcrumb": before_breadcrumb,
    }
    if release := os.environ.get("FACTORY_ERROR_REPORT_RELEASE"):
        parameters["release"] = release
    _STATE.instance = socket.gethostname()
    sentry_sdk.init(**parameters)
    monitor = os.environ.get("FACTORY_ERROR_REPORT_WORKER_MONITOR", "").strip()
    _STATE.worker_checkin = (
        partial(sentry_sdk.crons.capture_checkin, monitor_slug=monitor, status="ok") if monitor else None
    )
    atexit.unregister(_finish_reporting)
    atexit.register(_finish_reporting, partial(sentry_sdk.flush, timeout=2.0))


def _send(event: "Event") -> None:
    try:
        import sentry_sdk  # the client loads at its first use, never at the import of this module

        sentry_sdk.capture_event(event)
    except Exception as exc:  # noqa: BLE001 — reporting must never raise into the work it reports on
        _STATE.send_failures += 1
        sys.stderr.write(f"report: could not send an event: {type(exc).__name__}\n")


def _known_issue() -> type[Model]:
    return apps.get_model("core", "KnownIssue")


def _record_row(signal: HealthSignal) -> bool:
    _row, opened = _known_issue().objects.record_report(signal)
    return opened


def row_fingerprint(kind: str, subject: str) -> str:
    return f"{kind}:{subject}" if subject else str(kind)


def _control_db_notice_path() -> Path:
    state = control_state_dir_in(primary_data_dir(os.environ), env=os.environ)
    return state / "reporting" / ReportKind.CONTROL_DB_UNREACHABLE


def _announce_control_db_outage(summary: str) -> bool:
    marker = _control_db_notice_path()
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            stored = marker.open("x", encoding="utf-8")
        except FileExistsError:
            return False
        with stored:
            stored.write(f"{summary}\n")
    except OSError:
        logger.warning("report could not save the control database notice", exc_info=True)
    sys.stderr.write(f"{summary}\n")
    return True


def clear(kind: str, *, subject: str = "") -> None:
    """The condition behind *kind* and *subject* is gone: resolve its row. Never raises."""
    if kind == ReportKind.CONTROL_DB_UNREACHABLE:
        try:
            _control_db_notice_path().unlink(missing_ok=True)
        except OSError:
            logger.warning("report could not remove the control database notice", exc_info=True)
    try:
        _known_issue().objects.resolve_fingerprint(row_fingerprint(str(kind), subject))
    except Exception:
        logger.warning("report could not clear the %s row", kind, exc_info=True)


class Where(TypedDict, total=False):
    """The ids that place a report: names and numbers only, never text."""

    task_id: int | None
    ticket_id: int | None
    phase: str
    overlay: str
    summary: str
    display_subject: str


def report(kind: str, *, subject: str = "", **where: Unpack[Where]) -> HealthSignal | None:
    """Record a finding and hand it back to its caller for display."""
    signal = None
    try:
        severity = SEVERITY_OF[str(kind)]
        overlay, phase = where.get("overlay", ""), where.get("phase", "")
        notice = _REACH_NOTICES.get(kind)
        fallback = f"{kind}: {subject}" if subject else str(kind)
        summary = where.get("summary") or (
            ReportKind(kind).reach_notice_text(where.get("display_subject", subject)) if notice else fallback
        )
        signal = HealthSignal(row_fingerprint(kind, subject), severity, summary, kind=kind, overlay=overlay)
        control_db_outage = kind == ReportKind.CONTROL_DB_UNREACHABLE
        if control_db_outage and not _announce_control_db_outage(summary):
            return signal
        try:
            opened = _record_row(signal)
        except Exception:
            if not control_db_outage:
                logger.warning("report could not record the %s row", kind, exc_info=True)
            opened = True
        if severity is Severity.INFO or (notice is not None and not (opened or control_db_outage)):
            return signal
        if severity is Severity.WARNING:
            import sentry_sdk  # the client loads at its first use, never at the import of this module

            sentry_sdk.add_breadcrumb(category="report", message=str(kind), level="warning")
            return signal
        event: Event = {
            "message": str(kind),
            "level": _SENTRY_LEVEL[severity],
            "fingerprint": [str(kind), subject],
            "tags": {
                "instance": _STATE.instance,
                "overlay": overlay,
                "phase": phase,
                "kind": str(kind),
                "severity": severity.value,
            },
            "contexts": {
                "factory": {"subject": subject, "task_id": where.get("task_id"), "ticket_id": where.get("ticket_id")}
            },
        }
        if notice is not None:
            event["tags"]["reach_notice"] = "true"
            event["contexts"]["recovery"] = {"effect": notice.effect, "fix": notice.fix}
        _send(event)
    except Exception as exc:  # noqa: BLE001 — never raises
        _STATE.send_failures += 1
        sys.stderr.write(f"report: could not report {kind}: {type(exc).__name__}\n")
    return signal
