"""Which verdict each shape of evidence gets, and that only a proven LANDED is ever safe to remove.

The first group runs the rules end to end on real git; the second pins the precedence rules on evidence
built by hand, which is pure logic.
"""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from teatree.core.work_disposition.evidence import CheckoutState, EvidenceCollector, ForgeFacts, LiveFacts, WorkEvidence
from teatree.core.work_disposition.verdict import LandedProof, Verdict, WorkDisposition, decide
from tests._git_repo import run_git
from tests.teatree_core.work_disposition._repos import Scene

_LINES = "".join(f"line {n}\n" for n in range(1, 21))


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    return Scene(tmp_path)


def _asked_forge(_repo: str, _branch: str) -> ForgeFacts:
    return ForgeFacts(checked=True)


def _asked_live(_branch: str) -> LiveFacts:
    return LiveFacts(checked=True)


def _decide(scene: Scene, branch: str) -> WorkDisposition:
    evidence = EvidenceCollector(scene.repo, "origin/main").collect(branch, forge=_asked_forge, live=_asked_live)
    return decide(evidence)


class TestOnRealGit:
    def test_a_squash_merged_branch_is_landed_and_safe_to_remove(self, scene: Scene) -> None:
        scene.branch("feat/squash", {"a.txt": "a\n", "b.txt": "b\n"})
        scene.squash_merge("feat/squash")

        disposition = _decide(scene, "feat/squash")

        assert disposition.verdict is Verdict.LANDED
        assert disposition.safe_to_remove

    def test_a_member_of_a_squashed_grouping_merge_is_landed_by_the_merge_probe(self, scene: Scene) -> None:
        scene.on_main({"shared.txt": _LINES}, "base for shared")
        scene.branch("feat/first", {"shared.txt": _LINES.replace("line 2\n", "line two\n")})
        scene.branch("feat/second", {"shared.txt": _LINES.replace("line 18\n", "line eighteen\n")})
        scene.landing_merge("land/both", "feat/first", "feat/second")

        disposition = _decide(scene, "feat/second")

        assert disposition.verdict is Verdict.LANDED
        assert disposition.proof == LandedProof.MERGE_CHANGES_NOTHING.value
        assert disposition.safe_to_remove

    def test_content_main_took_then_rewrote_is_superseded_and_never_safe(self, scene: Scene) -> None:
        scene.branch("feat/old", {"s.txt": "draft\n"})
        run_git(scene.work, "checkout", "-q", "feat/old")
        scene.write("s.txt", "first version\n")
        scene.commit("second step, so no single patch matches the squash")
        scene.squash_merge("feat/old")
        scene.on_main({"s.txt": "rewritten later\n"}, "refactor s")

        disposition = _decide(scene, "feat/old")

        assert disposition.verdict is Verdict.SUPERSEDED
        assert not disposition.safe_to_remove
        assert disposition.needs_investigation

    def test_a_partly_landed_unpushed_branch_keeps_its_missing_path_and_asks_for_investigation(
        self, scene: Scene
    ) -> None:
        scene.branch("feat/partly", {"kept.txt": "kept\n", "lost.txt": "only here\n"})
        scene.on_main({"kept.txt": "kept\n"}, "take half of it")

        disposition = _decide(scene, "feat/partly")

        assert disposition.verdict is Verdict.UNPUSHED_RELEVANT
        assert not disposition.safe_to_remove
        assert disposition.needs_investigation
        assert "1 of 2 changed path(s) never reached origin/main" in disposition.reasons

    def test_a_pushed_branch_with_no_merge_request_is_pushed_no_mr(self, scene: Scene) -> None:
        scene.branch("feat/pushed", {"p.txt": "p\n"})
        scene.push("feat/pushed")

        assert _decide(scene, "feat/pushed").verdict is Verdict.PUSHED_NO_MR

    def test_a_landed_branch_with_a_dirty_checkout_is_never_safe(self, scene: Scene, tmp_path: Path) -> None:
        scene.branch("feat/landed-dirty", {"x.txt": "x\n"})
        scene.squash_merge("feat/landed-dirty")
        checkout = tmp_path / "checkout"
        run_git(scene.work, "worktree", "add", "-q", str(checkout), "feat/landed-dirty")
        (checkout / "scratch.txt").write_text("notes\n", encoding="utf-8")

        disposition = _decide(scene, "feat/landed-dirty")

        assert disposition.verdict is Verdict.UNPUSHED_RELEVANT
        assert not disposition.safe_to_remove

    def test_a_landed_branch_is_not_safe_when_the_forge_and_task_store_were_not_asked(self, scene: Scene) -> None:
        scene.branch("feat/unasked", {"u.txt": "u\n"})
        scene.squash_merge("feat/unasked")

        disposition = decide(EvidenceCollector(scene.repo, "origin/main").collect("feat/unasked"))

        assert disposition.verdict is Verdict.LANDED
        assert not disposition.safe_to_remove
        assert len(disposition.reasons) == 2


