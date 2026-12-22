"""GitHub intake has one reader for the board and one place that stamps the search results."""

from tests.conformance._src_tree import calling_sites, defining_sites


def test_board_positions_are_read_and_applied_in_one_home() -> None:
    home = ["teatree/backends/github/projects.py"]
    assert defining_sites("board_places") == defining_sites("ranked_on_board") == home
    assert calling_sites("board_places") == home
    assert calling_sites("ranked_on_board") == ["teatree/backends/github/client.py"]
