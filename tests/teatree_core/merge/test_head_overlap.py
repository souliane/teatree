"""Pairwise overlap of one repo's open PR heads over real git objects, and the carrier round that frees its members."""

import os
import string
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.head_overlap import (
    OpenHead,
    OpenHeadsUnreadableError,
    OverlapVerdict,
    overlap_refusal,
    overlaps_remembered,
    pair_overlaps,
    parse_carries,
    read_open_heads,
    record_carry_freeze,
)
from teatree.core.models import Finding, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.carrier_freeze import carry, frozen_by_carrier
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.worktree.branch_currency import predict_merge_conflicts
from teatree.utils.pr_ref import PrRef
from tests._git_repo import make_git_repo
from tests.factories import planned_ticket
from tests.teatree_core.merge.overlap_helpers import (
    NUMBERS,
    RecordingForge,
    commit,
    commit_on_branch,
    forge_for,
    git,
    make_three_heads,
)

_SLUG = "acme/widget"
_CARRIER_URL = "https://github.com/acme/widget/pull/30"
_MEMBER_URLS = ["https://github.com/acme/widget/pull/31", "https://github.com/acme/widget/pull/32"]


@pytest.fixture
def three_heads(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    return make_three_heads(tmp_path)


class TestPairOverlaps:
    def test_only_the_two_heads_editing_the_same_lines_are_ordered(self, three_heads) -> None:
        repo, shas = three_heads
        heads = tuple(OpenHead(pr_id=NUMBERS[key], sha=sha) for key, sha in shas.items())

        found = pair_overlaps(heads, repo_dir=str(repo))

        assert [(p.older.pr_id, p.newer.pr_id, p.verdict) for p in found] == [(11, 12, OverlapVerdict.ORDER)]
        assert found[0].conflict_paths == ("shared.txt",)
        assert found[0].shared_paths == ("shared.txt",)

    def test_involving_one_pr_compares_only_the_pairs_that_name_it(self, three_heads) -> None:
        repo, shas = three_heads
        heads = tuple(OpenHead(pr_id=NUMBERS[key], sha=sha) for key, sha in shas.items())
        missing = OpenHead(pr_id=14, sha="0123456789abcdef" * 2 + string.octdigits)

        assert pair_overlaps(heads, repo_dir=str(repo), involving=13) == ()
        assert [(p.older.pr_id, p.newer.pr_id) for p in pair_overlaps(heads, repo_dir=str(repo), involving=12)] == [
            (11, 12)
        ]
        assert {p.verdict for p in pair_overlaps((*heads, missing), repo_dir=str(repo), involving=11)} == {
            OverlapVerdict.ORDER,
            OverlapVerdict.UNREADABLE,
        }

    def test_a_single_head_has_no_pairs(self, three_heads) -> None:
        repo, shas = three_heads
        assert pair_overlaps((OpenHead(pr_id=11, sha=shas["a"]),), repo_dir=str(repo)) == ()

    def test_two_heads_on_the_same_file_without_conflict_are_only_shared(self, three_heads) -> None:
        repo, _ = three_heads
        git(repo, "checkout", "-q", "main")
        sha_d = commit_on_branch(repo, "pr-d", "shared.txt", "one\ntwo\nthree\nfour\n")
        sha_e = commit_on_branch(repo, "pr-e", "shared.txt", "zero\none\ntwo\nthree\n")

        found = pair_overlaps((OpenHead(pr_id=21, sha=sha_d), OpenHead(pr_id=22, sha=sha_e)), repo_dir=str(repo))

        assert [(p.verdict, p.conflict_paths, p.shared_paths) for p in found] == [
            (OverlapVerdict.SHARED, (), ("shared.txt",))
        ]

    def test_a_head_the_clone_does_not_hold_is_unreadable_not_clear(self, three_heads) -> None:
        repo, shas = three_heads
        missing = OpenHead(pr_id=14, sha="0123456789abcdef" * 2 + string.octdigits)
        heads = (*(OpenHead(pr_id=NUMBERS[key], sha=sha) for key, sha in shas.items()), missing)

        verdicts = {(p.older.pr_id, p.newer.pr_id): p.verdict for p in pair_overlaps(heads, repo_dir=str(repo))}

        assert [verdicts[older, 14] for older in (11, 12, 13)] == [OverlapVerdict.UNREADABLE] * 3
        assert verdicts[11, 12] is OverlapVerdict.ORDER

    def test_a_missing_head_of_one_ticket_still_folds(self, three_heads) -> None:
        repo, shas = three_heads
        heads = (
            OpenHead(pr_id=11, sha=shas["a"], ticket_id=7),
            OpenHead(pr_id=14, sha="0123456789abcdef" * 2 + string.octdigits, ticket_id=7),
        )

        assert [p.verdict for p in pair_overlaps(heads, repo_dir=str(repo))] == [OverlapVerdict.FOLD]

    def test_heads_of_one_ticket_fold(self, three_heads) -> None:
        repo, shas = three_heads
        heads = (OpenHead(pr_id=11, sha=shas["a"], ticket_id=7), OpenHead(pr_id=12, sha=shas["b"], ticket_id=7))

        assert [p.verdict for p in pair_overlaps(heads, repo_dir=str(repo))] == [OverlapVerdict.FOLD]

    def test_a_carrier_and_its_member_fold_even_when_they_conflict(self, three_heads) -> None:
        repo, shas = three_heads
        heads = (
            OpenHead(pr_id=11, sha=shas["a"], ticket_id=1, carries=frozenset({12})),
            OpenHead(pr_id=12, sha=shas["b"], ticket_id=2),
        )

        assert [p.verdict for p in pair_overlaps(heads, repo_dir=str(repo))] == [OverlapVerdict.FOLD]

    def test_a_member_conflicting_with_an_outsider_is_frozen(self, three_heads) -> None:
        repo, shas = three_heads
        heads = (
            OpenHead(pr_id=11, sha=shas["a"], ticket_id=1),
            OpenHead(pr_id=12, sha=shas["b"], ticket_id=2),
            OpenHead(pr_id=13, sha=shas["c"], ticket_id=3, carries=frozenset({12})),
        )

        verdicts = {(p.older.pr_id, p.newer.pr_id): p.verdict for p in pair_overlaps(heads, repo_dir=str(repo))}

        assert verdicts[11, 12] is OverlapVerdict.FREEZE
        assert verdicts[12, 13] is OverlapVerdict.FOLD


class TestReadOpenHeads(TestCase):
    def test_one_list_call_reads_every_head_with_its_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=f"https://github.com/{_SLUG}/pull/11", repo=_SLUG, iid="11"
        )
        forge = RecordingForge(
            [
                {"number": 11, "head": {"sha": "a" * 40}, "body": ""},
                {
                    "number": 12,
                    "head": {"sha": "b" * 40},
                    "body": f"Carries: https://github.com/{_SLUG}/pull/11 https://github.com/other/repo/pull/99",
                },
            ]
        )

        heads = read_open_heads(_SLUG, host=forge)

        assert forge.list_calls == [(_SLUG, "open")]
        assert [(h.pr_id, h.sha, h.ticket_id, h.carries) for h in heads] == [
            (11, "a" * 40, ticket.pk, frozenset()),
            (12, "b" * 40, None, frozenset({11})),
        ]

    def test_an_unreadable_list_raises_instead_of_reading_as_no_overlap(self) -> None:
        with pytest.raises(OpenHeadsUnreadableError, match="forge down"):
            read_open_heads(_SLUG, host=RecordingForge([], unreadable=True))

    def test_a_head_the_forge_cannot_name_raises(self) -> None:
        with pytest.raises(OpenHeadsUnreadableError, match="#12"):
            read_open_heads(_SLUG, host=RecordingForge([{"number": 12, "body": ""}]))


