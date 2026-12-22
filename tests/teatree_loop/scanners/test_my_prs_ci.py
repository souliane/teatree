"""Bounded per-MR reads for cross-project listings that carry no pipeline evidence."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE
from teatree.loop.scanners.my_prs_ci import BoundedCiEnricher, reset_ci_memo
from teatree.loop.scanners.scan_deadline import scanner_deadline

_URL = "https://gitlab.example.com/group/repo/-/merge_requests/7"
_SHA = "a" * 40


@pytest.fixture(autouse=True)
def _clean_memo() -> None:
    reset_ci_memo()


class _RecordingQuery:
    """Stands in for the merge gate's live-forge query, counting the reads it serves."""

    def __init__(self, verdict: str = "green") -> None:
        self.verdict = verdict
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        return self.verdict


class TestVerdictTranslation:
    def test_a_pipeline_from_the_new_head_cannot_be_memoised_against_the_listed_head(self) -> None:
        backend = MagicMock()
        moved = "b" * 40
        backend.fetch_live_head_sha.return_value = moved
        backend.fetch_required_checks_rollup.return_value = [{"sha": moved, "status": "success"}]
        with patch.object(CodeHostQuery, "for_ref", lambda ref: CodeHostQuery(ref, backend)):
            enricher = BoundedCiEnricher()
            assert enricher.status_for(url=_URL, head_sha=_SHA) == ""
            assert enricher.status_for(url=_URL, head_sha=moved) == "success"

    @pytest.mark.parametrize(
        ("verdict", "expected"),
        [("green", "success"), ("pending", "pending"), ("failed", "failed")],
    )
    def test_each_forge_verdict_maps_to_the_scanner_vocabulary(self, verdict: str, expected: str) -> None:
        enricher = BoundedCiEnricher(resolve=_RecordingQuery(verdict))

        assert enricher.status_for(url=_URL, head_sha=_SHA) == expected

    def test_an_unrecognised_verdict_is_not_guessed(self) -> None:
        """An unknown answer stays empty — never coerced into a green or a red."""
        enricher = BoundedCiEnricher(resolve=_RecordingQuery("something-new"))

        assert enricher.status_for(url=_URL, head_sha=_SHA) == ""

    def test_an_unreadable_forge_is_not_a_red_merge_request(self) -> None:
        """An unreadable pipeline must not route the MR to the debug agent.

        The merge gate refuses on ``unreadable`` exactly as it refuses on ``failed``
        — but a forge nobody could read is not a broken MR, and dispatching a
        debugger at one spends an agent on a pipeline that was never seen. The
        empty status is the same "nobody looked yet" an unread MR already gets.
        """
        enricher = BoundedCiEnricher(resolve=_RecordingQuery(CHECKS_UNREADABLE))

        assert enricher.status_for(url=_URL, head_sha=_SHA) == ""

    def test_a_genuinely_failing_pipeline_is_still_dispatched(self) -> None:
        # The over-correction guard beside it: a real red still reaches the lane.
        assert BoundedCiEnricher(resolve=_RecordingQuery("failed")).status_for(url=_URL, head_sha=_SHA) == "failed"

    def test_a_read_failure_leaves_the_status_unknown(self) -> None:
        def _boom(_url: str) -> str:
            unreachable = "forge down"
            raise RuntimeError(unreachable)

        enricher = BoundedCiEnricher(resolve=_boom)

        assert enricher.status_for(url=_URL, head_sha=_SHA) == ""


class TestBoundedness:
    def test_the_per_tick_cap_stops_further_reads(self) -> None:
        query = _RecordingQuery()
        enricher = BoundedCiEnricher(resolve=query, max_per_tick=2)

        resolved = [enricher.status_for(url=f"{_URL}{n}", head_sha=f"{n:040d}") for n in range(5)]

        assert len(query.calls) == 2
        assert resolved == ["success", "success", "", "", ""]

    def test_a_fresh_tick_gets_a_fresh_budget(self) -> None:
        """The budget lives on the instance, which the loop rebuilds each tick."""
        query = _RecordingQuery()
        BoundedCiEnricher(resolve=query, max_per_tick=1).status_for(url=_URL, head_sha=_SHA)
        BoundedCiEnricher(resolve=query, max_per_tick=1).status_for(url=f"{_URL}0", head_sha="b" * 40)

        assert len(query.calls) == 2


