"""The standing criterion each phase seeds."""

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

LIVE_MEASUREMENT = "the plan cites at least one measurement of the LIVE system, with its venue named"
TEST_ONLY_REASON = (
    "the live-system measurement criterion does not apply to a change whose pull request touches only test files"
)

#: The probe-first standard, one gradeable criterion per phase that has one.
#:
#: The standard the factory holds itself to WITHOUT the owner in the loop, stated so a
#: verifier can fail it.
#:
#: Each is positive by construction — it names something that must be PRESENT — because a
#: criterion satisfied by inaction certifies nothing, which is what
#: :func:`~teatree.quality.falsifiable_criteria.falsifiability_violation` refuses at
#: population and what a seeded criterion must never be.
PHASE_CRITERIA: dict[str, str] = {
    "planning": LIVE_MEASUREMENT,
    "design": "each claim about existing behaviour names the consumer that was read, not prose inferred from it",
    "investigation": "every empty result is paired with a control proving the probe would have found something",
}


TEST_DIRECTORIES = frozenset({"test", "tests"})


def is_under_test_directory(path: str) -> bool:
    """Whether *path* sits inside a ``test/`` or ``tests/`` directory; a ``test_`` file name alone does not count."""
    return not TEST_DIRECTORIES.isdisjoint(PurePosixPath(path).parts[:-1])


def is_test_only(paths: "Sequence[str]") -> bool:
    """Whether a read diff touches files and every one sits inside a test directory."""
    return bool(paths) and all(is_under_test_directory(path) for path in paths)