def _evidence(**changes: Any) -> WorkEvidence:
    base = WorkEvidence(
        repo="/repo",
        branch="feat/x",
        target="origin/main",
        tip="t",
        target_tip="m",
        merge_base="b",
        commits_ahead=1,
        unique_patches=("t",),
        net_paths=("a.txt",),
        commits_on_no_remote=1,
        forge=ForgeFacts(checked=True),
        live=LiveFacts(checked=True),
    )
    return replace(base, **changes)


class TestPrecedence:
    def test_a_probe_error_is_unknown_and_never_safe(self) -> None:
        disposition = decide(_evidence(error="git could not answer", on_target=True))

        assert disposition.verdict is Verdict.UNKNOWN
        assert not disposition.safe_to_remove

    def test_an_active_task_makes_it_live_even_when_landed(self) -> None:
        disposition = decide(_evidence(on_target=True, live=LiveFacts(checked=True, active_tasks=(5,))))

        assert disposition.verdict is Verdict.LIVE
        assert not disposition.safe_to_remove

    def test_an_open_merge_request_wins_over_a_landed_proof(self) -> None:
        forge = ForgeFacts(checked=True, open_mr_url="https://forge/mr/9")

        assert decide(_evidence(on_target=True, forge=forge)).verdict is Verdict.OPEN_MR

    def test_an_unfinished_ticket_keeps_a_landed_branch(self) -> None:
        disposition = decide(_evidence(on_target=True, live=LiveFacts(checked=True, unfinished_tickets=("42",))))

        assert disposition.verdict is Verdict.LANDED
        assert not disposition.safe_to_remove

    def test_a_forge_merge_at_the_exact_tip_is_a_landed_proof(self) -> None:
        disposition = decide(_evidence(forge=ForgeFacts(checked=True, merged_at_tip=True)))

        assert disposition.proof == LandedProof.FORGE_MERGED_AT_TIP.value
        assert disposition.safe_to_remove

    def test_a_unique_merge_commit_is_not_a_patch_proof(self) -> None:
        disposition = decide(_evidence(unique_patches=(), unique_merges=("m1",)))

        assert disposition.verdict is not Verdict.LANDED

    def test_old_unpushed_work_is_stale_but_still_kept(self) -> None:
        disposition = decide(_evidence(tip_age_days=60.0))

        assert disposition.verdict is Verdict.UNPUSHED_STALE
        assert not disposition.safe_to_remove

    def test_a_stash_alone_keeps_a_landed_branch(self) -> None:
        disposition = decide(_evidence(on_target=True, stashes=("stash@{0} WIP on feat/x: abc",)))

        assert disposition.verdict is Verdict.UNPUSHED_RELEVANT

    def test_an_unreadable_checkout_counts_as_uncommitted_work(self) -> None:
        checkout = CheckoutState(path="/wt", unreadable="git status failed")

        assert decide(_evidence(on_target=True, checkouts=(checkout,))).verdict is Verdict.UNPUSHED_RELEVANT

    def test_a_branch_with_no_net_change_is_landed_but_never_safe(self) -> None:
        disposition = decide(_evidence(net_paths=(), unique_patches=("a", "b"), commits_ahead=2))

        assert disposition.verdict is Verdict.LANDED
        assert disposition.proof == LandedProof.NO_NET_CHANGE.value
        assert disposition.safe_to_remove is False
