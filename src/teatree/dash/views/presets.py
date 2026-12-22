"""The preset editor page and its POSTs — the normal handle on what the fleet runs.

Every mutation here delegates to the ``teatree.loops`` write seams
(``preset_editing`` / ``preset_admin``) — the same ones
``t3 loop preset use`` / ``preset edit`` call, so
the two-plane enable/disable invariant and the tri-state preset semantics hold
whichever surface the operator uses. The views coordinate only: parse the POST,
call the seam, audit, redirect.
"""

from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from teatree.dash import audit
from teatree.dash.loop_control import MODE_SWITCH_AUTO
from teatree.dash.preset_editor import build_preset_editor
from teatree.dash.views.base import actor, nav_context
from teatree.dash.views.preset_answer import answer_editor, error_message, posted_preset
from teatree.loops.preset_admin import create_preset, delete_preset, rename_preset, update_preset_meta
from teatree.loops.preset_editing import (
    BackupWithoutReclaimError,
    PresetEditError,
    activate_preset,
    clear_preset_override,
    set_preset_action,
    set_preset_entry,
)

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@require_GET
def presets(request: "HttpRequest") -> "HttpResponse":
    """The editor page — a tab per preset, plus the schedule slot editor."""
    view = build_preset_editor(selected=request.GET.get("preset", "").strip())
    return render(request, "dash/presets.html", {**nav_context("dash:presets"), "editor": view})


@require_POST
def preset_entry(request: "HttpRequest") -> "HttpResponse":
    """POST one loop's tri-state opinion within a preset (``on`` / ``off`` / ``inherit``)."""
    preset = request.POST.get("preset", "").strip()
    loop = request.POST.get("loop", "").strip()
    state = request.POST.get("state", "").strip()
    try:
        set_preset_entry(preset, loop, state)
    except BackupWithoutReclaimError as exc:
        return answer_editor(request, posted_preset(request), error=exc.plain)
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="preset:entry", target=f"{preset}/{loop}", after=state)
    return answer_editor(request, preset)


@require_POST
def preset_action(request: "HttpRequest") -> "HttpResponse":
    """POST one colleague action's ``allow`` / ``hold`` within a preset."""
    preset = request.POST.get("preset", "").strip()
    action = request.POST.get("action", "").strip()
    verb = request.POST.get("verb", "").strip()
    try:
        set_preset_action(preset, action, verb)
    except (PresetEditError, ValidationError) as exc:
        return answer_editor(request, posted_preset(request), error=error_message(exc))
    audit.record(actor=actor(request), action="preset:action", target=f"{preset}/{action}", after=verb)
    return answer_editor(request, preset)


@require_POST
def preset_use(request: "HttpRequest") -> "HttpResponse":
    """POST the active preset override — activate one by name, or ``auto`` to clear it."""
    name = request.POST.get("preset", "").strip()
    try:
        if name == MODE_SWITCH_AUTO:
            clear_preset_override()
        else:
            activate_preset(name, reason=request.POST.get("reason", "").strip() or "switched on the dashboard")
    except (PresetEditError, ValidationError) as exc:
        return answer_editor(request, posted_preset(request), error=error_message(exc))
    audit.record(actor=actor(request), action="preset:use", after=name)
    return answer_editor(request, "" if name == MODE_SWITCH_AUTO else name)


@require_POST
def preset_create(request: "HttpRequest") -> "HttpResponse":
    """POST a new, opinion-free preset."""
    name = request.POST.get("name", "").strip()
    try:
        create_preset(name, description=request.POST.get("description", "").strip())
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="preset:create", target=name)
    return answer_editor(request, name)


@require_POST
def preset_meta(request: "HttpRequest") -> "HttpResponse":
    """POST a preset's description."""
    name = request.POST.get("preset", "").strip()
    try:
        update_preset_meta(name, description=request.POST.get("description", ""))
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="preset:meta", target=name)
    return answer_editor(request, name)


@require_POST
def preset_rename(request: "HttpRequest") -> "HttpResponse":
    """POST a preset rename — the seam re-points every by-name referrer atomically."""
    name = request.POST.get("preset", "").strip()
    new_name = request.POST.get("new_name", "").strip()
    try:
        rename_preset(name, new_name)
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="preset:rename", target=name, after=new_name)
    return answer_editor(request, new_name)


@require_POST
def preset_delete(request: "HttpRequest") -> "HttpResponse":
    """POST a preset deletion — refused while anything still resolves it by name."""
    name = request.POST.get("preset", "").strip()
    try:
        delete_preset(name, confirm=request.POST.get("confirm", ""))
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="preset:delete", target=name)
    return answer_editor(request)
