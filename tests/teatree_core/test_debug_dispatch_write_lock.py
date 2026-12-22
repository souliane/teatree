"""A red-MR fix dispatch reads the forge and compares PR heads without holding the control-DB write lock.

Only the forge transport is replaced: the superseded-head check and the open-PR overlap check run for real.
"""

from collections.abc import Callable
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import RedMrFixAttempt, Session, Task, Ticket
from teatree.loop.dispatch_tables import DispatchAction
from teatree.loop.persistence import _handle_debug

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
_HEAD = "a" * 40


class _Forge:
    """The forge answers for the open MRs it is given, at the scanned head; every read records its transaction depth."""

    def __init__(self, depth_outside: int, *, open_ids: tuple[int, ...], during_list: Callable[[], None]) -> None:
        self.depth_outside = depth_outside
        self.open_ids = open_ids
        self.during_list = during_list
        self.depths: list[int] = []

    def _record(self) -> None:
        self.depths.append(len(connection.atomic_blocks) - self.depth_outside)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        self._record()
        return _HEAD if slug and pr_id in self.open_ids else ""

    def list_prs(self, *, repo: str, state: str) -> list[dict[str, object]]:
        self._record()
        self.during_list()
        return [{"iid": pr_id, "sha": _HEAD, "project": repo, "state": state} for pr_id in self.open_ids]


@pytest.mark.real_open_heads
class TestTheDebugDispatchHoldsNoTransactionAcrossForgeReads(TestCase):
    def _dispatch(
        self, *, open_ids: tuple[int, ...] = (47,), meanwhile: Callable[[], None] = lambda: None
    ) -> tuple[Task | None, list[int]]:
        Ticket.objects.get_or_create(issue_url=_MR, defaults={"overlay": "t3-teatree", "role": Ticket.Role.AUTHOR})
        forge = _Forge(len(connection.atomic_blocks), open_ids=open_ids, during_list=meanwhile)
        payload = {"pr_url": _MR, "fix_kind": RedMrFixAttempt.Kind.CI_RED, "head_sha": _HEAD, "overlay": "t3-teatree"}
        with (
            patch.object(CodeHostQuery, "for_ref", side_effect=lambda ref: CodeHostQuery(ref=ref, backend=forge)),
            patch("teatree.core.merge.head_overlap.matching_clone", return_value=None),
        ):
            task = _handle_debug(DispatchAction(kind="agent", zone="t3:debug", detail="ci red", payload=payload))
        return task, forge.depths

    def test_the_live_head_read_and_the_open_list_run_outside_any_transaction(self) -> None:
        task, depths = self._dispatch()

        assert depths == [0, 0]
        assert task is not None
        assert RedMrFixAttempt.objects.filter(pr_url=_MR).count() == 1

    def test_an_open_list_that_misses_the_mr_holds_the_fix_unclaimed_and_keeps_the_ticket(self) -> None:
        task, _depths = self._dispatch(open_ids=(152,))

        assert task is None
        assert not RedMrFixAttempt.objects.filter(pr_url=_MR).exists()
        assert Ticket.objects.filter(issue_url=_MR).exists()

    def test_debugging_work_queued_between_the_two_transactions_stops_the_second_claim(self) -> None:
        def another_tick_queues_the_fix() -> None:
            ticket = Ticket.objects.get(issue_url=_MR)
            session = Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="other-tick")
            Task.objects.create(ticket=ticket, session=session, phase="debugging")

        task, _depths = self._dispatch(meanwhile=another_tick_queues_the_fix)

        assert task is None
        assert not RedMrFixAttempt.objects.filter(pr_url=_MR).exists()
        assert Task.objects.filter(ticket__issue_url=_MR, phase="debugging").count() == 1
