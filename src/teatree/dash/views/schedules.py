"""The schedule editor POSTs: which calendar decides, and its slots.

Each one delegates to ``teatree.loops.schedule_editing``, the seam ``t3 loop schedule`` calls,
then audits and answers with the refreshed preset editor.
"""

from typing import TYPE_CHECKING

from django.views.decorators.http import require_POST

from teatree.dash import audit
from teatree.dash.views.base import actor
from teatree.dash.views.preset_answer import answer_editor, posted_preset
from teatree.loops.preset_editing import PresetEditError
from teatree.loops.schedule_editing import (
    clear_active_schedule,
    create_schedule,
    delete_schedule,
    delete_schedule_slot,
    rename_schedule,
    set_active_schedule,
    upsert_schedule_slot,
)

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@require_POST
def schedule_activate(request: "HttpRequest") -> "HttpResponse":
    """POST the active schedule — switch calendars, or ``none`` to leave no L2 layer."""
    name = request.POST.get("schedule", "").strip()
    try:
        if name == "none":
            clear_active_schedule()
        else:
            set_active_schedule(name)
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:set-active", after=name)
    return answer_editor(request)


@require_POST
def schedule_slot(request: "HttpRequest") -> "HttpResponse":
    """POST a schedule slot — create when ``slot_id`` is absent, else update in place."""
    schedule = request.POST.get("schedule", "").strip()
    raw_slot_id = request.POST.get("slot_id", "").strip()
    try:
        upsert_schedule_slot(
            schedule,
            slot_id=int(raw_slot_id) if raw_slot_id else None,
            days=[int(day) for day in request.POST.getlist("days")],
            start_time=request.POST.get("start_time", "").strip(),
            preset_name=request.POST.get("preset", "").strip(),
        )
    except (PresetEditError, ValueError) as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:slot", target=schedule, after=raw_slot_id or "new")
    return answer_editor(request)


@require_POST
def schedule_slot_delete(request: "HttpRequest") -> "HttpResponse":
    """POST the removal of one schedule slot."""
    schedule = request.POST.get("schedule", "").strip()
    raw_slot_id = request.POST.get("slot_id", "").strip()
    try:
        delete_schedule_slot(schedule, int(raw_slot_id))
    except (PresetEditError, ValueError) as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:slot-delete", target=schedule, after=raw_slot_id)
    return answer_editor(request)


@require_POST
def schedule_create(request: "HttpRequest") -> "HttpResponse":
    """POST a new calendar; it remains inactive until explicitly selected."""
    name = request.POST.get("name", "").strip()
    try:
        create_schedule(name, description=request.POST.get("description", "").strip())
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:create", target=name)
    return answer_editor(request)


@require_POST
def schedule_rename(request: "HttpRequest") -> "HttpResponse":
    """POST a calendar rename, retaining its slots and active status."""
    name = request.POST.get("schedule", "").strip()
    new_name = request.POST.get("new_name", "").strip()
    try:
        rename_schedule(name, new_name)
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:rename", target=name, after=new_name)
    return answer_editor(request)


@require_POST
def schedule_delete(request: "HttpRequest") -> "HttpResponse":
    """POST a calendar deletion through the active-calendar and shipped-confirmation guards."""
    name = request.POST.get("schedule", "").strip()
    try:
        delete_schedule(name, confirm=request.POST.get("confirm", ""))
    except PresetEditError as exc:
        return answer_editor(request, posted_preset(request), error=str(exc))
    audit.record(actor=actor(request), action="schedule:delete", target=name)
    return answer_editor(request)
