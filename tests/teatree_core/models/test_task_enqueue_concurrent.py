"""Concurrent ``enqueue_phase_task_once`` queues exactly ONE task.

The dashboard's enqueue buttons are POST targets, so a double-click — or any repeated
POST — races two callers into
:func:`~teatree.core.models.task_enqueue.enqueue_phase_task_once` for one ticket and
phase. Queueing twice dispatches two headless agents at the same phase of the same
ticket, which is why the mint's probe and create share one ``transaction.atomic()``
under the ticket's row lock.

This module drives K real threads, each on its own connection to the test database,
through the real seam; the test is transactional so every caller's commit is visible to
the others.

Anti-vacuity: :func:`_enqueue_without_the_guard` is the guard's body with the
``atomic()`` block and the row lock removed, assembled from the same ``pending_in_phase``
probe and the same create, so it is the shipped code minus the guard rather than an
approximation of it. Raced through the same harness every caller reaches the create, and
only the database's one-active-task constraint refuses the losers, which is what makes the
green a measurement rather than an absence of evidence.
"""

import threading
import time
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest
from django.db import IntegrityError, transaction

from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_enqueue import DuplicatePhaseTaskError, enqueue_phase_task_once
from teatree.core.models.ticket import Ticket
from tests.db_alias import run_racing_threads

_PHASE = "reviewing"
_REASON = "Review now."
_CALLERS = 8

_CREATED = "created"
_REFUSED = "refused"
_REFUSED_BY_THE_DATABASE = "refused by the database"

Enqueue = Callable[[Ticket], Task]


def _enqueue_with_the_shipped_guard(ticket: Ticket) -> Task:
    return enqueue_phase_task_once(ticket=ticket, phase=_PHASE, reason=_REASON)


def _enqueue_without_the_guard(ticket: Ticket, *, probes_aligned: threading.Barrier | None = None) -> Task:
    """The mint's in-flight probe and create with the shared ``atomic()`` removed.

    Built from the same probe and create so it stays the shipped body minus the
    guard. The optional barrier is test-only scheduling: every caller first observes
    the same empty precondition, then they continue together. The ticket row lock
    goes with the ``atomic()`` because Django refuses ``select_for_update()`` outside a transaction.
    """
    existing = Task.objects.pending_in_phase(_PHASE).filter(ticket=ticket).first()
    if existing is not None:
        msg = f"TODO-{existing.pk} is already queued for {_PHASE} — nothing to enqueue."
        raise DuplicatePhaseTaskError(msg)
    if probes_aligned is not None:
        probes_aligned.wait(timeout=30)
    session = ticket.resolve_phase_session(agent_id="dashboard")
    return Task.objects.create(ticket=ticket, session=session, phase=_PHASE, execution_reason=_REASON)


