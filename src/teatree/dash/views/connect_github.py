"""The page that connects GitHub sign-in, and where GitHub sends the admin's browser back once the app is confirmed."""

from typing import TYPE_CHECKING

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from teatree.core.operator_auth import github_app_setup
from teatree.dash import audit
from teatree.dash.views.base import actor, nav_context

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@require_GET
def connect_github(request: "HttpRequest") -> "HttpResponse":
    context = {**nav_context("dash:settings"), "set_up": github_app_setup.prepare(request)}
    return render(request, "dash/connect_github.html", context)


@require_GET
def connect_github_done(request: "HttpRequest") -> "HttpResponse":
    try:
        connected = github_app_setup.finish(request)
    except github_app_setup.GitHubSetUpError as refused:
        messages.error(request, str(refused))
    else:
        audit.record(actor=actor(request), action="connect-github", target="operator_oauth_apps", after="***")
        messages.success(request, connected)
    return redirect("dash:connect_github")
