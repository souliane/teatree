from dataclasses import dataclass
from unittest.mock import Mock, patch

from django.test import TestCase

from teatree.core.models.scan_cursor import ScanCursor
from teatree.loop.scanners.pr_sweep import MergeAttempt, PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_types import BoundMergeResult
from teatree.loop.scanners.scan_deadline import SCAN_DEADLINE_MARGIN_SECONDS, scanner_deadline
from tests.factories import PullRequestFactory


def _pr(number: int, *, slug: str = "acme/widgets") -> PrSummary:
    return PrSummary(
        slug=slug,
        number=number,
        head_sha="a" * 40,
        is_draft=False,
        has_changes_requested=False,
        url=f"https://gitlab.com/{slug}/-/merge_requests/{number}",
        title=f"MR {number}",
        created_at=f"2026-10-01T10:{number:02d}:00Z",
    )


@dataclass
class _SlowForge:
    """A forge port whose every read costs *step* seconds of a fake clock."""

    prs: dict[str, list[PrSummary]]
    step: float
    now: float = 0.0

    def clock(self) -> float:
        return self.now

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        self.now += 1.0
        return list(self.prs.get(slug, []))

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:
        raise AssertionError(slug, pr_id, expected_head_oid)

    def update_pr_branch(self, *, slug: str, pr_id: int, expected_head_oid: str) -> bool:
        raise AssertionError(slug, pr_id, expected_head_oid)

    def evaluate(self, _scanner: PrSweepScanner, pr: PrSummary) -> MergeAttempt:
        self.now += self.step
        return MergeAttempt(slug=pr.slug, pr_id=pr.number, decision="skip", reason="ci_pending", url=pr.url)


class _Sweep:
    def __init__(self, forge: _SlowForge, *, repos: tuple[str, ...] = ("acme/widgets",)) -> None:
        self.forge = forge
        self.inventory_writer = Mock()
        self.scanner = PrSweepScanner(
            repos=repos,
            api=forge,
            keystone=Mock(),
            notifier=Mock(),
            overlay="acme",
            inventory_writer=self.inventory_writer,
            inventory_invalidator=Mock(),
            monotonic=forge.clock,
        )

    def run_pass(self, budget: float) -> list[int]:
        self.forge.now = 0.0
        with (
            scanner_deadline(budget),
            patch.object(PrSweepScanner, "_evaluate", autospec=True, side_effect=self.forge.evaluate),
        ):
            return [int(signal.payload["pr_id"]) for signal in self.scanner.scan()]


class SweepResumesWhereTheDeadlineStoppedItTestCase(TestCase):
    def test_the_next_pass_starts_after_the_last_pr_the_previous_pass_read(self) -> None:
        sweep = _Sweep(_SlowForge({"acme/widgets": [_pr(n) for n in range(1, 31)]}, step=1.0))
        budget = SCAN_DEADLINE_MARGIN_SECONDS + 8

        first = sweep.run_pass(budget)
        second = sweep.run_pass(budget)

        assert first == list(range(1, len(first) + 1))
        assert 0 < len(first) < 30
        assert second[0] == first[-1] + 1
        assert ScanCursor.objects.get(scope="pr_sweep:acme").last_read == f"acme/widgets!{second[-1]}"

    def test_successive_passes_cover_every_open_pr(self) -> None:
        sweep = _Sweep(_SlowForge({"acme/widgets": [_pr(n) for n in range(1, 31)]}, step=1.0))
        seen: set[int] = set()
        for _ in range(6):
            seen.update(sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 8))
        assert seen == set(range(1, 31))

    def test_started_prs_lead_every_pass_and_the_rest_rotates(self) -> None:
        prs = [_pr(n) for n in range(1, 31)]
        PullRequestFactory(url=prs[29].url, iid=str(prs[29].number))
        sweep = _Sweep(_SlowForge({"acme/widgets": prs}, step=1.0))

        first = sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 8)
        second = sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 8)

        assert first[0] == second[0] == 30
        assert second[1] == first[-1] + 1

    def test_a_pass_that_reads_everything_starts_over_next_time(self) -> None:
        sweep = _Sweep(_SlowForge({"acme/widgets": [_pr(n) for n in range(1, 4)]}, step=1.0))
        assert sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 2) == [1]
        assert sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 50) == [2, 3, 1]
        assert not ScanCursor.objects.filter(scope="pr_sweep:acme").exists()
        assert sweep.run_pass(SCAN_DEADLINE_MARGIN_SECONDS + 50) == [1, 2, 3]


class SweepReturnsInsideItsBudgetTestCase(TestCase):
    def test_a_step_longer_than_the_margin_is_not_started_when_it_cannot_finish(self) -> None:
        step = SCAN_DEADLINE_MARGIN_SECONDS + 1
        forge = _SlowForge({"acme/widgets": [_pr(n) for n in range(1, 6)]}, step=step)
        budget = 1.0 + step + SCAN_DEADLINE_MARGIN_SECONDS + 0.5

        read = _Sweep(forge).run_pass(budget)

        assert read == [1]
        assert forge.now <= budget

    def test_repos_left_when_the_deadline_is_near_are_not_listed(self) -> None:
        repos = tuple(f"acme/repo-{n}" for n in range(20))
        forge = _SlowForge({}, step=1.0)
        sweep = _Sweep(forge, repos=repos)
        budget = SCAN_DEADLINE_MARGIN_SECONDS + 3

        sweep.run_pass(budget)

        assert forge.now <= budget
        sweep.inventory_writer.assert_not_called()
