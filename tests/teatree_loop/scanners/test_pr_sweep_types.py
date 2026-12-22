"""Unit tests for the pure attempt builders in ``pr_sweep_types``."""

from teatree.loop.scanners.pr_sweep_reporting import signal_from_attempt
from teatree.loop.scanners.pr_sweep_types import PrSummary, awaiting_critic_attempt, blocked_merge_attempt

_PR = PrSummary(slug="souliane/teatree", number=33, head_sha="a" * 40, is_draft=False, has_changes_requested=False)


class TestBlockedMergeAttempt:
    def test_a_refusal_is_prefixed_with_its_first_line(self) -> None:
        attempt = blocked_merge_attempt(
            _PR, reason_prefix="solo_overlay_merge_refused", refusal="no rubric is recorded"
        )
        assert attempt.slug == _PR.slug
        assert attempt.pr_id == _PR.number
        assert attempt.decision == "blocked"
        assert attempt.merged is False
        assert attempt.reason == "solo_overlay_merge_refused: no rubric is recorded"

    def test_only_the_first_line_of_a_multiline_refusal_is_kept(self) -> None:
        attempt = blocked_merge_attempt(
            _PR, reason_prefix="solo_overlay_merge_refused", refusal="head moved\nretried twice"
        )
        assert attempt.reason == "solo_overlay_merge_refused: head moved"

    def test_an_empty_refusal_falls_back_to_the_bare_prefix(self) -> None:
        attempt = blocked_merge_attempt(_PR, reason_prefix="solo_overlay_merge_refused", refusal="")
        assert attempt.reason == "solo_overlay_merge_refused"


class TestAwaitingCriticAttempt:
    def test_reports_as_a_wait_that_merged_nothing(self) -> None:
        refusal = "a headless critic has been armed; retry once it records a clean verdict"

        signal = signal_from_attempt(awaiting_critic_attempt(_PR, reason=refusal), overlay="teatree")

        assert signal.kind == "pr_sweep.waiting_on_critic"
        assert signal.payload["merged"] is False
        assert signal.payload["reason"] == refusal
