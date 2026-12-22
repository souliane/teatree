"""A ticket's due date as the forge last said it, and whether it is due now, which only orders work.

The date lives on the forge issue (its own field, or the ``due:YYYY-MM-DD`` label an expedite writes through
:mod:`teatree.core.issue_writes.due_date_write`), and the ticket stores only what the forge says. A ticket keyed on a
merge request takes the earliest date of the tickets that merge request was shipped for, so its review goes with them.
"""

from collections.abc import Iterable
from datetime import date
from typing import Final

from django.apps import apps
from django.db.models import (
    BooleanField,
    Case,
    Func,
    IntegerField,
    Model,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.db.models.lookups import LessThanOrEqual, Regex
from django.utils import timezone

DUE_DATE: Final = "due_date"
#: Set while the last read of the issue failed: its due date is unknown and takes no place in the order.
DUE_DATE_UNREAD: Final = "due_date_unread"
DUE_DATE_REVISION: Final = "due_date_revision"
DUE_KEYS: Final = (DUE_DATE, DUE_DATE_REVISION, DUE_DATE_UNREAD)
DUE_NOW_FLAG: Final = "due_now_flag"
_UNDATED = "9999-12-31"


def stored_due_date(prefix: str = "") -> Coalesce:
    """The ticket's stored date, else, for one keyed on a merge request, the earliest of the tickets it shipped.

    A date kept from before a failed read stays stored for the next read to confirm, and orders nothing meanwhile.
    """
    shipped = (
        apps.get_model("core", "PullRequest")
        .objects.filter(url__iexact=OuterRef(f"{prefix}issue_url"))
        .exclude(ticket__extra__has_key=DUE_DATE_UNREAD)
        .annotate(day=_calendar_date(KeyTextTransform(DUE_DATE, "ticket__extra")))
        .filter(day__isnull=False)
        .order_by("day")
        .values("day")[:1]
    )
    own = Case(
        When(Q(**{f"{prefix}extra__has_key": DUE_DATE_UNREAD}), then=None),
        default=_calendar_date(KeyTextTransform(DUE_DATE, f"{prefix}extra")),
        output_field=TextField(),
    )
    return Coalesce(own, Subquery(shipped), output_field=TextField())


def _calendar_date(text: KeyTextTransform) -> Case:
    calendar_date = Q(
        Regex(text, r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
        Func(text, Value("date"), function="pg_input_is_valid", output_field=BooleanField()),
    )
    return Case(When(calendar_date, then=text), default=None, output_field=TextField())


def due_by_today(day: date | None) -> bool:
    """The rule :func:`due_now_q` applies in the database, for a date read off a forge payload."""
    return day is not None and day <= timezone.localdate()


def due_now_q(prefix: str = "") -> Q:
    """Rows whose ticket, reached through *prefix*, is due now; never NULL, so its negation is safe."""
    today = Value(timezone.localdate().isoformat(), output_field=TextField())
    due = Coalesce(stored_due_date(prefix), Value(_UNDATED), output_field=TextField())
    finished = apps.get_model("core", "Ticket").finished_states()
    return Q(LessThanOrEqual(due, today)) & ~Q(**{f"{prefix}state__in": finished})


def due_now_rank(prefix: str = "") -> Case:
    return Case(When(due_now_q(prefix), then=Value(1)), default=Value(0), output_field=IntegerField())


def due_now_annotation() -> dict[str, Case]:
    """The annotation :func:`is_due_now` reads, so a listing asks once and not once per row."""
    return {DUE_NOW_FLAG: due_now_rank()}


def is_due_now(ticket: Model) -> bool:
    if (known := ticket.__dict__.get(DUE_NOW_FLAG)) is not None:
        return bool(known)
    return ticket.pk is not None and apps.get_model("core", "Ticket").objects.filter(due_now_q(), pk=ticket.pk).exists()


def due_now_urls(urls: Iterable[str]) -> frozenset[str]:
    """Which of *urls* are merge requests of a ticket that is due now."""
    rows = apps.get_model("core", "PullRequest").objects.filter(due_now_q("ticket__"), url__in=set(urls))
    return frozenset(rows.values_list("url", flat=True))
