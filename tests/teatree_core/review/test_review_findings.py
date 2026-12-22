"""The findings store, the fingerprint it keys on, and the bare-reference defang the dream modules share."""

from pathlib import Path

from teatree.core.review.review_findings import (
    FindingsStore,
    ReviewFinding,
    find_bare_references,
    neutralize_bare_references,
)


def _finding(body: str = "Use a context manager here.", *, path: str = "src/a.py", line: int = 12) -> ReviewFinding:
    return ReviewFinding(body=body, path=path, line=line, author="reviewer")


class TestFingerprint:
    def test_is_stable_across_whitespace_and_case(self) -> None:
        a = _finding(body="Use a CONTEXT manager   here.")
        b = _finding(body="use a context manager here.")
        assert a.fingerprint == b.fingerprint

    def test_differs_on_different_line(self) -> None:
        assert _finding(line=12).fingerprint != _finding(line=13).fingerprint

    def test_differs_on_different_body(self) -> None:
        assert _finding(body="one").fingerprint != _finding(body="two").fingerprint


class TestFindingsStore:
    def test_records_and_reloads_fingerprints(self, tmp_path: Path) -> None:
        store = FindingsStore(data_dir=tmp_path)
        finding = _finding()
        store.record("https://github.com/o/r/pull/1", [finding])
        assert store.load("https://github.com/o/r/pull/1") == {finding.fingerprint: "C"}

    def test_recurring_fingerprints_across_prs(self, tmp_path: Path) -> None:
        store = FindingsStore(data_dir=tmp_path)
        finding = _finding()
        store.record("https://github.com/o/r/pull/1", [finding])
        store.record("https://github.com/o/r/pull/2", [finding])
        assert finding.fingerprint in store.recurring_fingerprints(min_occurrences=2)
        once = _finding(body="seen once")
        assert once.fingerprint not in store.recurring_fingerprints(min_occurrences=2)


class TestNeutralizeBareReferences:
    def test_defangs_issue_mr_ts_and_url(self) -> None:
        text = "See #1234 and !99, ts 1716900000.123456, https://github.com/o/r/issues/5"
        out = neutralize_bare_references(text)
        assert find_bare_references(out) == []
        assert "`issue 1234`" in out
        assert "`MR 99`" in out
        assert "<https://github.com/o/r/issues/5>" in out

    def test_leaves_plain_prose_untouched(self) -> None:
        text = "Prefer composition over this mixin pattern."
        assert neutralize_bare_references(text) == text
