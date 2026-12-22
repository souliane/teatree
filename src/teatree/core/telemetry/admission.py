"""OpenTelemetry admission and factory spans with bounded local readers.

The local exporter is always on: an optional OTLP endpoint is a second sink, not a
prerequisite for detecting a factory that is repeatedly refusing the same cause.
Only allowlisted attributes reach the shared JSONL ledger or optional OTLP sink.
Configured skill names are intentionally emitted as metadata and must not
contain secrets; prompt bodies, credential values, work paths, and account
identities are not emitted from runtime observations.
"""

import datetime as dt
import hashlib
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache, partial
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.core.exceptions import ImproperlyConfigured

from teatree.core.factory.report import Severity
from teatree.core.telemetry.admission_schema import (
    _ADMISSION_CAUSES,
    _FACTORY_CAUSES,
    _FACTORY_KINDS,
    _LIFECYCLE_CAUSES,
    _LIFECYCLE_KINDS,
    _safe_admission_reason,
    _safe_attempt_evidence,
    _valid_factory_row,
    _valid_identifier,
    _valid_lifecycle_row,
    _valid_observation,
)
from teatree.core.telemetry.gate_schema import checked_gate_observations
from teatree.core.telemetry.observation_read import (
    DEFAULT_WINDOW,
    READ_LIMIT_BYTES,
    RETENTION_DAYS,
    ObservationRead,
    ReadPeriod,
    RowValidator,
    append_observation,
    observation_directory,
    observation_file,
    read_recent_observations,
)
from teatree.core.telemetry.skill_assurance import emit_skill_assurance, safe_skill_observation, valid_skill_row
from teatree.utils.overlay_reader import all_overlays

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    from teatree.core.admission_pressure import AdmissionDecision, AdmissionPressure
    from teatree.loop.self_improve.detector_report import DetectorReport

logger = logging.getLogger(__name__)

SPAN_NAME = "teatree.admission.decision"
FACTORY_SPAN_NAME = "teatree.factory.issue"
LIFECYCLE_SPAN_NAME = "teatree.factory.lifecycle"
WINDOW = DEFAULT_WINDOW


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    kind: str
    entity_id: int
    ticket_id: int = 0
    task_id: int = 0
    cause: str = "none"
    iteration: int | None = None
    error_fingerprint: str = ""
    session_ref: str = ""


def _directory() -> Path:
    return observation_directory()


def _file_for_prefix(directory: Path, epoch: int, *, prefix: str) -> Path:
    return observation_file(directory, prefix, dt.datetime.fromtimestamp(epoch, tz=dt.UTC).date())


_file_for = partial(_file_for_prefix, prefix="admission")
_factory_file_for = partial(_file_for_prefix, prefix="factory")
_lifecycle_file_for = partial(_file_for_prefix, prefix="lifecycle")
_skill_file_for = partial(_file_for_prefix, prefix="skill")


def _safe_observation(span: "ReadableSpan") -> dict[str, str | int | float | bool] | None:
    if span.name != SPAN_NAME:
        return None
    attrs = span.attributes or {}
    cause = attrs.get("teatree.pressure.cause")
    band = attrs.get("teatree.pressure.band")
    pressure = attrs.get("teatree.pressure.value")
    admit = attrs.get("teatree.admission.admit")
    reason = attrs.get("teatree.admission.reason")
    lane = attrs.get("teatree.admission.lane")
    epoch = attrs.get("teatree.observed_epoch")
    if not isinstance(cause, str) or cause not in _ADMISSION_CAUSES:
        return None
    if not isinstance(band, str) or band not in {"full", "degraded", "shed", "halt"}:
        return None
    if not isinstance(pressure, (float, int)) or not math.isfinite(pressure):
        return None
    if not isinstance(admit, bool) or not isinstance(epoch, int) or epoch <= 0:
        return None
    return {
        "epoch": epoch,
        "cause": cause,
        "pressure": float(pressure),
        "band": band,
        "admit": admit,
        "reason": _safe_admission_reason(reason),
        "lane": lane if isinstance(lane, str) and lane in {"loop", "headless", "interactive"} else "unknown",
    }


def _safe_factory_observation(span: "ReadableSpan") -> dict[str, str | int] | None:
    attrs = span.attributes or {}
    epoch = attrs.get("teatree.observed_epoch")
    kind = attrs.get("teatree.issue.kind")
    cause = attrs.get("teatree.issue.cause")
    severity = Severity.parse(attrs.get("teatree.issue.severity"))
    count = attrs.get("teatree.issue.count")
    incident_id = attrs.get("teatree.issue.id")
    if span.name != FACTORY_SPAN_NAME or not isinstance(epoch, int) or epoch <= 0:
        return None
    if (
        not isinstance(kind, str)
        or kind not in _FACTORY_KINDS
        or not isinstance(cause, str)
        or cause not in _FACTORY_CAUSES
    ):
        return None
    if severity is None:
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        return None
    if not isinstance(incident_id, str) or re.fullmatch(r"[0-9a-f]{16}", incident_id) is None:
        return None
    return {
        "epoch": epoch,
        "kind": kind,
        "cause": cause,
        "severity": severity,
        "count": count,
        "incident_id": incident_id,
    }


