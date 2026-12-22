"""Who may do what on the dashboard: one table of URL names, enforced on every request by the view guard."""

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.urls import URLPattern, URLResolver

from teatree.core.answering.card_authority import asked_for_by
from teatree.core.models import OperatorIdentity, Ticket
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True, slots=True)
class Policy:
    """The lowest role that reads the page, the lowest that writes through it, and whether that write is own-ticket."""

    read: DashRole = DashRole.ADMIN
    write: DashRole = DashRole.ADMIN
    own_ticket: bool = False


_COLLABORATOR = Policy(read=DashRole.COLLABORATOR)
_ADMIN = Policy()
_OWN_TICKET = Policy(read=DashRole.COLLABORATOR, write=DashRole.COLLABORATOR, own_ticket=True)
# Which card or conversation is a person's own is decided by the view acting on it.
_OWN_ITEMS = Policy(read=DashRole.COLLABORATOR, write=DashRole.COLLABORATOR)

#: Every dashboard URL name. A name missing here is refused to everyone below admin.
POLICY: dict[str, Policy] = {
    **dict.fromkeys(
        ("index", "board", "board_prs", "board_lifecycle", "board_columns", "cycle_time", "live", "live_body"),
        _COLLABORATOR,
    ),
    "ticket_drawer": _COLLABORATOR,
    **dict.fromkeys(("inbox", "inbox_answer", "conversations", "conversation_say"), _OWN_ITEMS),
    **dict.fromkeys(("ticket_transition", "task_action"), _OWN_TICKET),
    **dict.fromkeys(
        ("health", "health_bands", "loops", "loops_table", "presets", "requests", "sessions"), _COLLABORATOR
    ),
    **dict.fromkeys(
        (
            "config",
            "connect_github",
            "connect_github_done",
            "skipped_start",
            "mode-switch",
            "loop_cadence",
            "preset_entry",
            "preset_action",
            "preset_use",
            "preset_create",
            "preset_meta",
            "preset_rename",
            "preset_delete",
            "schedule_activate",
            "schedule_create",
            "schedule_delete",
            "schedule_rename",
            "schedule_slot",
            "schedule_slot_delete",
            "settings",
            "settings_readouts",
            "settings_group",
            "settings_set",
            "settings_restore",
            "settings_seed_set",
            "settings_export",
            "skills",
            "skills_refresh",
            "interchange",
            "interchange_export",
            "interchange_import",
            "transcript",
            "directive",
        ),
        _ADMIN,
    ),
}


def _asked_for_by_the_signed_in_person(request: HttpRequest, ticket_id: object) -> bool:
    ticket = Ticket.objects.filter(pk=ticket_id).first()
    person = OperatorIdentity.objects.person_of_user(request.user.pk)
    return ticket is not None and bool(person) and asked_for_by(ticket, person)


def _refusal(request: HttpRequest, role: DashRole | None, policy: Policy, kwargs: Mapping[str, object]) -> str:
    writing = request.method not in _SAFE_METHODS
    needed = policy.write if writing else policy.read
    if role is None or role < needed:
        return f"the {role.group if role else 'signed-out'} role may not {'change' if writing else 'open'} this page"
    if (
        writing
        and policy.own_ticket
        and role < DashRole.ADMIN
        and not _asked_for_by_the_signed_in_person(request, kwargs.get("ticket_id"))
    ):
        return "a collaborator changes only the tickets they asked for"
    return ""


def guarded(name: str, view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    policy = POLICY.get(name, _ADMIN)

    @functools.wraps(view)
    def checked(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        if refusal := _refusal(request, dashboard_role_of(request.user), policy, dict(kwargs)):
            return HttpResponseForbidden(refusal)
        return view(request, *args, **kwargs)

    return checked


def guard_all(patterns: list[URLPattern | URLResolver]) -> list[URLPattern | URLResolver]:
    for pattern in patterns:
        if isinstance(pattern, URLPattern):
            pattern.callback = guarded(pattern.name or "", pattern.callback)
    return patterns
