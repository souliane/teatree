"""What the evidence collector reads from real git, for each way work reaches (or misses) main.

Real repos under ``tmp_path``: a squash or a grouping merge rewrites every sha, so a mocked git call cannot
reproduce what the collector exists to see.
"""

from pathlib import Path

import pytest

from teatree.core.work_disposition.evidence import EvidenceCollector, ForgeFacts, LiveFacts
from tests._git_repo import run_git
from tests.teatree_core.work_disposition._repos import FailingGitRead, Scene

_LINES = "".join(f"line {n}\n" for n in range(1, 21))


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    return Scene(tmp_path)


def _collect(scene: Scene, branch: str):
    return EvidenceCollector(scene.repo, "origin/main").collect(branch)


def test_a_plain_merged_branch_is_an_ancestor_of_the_target(scene: Scene) -> None:
    scene.branch("feat/plain", {"a.txt": "a\n"})
    run_git(scene.work, "merge", "-q", "--no-ff", "-m", "merge", "feat/plain")
    scene.publish_main()

    evidence = _collect(scene, "feat/plain")

    assert evidence.on_target
    assert not evidence.error


def test_a_squash_merge_puts_every_changed_path_on_target_and_merging_changes_nothing(scene: Scene) -> None:
    scene.branch("feat/squash", {"a.txt": "a\n", "b.txt": "b\n"})
    scene.squash_merge("feat/squash")

    evidence = _collect(scene, "feat/squash")

    assert not evidence.on_target
    assert evidence.net_paths == ("a.txt", "b.txt")
    assert evidence.paths_present_now == ("a.txt", "b.txt")
    assert evidence.merge_noop


def test_a_grouping_merge_of_two_members_in_one_file_is_seen_by_the_merge_probe_only(scene: Scene) -> None:
    scene.on_main({"shared.txt": _LINES}, "base for shared")
    scene.branch("feat/first", {"shared.txt": _LINES.replace("line 2\n", "line two\n")})
    scene.branch("feat/second", {"shared.txt": _LINES.replace("line 18\n", "line eighteen\n")})
    scene.landing_merge("land/both", "feat/first", "feat/second")

    evidence = _collect(scene, "feat/first")

    assert evidence.paths_present_now == ()
    assert evidence.paths_landed_once == ()
    assert evidence.merge_noop


def test_a_member_rewritten_after_its_landing_merge_is_named_by_that_merge(scene: Scene) -> None:
    scene.branch("feat/member", {"m.txt": "m\n"})
    scene.landing_merge("land/one", "feat/member", squash=False)
    run_git(scene.work, "checkout", "-q", "feat/member")
    run_git(scene.work, "commit", "-q", "--amend", "-m", "feat: member, reworded locally")
    run_git(scene.work, "checkout", "-q", "main")

    evidence = _collect(scene, "feat/member")

    assert not evidence.on_target
    assert len(evidence.landing_mentions) == 1
    assert "chore(merge): land feat/member" in evidence.landing_mentions[0]


def test_a_cherry_picked_branch_has_no_unique_patch(scene: Scene) -> None:
    tip = scene.branch("feat/picked", {"c.txt": "c\n"})
    scene.on_main({"unrelated.txt": "u\n"}, "main moves first")
    run_git(scene.work, "cherry-pick", tip)
    scene.publish_main()

    evidence = _collect(scene, "feat/picked")

    assert evidence.unique_patches == ()
    assert evidence.commits_ahead == 1


def test_a_rebased_copy_on_main_matches_by_patch(scene: Scene) -> None:
    scene.branch("feat/rebased", {"r.txt": "r\n"})
    scene.on_main({"other.txt": "o\n"}, "unrelated")
    run_git(scene.work, "checkout", "-q", "-b", "feat/rebased-copy", "feat/rebased")
    run_git(scene.work, "rebase", "-q", "main")
    run_git(scene.work, "checkout", "-q", "main")
    run_git(scene.work, "merge", "-q", "--ff-only", "feat/rebased-copy")
    scene.publish_main()

    evidence = _collect(scene, "feat/rebased")

    assert not evidence.on_target
    assert evidence.unique_patches == ()


def test_a_partly_landed_branch_names_the_paths_that_never_reached_main(scene: Scene) -> None:
    scene.branch("feat/partly", {"kept.txt": "kept\n", "lost.txt": "only here\n"})
    scene.on_main({"kept.txt": "kept\n"}, "take half of it")

    evidence = _collect(scene, "feat/partly")

    assert evidence.paths_landed_once == ("kept.txt",)
    assert evidence.paths_not_on_target == ("lost.txt",)
    assert not evidence.merge_noop