def _safe_lifecycle_observation(span: "ReadableSpan") -> dict[str, str | int] | None:
    attrs = span.attributes or {}
    epoch = attrs.get("teatree.observed_epoch")
    kind = attrs.get("teatree.lifecycle.kind")
    entity_id = attrs.get("teatree.lifecycle.entity_id")
    ticket_id = attrs.get("teatree.lifecycle.ticket_id")
    task_id = attrs.get("teatree.lifecycle.task_id")
    cause = attrs.get("teatree.lifecycle.cause")
    if span.name != LIFECYCLE_SPAN_NAME or not isinstance(epoch, int) or epoch <= 0:
        return None
    if not isinstance(kind, str) or kind not in _LIFECYCLE_KINDS:
        return None
    if not all(
        (
            _valid_identifier(entity_id),
            _valid_identifier(ticket_id, allow_zero=True),
            _valid_identifier(task_id, allow_zero=True),
        )
    ):
        return None
    if not isinstance(cause, str) or cause not in _LIFECYCLE_CAUSES:
        return None
    row: dict[str, str | int] = {
        "epoch": epoch,
        "kind": kind,
        "entity_id": cast("int", entity_id),
        "ticket_id": cast("int", ticket_id),
        "task_id": cast("int", task_id),
        "cause": cause,
    }
    if kind == "attempt.finished":
        row.update(_safe_attempt_evidence(attrs))
    return row


class PressureSpanExporter:
    """Persist decision spans on the runtime's shared volume, one day per file.

    Duck-types the SDK exporter interface rather than subclassing it, so the hook
    interpreter — which has no OpenTelemetry SDK — can import the models.
    """

    def __init__(self, *, directory: Path | None = None) -> None:
        self.directory = directory
        self._last_pruned_day: dt.date | None = None

    def export(self, spans: "Sequence[ReadableSpan]") -> "SpanExportResult":
        from opentelemetry.sdk.trace.export import SpanExportResult

        directory = self.directory or _directory()
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for span in spans:
                row = _safe_observation(span)
                file_for = _file_for
                if row is None:
                    row = _safe_factory_observation(span)
                    file_for = _factory_file_for
                if row is None:
                    row = _safe_lifecycle_observation(span)
                    file_for = _lifecycle_file_for
                if row is None:
                    row = safe_skill_observation(span)
                    file_for = _skill_file_for
                if row is None:
                    continue
                context = span.get_span_context()
                if context is not None and context.is_valid:
                    row["trace_id"] = f"{context.trace_id:032x}"
                    row["span_id"] = f"{context.span_id:016x}"
                append_observation(file_for(directory, int(row["epoch"])), row)
            self._prune(directory)
        except OSError:
            logger.exception("admission telemetry local export failed")
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    @staticmethod
    def shutdown() -> None:
        return None

    @staticmethod
    def force_flush(timeout_millis: int = 30000) -> bool:
        del timeout_millis
        return True

    def _prune(self, directory: Path) -> None:
        today = dt.datetime.now(tz=dt.UTC).date()
        if self._last_pruned_day == today:
            return
        cutoff = today - dt.timedelta(days=RETENTION_DAYS)
        for path in (
            *directory.glob("admission-????-??-??.jsonl"),
            *directory.glob("factory-????-??-??.jsonl"),
            *directory.glob("lifecycle-????-??-??.jsonl"),
            *directory.glob("skill-????-??-??.jsonl"),
        ):
            try:
                day = dt.date.fromisoformat(path.stem[-10:])
                if day < cutoff:
                    path.unlink()
            except (OSError, ValueError):
                logger.warning("could not prune stale admission telemetry file %s", path)
        self._last_pruned_day = today


def _checked_observations(
    prefix: str, validator: RowValidator, directory: Path | None, now: dt.datetime | None, window: dt.timedelta
) -> ObservationRead:
    return read_recent_observations(
        directory=directory or _directory(),
        prefix=prefix,
        validator=validator,
        period=ReadPeriod(now or dt.datetime.now(tz=dt.UTC), window),
        read_limit=READ_LIMIT_BYTES,
    )


def checked_pressure_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> ObservationRead:
    return _checked_observations("admission", _valid_observation, directory, now, window)


def recent_pressure_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> list[dict]:
    return checked_pressure_observations(directory=directory, now=now, window=window).rows