def _unreadable_attempts(open_count: int, *, reporters: int = 1, **enricher: int) -> int:
    """Forge calls made when every PR is asked about three times and no read ever lands in the memo."""
    query = _RecordingQuery(CHECKS_UNREADABLE)
    subject = BoundedCiEnricher(resolve=query, **enricher)
    heads = [(f"{_URL}{n}", _SHA) for n in range(open_count)]
    for _ in range(reporters):
        subject.observe_open_prs(heads)
    for _ in range(3):
        for url, sha in heads:
            subject.status_for(url=url, head_sha=sha)
    return len(query.calls)


class TestTheBudgetFollowsTheOpenCount:
    @pytest.mark.parametrize(
        ("open_count", "expected_attempts"),
        [(3, 3), (8, 8), (12, 12), (13, 12)],
    )
    def test_attempts_equal_the_open_count_up_to_the_ceiling(self, open_count: int, expected_attempts: int) -> None:
        assert _unreadable_attempts(open_count) == expected_attempts

    def test_a_small_open_count_keeps_the_floor_budget(self) -> None:
        enricher = BoundedCiEnricher(resolve=_RecordingQuery())
        enricher.observe_open_prs([(_URL, _SHA), (f"{_URL}0", _SHA)])

        assert enricher.read_budget == 6

    def test_a_pair_with_no_url_or_no_head_sha_cannot_be_read_so_it_adds_nothing(self) -> None:
        enricher = BoundedCiEnricher(resolve=_RecordingQuery())
        enricher.observe_open_prs([*((f"{_URL}{n}", "") for n in range(9)), ("", _SHA)])

        assert enricher.read_budget == 6

    def test_two_scanners_reporting_the_same_prs_count_them_once(self) -> None:
        assert _unreadable_attempts(7, reporters=2) == 7

    def test_an_explicit_override_cannot_lift_the_ceiling(self) -> None:
        assert _unreadable_attempts(40, max_per_tick=50) == 12


class TestAnUnreadableHeadYieldsToTheHeadsBehindIt:
    def test_the_head_a_stuck_backlog_starved_is_read_next_and_the_skipped_stuck_head_follows(self) -> None:
        stuck = [f"{_URL}{n}" for n in range(12)]
        last = f"{_URL}12"
        calls: list[str] = []

        def resolve(url: str) -> str:
            calls.append(url)
            return CHECKS_UNREADABLE if url in stuck else "green"

        for _tick in range(3):
            tick = BoundedCiEnricher(resolve=resolve)
            tick.observe_open_prs([(url, _SHA) for url in [*stuck, last]])
            for url in [*stuck, last]:
                tick.status_for(url=url, head_sha=_SHA)

        assert calls == [*stuck, *stuck[:11], last, *stuck]

    def test_a_head_that_missed_the_budget_gets_priority_next_tick(self) -> None:
        memoised = [(f"{_URL}{n}", _SHA) for n in range(12)]
        unreadable = (f"{_URL}12", _SHA)
        first = BoundedCiEnricher(resolve=_RecordingQuery())
        first.observe_open_prs(memoised)
        for url, sha in memoised:
            first.status_for(url=url, head_sha=sha)
        query = _RecordingQuery(CHECKS_UNREADABLE)
        tick = BoundedCiEnricher(resolve=query)
        tick.observe_open_prs([*memoised, unreadable])

        for url, sha in [*memoised, unreadable]:
            tick.status_for(url=url, head_sha=sha)

        assert query.calls == [*(url for url, _ in memoised[:11]), unreadable[0]]