def test_content_main_took_and_then_rewrote_landed_once_but_is_not_present(scene: Scene) -> None:
    scene.branch("feat/superseded", {"s.txt": "first version\n"})
    scene.squash_merge("feat/superseded")
    scene.on_main({"s.txt": "rewritten later\n"}, "refactor s")

    evidence = _collect(scene, "feat/superseded")

    assert evidence.paths_present_now == ()
    assert evidence.paths_landed_once == ("s.txt",)
    assert evidence.paths_rewritten_on_target == ("s.txt",)
    assert not evidence.merge_noop


def test_uncommitted_and_untracked_work_in_a_checkout_is_reported(scene: Scene, tmp_path: Path) -> None:
    scene.branch("feat/dirty", {"d.txt": "d\n"})
    checkout = tmp_path / "dirty-checkout"
    run_git(scene.work, "worktree", "add", "-q", str(checkout), "feat/dirty")
    (checkout / "d.txt").write_text("edited\n", encoding="utf-8")
    (checkout / "new.txt").write_text("new\n", encoding="utf-8")

    evidence = _collect(scene, "feat/dirty")

    assert len(evidence.checkouts) == 1
    assert Path(evidence.checkouts[0].path).resolve() == checkout.resolve()
    assert evidence.checkouts[0].dirty_paths == ("d.txt",)
    assert evidence.checkouts[0].untracked_paths == ("new.txt",)
    assert evidence.has_uncommitted_work


def test_a_stash_taken_on_the_branch_is_reported(scene: Scene) -> None:
    scene.branch("feat/stashed", {"st.txt": "st\n"})
    run_git(scene.work, "checkout", "-q", "feat/stashed")
    scene.write("st.txt", "stashed edit\n")
    run_git(scene.work, "stash", "push", "-q")
    run_git(scene.work, "checkout", "-q", "main")

    evidence = _collect(scene, "feat/stashed")

    assert len(evidence.stashes) == 1
    assert evidence.has_uncommitted_work


def test_unpushed_work_counts_its_commits_and_no_remote_holds_it(scene: Scene) -> None:
    scene.branch("feat/local", {"l.txt": "l\n"})

    evidence = _collect(scene, "feat/local")

    assert evidence.commits_on_no_remote == 1
    assert evidence.remote_refs == ()
    assert evidence.paths_not_on_target == ("l.txt",)


def test_pushed_work_is_held_by_its_remote_ref(scene: Scene) -> None:
    scene.branch("feat/pushed", {"p.txt": "p\n"})
    scene.push("feat/pushed")

    evidence = _collect(scene, "feat/pushed")

    assert evidence.commits_on_no_remote == 0
    assert evidence.remote_refs == ("refs/remotes/origin/feat/pushed",)


def test_a_branch_whose_commits_cancel_out_has_no_net_change(scene: Scene) -> None:
    run_git(scene.work, "checkout", "-q", "-b", "feat/noop")
    scene.write("tmp.txt", "x\n")
    scene.commit("add tmp")
    run_git(scene.work, "rm", "-q", "tmp.txt")
    scene.commit("drop tmp")
    run_git(scene.work, "checkout", "-q", "main")

    evidence = _collect(scene, "feat/noop")

    assert evidence.net_paths == ()
    assert evidence.commits_ahead == 2


def test_an_unknown_branch_is_an_error_not_a_verdict(scene: Scene) -> None:
    evidence = _collect(scene, "feat/does-not-exist")

    assert evidence.error.startswith("git could not answer")


def test_forge_and_task_store_facts_come_from_the_injected_probes(scene: Scene) -> None:
    scene.branch("feat/asked", {"q.txt": "q\n"})

    evidence = EvidenceCollector(scene.repo, "origin/main").collect(
        "feat/asked",
        forge=lambda _repo, _branch: ForgeFacts(checked=True, open_mr_url="https://forge/mr/1"),
        live=lambda _branch: LiveFacts(checked=True, active_tasks=(7,)),
    )

    assert evidence.forge.open_mr_url == "https://forge/mr/1"
    assert evidence.live.active_tasks == (7,)


@pytest.mark.parametrize("verb", [("stash", "list"), ("worktree", "list")])
def test_an_unreadable_stash_or_worktree_list_is_an_error_not_an_empty_list(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, verb: tuple[str, ...]
) -> None:
    scene.branch("feat/merged", {"m.txt": "m\n"})
    run_git(scene.work, "merge", "-q", "--no-ff", "-m", "merge", "feat/merged")
    scene.publish_main()
    FailingGitRead(monkeypatch, verb)

    evidence = _collect(scene, "feat/merged")

    assert evidence.error.startswith("git could not answer")