@pytest.mark.real_open_heads
class TestOverlapRefusal(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo, self.shas = make_three_heads(Path(self._tmp.name))

    @staticmethod
    def _ref(pr_id: int) -> PrRef:
        return PrRef(slug=_SLUG, pr_id=pr_id)

    def test_the_newer_pr_is_refused_naming_the_older(self) -> None:
        repo, shas = self.repo, self.shas

        refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=forge_for(shas), repo_dir=str(repo))

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "shared.txt" in refusal

    def test_a_draft_older_pr_does_not_hold_the_newer_one_back(self) -> None:
        repo, shas = self.repo, self.shas
        host = forge_for(shas)
        host.prs[0]["draft"] = True

        assert overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(repo)) is None

    def test_an_older_pr_nobody_touched_for_over_thirty_days_does_not_hold_the_newer_one_back(self) -> None:
        yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        for updated, holds in (
            ("2024-09-18T08:00:00.000Z", False),
            (yesterday, True),
            ("not a time", True),
            (None, True),
        ):
            with self.subTest(updated_at=updated):
                host = forge_for(self.shas)
                host.prs[0]["updated_at"] = updated
                comparing = patch(
                    "teatree.core.merge.head_overlap.predict_merge_conflicts", wraps=predict_merge_conflicts
                )

                with comparing as compared:
                    refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(self.repo))

                assert (refusal is not None) is holds
                assert (self.shas["a"] in {call.args[2] for call in compared.call_args_list}) is holds

    def test_an_older_pr_on_a_review_hold_does_not_hold_the_newer_one_back(self) -> None:
        repo, shas = self.repo, self.shas
        ReviewVerdict.record(
            pr_id=11,
            slug=_SLUG,
            reviewed_sha=shas["a"],
            verdict="hold",
            reviewer_identity="cold-reviewer",
            gh_verify_result="failed",
            findings=[Finding(severity="blocker", summary="wrong behaviour")],
        )

        assert overlap_refusal(ref=self._ref(12), ticket=None, host=forge_for(shas), repo_dir=str(repo)) is None

    def test_a_stale_older_pr_that_conflicts_with_its_target_does_not_hold_back_an_unrelated_newer_one(self) -> None:
        repo = self.repo
        git(repo, "checkout", "-q", "main")
        stale = commit_on_branch(repo, "pr-stale", "doc.txt", "stale edit\n")
        git(repo, "checkout", "-q", "main")
        (repo / "doc.txt").write_text("main moved on\n", encoding="utf-8")
        git(repo, "add", "doc.txt")
        commit(repo, "main edits doc.txt after the stale branch was cut")
        fresh = commit_on_branch(repo, "pr-fresh", "notes.txt", "fix\n")
        assert predict_merge_conflicts(str(repo), fresh, stale) == ("doc.txt",)
        host = RecordingForge(
            [
                {"number": 31, "head": {"sha": stale}, "body": "", "has_conflicts": True},
                {"number": 32, "head": {"sha": fresh}, "body": "", "has_conflicts": False},
            ]
        )

        assert overlap_refusal(ref=self._ref(32), ticket=None, host=host, repo_dir=str(repo)) is None

    def test_a_stale_older_pr_sharing_a_path_is_skipped_as_unmergeable(self) -> None:
        repo, shas = self.repo, self.shas
        host = forge_for(shas)
        host.prs[0]["has_conflicts"] = True

        assert overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(repo)) is None

    def test_a_mergeable_older_pr_sharing_a_path_still_refuses_the_newer_one(self) -> None:
        repo, shas = self.repo, self.shas
        host = forge_for(shas)
        host.prs[0]["has_conflicts"] = False

        refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(repo))

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "shared.txt" in refusal

    def _drifted_pair(self) -> tuple[str, str]:
        """An older head on doc.txt, then main editing doc.txt, then a newer head cut from it editing notes.txt."""
        repo = self.repo
        git(repo, "checkout", "-q", "main")
        older = commit_on_branch(repo, "pr-older", "doc.txt", "older edit\n")
        git(repo, "checkout", "-q", "main")
        (repo / "doc.txt").write_text("main moved on\n", encoding="utf-8")
        git(repo, "add", "doc.txt")
        commit(repo, "main edits doc.txt after the older branch was cut")
        newer = commit_on_branch(repo, "pr-newer", "notes.txt", "fix\n")
        assert predict_merge_conflicts(str(repo), newer, older) == ("doc.txt",)
        return older, newer

    def test_a_tip_conflict_from_target_drift_alone_does_not_hold_back_a_newer_pr(self) -> None:
        older, newer = self._drifted_pair()
        host = RecordingForge(
            [
                {"number": 41, "head": {"sha": older}, "body": "", "has_conflicts": False, "target_branch": "main"},
                {"number": 42, "head": {"sha": newer}, "body": "", "has_conflicts": False, "target_branch": "main"},
            ]
        )

        assert overlap_refusal(ref=self._ref(42), ticket=None, host=host, repo_dir=str(self.repo)) is None

    def test_a_conflict_on_a_path_both_prs_change_still_refuses_when_both_name_their_target(self) -> None:
        host = forge_for(self.shas)
        for raw in host.prs:
            raw["target_branch"] = "main"

        refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(self.repo))

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "shared.txt" in refusal

    def test_prs_aimed_at_different_branches_are_not_compared_even_when_the_older_branch_is_gone(self) -> None:
        git(self.repo, "branch", "release")
        for older_target in ("release", "release_that_was_deleted"):
            with self.subTest(older_target=older_target):
                host = forge_for(self.shas)
                host.prs[0]["target_branch"] = older_target
                host.prs[1]["target_branch"] = "main"

                assert overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(self.repo)) is None
                assert pair_overlaps(read_open_heads(_SLUG, host=host), repo_dir=str(self.repo)) == ()

    def test_a_target_the_clone_cannot_resolve_keeps_the_tip_to_tip_refusal(self) -> None:
        older, newer = self._drifted_pair()
        host = RecordingForge(
            [
                {"number": 41, "head": {"sha": older}, "body": "", "target_branch": "gone"},
                {"number": 42, "head": {"sha": newer}, "body": "", "target_branch": "gone"},
            ]
        )

        refusal = overlap_refusal(ref=self._ref(42), ticket=None, host=host, repo_dir=str(self.repo))

        assert refusal is not None
        assert "doc.txt" in refusal

    def test_a_pr_the_open_list_does_not_name_is_refused_not_passed(self) -> None:
        host = RecordingForge([])

        refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=host, repo_dir=str(self.repo))

        assert refusal is not None
        assert f"does not name {_SLUG}#12" in refusal

    def test_the_older_pr_merges(self) -> None:
        repo, shas = self.repo, self.shas
        assert overlap_refusal(ref=self._ref(11), ticket=None, host=forge_for(shas), repo_dir=str(repo)) is None

    def test_a_pr_overlapping_nothing_merges(self) -> None:
        repo, shas = self.repo, self.shas
        assert overlap_refusal(ref=self._ref(13), ticket=None, host=forge_for(shas), repo_dir=str(repo)) is None

    def test_the_refusal_compares_only_the_pairs_naming_the_pr_in_git(self) -> None:
        repo, shas = self.repo, self.shas

        with patch("teatree.core.merge.head_overlap.predict_merge_conflicts", wraps=predict_merge_conflicts) as predict:
            overlap_refusal(ref=self._ref(12), ticket=None, host=forge_for(shas), repo_dir=str(repo))

        assert [call.args[1:] for call in predict.call_args_list] == [(shas["b"], shas["a"]), (shas["c"], shas["b"])]

    def test_an_unreadable_head_list_refuses(self) -> None:
        repo = self.repo
        host = RecordingForge([], unreadable=True)

        refusal = overlap_refusal(ref=self._ref(11), ticket=None, host=host, repo_dir=str(repo))

        assert refusal is not None
        assert "could not be read" in refusal

    def test_a_forge_no_backend_can_read_refuses_instead_of_raising(self) -> None:
        with patch.object(CodeHostQuery, "for_ref", side_effect=BackendResolutionError("no login can act")):
            refusal = overlap_refusal(ref=self._ref(11), ticket=None, repo_dir=str(self.repo))

        assert refusal is not None
        assert "could not be read (no login can act)" in refusal

    def test_a_pr_whose_head_the_clone_cannot_read_is_refused_naming_the_older_pr(self) -> None:
        repo, shas = self.repo, self.shas
        host = forge_for(shas)
        host.prs.append({"number": 14, "head": {"sha": "0123456789abcdef" * 2 + string.octdigits}, "body": ""})

        refusal = overlap_refusal(ref=self._ref(14), ticket=None, host=host, repo_dir=str(repo))

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "could not be compared" in refusal

    def test_the_older_pr_still_merges_when_a_newer_head_is_unreadable(self) -> None:
        repo, shas = self.repo, self.shas
        host = forge_for(shas)
        host.prs.append({"number": 14, "head": {"sha": "0123456789abcdef" * 2 + string.octdigits}, "body": ""})

        assert overlap_refusal(ref=self._ref(11), ticket=None, host=host, repo_dir=str(repo)) is None

    def test_other_open_prs_and_no_local_clone_refuses(self) -> None:
        with patch("teatree.core.merge.head_overlap.matching_clone", return_value=None):
            refusal = overlap_refusal(ref=self._ref(12), ticket=None, host=forge_for(self.shas))

        assert refusal is not None
        assert "no local clone" in refusal

    def test_another_projects_clone_under_the_declared_name_is_neither_compared_nor_cloned_over(self) -> None:
        clone_root = Path(self._tmp.name) / "workspace"
        stranger = make_git_repo(clone_root / "widget")
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://github.com/{_SLUG}/pull/12")
        declared = SimpleNamespace(
            repo_project_paths=lambda: {"widget": _SLUG},
            repo_clone_url=lambda name: str(self.repo) if name == "widget" else "",
        )

        with (
            patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(clone_root)}),
            patch("teatree.core.overlay_loader.get_overlay", return_value=declared),
        ):
            refusal = overlap_refusal(ref=self._ref(12), ticket=ticket, host=forge_for(self.shas))

        assert refusal is not None
        assert f"the destination holds another project's clone: {stranger}" in refusal
        assert git(stranger, "rev-list", "--all", "--count") == "1"

    def test_a_lone_open_pr_needs_no_clone_and_makes_none_where_one_is_declared(self) -> None:
        clone_root = Path(self._tmp.name) / "workspace"
        host = RecordingForge([{"number": 12, "head": {"sha": self.shas["b"]}, "body": ""}])
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://github.com/{_SLUG}/pull/12")
        declared = SimpleNamespace(
            repo_project_paths=lambda: {"widget": _SLUG},
            repo_clone_url=lambda name: str(self.repo) if name == "widget" else "",
        )

        with (
            patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(clone_root)}),
            patch("teatree.core.overlay_loader.get_overlay", return_value=declared),
            patch("teatree.core.merge.head_overlap.matching_clone", return_value=None),
        ):
            assert overlap_refusal(ref=self._ref(12), ticket=ticket, host=host) is None

        assert not clone_root.exists()

    def test_a_member_of_an_open_carrier_is_refused_naming_the_carrier(self) -> None:
        repo, shas = self.repo, self.shas
        carrier_ticket = Ticket.objects.create(overlay="t3-teatree")
        member_ticket = Ticket.objects.create(overlay="t3-teatree")
        carrier_url = f"https://github.com/{_SLUG}/pull/13"
        member_url = f"https://github.com/{_SLUG}/pull/11"
        for ticket, url, iid in ((carrier_ticket, carrier_url, "13"), (member_ticket, member_url, "11")):
            PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=url, repo=_SLUG, iid=iid)
        record_carry_freeze(carrier_ticket=carrier_ticket, carrier_url=carrier_url, member_urls=[member_url])
        member_ticket.refresh_from_db()

        refusal = overlap_refusal(ref=self._ref(11), ticket=member_ticket, host=forge_for(shas), repo_dir=str(repo))

        assert refusal is not None
        assert carrier_url in refusal


