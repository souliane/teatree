"""The "is everything OK?" health view, its htmx-poll bands partial, and the skipped-tickets buttons."""

from typing import TYPE_CHECKING, TypedDict

from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from teatree.core.factory.report import Severity
from teatree.dash import audit
from teatree.dash.connectors import ConnectorsView, build_connectors_view
from teatree.dash.deploys import DeploysView, build_deploys_view
from teatree.dash.health_bands import HealthView, build_health_view, fail_open
from teatree.dash.skipped_starts import skipped_rows, start_or_requeue
from teatree.dash.telemetry import TelemetryView, build_telemetry_view
from teatree.dash.views.base import actor, error_page, is_htmx, nav_context

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


class HealthContext(TypedDict):
    health: HealthView
    telemetry: TelemetryView
    headline: str


def _health_context() -> HealthContext:
    health, telemetry = build_health_view(), build_telemetry_view()
    pressing = sum(incident.severity != Severity.INFO for incident in telemetry.incidents)
    headline = health.headline(pressing + bool(telemetry.error))
    return {"health": health, "telemetry": telemetry, "headline": headline}


@require_GET
def health(request: "HttpRequest") -> "HttpResponse":
    """Full health page — verdict, capacity and mode bands, the connectors, the deploys and the skipped starts."""
    context = {
        **nav_context("dash:health"),
        **_health_context(),
        "connectors": fail_open(build_connectors_view, ConnectorsView.degraded, "connectors"),
        "deploys": fail_open(build_deploys_view, DeploysView.degraded, "deploys"),
        "skipped": skipped_rows(),
    }
    return render(request, "dash/health.html", context)


@require_GET
def health_bands_partial(request: "HttpRequest") -> "HttpResponse":
    """The four bands fragment — the target of the htmx poll."""
    return render(request, "dash/sections/health_bands.html", _health_context())


@require_POST
def skipped_start(request: "HttpRequest", verb: str) -> "HttpResponse":
    """Start a skipped ticket now, or put it back in the queue, through the overlay hook; one audit line either way."""
    url = request.POST.get("url", "").strip()
    done, detail = start_or_requeue(url, verb=verb)
    audit.record(
        actor=actor(request),
        action=f"intake:{verb}" if done else f"intake:{verb}-refused",
        target=url,
        before="skipped",
        after=detail,
    )
    if not done:
        if is_htmx(request):
            context = {"skipped": skipped_rows(), "skipped_error": detail}
            return render(request, "dash/sections/skipped_starts.html", context, status=400)
        return error_page(request, detail, back="dash:health")
    if is_htmx(request):
        return render(request, "dash/sections/skipped_starts.html", {"skipped": skipped_rows()})
    return redirect("dash:health")