def latest_admission_reason(*, directory: Path | None = None, now: dt.datetime | None = None) -> str | None:
    """Explain a stalled queue from the latest local admission span, if recent."""
    rows = recent_pressure_observations(directory=directory, now=now, window=dt.timedelta(days=1))
    decisions = [row for row in rows if row.get("lane") in {"loop", "headless"} and row.get("reason")]
    return str(max(decisions, key=itemgetter("epoch"))["reason"]) if decisions else None


def checked_factory_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> ObservationRead:
    return _checked_observations("factory", _valid_factory_row, directory, now, window)


def recent_factory_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> list[dict]:
    return checked_factory_observations(directory=directory, now=now, window=window).rows


def checked_lifecycle_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> ObservationRead:
    return _checked_observations("lifecycle", _valid_lifecycle_row, directory, now, window)


def recent_lifecycle_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> list[dict]:
    return checked_lifecycle_observations(directory=directory, now=now, window=window).rows


def checked_skill_assurance_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> ObservationRead:
    return _checked_observations("skill", valid_skill_row, directory, now, window)


def recent_skill_assurance_observations(
    *, directory: Path | None = None, now: dt.datetime | None = None, window: dt.timedelta = WINDOW
) -> list[dict]:
    return checked_skill_assurance_observations(directory=directory, now=now, window=window).rows


@lru_cache(maxsize=1)
def _provider() -> "TracerProvider":
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": "teatree-factory"}))
    provider.add_span_processor(SimpleSpanProcessor(cast("SpanExporter", PressureSpanExporter())))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


