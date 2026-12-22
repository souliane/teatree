"""Every dashboard page's query plan, pinned exactly and proven flat.

A pin at ONE population size is satisfied by a plan that scales — the count simply
happens to be right for that fixture. So each page is measured twice, at two
populated sizes, and both the exact count and its invariance are asserted. The board
and the health bands matter most: both are polled, so an N+1 there is multiplied by
the poll rate rather than paid once.

``assertNumQueries`` is the whole point of the file — a page that grows a query is a
failure here, and raising a peg to make this green is the thing not to do.
"""

# test-path: cross-cutting — one contract over every dash page, seeded across the core models they read

from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from teatree.core.models import Loop, Mode, Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.session import Session
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.transition import TicketTransition
from teatree.dash.selectors import BOARD_PAGE_SIZE, build_kanban_columns
from tests.factories import PullRequestFactory, TaskAttemptFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

State = Ticket.State

_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}

#: url name -> the exact number of queries the page issues, at any population size.
#:
#: The pages that read the loop fleet each carry the starvation axis: ONE bounded
#: ``status__in`` read of the live ``loop_timer`` rows, plus the effective-verdict bulk
#: read where the page did not already resolve it. Both are O(1) in the population — the
#: two-population assertion below is what proves that, and it is the invariant this file
#: exists to hold. A count that differs BETWEEN the two populations is the failure; a
#: flat count that rose because the page reads a new datum is a re-pin, not an N+1.
#:
#: An earlier change folded the effective verdict onto the resolver the tick itself gates on, and
#: routed the loop-list/statusline read model through it too. That nets OUT on every page
#: that already resolved the operating mode — health, the bands and the loop table each
#: shed the duplicate preset read they used to pay. ``live`` resolved no mode at all, so
#: it now pays the L0 default lookup its membership read needs. Still flat, still one
#: bounded read per datum.
#: An earlier change collapsed the mode to a pure loop table. The loops header offers the LIVE set of mode
#: names instead of three hard-coded posture tokens, which is one bounded ``Mode`` name read,
#: O(1) in the population.
#: The tri-state manual layer nets the presence-upgrade read AWAY — nothing reads
#: ``presence_upgrade_mode`` any more — and replaces it with the manual-override map plus the
#: override-reason read the deciding-layer column renders: +1 on the two health pages, +2 on
#: the loop pages, each ONE bounded read of the whole fleet rather than one per row. ``presets``
#: pays one FEWER: totality removed the base-tier lookup a preset with no opinion used to need.
#: Every one of these is flat across both populations — which is the only thing that makes a
#: re-pin honest here, and it was measured before the numbers were touched.
#: The transfer page reads no work at all — its scope statement is code — so its two
#: queries are the nav's instance label alone, and flat by construction.
#: An earlier change put "Review now" / "Ship now" on every card. Their enabled state is ONE bounded
#: read of the whole board's unstarted tasks, not one per card — which is precisely what
#: the two-population assertion below proves, on the page where an N+1 would be
#: multiplied by the 4s poll.
#: The health bands now name which routing scopes are PINNED to each account, which is ONE
#: bounded read of the whole pointer table built before the per-account comprehension — not
#: one per account. +1 on the two health pages, flat across both populations.
#: The health chip also dates its verdict, so ``read_health`` pays ONE ``MAX(last_seen)`` over
#: the whole registry — a second, independent +1 on the same two pages, O(1) in the population
#: and flat at both. The two land together: 21 -> 23, not 22.
#: The lifecycle board's PR chips read the voided-merge refs once per render: +1, O(1), flat at both.
#: The lifecycle board counts every column in one grouped read before fetching pages: +1, O(1), flat at both.
#: Eight merge-attribution reads plus one batched first-session read for inferred hand tasks; flat at both sizes.
MERGE_READ_QUERIES = 9
#: The cycle-time page also reads the stored scorecard lines of its merged tickets, in one query.
SCORECARD_READ_QUERIES = 1
#: The board's speed summary reads three of the merge queries: its merged pull requests are summarised, not itemised.
BOARD_MERGE_READ_QUERIES = 3
#: With no open pull request the PR board reads no owner question and no held head.
NO_OPEN_PULL_REQUEST_SAVED_QUERIES = 2
#: A lifecycle column with more cards than one page fetches its slice in its own query: +1 per paged column.
PAGED_COLUMN_QUERIES = 1
#: Board cards reuse their pull requests and read the replay cursors once.
FORGE_REPLAY_READ_QUERIES = 1
#: The cycle-time page reads merged and open pull-request flow plus phase gaps: +3, O(1), flat at both.
#: A signed-in request reads its session and user once each, independent of page population.
#: The lifecycle board no longer repeats the Board's speed summary: its one merge read goes, 15 -> 14.
#: The cycle-time panels the admins removed (per transition, trend, per ticket) read 8 queries: 14 -> 6.
#: Live lost its loops table and its copy of the incident table (R-7): 20 -> 6, flat at both.
#: The Loops component gained each tick's refusal reason and the starved flag: 18 -> 23, flat at both.
#: The control database rows read the server and size, the data volume and the last vacuum: +3 on the two health pages.
#: The health page lists forge event sources in one grouped read, +1; connector findings are read only when an
#: overlay declares a check.
#: The health page lists the recent deploys in one bounded read (their cut runs in one aggregate when any drained): +1.
# Three reads of each page are the operator registry's, for the signed-in person.
#: The capacity band filters readings by current instance membership at both populations.
#: Live reads the worker's published session list once per render: 9 -> 10, flat at both.
#: Board reads what a push met on a held head, once for the tickets shown: 14 -> 15, flat at both.
#: The top bar reads who is signed in, to count the cards that wait for them: +1 on each full page, O(1), flat at both.
PAGE_QUERY_PINS: dict[str, int] = {
    "dash:board": 16,
    "dash:board_lifecycle": 18,
    "dash:board_columns": 17,
    "dash:cycle_time": 10,
    "dash:health": 29,
    "dash:health_bands": 26,
    "dash:live": 10,
    "dash:live_body": 9,
    "dash:loops": 24,
    "dash:loops_table": 23,
    "dash:presets": 19,
    "dash:sessions": 7,
    "dash:settings": 10,
    "dash:interchange": 6,
    "dash:settings_readouts": 9,
}
# An earlier change added the enqueue-button row: ONE bounded read of the ticket's unstarted tasks,
# O(1) in the population. A re-pin because the drawer reads a new datum, not an N+1 —
# the two-population assertion below is what tells those apart.
# code_direct's legality now reads the recorded plan decision: one more bounded EXISTS, O(1).
# The PR chips read the voided-merge refs once per render: one more bounded read, O(1).
# The enqueue buttons' coding legality reads the plan decision again: one more bounded EXISTS, O(1).
# The operator registry reads the signed-in person on every request: three bounded reads, O(1).
TICKET_DRAWER_QUERIES = 20
TRANSCRIPT_QUERIES = 6


