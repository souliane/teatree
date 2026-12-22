"""The owner's repetition and anger markers live in one list, and the correction keeper reads it."""

from pathlib import Path

import pytest

from teatree.dream_constants import OWNER_FRUSTRATION_MARKERS
from teatree.loops.dream.transcript_extract import looks_like_user_correction
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"


def test_the_marker_list_is_defined_once() -> None:
    homes = [path for path in python_files(SRC) if '"how many times"' in path.read_text()]

    assert homes == [SRC / "teatree/dream_constants.py"]


@pytest.mark.parametrize("marker", OWNER_FRUSTRATION_MARKERS)
def test_the_correction_keeper_keeps_a_turn_carrying_each_marker(marker: str) -> None:
    assert looks_like_user_correction(f'{{"type":"user","text":"{marker}"}}')
