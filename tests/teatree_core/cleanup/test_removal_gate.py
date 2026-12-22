"""The removal gate allows a deletion only on a proven-landed disposition; every doubt keeps."""

from pathlib import Path
from unittest.mock import patch

from teatree.core.cleanup import removal_gate
from teatree.core.cleanup.removal_gate import ERROR, NO_CHECKOUT, removal_decision
from teatree.core.work_disposition.evidence import WorkEvidence
from teatree.core.work_disposition.verdict import Verdict, WorkDisposition


def _disposition(verdict: Verdict, *, safe: bool, proof: str = "", reasons: tuple[str, ...] = ()) -> WorkDisposition:
    evidence = WorkEvidence(repo="/repo", branch="feat", target="origin/main")
    return WorkDisposition(evidence=evidence, verdict=verdict, safe_to_remove=safe, proof=proof, reasons=reasons)


def _checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    return checkout


class TestRemovalDecision:
    def test_a_proven_landed_checkout_is_allowed_with_its_proof(self, tmp_path: Path) -> None:
        landed = _disposition(Verdict.LANDED, safe=True, proof="tip-is-an-ancestor-of-target")
        with patch.object(removal_gate, "assess_checkout", return_value=landed):
            decision = removal_decision(_checkout(tmp_path))

        assert decision.allowed is True
        assert decision.label == "LANDED: tip-is-an-ancestor-of-target"

    def test_a_verdict_that_is_not_safe_keeps_the_checkout_and_gives_the_reasons(self, tmp_path: Path) -> None:
        unpushed = _disposition(Verdict.UNPUSHED_RELEVANT, safe=False, reasons=("2 commits on no remote",))
        with patch.object(removal_gate, "assess_checkout", return_value=unpushed):
            decision = removal_decision(_checkout(tmp_path))

        assert decision.allowed is False
        assert decision.label == "UNPUSHED-RELEVANT: 2 commits on no remote"

    def test_a_landed_verdict_without_the_safe_flag_is_kept(self, tmp_path: Path) -> None:
        unasked = _disposition(Verdict.LANDED, safe=False, reasons=("the forge was not asked",))
        with patch.object(removal_gate, "assess_checkout", return_value=unasked):
            assert removal_decision(_checkout(tmp_path)).allowed is False

    def test_an_exception_from_the_disposition_call_keeps_the_checkout(self, tmp_path: Path) -> None:
        with patch.object(removal_gate, "assess_checkout", side_effect=OSError("unreadable")):
            decision = removal_decision(_checkout(tmp_path))

        assert decision.allowed is False
        assert decision.verdict == ERROR

    def test_a_directory_that_is_not_a_git_checkout_is_kept_for_investigation(self, tmp_path: Path) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        (scratch / "notes.md").write_text("hand-made\n", encoding="utf-8")

        decision = removal_decision(scratch)

        assert decision.allowed is False
        assert decision.verdict == "UNKNOWN"

    def test_a_path_with_no_directory_has_nothing_to_lose(self, tmp_path: Path) -> None:
        decision = removal_decision(tmp_path / "gone")

        assert decision.allowed is True
        assert decision.verdict == NO_CHECKOUT
