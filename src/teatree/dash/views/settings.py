"""The ONE settings page and its POSTs — every config key, plus the live readouts.

Coordinate only: parse the POST, write through ``global_write.set_global`` (the same seam
``config_setting set`` uses, so the coercion + cross-key checks fire), audit,
answer. Restore-to-default deletes the row; a safety-posture key needs the extra confirm
phrase. A secret's value never enters the page — the editor surface masks it before the
context is built.

Transferring the whole store is :mod:`teatree.dash.views.interchange`'s page, not this one:
a dump reaches past the settings store into the loop, preset and schedule rows, so hosting
that control here under-stated what it does.

**One section per request.** The page is a left nav of sections and a right pane; selecting
a section ``hx-get``s :func:`settings_group` for that section alone. Rendering every key at
once produced a 260KB, 14,000px page carrying 272 forms and 1,060 inputs, most of them
hidden fields and a CSRF token repeated on every row. The page now carries ONE CSRF token
(the body's ``hx-headers`` in ``base.html``, the pattern the terminal button already uses)
and each row's ``key`` rides in its ``hx-post`` URL instead of hidden inputs.

The retired ``/dash/config`` page is absorbed here: its resolved model / credential /
self-repair readouts keep their own 15s htmx poll (:func:`settings_readouts`) beside the
editable rows, and every dial it rendered read-only is now an editable row instead.

The answer to a write is the edited ROW for an htmx request — the browser swaps that one
``<tr>``, so an edit never re-renders the document and the scroll position never moves —
and a redirect otherwise. Both paths run the identical write and audit first.
"""

import json
import logging
from typing import TYPE_CHECKING, TypedDict

from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from teatree.config import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.known_settings import config_key_hint
from teatree.config.setting_registries import SAFETY_POSTURE_KEYS, env_pin
from teatree.config.write_validation import ConfigWriteError, validate_config_write
from teatree.core.config_display import is_secret
from teatree.core.settings.global_write import clear_global, set_global
from teatree.core.settings.seed_editing import write_seed_cell
from teatree.dash import audit
from teatree.dash.settings_editor import (
    SettingsEditorView,
    SettingsGroupView,
    build_setting_row,
    build_settings_editor,
    build_settings_group,
)
from teatree.dash.settings_readouts import ReadoutsView, build_readouts_view
from teatree.dash.views.base import SAFETY_CONFIRM_PHRASE, NavContext, actor, is_htmx, nav_context
from teatree.deployment_mode import describe
from teatree.loops.loop_table import loop_block_reasons

if TYPE_CHECKING:
    from django.http import HttpRequest


class ReadoutsContext(TypedDict):
    readouts: ReadoutsView


class SettingsPageContext(NavContext, ReadoutsContext):
    editor: SettingsEditorView
    confirm_phrase: str


class SettingsGroupContext(TypedDict):
    """The right pane on its own — the htmx target of a section click."""

    group: SettingsGroupView
    confirm_phrase: str


def _readouts_context() -> ReadoutsContext:
    return {"readouts": build_readouts_view()}


def _page_context(section: str = "") -> SettingsPageContext:
    """The whole settings page — nav, the selected section's rows, and the live readouts."""
    nav = nav_context("dash:settings")
    return {
        **nav,
        "readouts": build_readouts_view(),
        "editor": build_settings_editor(section),
        "confirm_phrase": SAFETY_CONFIRM_PHRASE,
    }


def _audit_after(key: str, canonical: object) -> str:
    """The audit ``after`` value — never the real value of a secret key."""
    return "***" if is_secret(key) else str(canonical)


def _row_fragment(request: "HttpRequest", key: str, *, error: str = "", status: int = 200) -> HttpResponse:
    """Re-read *key* and answer its row alone — the htmx swap unit."""
    context = {
        "variant": "editable",
        "s": build_setting_row(key),
        "confirm_phrase": SAFETY_CONFIRM_PHRASE,
        "row_error": error,
    }
    return render(request, "dash/components/setting_row.html", context, status=status)


def _refused(request: "HttpRequest", key: str, reason: str) -> HttpResponse:
    """A refused write — the row carrying its reason for htmx, the plain 400 body otherwise.

    The row is re-read before it goes back, so the cell shows what is actually stored rather
    than the typed text that was refused: a failed write can never look saved.
    """
    if request.headers.get("HX-Request") != "true":
        return HttpResponseBadRequest(reason)
    return _row_fragment(request, key, error=reason, status=400)


def _written(request: "HttpRequest", key: str) -> HttpResponse:
    """A landed write — the refreshed row for htmx, the pre-htmx redirect otherwise."""
    if request.headers.get("HX-Request") != "true":
        return _back()
    return _row_fragment(request, key)


def _env_pin_refusal(key: str) -> str:
    """Why a stored write to *key* is refused, or ``""`` — the env tier outranks every store.

    Accepting the write would report success and change nothing an operator can read back, so
    the refusal is the only honest answer: a wrong-layer write is worse than a refusal.
    """
    if pinned := env_pin(key):
        return f"{key} is pinned by the {pinned} environment variable — a stored write cannot take effect"
    return ""


def _safety_refusal(request: "HttpRequest", key: str) -> str:
    """Why *key*'s mutation is refused, or ``""`` — every write path asks, deletes included."""
    if key in SAFETY_POSTURE_KEYS and request.POST.get("confirm", "").strip() != SAFETY_CONFIRM_PHRASE:
        return f"a safety-posture key needs the confirm phrase {SAFETY_CONFIRM_PHRASE!r}"
    return ""


