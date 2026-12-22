"""Fair claim order: among tasks of equal score, the requester holding the fewest expensive seats goes first.

Nothing started is preempted and the cheap lanes are untouched: the part is zero for any task outside the expensive
lane. The seat counts are read when the claim order is built, before the claim opens its lock section, so the claim
holds the lock for the same statements with or without this order.
"""

import datetime as dt
from collections import Counter

from django.apps import apps
from django.db import models
from django.db.models import Case, Q, Value, When
from django.db.models.functions import Cast
from django.utils import timezone

from teatree.core.managers_admission import _lane_occupancy_q, _task_model, lane_membership_q
from teatree.core.modelkit.phases import PhaseCost


def _keys_of_the_person_behind(requester: str) -> list[str]:
    identities = apps.get_model("core", "OperatorIdentity").objects
    try:
        row = identities.active().of(requester) if requester else None
    except ValueError:
        row = None
    return [requester] if row is None else [each.key for each in identities.filter(user_id=row.user_id)]


def _seats_by_requester(now: dt.datetime, occupied: Q | None) -> Counter[str]:
    task = _task_model()
    held = task.objects.filter(_lane_occupancy_q(now, lane=PhaseCost.EXPENSIVE), status=task.Status.CLAIMED)
    if occupied is not None:
        held = held.filter(occupied)
    return Counter(held.values_list("ticket__requested_by", flat=True))


def requester_load_part(now: dt.datetime | None = None, *, occupied: Q | None = None) -> Cast:
    """How many expensive seats the task's requester holds; every requester a person signs in as counts as one."""
    now = now or timezone.now()
    people: Counter[str] = Counter()
    keys: dict[str, list[str]] = {}
    for requester, seats in _seats_by_requester(now, occupied).items():
        names = _keys_of_the_person_behind(requester)
        lead = min(names)
        people[lead] += seats
        keys[lead] = names
    return Cast(
        Case(
            *(
                When(
                    Q(lane_membership_q(PhaseCost.EXPENSIVE)) & Q(ticket__requested_by__in=keys[lead]),
                    then=Value(seats),
                )
                for lead, seats in people.items()
            ),
            default=Value(0),
            output_field=models.IntegerField(),
        ),
        output_field=models.IntegerField(),
    )