def _seed_task_without_dispatch(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, overlay="t3-teatree")
    return Task.objects.bulk_create([Task(ticket=ticket, session=session, phase="coding")])[0]


def _populate(scale: int) -> Ticket:
    """A dashboard's worth of rows across every model the pages read."""
    ticket = Ticket.objects.create(state=State.WORK_STARTED)
    for index in range(scale):
        each = TicketFactory(state=State.WORK_STARTED)
        task = _seed_task_without_dispatch(each)
        TaskAttempt.objects.create(
            task=task,
            model="claude-opus-4-8",
            agent_session_id=f"sess-{each.pk}",
        )
        PullRequest.objects.create(ticket=each, url=f"https://example.test/{each.pk}", repo="r", iid=str(each.pk))
        TicketTransition.objects.create(
            ticket=each, from_state=State.SCOPED, to_state=State.WORK_STARTED, triggered_by="start"
        )
        unique = f"{index}-{scale}-{uuid4().hex[:8]}"
        Loop.objects.create(name=f"loop-{unique}", delay_seconds=60, script="run.py")
        Mode.objects.create(name=f"preset-{unique}", entries={})
    return ticket


def _paged_columns() -> int:
    board = build_kanban_columns()
    return sum(1 for group in board.groups for column in group.columns if column.count > BOARD_PAGE_SIZE)


