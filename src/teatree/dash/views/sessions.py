"""The agent-session index page — the nav home the transcript viewer lacked."""

from typing import TYPE_CHECKING

from django.shortcuts import render
from django.views.decorators.http import require_GET

from teatree.dash.sessions import build_session_index, read_session_rows
from teatree.dash.views.base import nav_context

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@require_GET
def sessions(request: "HttpRequest") -> "HttpResponse":
    """Recent agent sessions, each linking to its redacted transcript tail."""
    context = {
        **nav_context("dash:sessions"),
        "sessions": read_session_rows(build_session_index, panel="Agent"),
    }
    return render(request, "dash/sessions.html", context)
