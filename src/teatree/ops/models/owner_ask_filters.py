"""The row filters the owner-ask models share."""

import datetime as dt
from functools import reduce
from operator import or_
from typing import TYPE_CHECKING

from django.db import models
from django.db.models import Exists, OuterRef, Q

from teatree.core.models import Task
from teatree.ops.models.owner_ask_vocabulary import EventKind

if TYPE_CHECKING:
    from teatree.ops.models.owner_ask import OwnerAskEvent

WHY_CHARACTERS = 280


def worked_since(queued_since: dt.datetime) -> Q:
    """A task someone is working: claimed, or queued since *queued_since* (older and unclaimed counts as no work)."""
    return Q(status=Task.Status.CLAIMED) | Q(status=Task.Status.PENDING, created_at__gte=queued_since)


def one_of_edges(*edges: tuple[str, str]) -> Q:
    return reduce(or_, (Q(from_state=source, to_state=target) for source, target in edges))


class OwnerAskEventQuerySet(models.QuerySet["OwnerAskEvent"]):
    def outstanding_mismatches(self) -> "OwnerAskEventQuerySet":
        read_back_since: models.QuerySet[OwnerAskEvent] = self.model.objects.filter(
            ask=OuterRef("ask"),
            ref_kind=OuterRef("ref_kind"),
            ref=OuterRef("ref"),
            kind__in=(EventKind.EVIDENCE, EventKind.TRANSITION, EventKind.VERIFY_CLEARED),
            pk__gt=OuterRef("pk"),
        )
        return self.filter(kind=EventKind.VERIFY_MISMATCH).filter(~Exists(read_back_since))
