"""Both review recovery paths retire a wait in the same place, using the existing review lifetime."""

from pathlib import Path

from tests.conformance._src_tree import python_files


def test_only_the_waiting_review_reader_applies_the_review_claim_lifetime() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    homes = set()
    for path in python_files(src):
        source = path.read_text(encoding="utf-8")
        if "DEFAULT_DISPATCH_TTL" in source and ("AWAITING_CHECKS_KEY" in source or '"awaiting_checks"' in source):
            homes.add(path.relative_to(src).as_posix())
    assert homes == {"teatree/agents/review_awaiting_checks.py"}
