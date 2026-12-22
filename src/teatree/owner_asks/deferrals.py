"""Read each overdue deferral's registered check on its day: a passed check closes the row, the rest is for a worker."""

import datetime as dt
import logging

from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import Actor, EventKind, RefKind
from teatree.owner_asks.conditions import Outcome, Verdict, evaluate
from teatree.owner_asks.delivery import close_on_read_back

logger = logging.getLogger(__name__)


def _record_read(ask: OwnerAsk, verdict: Verdict) -> None:
    if ask.last_condition_read() != verdict.observed:
        ask.log(EventKind.CONDITION_READ, Actor.LOOP, Evidence(RefKind.CONDITION, ask.condition, verdict.observed))


def close_passed(now: dt.datetime) -> tuple[list[int], list[str]]:
    """Close every overdue row whose check passed; the closed ids and one line per row that could not be read."""
    closed: list[int] = []
    unreadable: list[str] = []
    for ask in OwnerAsk.objects.overdue(now).exclude(condition=""):
        try:
            verdict = evaluate(ask.condition, ask.condition_args, now)
            _record_read(ask, verdict)
            if verdict.outcome is Outcome.PASSED:
                close_on_read_back(ask, Evidence(RefKind.CONDITION, ask.condition, verdict.observed))
                closed.append(ask.pk)
        except (OwnerAskError, ArithmeticError, LookupError, OSError, RuntimeError) as exc:
            logger.exception("ask:%s: its condition %s could not be read", ask.pk, ask.condition)
            unreadable.append(f"ask:{ask.pk} condition {ask.condition} could not be read: {exc}")
    return closed, unreadable
