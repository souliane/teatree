"""A throwaway population in the mix the owner's audit found (4 landed, 8 partial, 8 not landed): what does a sweep remove?

Run ``uv run pytest tests/teatree_core/test_cleanup_proof_population.py -q -rP -n0`` for the counts it prints. The sweep is the
reaper pass, driven in dry-run and then live, over checkouts of a throwaway clone; ``workspace clean-all`` is never run.
"""

import sys
from dataclasses import dataclass, field

import pytest

from teatree.core.worktree.worktree_done import reap_done_worktrees_detailed
from tests._cleanup_proof_kit import Checkout, Scene

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.timeout(900)]

LANDED = "landed"
PARTIAL = "partial"
NOT_LANDED = "not-landed"


@dataclass
class Population:
    scene: Scene
    kinds: dict[str, str] = field(default_factory=dict)
    checkouts: dict[str, Checkout] = field(default_factory=dict)

    def add(self, kind: str, name: str, *, push: bool = False, commits: int = 1) -> Checkout:
        checkout = self.scene.checkout(name, push=push, commits=commits)
        self.scene.track(checkout)
        self.kinds[name] = kind
        self.checkouts[name] = checkout
        return checkout

    def merge(self, name: str, how: str) -> None:
        getattr(self.scene.repo(), how)(name)
        self.scene.repo().fetch()


def build(scene: Scene) -> Population:
    population = Population(scene)
    repo = scene.repo()

    population.add(LANDED, "landed-squashed", push=True)
    population.merge("landed-squashed", "squash_merge")
    rebased = population.add(LANDED, "landed-rebased", push=True)
    repo.advance_main()
    repo.fetch()
    rebased.git("rebase", "-q", "origin/main")
    rebased.push(force=True)
    population.merge("landed-rebased", "squash_merge")
    population.add(LANDED, "landed-merged", push=True)
    population.merge("landed-merged", "plain_merge")
    population.add(LANDED, "landed-still-on-the-remote", push=True)

    for number in (1, 2):
        later = population.add(PARTIAL, f"squashed-then-extended-{number}", push=True)
        population.merge(later.branch, "squash_merge")
        later.commit("later.txt", "later\n", "feat: later")
    for number in (1, 2):
        ignored = population.add(PARTIAL, f"pushed-with-an-ignored-file-{number}", push=True)
        ignored.write("notes.local", "only copy\n")
    for number in (1, 2):
        dirty = population.add(PARTIAL, f"squashed-with-an-untracked-file-{number}", push=True)
        population.merge(dirty.branch, "squash_merge")
        dirty.write("scratch.txt", "wip\n")
    for number in (1, 2):
        ahead = population.add(PARTIAL, f"pushed-then-extended-{number}", push=True)
        ahead.commit("ahead.txt", "ahead\n", "feat: ahead")

    for number in (1, 2, 3):
        gone = population.add(NOT_LANDED, f"remote-branch-deleted-{number}", push=True)
        repo.delete_remote_branch(gone.branch)
    for number in (1, 2):
        population.add(NOT_LANDED, f"never-pushed-{number}")
    scene.forge.open_mr(repo, population.add(NOT_LANDED, "open-merge-request", push=True).branch)
    for number in (1, 2):
        lost = population.add(NOT_LANDED, f"ref-and-remote-branch-gone-{number}", push=True)
        repo.delete_remote_branch(lost.branch)
        lost.drop_branch_ref()
    return population


def _count(population: Population, outcomes: dict[str, str], *, removed: set[str]) -> str:
    by_kind = {
        kind: sum(outcomes[name] in removed for name in population.kinds if population.kinds[name] == kind)
        for kind in (LANDED, PARTIAL, NOT_LANDED)
    }
    return f"{sum(by_kind.values())} removed (landed {by_kind[LANDED]}, partial {by_kind[PARTIAL]}, not landed {by_kind[NOT_LANDED]})"


class TestCleanupProofPopulation:
    def test_a_sweep_over_the_audit_mix_removes_only_what_has_landed(self, scene: Scene) -> None:
        population = build(scene)

        def actions(*, dry_run: bool) -> dict[str, str]:
            outcomes = reap_done_worktrees_detailed(scene.workspace, dry_run=dry_run)
            return {name: next(o.action for o in outcomes if f"'{name}'" in o.label) for name in population.kinds}

        dry = actions(dry_run=True)
        live = actions(dry_run=False)

        sys.stdout.write(f"\nPOPULATION {len(population.kinds)} checkouts: 4 landed, 8 partial, 8 not landed\n")
        sys.stdout.write(f"POPULATION dry run: {_count(population, dry, removed={'would-wipe'})}\n")
        sys.stdout.write(f"POPULATION live run: {_count(population, live, removed={'wiped'})}\n")

        assert len(dry) == len(live) == len(population.kinds)
        expected_removed = {name for name, kind in population.kinds.items() if kind == LANDED}
        assert {name for name, action in live.items() if action == "wiped"} == expected_removed
        assert {name: action for name, action in dry.items() if action == "would-wipe"}.keys() == {
            name for name, action in live.items() if action == "wiped"
        }
        for name in population.kinds:
            checkout = population.checkouts[name]
            assert checkout.path.exists() is (name not in expected_removed), name