@pytest.mark.real_open_heads
class TestAHeadTheCloneLacksIsFetched(TestCase):
    """The clone the comparison reads may lack an open head; it fetches it by its forge head ref first."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.forge, self.shas = make_three_heads(Path(self._tmp.name))
        self.clone = Path(self._tmp.name) / "worker-clone"
        git(
            self.forge,
            "clone",
            "-q",
            "--no-local",
            "--single-branch",
            "--branch",
            "main",
            f"file://{self.forge}",
            str(self.clone),
        )

    def _publish(self, *keys: str) -> None:
        for key in keys:
            git(self.forge, "update-ref", f"refs/merge-requests/{NUMBERS[key]}/head", self.shas[key])

    def _refusal(self, pr_id: int) -> str | None:
        ref = PrRef(slug=_SLUG, pr_id=pr_id)
        return overlap_refusal(ref=ref, ticket=None, host=forge_for(self.shas), repo_dir=str(self.clone))

    def test_missing_heads_are_fetched_and_a_pr_overlapping_nothing_merges(self) -> None:
        self._publish("a", "b", "c")

        assert self._refusal(13) is None

    def test_a_head_that_cannot_be_fetched_still_refuses_as_unreadable(self) -> None:
        self._publish("b", "c")

        refusal = self._refusal(13)

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "could not be compared" in refusal

    def test_a_fetched_head_that_overlaps_still_refuses_the_newer_pr(self) -> None:
        self._publish("a", "b")

        refusal = self._refusal(12)

        assert refusal is not None
        assert f"{_SLUG}#11" in refusal
        assert "shared.txt" in refusal


class TestOverlapsRemembered(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo, self.shas = make_three_heads(Path(self._tmp.name))
        compared = patch("teatree.core.merge.head_overlap.predict_merge_conflicts", wraps=predict_merge_conflicts)
        self.comparisons = compared.start()
        self.addCleanup(compared.stop)

    def _refusal(self, host: RecordingForge, *, pr_id: int = 12) -> str | None:
        return overlap_refusal(ref=PrRef(slug=_SLUG, pr_id=pr_id), ticket=None, host=host, repo_dir=str(self.repo))

    def test_the_same_pr_against_the_same_open_heads_is_compared_once_per_scope(self) -> None:
        with overlaps_remembered():
            first = self._refusal(forge_for(self.shas))
            compared_once = self.comparisons.call_count
            second = self._refusal(forge_for(self.shas))

        assert first is not None
        assert second == first
        assert compared_once > 0
        assert self.comparisons.call_count == compared_once

    def test_every_call_outside_a_scope_compares_afresh(self) -> None:
        self._refusal(forge_for(self.shas))
        compared_once = self.comparisons.call_count

        self._refusal(forge_for(self.shas))

        assert self.comparisons.call_count == 2 * compared_once

    def test_nothing_is_remembered_from_one_scope_to_the_next(self) -> None:
        with overlaps_remembered():
            self._refusal(forge_for(self.shas))
        compared_once = self.comparisons.call_count

        with overlaps_remembered():
            self._refusal(forge_for(self.shas))

        assert self.comparisons.call_count == 2 * compared_once

    def test_a_scope_opened_inside_another_keeps_the_outer_scopes_comparisons(self) -> None:
        with overlaps_remembered():
            with overlaps_remembered():
                first = self._refusal(forge_for(self.shas))
            compared_once = self.comparisons.call_count
            with overlaps_remembered():
                second = self._refusal(forge_for(self.shas))

        assert compared_once > 0
        assert second == first
        assert self.comparisons.call_count == compared_once

    def test_a_moved_head_or_another_open_set_or_another_pr_is_compared_afresh(self) -> None:
        moved = {**self.shas, "a": self.shas["c"]}
        without_c = {key: sha for key, sha in self.shas.items() if key != "c"}
        for host, pr_id in ((forge_for(moved), 12), (forge_for(without_c), 12), (forge_for(self.shas), 13)):
            with self.subTest(open_heads=len(host.prs), pr_id=pr_id), overlaps_remembered():
                self._refusal(forge_for(self.shas))
                before = self.comparisons.call_count

                self._refusal(host, pr_id=pr_id)

                assert self.comparisons.call_count > before

    def test_a_flag_the_verdict_reads_changes_the_answer_inside_one_scope(self) -> None:
        draft_older = forge_for(self.shas)
        draft_older.prs[0]["draft"] = True

        with overlaps_remembered():
            held_back = self._refusal(forge_for(self.shas))
            free = self._refusal(draft_older)

        assert held_back is not None
        assert free is None


class TestParseCarries:
    def test_reads_the_urls_of_the_single_carries_line(self) -> None:
        body = f"Merge round for the retro fixes.\n\nCarries: {_MEMBER_URLS[0]} {_MEMBER_URLS[1]}\n\nMore text."
        assert parse_carries(body) == tuple(_MEMBER_URLS)

    def test_no_line_declares_nothing(self) -> None:
        assert parse_carries("A PR body with no round declared.") == ()

    def test_two_lines_are_ambiguous_and_declare_nothing(self) -> None:
        body = f"Carries: {_MEMBER_URLS[0]}\nCarries: {_MEMBER_URLS[1]}"
        assert parse_carries(body) == ()

    def test_punctuation_after_a_url_is_not_part_of_it(self) -> None:
        assert parse_carries(f"Carries: {_MEMBER_URLS[0]}, {_MEMBER_URLS[1]}.") == tuple(_MEMBER_URLS)


class TestFrozenByCarrier(TestCase):
    @staticmethod
    def _pull_request(ticket: Ticket, url: str) -> PullRequest:
        return PullRequest.objects.create(
            ticket=ticket, overlay=ticket.overlay, url=url, repo="acme/widget", iid=url.rsplit("/", 1)[1]
        )

    def _round(self) -> tuple[Ticket, Ticket, PullRequest]:
        carrier = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/1")
        member = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/2")
        carrier_pr = self._pull_request(carrier, _CARRIER_URL)
        self._pull_request(member, _MEMBER_URLS[0])
        record_carry_freeze(carrier_ticket=carrier, carrier_url=_CARRIER_URL, member_urls=_MEMBER_URLS)
        member.refresh_from_db()
        carrier.refresh_from_db()
        return carrier, member, carrier_pr

    def test_recording_marks_the_member_and_the_carrier(self) -> None:
        carrier, member, _ = self._round()

        assert member.extra["carried_by"] == _CARRIER_URL
        assert carrier.extra["carries"] == _MEMBER_URLS

    def test_the_member_is_frozen_and_the_carrier_never_is(self) -> None:
        carrier, member, _ = self._round()

        assert frozen_by_carrier(member) == _CARRIER_URL
        assert frozen_by_carrier(carrier) is None

    def test_minting_a_coding_task_on_a_member_raises_naming_the_carrier(self) -> None:
        _, member, _ = self._round()

        with pytest.raises(InvalidTransitionError, match=_CARRIER_URL):
            member.schedule_coding()

    def test_minting_a_debugging_task_on_a_member_raises_naming_the_carrier(self) -> None:
        _, member, _ = self._round()

        with pytest.raises(InvalidTransitionError, match=_CARRIER_URL):
            member.schedule_implementing("debugging", reason="fix the red check")

    def test_the_carrier_ticket_still_mints_coding(self) -> None:
        carrier, _, _ = self._round()

        assert carrier.schedule_coding().phase == "coding"

    def test_a_round_that_drops_a_member_leaves_it_with_the_newer_carrier_that_took_it(self) -> None:
        carrier, member, _ = self._round()
        newer_carrier = "https://github.com/acme/widget/pull/99"
        carry(member, newer_carrier)

        record_carry_freeze(carrier_ticket=carrier, carrier_url=_CARRIER_URL, member_urls=[])
        member.refresh_from_db()

        assert member.extra["carried_by"] == newer_carrier

    def test_a_merged_member_keeps_its_carrier_when_an_open_round_names_its_request(self) -> None:
        carrier = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/1")
        member = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/2")
        self._pull_request(carrier, _CARRIER_URL)
        self._pull_request(member, _MEMBER_URLS[0])
        merged_carrier = "https://github.com/acme/widget/pull/99"
        Ticket.objects.filter(pk=member.pk).update(state=Ticket.State.MERGED)
        member.refresh_from_db()
        carry(member, merged_carrier)

        record_carry_freeze(carrier_ticket=carrier, carrier_url=_CARRIER_URL, member_urls=[_MEMBER_URLS[0]])
        member.refresh_from_db()

        assert member.extra["carried_by"] == merged_carrier

    def test_a_carrier_that_is_itself_carried_is_never_frozen(self) -> None:
        outer = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/1")
        inner = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/2")
        deepest = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/3")
        for ticket, url in ((outer, _CARRIER_URL), (inner, _MEMBER_URLS[0]), (deepest, _MEMBER_URLS[1])):
            self._pull_request(ticket, url)

        record_carry_freeze(carrier_ticket=outer, carrier_url=_CARRIER_URL, member_urls=[_MEMBER_URLS[0]])
        record_carry_freeze(carrier_ticket=inner, carrier_url=_MEMBER_URLS[0], member_urls=[_MEMBER_URLS[1]])
        inner.refresh_from_db()

        assert inner.extra["carried_by"] == _CARRIER_URL
        assert frozen_by_carrier(inner) is None
        assert inner.schedule_coding().phase == "coding"

    def test_a_carrier_naming_its_own_pull_request_is_not_marked_as_carried(self) -> None:
        carrier = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/1")
        member = planned_ticket(overlay="t3-teatree", issue_url="https://github.com/acme/widget/issues/2")
        self._pull_request(carrier, _CARRIER_URL)
        self._pull_request(member, _MEMBER_URLS[0])

        record_carry_freeze(
            carrier_ticket=carrier, carrier_url=_CARRIER_URL, member_urls=[_CARRIER_URL, _MEMBER_URLS[0]]
        )
        carrier.refresh_from_db()
        member.refresh_from_db()

        assert "carried_by" not in carrier.extra
        assert member.extra["carried_by"] == _CARRIER_URL

    def _assert_released_by(self, released_state: str) -> None:
        _, member, carrier_pr = self._round()
        PullRequest.objects.filter(pk=carrier_pr.pk).update(state=released_state)

        assert frozen_by_carrier(member) is None
        assert member.schedule_coding().phase == "coding"

    def test_closing_the_carrier_releases_the_member(self) -> None:
        self._assert_released_by(PullRequest.State.CLOSED)

    def test_merging_the_carrier_releases_the_member(self) -> None:
        self._assert_released_by(PullRequest.State.MERGED)