def _race_enqueues(ticket_pk: int, enqueue: Enqueue) -> list[str]:
    """K real threads call *enqueue* on the same ticket, released together by a barrier.

    Each thread reads its own ``Ticket`` first so its ``default`` connection is already
    open when the barrier drops — otherwise connection setup, not the guard, decides who
    gets there first.
    """
    barrier = threading.Barrier(_CALLERS)

    def caller(_idx: int) -> str:
        ticket = Ticket.objects.get(pk=ticket_pk)
        barrier.wait(timeout=30)
        try:
            enqueue(ticket)
        except DuplicatePhaseTaskError:
            return _REFUSED
        except IntegrityError:
            return _REFUSED_BY_THE_DATABASE
        return _CREATED

    return run_racing_threads(caller, _CALLERS, timeout=60.0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.timeout(300)
class TestEnqueuePhaseTaskOnceUnderConcurrentCallers:
    """K real threads race the dashboard's enqueue seam."""

    def _race(self, enqueue: Enqueue) -> tuple[list[str], int]:
        ticket = Ticket.objects.create(overlay="test")
        outcomes = _race_enqueues(ticket.pk, enqueue)
        return outcomes, Task.objects.filter(ticket=ticket, phase=_PHASE).count()

    def test_concurrent_callers_queue_one_task_and_the_losers_are_refused(self) -> None:
        """The shipped guard: one caller creates, every other is refused, one row lands."""
        outcomes, rows = self._race(_enqueue_with_the_shipped_guard)

        assert outcomes.count(_CREATED) == 1, f"expected exactly one create, got {outcomes}"
        assert outcomes.count(_REFUSED) == _CALLERS - 1, f"expected {_CALLERS - 1} refusals, got {outcomes}"
        assert rows == 1, f"expected exactly one queued task in the database, found {rows}"

    def test_without_the_guard_every_loser_reaches_the_create_and_only_the_database_refuses_it(self) -> None:
        """Anti-vacuity: without ``atomic()`` the callers all probe empty and all attempt the create.

        Align the unguarded probes after they all observe the same empty precondition.
        This makes the mutation control deterministic instead of relying on the runner
        scheduler to keep every probe ahead of the first commit.
        """
        probes_aligned = threading.Barrier(_CALLERS)

        def unguarded_control(ticket: Ticket) -> Task:
            return _enqueue_without_the_guard(ticket, probes_aligned=probes_aligned)

        outcomes, rows = self._race(unguarded_control)

        assert outcomes.count(_REFUSED) == 0, f"a caller was refused before its create: {outcomes}"
        assert outcomes.count(_REFUSED_BY_THE_DATABASE) == _CALLERS - 1, (
            f"the harness cannot detect an unguarded create: {outcomes}"
        )
        assert rows == outcomes.count(_CREATED) == 1, f"{rows} rows for {outcomes.count(_CREATED)} creates"


_URL = "https://gitlab.com/example-group/example-repo/-/merge_requests/4711"
_READ_HEAD = "3f9c2a71d84e0b56c1a7e9d2f4b80c63a5e1d927"
_WRITER_HEAD = "9e47b0c2a1f35d86e0c4b7a92d1f6e38c5a0b471"
_HOLD_SECONDS = 1.5


def _order_against_a_locking_writer(ticket_pk: int, *, writer_mints_a_twin: bool) -> tuple[str, float]:
    """A scan holds the ticket's row lock with a newer head while a hand order reads the forge and then aims."""
    holding = threading.Event()
    order_reading = threading.Event()

    def scan() -> tuple[str, float]:
        with transaction.atomic():
            locked = Ticket.objects.select_for_update().get(pk=ticket_pk)
            locked.admit_review_at(_WRITER_HEAD)
            if writer_mints_a_twin:
                Task.objects.create(
                    ticket=locked,
                    session=Session.objects.create(ticket=locked, overlay="test"),
                    phase=_PHASE,
                    execution_reason="scan",
                )
            holding.set()
            assert order_reading.wait(30)
            time.sleep(_HOLD_SECONDS)
        return _CREATED, 0.0

    def order() -> tuple[str, float]:
        ticket = Ticket.objects.get(pk=ticket_pk)

        def read() -> LiveHeadRead:
            assert holding.wait(30)
            order_reading.set()
            return LiveHeadRead(sha=_READ_HEAD, unreadable=False)

        forge = MagicMock()
        forge.return_value.live_head_read.side_effect = read
        started = time.monotonic()
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", forge):
            try:
                enqueue_phase_task_once(ticket=ticket, phase=_PHASE, reason=_REASON)
            except DuplicatePhaseTaskError:
                return _REFUSED, time.monotonic() - started
        return _CREATED, time.monotonic() - started

    return run_racing_threads(lambda idx: scan() if idx == 0 else order(), 2, timeout=60.0)[1]


@pytest.mark.django_db(transaction=True)
@pytest.mark.timeout(120)
class TestAHandOrderedReviewWaitsForAScanHoldingTheTicket:
    def _reviewer(self) -> Ticket:
        return Ticket.objects.create(
            overlay="test", issue_url=_URL, role=Ticket.Role.REVIEWER, extra={"review_origin": "direct"}
        )

    def test_the_order_waits_for_the_lock_and_keeps_the_head_the_scan_recorded(self) -> None:
        ticket = self._reviewer()

        outcome, waited = _order_against_a_locking_writer(ticket.pk, writer_mints_a_twin=False)

        ticket.refresh_from_db()
        assert waited >= _HOLD_SECONDS * 0.8
        assert outcome == _CREATED
        assert (ticket.extra.get("reviewed_sha"), ticket.extra.get("review_admitted_sha")) == (_WRITER_HEAD,) * 2
        assert Task.objects.filter(ticket=ticket, phase=_PHASE).count() == 1

    def test_a_twin_the_scan_minted_under_the_lock_refuses_the_order_and_keeps_the_scan_head(self) -> None:
        ticket = self._reviewer()

        outcome, waited = _order_against_a_locking_writer(ticket.pk, writer_mints_a_twin=True)

        ticket.refresh_from_db()
        assert waited >= _HOLD_SECONDS * 0.8
        assert outcome == _REFUSED
        assert (ticket.extra.get("reviewed_sha"), ticket.extra.get("review_admitted_sha")) == (_WRITER_HEAD,) * 2
        assert Task.objects.filter(ticket=ticket, phase=_PHASE).count() == 1
