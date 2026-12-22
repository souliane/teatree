"""K concurrent claimers over M pending tasks hand out each task exactly once.

``Task.objects.claim_next_pending`` is a compare-and-swap on ``status``: a claimer that loses the swap gets ``None``
and asks again. With several ticks claiming at once, K real threads draining M pending rows must between them claim
**exactly M** rows, every one **distinct**, each stamped with its own winner's session. The capacity governor bounds
how many tasks may run, not who wins a row, so it is stepped aside here.
"""

import threading
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from teatree.core.managers_task_claim import SeatGate
from teatree.core.models import Session, Task, Ticket
from tests.db_alias import run_racing_threads

M_ROWS = 5
K_CLAIMERS = 8


@pytest.fixture
def capacity_governor_out_of_the_way() -> Iterator[None]:
    with (
        patch.object(SeatGate, "factory", lambda: lambda _task: ""),
        patch("teatree.core.managers.task_admission_refusal", lambda _task: None),
    ):
        yield


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("capacity_governor_out_of_the_way")
class TestClaimNextPendingKClaimersMRows:
    def test_k_concurrent_claimers_claim_each_of_m_rows_exactly_once_for_their_own_session(self) -> None:
        for _ in range(M_ROWS):
            ticket = Ticket.objects.create()
            Task.objects.create(
                ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="a"), phase="reviewing"
            )
        everyone_ready = threading.Barrier(K_CLAIMERS, timeout=10)

        def claim_until_nothing_is_left(worker: int) -> list[int]:
            everyone_ready.wait()
            claimed: list[int] = []
            while task := Task.objects.claim_next_pending(
                claimed_by=f"tick-{worker}", claimed_by_session=f"session-{worker}"
            ):
                claimed.append(task.pk)
            return claimed

        claimed_by_worker = run_racing_threads(claim_until_nothing_is_left, K_CLAIMERS)

        handed_out = [pk for claimed in claimed_by_worker for pk in claimed]
        assert len(handed_out) == M_ROWS, f"{M_ROWS} rows, {len(handed_out)} claims: {claimed_by_worker}"
        assert len(set(handed_out)) == M_ROWS, f"a row was claimed twice: {claimed_by_worker}"
        rows = list(Task.objects.filter(status=Task.Status.CLAIMED).order_by("pk"))
        assert [row.pk for row in rows] == sorted(handed_out)
        for worker, claimed in enumerate(claimed_by_worker):
            for row in (row for row in rows if row.pk in claimed):
                assert (row.claimed_by, row.claimed_by_session) == (f"tick-{worker}", f"session-{worker}")