# 172.0s recorded under the shard lane's 12-way contention: 96% of the `-o timeout=180` it enforces.
@pytest.mark.timeout(240)
class DashboardPageQueryPlansTestCase(TestCase):
    """Each page's plan, asserted at a small and a large population."""

    def setUp(self) -> None:
        # The health page memoizes its spend chip for 30s, so a warm cache would make
        # the second measurement cheaper than the first and hide a plan that scales.
        # Every measurement here is the COLD plan — the one an operator pays.
        cache.clear()
        self.addCleanup(cache.clear)

    def test_every_page_holds_its_pinned_query_count_at_two_populations(self) -> None:
        for scale in (3, 15):
            _populate(scale)
            board_reads = _paged_columns() * PAGED_COLUMN_QUERIES + FORGE_REPLAY_READ_QUERIES
            for name, expected in PAGE_QUERY_PINS.items():
                reads = board_reads if name in {"dash:board_lifecycle", "dash:board_columns"} else 0
                cache.clear()
                with self.subTest(page=name, scale=scale), self.assertNumQueries(expected + reads):
                    assert self.client.get(reverse(name), **_LOOPBACK).status_code == 200

    def test_pr_board_stays_flat_for_cards_owned_by_recorded_pull_requests(self) -> None:
        measured: list[tuple[int, int]] = []
        for scale in (2, 8):
            for _ in range(scale):
                ticket = TicketFactory(state=State.TESTED)
                pr = PullRequestFactory(ticket=ticket)
                task = TaskFactory(ticket=ticket, status=Task.Status.CLAIMED, claimed_by="agent")
                TaskAttemptFactory(task=task, result={"summary": "ran"})
                ReviewRequestPost.objects.create(
                    mr_url=pr.url, overlay="t3-teatree", slack_channel_id="C1", slack_thread_ts=f"{pr.pk}.0"
                )
                DeferredQuestion.objects.create(question="Merge it?", evidence={"pr_url": pr.url})
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                body = self.client.get(reverse("dash:board"), **_LOOPBACK).content.decode()
            measured.append((body.count("data-pr-card="), len(queries)))
        assert [cards for cards, _ in measured] == [2, 10]
        assert measured[0][1] == measured[1][1], measured

    def test_live_stays_flat_with_more_running_claims(self) -> None:
        measured: list[tuple[int, int]] = []
        for scale in (2, 8):
            for _ in range(scale):
                now = timezone.now()
                task = TaskFactory(
                    status=Task.Status.CLAIMED, claimed_at=now, lease_expires_at=now + timedelta(hours=1)
                )
                TaskAttemptFactory(task=task, ended_at=now, skills_loaded=["t3:code"])
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                body = self.client.get(reverse("dash:live_body"), **_LOOPBACK).content.decode()
            measured.append((body.count('id="running-'), len(queries)))
        assert [rows for rows, _ in measured] == [2, 10]
        assert measured[0][1] == measured[1][1], measured

    def test_merge_wait_reads_stay_flat_with_more_merged_tickets(self) -> None:
        for scale in (3, 15):
            _populate(scale)
            merged_ids = list(
                Ticket.objects.filter(state=State.WORK_STARTED, tasks__isnull=False).values_list("pk", flat=True)
            )
            Ticket.objects.filter(pk__in=merged_ids).update(state=State.MERGED)
            PullRequest.objects.filter(ticket_id__in=merged_ids).update(state=PullRequest.State.MERGED)
            TicketTransition.objects.bulk_create(
                TicketTransition(ticket_id=ticket_id, from_state=State.PR_OPENED, to_state=State.MERGED)
                for ticket_id in merged_ids
            )
            for name in ("dash:board", "dash:cycle_time"):
                with self.subTest(page=name, scale=scale):
                    cache.clear()
                    merge_reads = (
                        MERGE_READ_QUERIES + SCORECARD_READ_QUERIES
                        if name == "dash:cycle_time"
                        else BOARD_MERGE_READ_QUERIES - NO_OPEN_PULL_REQUEST_SAVED_QUERIES
                    )
                    with self.assertNumQueries(PAGE_QUERY_PINS[name] + merge_reads):
                        assert self.client.get(reverse(name), **_LOOPBACK).status_code == 200

    def test_the_ticket_drawer_holds_its_plan_however_much_history_the_ticket_has(self) -> None:
        ticket = _populate(3)
        task = _seed_task_without_dispatch(ticket)
        for scale in (4, 40):
            TaskAttempt.objects.bulk_create(TaskAttempt(task=task) for _ in range(scale))
            TicketTransition.objects.bulk_create(
                TicketTransition(
                    ticket=ticket, from_state=State.SCOPED, to_state=State.WORK_STARTED, triggered_by="start"
                )
                for _ in range(scale)
            )
            url = reverse("dash:ticket_drawer", args=[ticket.pk])
            with self.assertNumQueries(TICKET_DRAWER_QUERIES, msg=f"drawer at scale {scale}"):
                assert self.client.get(url, **_LOOPBACK).status_code == 200

    def test_the_transcript_page_reads_the_filesystem_not_the_database(self) -> None:
        _populate(3)
        url = reverse("dash:transcript", args=["sess-missing"])
        with self.assertNumQueries(TRANSCRIPT_QUERIES):
            assert self.client.get(url, **_LOOPBACK).status_code == 200