@require_GET
def settings(request: "HttpRequest") -> "HttpResponse":
    """The one settings page — the section nav, the selected section's grid, the readouts."""
    if request.GET.get("view") == "basic":
        return _behaviour_page(request)
    section = request.GET.get("section", "").strip()
    if section and is_htmx(request):
        return settings_group(request, section)
    return render(request, "dash/settings.html", _page_context(section))


def _behaviour_page(request: "HttpRequest") -> HttpResponse:
    try:
        admission = loop_block_reasons(timezone.now())
    except Exception:
        logging.getLogger(__name__).warning("Could not read live loop admission", exc_info=True)
        admission = None
    try:
        deployment = describe()
    except ValueError:
        deployment = ()
    return render(
        request,
        "dash/settings.html",
        {
            **nav_context("dash:settings"),
            "basic": True,
            "editor": build_settings_editor(basic=True),
            "admission": admission,
            "deployment": deployment,
        },
    )


@require_GET
def settings_group(request: "HttpRequest", slug: str) -> "HttpResponse":
    """One section's rows — the right pane, and the whole cost of switching sections."""
    context: SettingsGroupContext = {
        "group": build_settings_group(slug),
        "confirm_phrase": SAFETY_CONFIRM_PHRASE,
    }
    return render(request, "dash/sections/settings_group.html", context)


@require_GET
def settings_readouts(request: "HttpRequest") -> "HttpResponse":
    """The resolved model / credential / self-repair readouts — the target of the htmx poll."""
    return render(request, "dash/sections/settings_readouts.html", _readouts_context())


def _unknown_setting(key: str) -> HttpResponseBadRequest:
    return HttpResponseBadRequest(f"unknown setting {key!r}; {config_key_hint(key)}")


def _overlay_scope_refusal(request: "HttpRequest") -> HttpResponseBadRequest | None:
    if request.GET.get("scope", "").strip():
        return HttpResponseBadRequest("settings are written at the global scope only")
    return None


@require_POST
def settings_set(request: "HttpRequest", key: str) -> "HttpResponse":
    """POST one cell → the DB store, through the validating ``set_value`` seam.

    *key* rides in the URL, so a row carries no hidden inputs — the reduction that took 812
    hidden fields off the page.

    An EMPTY submitted value clears the row, so the setting resolves its default again. With
    click-to-edit that IS the restore gesture: emptying the cell and changing it are the same
    interaction, which is why the row carries no separate restore control.
    """
    if refused := _overlay_scope_refusal(request):
        return refused
    if key not in ALL_KNOWN_CONFIG_SETTINGS:
        # No row exists to swap for a key the schema does not know — plain refusal either way.
        return _unknown_setting(key)
    if refusal := _env_pin_refusal(key) or _safety_refusal(request, key):
        return _refused(request, key, refusal)
    submitted = request.POST.get("value", "").strip()
    if not submitted:
        return _cleared(request, key)
    refusal, canonical = _stored(key, submitted)
    if refusal:
        return _refused(request, key, refusal)
    audit.record(actor=actor(request), action="settings:set", target=key, after=_audit_after(key, canonical))
    return _written(request, key)


def _stored(key: str, submitted: str) -> tuple[str, object]:
    """Parse, validate and WRITE *submitted*; ``("", canonical)`` or ``(reason, None)``.

    The three ways a cell's text is refused answer identically — the row comes back carrying
    the reason — so they are decided here and the view is left with one branch.
    """
    try:
        parsed = json.loads(submitted)
    except json.JSONDecodeError as exc:
        return f"invalid JSON value: {exc}", None
    try:
        canonical = validate_config_write(key, parsed)
    except ConfigWriteError as exc:
        return f"invalid value for {key}: {exc}", None
    try:
        set_global(key, canonical)
    except ValidationError as exc:
        return f"inconsistent config for {key}: {exc.messages[0]}", None
    except ValueError as exc:
        return f"refused: {exc}", None
    return "", canonical


def _cleared(request: "HttpRequest", key: str) -> "HttpResponse":
    """Clear *key* — the emptied-cell half of the click-to-edit gesture."""
    if clear_global(key).removed_anything:
        audit.record(actor=actor(request), action="settings:restore", target=key)
    return _written(request, key)


@require_POST
def settings_seed_set(request: "HttpRequest", table: str, name: str, field: str) -> "HttpResponse":
    """POST one seed cell — a loop's, preset's or schedule's own field — through the interchange.

    The write goes through the SAME classifier and writer ``config_setting import`` uses, so
    what a seed field may hold has one answer rather than two. The answer carries no fragment:
    a caller posts with ``hx-swap="none"``. A refusal is its reason and a 400, exactly as a
    settings cell's is.
    """
    if refusal := write_seed_cell(table, name, field, request.POST.get("value", "").strip()):
        return HttpResponseBadRequest(refusal)
    audit.record(actor=actor(request), action="settings:seed", target=f"{table}.{name}.{field}")
    return HttpResponse(status=204)


@require_POST
def settings_restore(request: "HttpRequest", key: str) -> "HttpResponse":
    """POST a restore-to-default — DELETE the DB row so the setting resolves its default again."""
    if refused := _overlay_scope_refusal(request):
        return refused
    if key not in ALL_KNOWN_CONFIG_SETTINGS:
        return _unknown_setting(key)
    if refusal := _env_pin_refusal(key) or _safety_refusal(request, key):
        return _refused(request, key, refusal)
    return _cleared(request, key)


def _back() -> "HttpResponse":
    """Redirect back to the grid — the answer to a write that did not come through htmx."""
    return redirect("dash:settings")
