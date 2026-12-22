"""The one response every preset and schedule editor POST returns: the refreshed editor, or where to go back to."""

from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render

from teatree.dash.preset_editor import build_preset_editor
from teatree.dash.views.base import error_page, is_htmx

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


def answer_editor(request: "HttpRequest", preset: str = "", *, error: str = "") -> "HttpResponse":
    """The page body for an htmx request, the pre-htmx redirect (or error page) otherwise.

    One target for all eleven POSTs: an entry flip changes the tallies and the
    no-opinion banner, a rename moves every referrer, and a schedule edit changes what
    is deciding — none of them are confined to the control that was clicked.
    """
    if not is_htmx(request):
        return error_page(request, error, back="dash:presets") if error else _back_to_preset(preset)
    context = {"editor": build_preset_editor(selected=preset), "page_error": error}
    return render(request, "dash/sections/presets_body.html", context, status=400 if error else 200)


def error_message(exc: Exception) -> str:
    return " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)


def posted_preset(request: "HttpRequest") -> str:
    """The tab a refused POST should leave open — the preset it names, if any."""
    return request.POST.get("preset", "").strip()


def _back_to_preset(name: str) -> "HttpResponse":
    """Redirect to the editor, keeping the edited preset's tab open."""
    target = redirect("dash:presets")
    if name:
        target["Location"] = f"{target['Location']}?preset={name}"
    return target
