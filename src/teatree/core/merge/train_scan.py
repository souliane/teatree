"""The factory's own merge train joins: per merge request, the text its scan passed and the car the join created."""

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from django.db.models.signals import post_save

from teatree.core.factory.report import ReportKind, clear, report
from teatree.core.merge.second_opinion_gate import registered_overlays
from teatree.core.merge.ticket_resolution import related_gated_tickets
from teatree.core.models import PullRequest, Ticket
from teatree.utils.pr_ref import PrRef, project_key

logger = logging.getLogger(__name__)

_KEY = "merge_train_scanned_text"
_CAR_READS = 3
_CAR_READ_PAUSE_SECONDS = 1.0
_CAR_READ_BUDGET_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class FactoryJoin:
    head: str
    digest: str
    #: ``""`` when no car could be identified right after the join: the factory's own car is then unknown.
    car: str

    @staticmethod
    def key(slug: str, pr_id: int | str) -> str:
        return f"{project_key(slug)}#{pr_id}"


class UnknownOwnCar:
    """A factory join whose own car could not be identified: what is said of it, and its row until it settles."""

    @staticmethod
    def line(head: str, *, scheduled: bool = False) -> str:
        joined = "scheduled it for" if scheduled else "joined"
        return (
            f"the factory {joined} the merge train at {head[:8]} but could not identify its own car, so it takes no "
            f"car off and stops its own merge path there until a person checks the train car"
        )

    @staticmethod
    def report(ref: PrRef, *, url: str, line: str) -> None:
        ticket = text_holder(ref)
        report(
            ReportKind.OWN_TRAIN_CAR_UNKNOWN,
            subject=FactoryJoin.key(ref.slug, ref.pr_id),
            ticket_id=None if ticket is None else ticket.pk,
            overlay="" if ticket is None else ticket.overlay,
            summary=f"{url}: {line}",
        )

    @staticmethod
    def clear(slug: str, pr_id: int | str) -> None:
        clear(ReportKind.OWN_TRAIN_CAR_UNKNOWN, subject=FactoryJoin.key(slug, pr_id))

    @classmethod
    def connect_settlement(cls) -> None:
        post_save.connect(
            cls._settle_with_its_request, sender=PullRequest, dispatch_uid="pull_request_settles_own_car_row"
        )

    @staticmethod
    def _settle_with_its_request(
        *, instance: PullRequest, update_fields: frozenset[str] | None, **_kwargs: object
    ) -> None:
        if instance.state in PullRequest.SETTLED_STATES and (update_fields is None or "state" in update_fields):
            UnknownOwnCar.clear(instance.repo, instance.iid)


class _OwnCarReader:
    """The instance's read of a request's own train car, by the request's address."""

    @staticmethod
    def registered() -> Callable[[str], str | None] | None:
        return next(filter(None, (overlay.train_car for overlay in registered_overlays())), None)

    @classmethod
    def after_the_join(cls, url: str) -> str:
        """The car the join created, read again while the forge names none within the budget; ``""`` when none is."""
        if (read := cls.registered()) is None or not url:
            return ""
        deadline = time.monotonic() + _CAR_READ_BUDGET_SECONDS
        for attempt in range(_CAR_READS):
            if attempt:
                if time.monotonic() + _CAR_READ_PAUSE_SECONDS >= deadline:
                    break
                time.sleep(_CAR_READ_PAUSE_SECONDS)
            try:
                if car := read(url):
                    return str(car)
            except Exception:
                logger.warning("the train car of %s could not be read after the factory's join", url, exc_info=True)
        return ""


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def text_holder(ref: PrRef) -> Ticket | None:
    """The delivery ticket, else the review ticket of a request the factory did not write."""
    owning = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id)
    return owning or next(iter(related_gated_tickets(slug=ref.slug, pr_id=ref.pr_id)), None)


def record_factory_join(ref: PrRef, head: str, text: str, *, url: str, riding_before: str | None) -> str:
    """Record the join the factory just made; its car only once the forge said none rode before the join.

    Returns why the factory's own car is unknown; ``""`` once its car is known or the join rides a car already there.
    """
    if riding_before:
        return ""
    ticket = text_holder(ref)
    if ticket is None:
        line = (
            f"no ticket holds it, so the factory's merge train join at {head[:8]} is not recorded: the factory reads "
            f"its car as anyone's and takes no car off"
        )
        logger.warning("%s: %s", url, line)
        return line
    car = "" if riding_before is None else _OwnCarReader.after_the_join(url)
    joined = {"head": head, "digest": text_digest(text), "car": car}
    ticket.merge_extra(merge_into_dicts={_KEY: {FactoryJoin.key(ref.slug, ref.pr_id): joined}})
    if car:
        UnknownOwnCar.clear(ref.slug, ref.pr_id)
        return ""
    line = UnknownOwnCar.line(head)
    logger.warning("%s: %s", url, line)
    UnknownOwnCar.report(ref, url=url, line=line)
    return line


def factory_join_at(ref: PrRef, head: str) -> FactoryJoin | None:
    joined = factory_join(ref)
    return joined if joined is not None and joined.head == head else None


def factory_join(ref: PrRef) -> FactoryJoin | None:
    ticket = text_holder(ref)
    joins = None if ticket is None else (Ticket.objects.get(pk=ticket.pk).extra or {}).get(_KEY)
    recorded = joins.get(FactoryJoin.key(ref.slug, ref.pr_id)) if isinstance(joins, dict) else None
    if not isinstance(recorded, dict):
        return None
    return FactoryJoin(
        head=str(recorded.get("head") or ""),
        digest=str(recorded.get("digest") or ""),
        car=str(recorded.get("car") or ""),
    )


def joined_by_the_factory(ref: PrRef, car: object) -> bool:
    """Whether the live train *car* is the one the factory's own join created; any other is not the factory's."""
    joined = factory_join(ref)
    live = car_id(car)
    return joined is not None and bool(live) and joined.car == live


def text_changed_since_the_factory_joined(ref: PrRef, head: str, live_text: Callable[[], str | None]) -> bool:
    """Whether the request's text at *head* is not what the scan passed at the factory's join there.

    False without a recorded join at *head*: a missing record says nothing of the text, which is then not read.
    """
    if (joined := factory_join_at(ref, head)) is None:
        return False
    live = live_text()
    return live is None or text_digest(live) != joined.digest


def own_car_unknown(ref: PrRef, head: str) -> bool:
    """Whether the factory joined *ref* at *head* without identifying the car its join created."""
    joined = factory_join_at(ref, head)
    return joined is not None and not joined.car


def car_id(car: object) -> str:
    return str(car.get("id") or "") if isinstance(car, dict) else ""


def own_car(url_of: Callable[[], str]) -> str | None:
    """The request's own car as the instance reads it, ``None`` when unread; only a car reader asks the address."""
    if (read := _OwnCarReader.registered()) is None:
        return ""
    car = read(url) if (url := url_of()) else None
    return None if car is None else str(car)
