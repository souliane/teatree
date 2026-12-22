"""Intake spends its budget on the frontier, and resumes there when it runs out.

The scanner walks candidates oldest-filed first under a 60s scan deadline it owns alone. The
walk cost the PRODUCT of the candidate set and the PR corpus, so the budget was exhausted
before the newest issues were reached — and every abandoned pass restarted from the oldest,
so the same tail was dropped forever. Newly-filed issues were therefore never admitted.

The clock is injected and advances one second per candidate examined, so "the budget ran
out" is a fixed candidate index rather than a wall-clock race.
"""

import contextlib
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import IntakeScanCursor, Ticket, UnclaimedIntakeCandidate, WaitingCandidate
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.types import RawAPIDict
from tests.teatree_loop._fleet_claim_stub import FleetClaimStub

OWNER = "souliane"
OVERLAY = "acme"
LABEL = "auto-implement"
REPO = "https://github.com/souliane/teatree"


def _url(number: int) -> str:
    return f"{REPO}/issues/{number}"


def _issue(number: int, *, created_at: str) -> RawAPIDict:
    return {
        "web_url": _url(number),
        "title": f"issue {number}",
        "labels": [],
        "state": "open",
        "user": {"login": OWNER},
        "body": "",
        "created_at": created_at,
    }


def _pr(number: int) -> RawAPIDict:
    return {"html_url": f"{REPO}/pull/{number}", "head": {"ref": f"{number}-branch"}, "body": "", "title": ""}


@dataclass
class _Host:
    authored: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    open_prs: list[RawAPIDict] = field(default_factory=list)
    merged_prs: list[RawAPIDict] = field(default_factory=list)
    enrich_requested: list[bool] = field(default_factory=list)
    related: dict[str, list[RawAPIDict]] = field(default_factory=dict)

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        return self.related.get(issue_url, [])

    def current_user(self) -> str:
        return OWNER

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        _ = repo_slugs
        held = [issue for issues in self.authored.values() for issue in issues]
        return [{**issue, "assignees": [{"username": assignee}]} for issue in held]

    def list_my_prs(self, *, author: str, enrich: bool = True) -> list[RawAPIDict]:
        _ = author
        self.enrich_requested.append(enrich)
        return self.open_prs

    def list_my_merged_prs(self, *, author: str) -> list[RawAPIDict]:
        _ = author
        return self.merged_prs


def _one_second_per_candidate() -> Callable[[], float]:
    """A monotonic clock advancing 1s per read — one candidate's examination per second."""
    ticks = itertools.count(0.0, 1.0)
    return lambda: next(ticks)


class _IntakeTestCase(TestCase):
    def setUp(self) -> None:
        patcher = patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        FleetClaimStub().install(self)
        # The governor reads live box load, so on a busy host it denies admission and the
        # scan claims nothing — which is not what any test below is about.
        governor = patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None)
        governor.start()
        self.addCleanup(governor.stop)

    def _scanner(self, host: _Host, **overrides: object) -> IssueIntakeScanner:
        kwargs: dict[str, object] = {
            "host": host,
            "overlay_name": OVERLAY,
            "identities": (OWNER,),
            "factory_identities": (OWNER,),
        }
        kwargs.update(overrides)
        return IssueIntakeScanner(**kwargs)


