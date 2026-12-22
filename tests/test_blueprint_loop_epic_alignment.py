# test-path: cross-cutting — reads the blueprint's loop section together with the detail pages it inlines.
"""The blueprint's Loop Topology section states who runs the loops and the three invariants that hold."""

import re
from pathlib import Path

import pytest

from tests._doc_corpus import charter_text

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def loop_topology() -> str:
    """The § 5.6 body up to the next ``##`` heading, its moved detail read in place."""
    charter = charter_text(REPO_ROOT)
    start = charter.index("### 5.6 Loop Topology") + len("### 5.6 Loop Topology")
    return re.split(r"\n## ", charter[start:], maxsplit=1)[0]


def test_every_loop_is_owned_by_the_worker(loop_topology: str) -> None:
    assert "per-loop ownership holds for every loop" in loop_topology
    assert "the per-loop split is unconditional" in loop_topology


def test_the_three_invariants_are_numbered_in_order(loop_topology: str) -> None:
    assert re.findall(r"\*\*Invariant (\d) — ", loop_topology) == ["1", "2", "3"]


@pytest.mark.parametrize("retired", ["teatree.teams", "dedicated_loops", "pane_reaper", "spawn_brief", "roster model"])
def test_a_retired_loop_mechanism_is_not_described(loop_topology: str, retired: str) -> None:
    assert retired not in loop_topology
