"""What a reported event keeps: names and ids only, and the fingerprint its repeats are counted under."""

import os
from collections.abc import Mapping
from typing import Any


def event_fingerprint(event: Mapping[str, Any]) -> tuple[str, ...]:
    if fingerprint := event.get("fingerprint"):
        return tuple(str(part) for part in fingerprint)
    template = (event.get("logentry") or {}).get("message") or ""
    return (str(event.get("logger") or ""), str(template))


def without_text(event: dict[str, Any]) -> dict[str, Any]:
    """Names and ids only: the rendered message, the parameters, extras and the exception value stay local."""
    event.pop("extra", None)
    event.pop("message", None)
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        logentry.pop("params", None)
        logentry.pop("formatted", None)
    for value in (event.get("exception") or {}).get("values") or []:
        value.pop("value", None)
    return event


def before_breadcrumb(crumb: dict[str, Any], hint: Mapping[str, Any]) -> dict[str, Any]:
    """A breadcrumb keeps the logger and the message template, never the rendered text or its data."""
    record = hint.get("log_record")
    crumb.pop("data", None)
    crumb["message"] = str(getattr(record, "msg", "")) if record is not None else ""
    return crumb


def traces_sampler(_sampling_context: dict[str, Any]) -> float:
    return float(os.environ.get("FACTORY_ERROR_REPORT_TRACES_SAMPLE_RATE", "0"))