class TestScannersSharingOneEnricherReadAHeadOnce:
    def test_an_unreadable_head_the_second_scanner_asks_about_costs_no_second_read(self) -> None:
        query = _RecordingQuery(CHECKS_UNREADABLE)
        enricher = BoundedCiEnricher(resolve=query)
        heads = [(f"{_URL}{n}", _SHA) for n in range(4)]
        enricher.observe_open_prs(heads)

        for url, sha in heads:
            for _scanner in ("my_prs", "mr_triage"):
                assert enricher.status_for(url=url, head_sha=sha) == ""

        assert query.calls == [url for url, _ in heads]

    def test_a_head_two_scanners_want_at_once_is_read_once(self) -> None:
        entered, release = threading.Event(), threading.Event()
        reads: list[str] = []

        def slow_read(url: str) -> str:
            reads.append(url)
            entered.set()
            release.wait(timeout=5)
            return "green"

        enricher = BoundedCiEnricher(resolve=slow_read)
        statuses: list[str] = []
        scanners = [
            threading.Thread(target=lambda: statuses.append(enricher.status_for(url=_URL, head_sha=_SHA)))
            for _ in range(2)
        ]
        scanners[0].start()
        assert entered.wait(timeout=5)
        scanners[1].start()
        time.sleep(0.1)
        release.set()
        for scanner in scanners:
            scanner.join(timeout=5)

        assert statuses == ["success", "success"]
        assert reads == [_URL]

    def test_a_scanner_still_waiting_at_the_scan_deadline_gets_the_empty_status(self) -> None:
        entered, release = threading.Event(), threading.Event()

        def slow_read(url: str) -> str:
            _ = url
            entered.set()
            release.wait(timeout=5)
            return "green"

        enricher = BoundedCiEnricher(resolve=slow_read)
        holder = threading.Thread(target=lambda: enricher.status_for(url=_URL, head_sha=_SHA))
        holder.start()
        assert entered.wait(timeout=5)
        waited: list[str] = []

        def impatient_scanner() -> None:
            with scanner_deadline(time.monotonic() + 0.05):
                waited.append(enricher.status_for(url=f"{_URL}0", head_sha="b" * 40))

        waiter = threading.Thread(target=impatient_scanner)
        waiter.start()
        waiter.join(timeout=2)
        finished_while_the_read_was_still_held = not waiter.is_alive()
        release.set()
        holder.join(timeout=5)

        assert finished_while_the_read_was_still_held
        assert waited == [""]


class TestVerdictsAreSharedWithinATick:
    def test_a_replacement_pipeline_at_the_same_head_is_seen_on_the_next_tick(self) -> None:
        backend = MagicMock()
        backend.fetch_required_checks_rollup.return_value = [{"id": 41, "sha": _SHA, "status": "success"}]
        with patch.object(CodeHostQuery, "for_ref", lambda ref: CodeHostQuery(ref, backend)):
            assert BoundedCiEnricher().status_for(url=_URL, head_sha=_SHA) == "success"
            backend.fetch_required_checks_rollup.return_value = [{"id": 42, "sha": _SHA, "status": "failed"}]
            assert BoundedCiEnricher().status_for(url=_URL, head_sha=_SHA) == "failed"

    def test_a_second_look_at_the_same_head_costs_no_forge_call(self) -> None:
        query = _RecordingQuery()
        enricher = BoundedCiEnricher(resolve=query)
        first = enricher.status_for(url=_URL, head_sha=_SHA)
        second = enricher.status_for(url=_URL, head_sha=_SHA)

        assert (first, second) == ("success", "success")
        assert len(query.calls) == 1

    def test_a_memo_hit_does_not_spend_the_tick_budget(self) -> None:
        query = _RecordingQuery()
        enricher = BoundedCiEnricher(resolve=query, max_per_tick=2)
        enricher.status_for(url=_URL, head_sha=_SHA)

        enricher.status_for(url=_URL, head_sha=_SHA)
        fresh = enricher.status_for(url=f"{_URL}0", head_sha="b" * 40)

        assert fresh == "success"

    def test_a_new_push_is_read_again(self) -> None:
        query = _RecordingQuery()
        enricher = BoundedCiEnricher(resolve=query)
        enricher.status_for(url=_URL, head_sha=_SHA)
        enricher.status_for(url=_URL, head_sha="b" * 40)

        assert len(query.calls) == 2

    def test_an_unresolved_read_is_not_memoised(self) -> None:
        """A new tick retries a previously unreadable verdict."""
        failing = _RecordingQuery("")
        BoundedCiEnricher(resolve=failing).status_for(url=_URL, head_sha=_SHA)

        working = _RecordingQuery("failed")
        retried = BoundedCiEnricher(resolve=working).status_for(url=_URL, head_sha=_SHA)

        assert retried == "failed"


class TestRefusesToActWithoutAnAnchor:
    @pytest.mark.parametrize(("url", "sha"), [("", _SHA), (_URL, "")])
    def test_a_missing_url_or_head_sha_is_never_read(self, url: str, sha: str) -> None:
        query = _RecordingQuery()

        assert BoundedCiEnricher(resolve=query).status_for(url=url, head_sha=sha) == ""
        assert query.calls == []
