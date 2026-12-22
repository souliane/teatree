"""Among equal claims the requester holding the fewest expensive seats goes first; the claim's lock stays as short."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.core import managers
from teatree.core.admission_priority import (
    ADMISSION_ORDER,
    ADMISSION_REQUESTER_LOAD_ALIAS,
    admission_claim_order,
    admission_priority_annotations,
)
from teatree.core.managers import ClaimOrder
from teatree.core.models import OperatorIdentity, Task
from tests._expedite_kit import due_today
from tests.factories import TaskFactory, TicketFactory

# Statements one claim runs inside its lock section: fence, admission re-read, candidate read, update, seat check.
CLAIM_LOCK_STATEMENT_CEILING = 39


def _register(username: str, *, slack_id: str = "") -> None:
    user = get_user_model().objects.create(username=username)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    if slack_id:
        OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)


def _holding_a_seat(requested_by: str) -> Task:
    return TaskFactory(
        ticket=TicketFactory(requested_by=requested_by),
        status=Task.Status.CLAIMED,
        lease_expires_at=timezone.now() + timedelta(hours=1),
    )


def _waiting(requested_by: str, *, phase: str = "coding", expedited: bool = False) -> Task:
    return TaskFactory(
        ticket=TicketFactory(requested_by=requested_by, extra=due_today(expedited=expedited)), phase=phase
    )


def _claim_order() -> list[int]:
    pending = Task.objects.filter(status=Task.Status.PENDING)
    return list(
        pending.annotate(**admission_priority_annotations()).order_by(*ADMISSION_ORDER).values_list("pk", flat=True)
    )


class TestAFairClaimOrder(TestCase):
    def setUp(self) -> None:
        _register("bo", slack_id="U0BO")
        _register("cy")
        _holding_a_seat("slack:U0BO")
        self.bo_first = _waiting("gitlab:bo")
        self.cy_second = _waiting("gitlab:cy")

    def test_the_requester_with_no_seat_goes_first_though_they_asked_later_and_every_sign_in_of_a_person_counts(
        self,
    ) -> None:
        assert _claim_order() == [self.cy_second.pk, self.bo_first.pk]

    def test_an_expedited_ticket_and_the_cheap_lane_keep_their_order_whoever_holds_a_seat(self) -> None:
        expedited = _waiting("gitlab:bo", expedited=True)
        review_by_bo, review_by_cy = _waiting("gitlab:bo", phase="reviewing"), _waiting("gitlab:cy", phase="reviewing")

        order = _claim_order()

        assert order[0] == expedited.pk
        assert order.index(review_by_bo.pk) < order.index(review_by_cy.pk)

    def test_nobody_holding_a_seat_leaves_the_oldest_task_first(self) -> None:
        Task.objects.filter(status=Task.Status.CLAIMED).delete()

        assert _claim_order() == [self.bo_first.pk, self.cy_second.pk]


class TestTheClaimHoldsItsLockForTheSameStatementsWithTheFairOrder(TestCase):
    def setUp(self) -> None:
        _register("bo", slack_id="U0BO")
        _register("cy")
        _holding_a_seat("slack:U0BO")

    @contextmanager
    def _timed_lock(self, spans: list[int], seen: CaptureQueriesContext) -> Iterator[None]:
        real = managers.claim_window

        @contextmanager
        def timed() -> Iterator[object]:
            before = len(seen.captured_queries)
            with real() as window:
                yield window
            spans.append(len(seen.captured_queries) - before)

        with patch.object(managers, "claim_window", timed):
            yield

    def _lock_statements_of_one_claim(self, ordering: ClaimOrder) -> tuple[int, int]:
        spans: list[int] = []
        with transaction.atomic():
            with CaptureQueriesContext(connection) as seen, self._timed_lock(spans, seen):
                claimed = Task.objects.claim_next_pending(claimed_by="worker", ordering=ordering)
            transaction.set_rollback(True)
        assert claimed is not None
        return spans[0], claimed.pk

    def test_the_order_is_built_before_the_lock_opens_and_the_lock_holds_no_more_statements_for_it(self) -> None:
        cy_first = _waiting("gitlab:cy")
        _waiting("gitlab:bo")
        with CaptureQueriesContext(connection) as building:
            fair = admission_claim_order()
        without_the_fair_part = ClaimOrder(
            annotations={key: part for key, part in fair.annotations.items() if key != ADMISSION_REQUESTER_LOAD_ALIAS},
            order_by=tuple(part for part in fair.order_by if part != _the_fair_part(fair)),
        )

        plain, first = self._lock_statements_of_one_claim(without_the_fair_part)
        with_fair, second = self._lock_statements_of_one_claim(fair)

        assert len(building) > 0, "the seat counts are read while the order is built, outside the lock"
        assert first == second == cy_first.pk
        assert with_fair == plain
        assert with_fair <= CLAIM_LOCK_STATEMENT_CEILING

    def test_the_claim_takes_the_requester_holding_no_seat_first(self) -> None:
        _waiting("gitlab:bo")
        cy_second = _waiting("gitlab:cy")

        claimed = Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order())

        assert claimed is not None
        assert claimed.pk == cy_second.pk


def _the_fair_part(order: ClaimOrder) -> object:
    return next(part for part in order.order_by if ADMISSION_REQUESTER_LOAD_ALIAS in str(part))
