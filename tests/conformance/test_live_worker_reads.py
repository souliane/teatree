"""Worker discovery shares the reason an entire host could not be read."""

from tests.conformance._src_tree import SRC_DIR


def test_the_live_client_has_one_home_for_an_unanswered_worker_scan() -> None:
    source = (SRC_DIR / "agents/live_client.py").read_text()
    assert source.count("no live worker answered on this host:") == 1