class LocalSpanRecorder:
    """Group the four bounded factory emission paths without changing callers' API."""

    @staticmethod
    def record_admission_decision(*, decision: "AdmissionDecision", pressure: "AdmissionPressure", lane: str) -> None:
        """Emit exactly the pressure scalar and outcome the admission decision used."""
        try:
            raw_cause = getattr(decision, "cause", "") or (pressure.dominant.name if pressure.dominant else "unknown")
            cause = raw_cause if isinstance(raw_cause, str) and raw_cause in _ADMISSION_CAUSES else "unknown"
            safe_lane = lane if lane in {"loop", "headless", "interactive"} else "unknown"
            value = pressure.value
            band = pressure.band.value
            invalid_pressure = (
                not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
            )
            invalid_decision = (
                band not in {"full", "degraded", "shed", "halt"}
                or not isinstance(decision.admit, bool)
                or not isinstance(decision.ceiling, int)
                or isinstance(decision.ceiling, bool)
                or decision.ceiling < 0
            )
            if invalid_pressure or invalid_decision:
                logger.warning("admission telemetry rejected invalid decision fields")
                return
            with _provider().get_tracer(__name__).start_as_current_span(SPAN_NAME) as span:
                span.set_attribute("teatree.pressure.cause", cause)
                span.set_attribute("teatree.pressure.value", value)
                span.set_attribute("teatree.pressure.band", band)
                span.set_attribute("teatree.admission.admit", decision.admit)
                span.set_attribute("teatree.admission.ceiling", decision.ceiling)
                span.set_attribute("teatree.admission.lane", safe_lane)
                span.set_attribute("teatree.admission.reason", _safe_admission_reason(decision.reason))
                span.set_attribute("teatree.observed_epoch", int(time.time()))
        except Exception as exc:  # noqa: BLE001 — telemetry cannot change the admission verdict
            logger.warning("admission telemetry emission failed (%s); decision unaffected", type(exc).__name__)

    @staticmethod
    def record_factory_issue(report: "DetectorReport") -> None:
        try:
            try:
                offered = (overlay.leaks_into_live_spans for overlay in all_overlays().values())
                leaks_into_live_spans = next((hook for hook in offered if hook is not None), None)
            except ImproperlyConfigured:
                logger.warning("factory issue telemetry skipped: the overlay registry is unreadable")
                return
            if leaks_into_live_spans is not None and leaks_into_live_spans(_directory()):
                logger.warning("factory issue telemetry skipped: this ledger is not the live one")
                return
            raw_cause = report.payload.get("cause") or "unknown"
            kind = next(
                (
                    name
                    for name in (report.payload.get("kind"), report.detector)
                    if isinstance(name, str) and name in _FACTORY_KINDS
                ),
                "unknown",
            )
            cause = raw_cause if isinstance(raw_cause, str) and raw_cause in _FACTORY_CAUSES else "unknown"
            count = report.payload.get("count", 1)
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                count = 1
            severity = Severity.parse(report.severity) or Severity.WARNING
            with _provider().get_tracer(__name__).start_as_current_span(FACTORY_SPAN_NAME) as span:
                span.set_attribute("teatree.issue.kind", kind)
                span.set_attribute("teatree.issue.cause", cause)
                span.set_attribute("teatree.issue.severity", severity)
                span.set_attribute("teatree.issue.count", count)
                span.set_attribute("teatree.issue.id", hashlib.sha256(report.dedup_key.encode()).hexdigest()[:16])
                span.set_attribute("teatree.observed_epoch", int(time.time()))
        except Exception as exc:  # noqa: BLE001 — monitoring must not prevent the incident action
            logger.warning("factory issue telemetry emission failed (%s); action unaffected", type(exc).__name__)

    @staticmethod
    def record_lifecycle_transition(
        *, kind: str, entity_id: int, ticket_id: int = 0, task_id: int = 0, cause: str = "none"
    ) -> None:
        LocalSpanRecorder.record_lifecycle_event(
            LifecycleEvent(kind=kind, entity_id=entity_id, ticket_id=ticket_id, task_id=task_id, cause=cause)
        )

    @staticmethod
    def record_lifecycle_event(event: LifecycleEvent) -> None:
        try:
            try:
                offered = (overlay.leaks_into_live_spans for overlay in all_overlays().values())
                leaks_into_live_spans = next((hook for hook in offered if hook is not None), None)
            except ImproperlyConfigured:
                logger.warning("factory lifecycle telemetry skipped: the overlay registry is unreadable")
                return
            if leaks_into_live_spans is not None and leaks_into_live_spans(_directory()):
                logger.warning("factory lifecycle telemetry skipped: this ledger is not the live one")
                return
            if event.kind not in _LIFECYCLE_KINDS or not all(
                (
                    _valid_identifier(event.entity_id),
                    _valid_identifier(event.ticket_id, allow_zero=True),
                    _valid_identifier(event.task_id, allow_zero=True),
                )
            ):
                logger.warning("factory lifecycle telemetry rejected an invalid event")
                return
            cause = event.cause if isinstance(event.cause, str) and event.cause in _LIFECYCLE_CAUSES else "unknown"
            with _provider().get_tracer(__name__).start_as_current_span(LIFECYCLE_SPAN_NAME) as span:
                span.set_attribute("teatree.lifecycle.kind", event.kind)
                span.set_attribute("teatree.lifecycle.entity_id", event.entity_id)
                span.set_attribute("teatree.lifecycle.ticket_id", event.ticket_id)
                span.set_attribute("teatree.lifecycle.task_id", event.task_id)
                span.set_attribute("teatree.lifecycle.cause", cause)
                if event.kind == "attempt.finished":
                    if re.fullmatch(r"[0-9a-f]{16}", event.session_ref):
                        span.set_attribute("teatree.lifecycle.session_ref", event.session_ref)
                    if event.iteration is not None and _valid_identifier(event.iteration):
                        span.set_attribute("teatree.lifecycle.iteration", event.iteration)
                    if isinstance(event.error_fingerprint, str) and (
                        not event.error_fingerprint or re.fullmatch(r"[0-9a-f]{64}", event.error_fingerprint)
                    ):
                        span.set_attribute("teatree.lifecycle.error_fingerprint", event.error_fingerprint)
                span.set_attribute("teatree.observed_epoch", int(time.time()))
        except Exception as exc:  # noqa: BLE001 — observability cannot change a committed lifecycle transition
            logger.warning(
                "factory lifecycle telemetry emission failed (%s); transition unaffected", type(exc).__name__
            )

    @staticmethod
    def record_skill_assurance(
        *, task_id: int, ticket_id: int, attempt_id: int, assurance: "Mapping[str, object]"
    ) -> None:
        try:
            if not emit_skill_assurance(
                _provider, task_id=task_id, ticket_id=ticket_id, attempt_id=attempt_id, assurance=assurance
            ):
                logger.warning("factory skill assurance telemetry rejected invalid identifiers or status")
        except Exception as exc:  # noqa: BLE001 — telemetry cannot change a recorded attempt
            logger.warning(
                "factory skill assurance telemetry emission failed (%s); attempt unaffected", type(exc).__name__
            )


record_admission_decision = LocalSpanRecorder.record_admission_decision
record_factory_issue = LocalSpanRecorder.record_factory_issue
record_lifecycle_event = LocalSpanRecorder.record_lifecycle_event
record_lifecycle_transition = LocalSpanRecorder.record_lifecycle_transition
record_skill_assurance = LocalSpanRecorder.record_skill_assurance


__all__ = [
    "LifecycleEvent",
    "PressureSpanExporter",
    "checked_factory_observations",
    "checked_gate_observations",
    "checked_lifecycle_observations",
    "checked_pressure_observations",
    "checked_skill_assurance_observations",
    "latest_admission_reason",
    "recent_factory_observations",
    "recent_lifecycle_observations",
    "recent_pressure_observations",
    "recent_skill_assurance_observations",
    "record_admission_decision",
    "record_factory_issue",
    "record_lifecycle_event",
    "record_lifecycle_transition",
    "record_skill_assurance",
]