class FrontierIsReachedTests(_IntakeTestCase):
    """The acceptance criterion: a decided prefix longer than one budget, and the fresh one still lands.

    The clock is injected here too. Racing the REAL clock made the assertion a function of how
    loaded the runner was — 200 candidates fitted inside 45 wall-clock seconds locally and did not
    on a 12-way CI shard, where the walk was abandoned at 180 and the frontier, the only place a
    claimable issue lives, went unreached. The scale is small for the same reason: what the walk
    costs per candidate is the runner's business, and the invariant does not depend on it.
    """

    DECIDED = 39
    BUDGET = 10.0
    #: 10s at one second per candidate examines 9 of the 40, so the tail is the fifth pass; the
    #: bound carries a spare one. That the tail is reached AT ALL is the fix — every pre-cursor
    #: pass restarted at the oldest, so nothing past one budget's worth was ever examined, however
    #: many ticks ran.
    PASS_BOUND = 6

    def _pass(self, host: _Host) -> list[str]:
        scanner = self._scanner(host, pass_budget_seconds=self.BUDGET, monotonic=_one_second_per_candidate())
        return [str(signal.payload["url"]) for signal in scanner.scan()]

    def test_the_fresh_candidate_is_admitted_behind_a_decided_prefix(self) -> None:
        decided = [_issue(n, created_at=f"2026-01-01T00:{n:02d}:00Z") for n in range(1, self.DECIDED + 1)]
        fresh = _issue(500, created_at="2026-08-14T21:45:00Z")
        for issue in decided:
            Ticket.objects.create(issue_url=str(issue["web_url"]), overlay=OVERLAY, state=Ticket.State.WORK_STARTED)
        host = _Host(authored={OWNER: [*decided, fresh]})

        admitted: list[str] = []
        for _ in range(self.PASS_BOUND):
            admitted += self._pass(host)
            if admitted:
                break

        assert admitted == [_url(500)]

    def test_the_pass_records_itself_complete(self) -> None:
        host = _Host(authored={OWNER: [_issue(1, created_at="2026-01-01T00:00:00Z")]})

        self._scanner(host).scan()

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 0


class ReadbackCostTests(_IntakeTestCase):
    """``ignore_work_exists`` must not cost a scan of the whole PR corpus per candidate."""

    def test_the_open_pr_fetch_does_not_ask_for_the_per_pr_ci_enrichment(self) -> None:
        host = _Host(authored={OWNER: [_issue(1, created_at="2026-01-01T00:00:00Z")]})

        self._scanner(host).scan()

        assert host.enrich_requested == [False]

    def test_a_merged_pr_closing_the_issue_still_holds_it(self) -> None:
        host = _Host(
            authored={OWNER: [_issue(7, created_at="2026-01-01T00:00:00Z")]},
            merged_prs=[{**_pr(7), "body": "Closes #7"}],
            related={_url(7): [{"url": f"{REPO}/pull/7", "state": "merged", "closes": True}]},
        )

        assert self._scanner(host).scan() == []


class PartialPassTests(_IntakeTestCase):
    """A pass that runs out of budget resumes at the frontier rather than restarting."""

    CANDIDATES = 10
    BUDGET = 4.0

    def _issues(self) -> list[RawAPIDict]:
        return [_issue(n, created_at=f"2026-01-0{n}T00:00:00Z") for n in range(1, self.CANDIDATES + 1)]

    def _partial_scanner(self, host: _Host) -> IssueIntakeScanner:
        return self._scanner(
            host,
            can_claim=False,
            pass_budget_seconds=self.BUDGET,
            monotonic=_one_second_per_candidate(),
        )

    def test_the_first_pass_stops_at_the_budget(self) -> None:
        host = _Host(authored={OWNER: self._issues()})

        self._partial_scanner(host).scan()

        waiting = set(UnclaimedIntakeCandidate.objects.filter(overlay=OVERLAY).values_list("issue_url", flat=True))
        assert waiting == {_url(n) for n in range(1, 4)}

    def test_the_next_pass_resumes_after_the_cursor(self) -> None:
        host = _Host(authored={OWNER: self._issues()})
        self._partial_scanner(host).scan()

        self._partial_scanner(host).scan()

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.last_issue_url == _url(6)

    def test_a_partial_pass_keeps_the_waiting_rows_it_did_not_examine(self) -> None:
        UnclaimedIntakeCandidate.objects.sync(
            OVERLAY,
            [WaitingCandidate(issue_url=_url(9), title="issue 9")],
        )
        host = _Host(authored={OWNER: self._issues()})

        self._partial_scanner(host).scan()

        assert UnclaimedIntakeCandidate.objects.filter(overlay=OVERLAY, issue_url=_url(9)).exists()

    def test_a_complete_pass_still_evicts_a_stale_waiting_row(self) -> None:
        UnclaimedIntakeCandidate.objects.sync(
            OVERLAY,
            [WaitingCandidate(issue_url=_url(999), title="gone")],
        )
        host = _Host(authored={OWNER: self._issues()})

        self._scanner(host, can_claim=False).scan()

        assert not UnclaimedIntakeCandidate.objects.filter(overlay=OVERLAY, issue_url=_url(999)).exists()

    def test_the_walk_wraps_to_the_oldest_once_past_the_frontier(self) -> None:
        host = _Host(authored={OWNER: self._issues()})
        for _ in range(3):
            self._partial_scanner(host).scan()

        self._partial_scanner(host).scan()

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.last_issue_url == _url(10)
        assert cursor.consecutive_incomplete_passes == 0

        self._partial_scanner(host).scan()
        assert IntakeScanCursor.objects.get(overlay=OVERLAY).last_issue_url == _url(3)

    def test_repeated_partial_passes_are_counted(self) -> None:
        host = _Host(authored={OWNER: self._issues()})

        self._partial_scanner(host).scan()
        self._partial_scanner(host).scan()

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 2

    def test_a_complete_pass_clears_the_incomplete_streak(self) -> None:
        host = _Host(authored={OWNER: self._issues()})
        self._partial_scanner(host).scan()

        self._scanner(host, can_claim=False).scan()

        cursor = IntakeScanCursor.objects.get(overlay=OVERLAY)
        assert cursor.consecutive_incomplete_passes == 0


