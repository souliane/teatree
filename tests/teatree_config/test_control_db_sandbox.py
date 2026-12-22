"""The overlay suite runs on a throwaway data home, never the host's control DB."""

import os
from pathlib import Path

from teatree import paths
from teatree.config.control_database import control_db_url


def test_the_cold_readers_have_no_control_database_unless_a_test_names_one() -> None:
    assert control_db_url(os.environ) == ""


def test_the_data_home_is_the_test_s_own_throwaway_directory(tmp_path: Path) -> None:
    assert paths.DATA_DIR.is_relative_to(tmp_path)
