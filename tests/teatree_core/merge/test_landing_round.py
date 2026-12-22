"""A landing round merges the oldest ready requests in order into one carrier and says why the others stay out."""

import tempfile
from pathlib import Path

from django.test import TestCase

from teatree.core.merge.head_overlap import OpenHead, read_open_heads
from teatree.core.merge.landing_round import ROUND_SIZE, assemble_round, plan_round
from teatree.core.merge.landing_round_receipts import RoundReceipts
from teatree.core.models import ReviewVerdict
from tests.factories import PullRequestFactory
from tests.teatree_core.merge.overlap_helpers import (
    RecordingForge,
    commit_on_branch,
    git,
    make_three_heads,
    with_bare_origin,
)

SLUG = "souliane/teatree"


def _url(pr_id: int) -> str:
    return f"https://github.com/{SLUG}/pull/{pr_id}"


def _numbered(passed_over: tuple[tuple[OpenHead, str], ...]) -> list[tuple[int, str]]:
    return [(head.pr_id, why) for head, why in passed_over]


class TestALandingRound(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clone, shas = make_three_heads(self.tmp)
        with_bare_origin(self.clone)
        self.shas = {11: shas["a"], 12: shas["c"], 13: shas["b"]}

    def _listed(self, pr_id: int, sha: str, *, reviewed: bool = True, **raw: object) -> dict[str, object]:
        PullRequestFactory(url=_url(pr_id), repo=SLUG, iid=str(pr_id))
        if reviewed:
            ReviewVerdict.objects.create(
                slug=SLUG,
                pr_id=pr_id,
                reviewed_sha=sha,
                verdict=ReviewVerdict.Verdict.MERGE_SAFE,
                reviewer_identity="cold-reviewer",
                findings=[],
                blast_class="logic",
                gh_verify_result="green",
            )
        return {"number": pr_id, "head": {"sha": sha}, "base": {"ref": "main"}, "body": "", **raw}

    def test_the_oldest_ready_requests_merge_in_order_and_one_that_conflicts_stays_out_with_its_reason(self) -> None:
        unreviewed = commit_on_branch(self.clone, "pr-d", "fourth.txt", "four\n")
        draft = commit_on_branch(self.clone, "pr-e", "fifth.txt", "five\n")
        listed = [
            self._listed(13, self.shas[13]),
            self._listed(11, self.shas[11]),
            self._listed(12, self.shas[12]),
            self._listed(14, unreviewed, reviewed=False),
            self._listed(15, draft, draft=True),
        ]
        heads = read_open_heads(SLUG, host=RecordingForge(listed))

        plan = plan_round(SLUG, heads, target="main")
        assembly = assemble_round(
            str(self.clone), target="main", members=plan.members, branch="landing-1", checkout=self.tmp / "round"
        )

        assert [head.pr_id for head in plan.members] == [11, 12, 13]
        assert _numbered(plan.passed_over) == [(14, "no merge-safe review stands at its head"), (15, "it is a draft")]
        assert [head.pr_id for head in assembly.merged] == [11, 12]
        assert [head.pr_id for head in assembly.conflicted] == [13]
        assert git(assembly.checkout, "rev-parse", "HEAD") == assembly.head
        for pr_id in (11, 12):
            git(assembly.checkout, "merge-base", "--is-ancestor", self.shas[pr_id], "HEAD")
        assert git(assembly.checkout, "status", "--porcelain") == ""
        assert RoundReceipts.declared("main", plan, assembly, _url).text().splitlines() == [
            f"Carries: {_url(11)} {_url(12)}",
            "",
            f"1. {_url(11)} at {self.shas[11]}, carried",
            f"2. {_url(12)} at {self.shas[12]}, carried",
            f"3. {_url(13)} at {self.shas[13]}, left out: it conflicts with the requests merged before it",
            f"4. {_url(14)} at {unreviewed}, left out: no merge-safe review stands at its head",
            f"5. {_url(15)} at {draft}, left out: it is a draft",
        ]

    def test_a_round_takes_at_most_its_size_oldest_first_and_honours_what_was_left_out_by_hand(self) -> None:
        listed = [
            self._listed(pr_id, commit_on_branch(self.clone, f"pr-{pr_id}", f"f{pr_id}.txt", f"{pr_id}\n"))
            for pr_id in range(20, 20 + ROUND_SIZE + 2)
        ]
        heads = read_open_heads(SLUG, host=RecordingForge(listed))

        plan = plan_round(SLUG, heads, target="main", leave_out={21})

        assert [head.pr_id for head in plan.members] == [20, *range(22, 22 + ROUND_SIZE - 1)]
        assert _numbered(plan.passed_over) == [
            (21, "it was left out by hand"),
            (20 + ROUND_SIZE + 1, f"the round already holds the {ROUND_SIZE} oldest ready requests"),
        ]