class AgeOrderFairnessTests(_IntakeTestCase):
    """Resuming must not rotate the queue for a pass that FINISHED.

    The oldest admissible issue takes the first slot that frees. A resume point carried
    into a completed pass starts the next walk at a newer issue, so the slot goes to it
    and the longest-waiting issue keeps losing — the exact starvation an earlier change closed.
    """

    OLD = _url(4188)

    def _queue(self) -> list[RawAPIDict]:
        return [
            _issue(4188, created_at="2026-08-01T09:00:00Z"),
            _issue(4230, created_at="2026-08-02T09:00:00Z"),
            _issue(4330, created_at="2026-08-03T09:00:00Z"),
        ]

    def test_a_completed_pass_leaves_no_resume_point(self) -> None:
        host = _Host(authored={OWNER: self._queue()})
        self._scanner(host, can_claim=False).scan()

        assert IntakeScanCursor.objects.resume_after(OVERLAY) == ""

    def test_the_oldest_issue_takes_the_slot_after_a_completed_pass(self) -> None:
        host = _Host(authored={OWNER: self._queue()})
        self._scanner(host, can_claim=False).scan()

        signals = self._scanner(host, max_concurrent=1).scan()

        assert [signal.payload["url"] for signal in signals] == [self.OLD]

    def test_an_incomplete_pass_does_leave_a_resume_point(self) -> None:
        host = _Host(authored={OWNER: self._queue()})

        # 3s examines two candidates (the deadline is read once before the walk), so the
        # resume point is genuinely past the head of the queue.
        self._scanner(
            host,
            can_claim=False,
            pass_budget_seconds=3.0,
            monotonic=_one_second_per_candidate(),
        ).scan()

        assert IntakeScanCursor.objects.resume_after(OVERLAY) == _url(4230)


class _ScanCutError(BaseException):
    """What an abandoned scan looks like from the inside: no handler of the walk gets to run."""


class ScanCutByTheDeadlineTests(_IntakeTestCase):
    """A scan the tick cuts short still leaves where it stopped, and the next tick resumes there."""

    COUNT = 25
    CUT_AT = 23

    def _host(self) -> tuple[_Host, list[str]]:
        issues = [_issue(n, created_at=f"2026-01-01T00:{n:02d}:00Z") for n in range(1, self.COUNT + 1)]
        return _Host(authored={OWNER: issues}), [str(issue["web_url"]) for issue in issues]

    def _walk(self, scanner: IssueIntakeScanner, *, cut_at: str = "") -> list[str]:
        decided: list[str] = []
        original = IssueIntakeScanner._admits

        def admits(this: IssueIntakeScanner, issue: RawAPIDict, url: str, **kwargs: object) -> object:
            if url == cut_at:
                raise _ScanCutError
            decided.append(url)
            return original(this, issue, url, **kwargs)

        with patch.object(IssueIntakeScanner, "_admits", admits), contextlib.suppress(_ScanCutError):
            scanner.scan()
        return decided

    def test_a_cut_scan_leaves_its_progress_and_the_next_scan_resumes_after_it(self) -> None:
        host, urls = self._host()

        first = self._walk(self._scanner(host, can_claim=False), cut_at=urls[self.CUT_AT - 1])
        covered = IntakeScanCursor.objects.examined_urls(OVERLAY)

        assert 0 < len(covered) < self.CUT_AT
        assert covered == set(urls[: len(covered)])
        assert covered <= set(first)
        assert IntakeScanCursor.objects.get(overlay=OVERLAY).consecutive_incomplete_passes == 1
        assert set(UnclaimedIntakeCandidate.objects.values_list("issue_url", flat=True)) >= covered
        second = self._walk(self._scanner(host, can_claim=False))
        assert second == urls[len(covered) :]
        assert IntakeScanCursor.objects.get(overlay=OVERLAY).consecutive_incomplete_passes == 0

    def test_a_scan_near_the_scan_deadline_stops_after_one_candidate_and_records_it(self) -> None:
        host, urls = self._host()
        clock = itertools.count(0.0, 1.0)
        scanner = self._scanner(host, can_claim=False, monotonic=lambda: next(clock))

        with scanner_deadline(0.5):
            first = self._walk(scanner)

        assert first == urls[:1]
        assert IntakeScanCursor.objects.examined_urls(OVERLAY) == {urls[0]}
        assert IntakeScanCursor.objects.get(overlay=OVERLAY).consecutive_incomplete_passes == 1
        with scanner_deadline(0.5):
            assert self._walk(scanner) == urls[1:2]


class DeferredRetriesUnderAHoldTests(_IntakeTestCase):
    """A hold that refuses one deferred retry refuses them all, so the walk asks it once and reaches the frontier."""

    COUNT = 20

    def test_the_hold_is_asked_once_per_pass_and_the_unexamined_issue_is_still_reached(self) -> None:
        issues = [_issue(n, created_at=f"2026-01-01T00:{n:02d}:00Z") for n in range(1, self.COUNT + 1)]
        urls = [str(issue["web_url"]) for issue in issues]
        IntakeScanCursor.objects.begin_pass(OVERLAY)
        IntakeScanCursor.objects.checkpoint(OVERLAY, examined_issue_urls=tuple(urls[:-1]), last_issue_created_at=None)
        UnclaimedIntakeCandidate.objects.sync(OVERLAY, [WaitingCandidate(url) for url in urls[:-1]], complete=False)
        asked: list[str] = []

        def hold(_scanner: IssueIntakeScanner) -> bool:
            asked.append("asked")
            return True

        with patch.object(IssueIntakeScanner, "_budget_exhausted", hold):
            signals = self._scanner(_Host(authored={OWNER: issues})).scan()

        assert signals == []
        assert len(asked) == 1
        assert urls[-1] in set(UnclaimedIntakeCandidate.objects.values_list("issue_url", flat=True))


class TrackedUnderEitherUrlFormTests(_IntakeTestCase):
    """A ticket owns its issue whichever of the two GitLab spellings it was keyed in, so no second one is made."""

    def test_an_issue_the_forge_spells_one_way_is_tracked_by_a_ticket_keyed_the_other_way(self) -> None:
        for keyed, spelled in (("issues", "work_items"), ("work_items", "issues")):
            with self.subTest(keyed=keyed):
                Ticket.objects.all().delete()
                base = "https://gitlab.com/acme/app/-/{}/5"
                issue = _issue(5, created_at="2026-01-01T00:00:00Z") | {"web_url": base.format(spelled)}
                Ticket.objects.create(issue_url=base.format(keyed), overlay=OVERLAY, state=Ticket.State.WORK_STARTED)

                signals = self._scanner(_Host(authored={OWNER: [issue]})).scan()

                assert signals == []
                assert Ticket.objects.count() == 1
