"""One failure-kind → recovery-strategy table, read by both axes.

The classification and the recovery decision used to be two hand-maintained lists that never
consulted each other: ``_ENVIRONMENTAL`` (keyed on the kind) and ``_TRANSIENT_MARKERS`` (keyed on
error text). ``harness_crash`` was environmental by classification and absent from the requeue
predicate, which dropped eleven tasks in a day. These tests pin the replacement: every kind has an
explicit strategy, the retry set is a subset of the environmental one, and the strategy a real error
string resolves to is the one the deleted text predicate produced.
"""

import ast
from pathlib import Path

import pytest

from teatree.agents.cli_crash_report import exit_in_words
from teatree.agents.envelope_refusal import (
    ANTI_VACUITY_REFUSAL_PREFIX,
    REVIEW_CONTEXT_REFUSAL_PREFIX,
    is_recorder_refusal,
)
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.core.gates.closed_issue_dispatch_gate import ISSUE_CLOSED_PREFIX
from teatree.core.modelkit import task_failure_taxonomy
from teatree.core.modelkit.failure_stalls import stall_fingerprints, stall_kinds
from teatree.core.modelkit.task_failure_taxonomy import (
    ADMISSION_HELD_PREFIX,
    CHECKOUT_AHEAD_OF_ITS_REQUEST,
    CHECKOUT_PARKED_PREFIX,
    CLI_TOO_OLD_PREFIX,
    HEAD_SUPERSEDED_PREFIX,
    LEASE_LAPSED_PREFIX,
    MALFORMED_FIX_RECORD_PREFIX,
    MALFORMED_RUBRIC_GRADES_PREFIX,
    MALFORMED_TICKET_SWEEP_PREFIX,
    NON_REPAIR_KINDS,
    OPERATOR_PAUSED_PREFIX,
    OUTAGE_PREFIX,
    OWNER_STOP_REFUSAL_PREFIX,
    PLAN_STALE_PREFIX,
    RECOVERY,
    REVIEW_HELD_PREFIX,
    REVIEW_UNRECORDABLE_PREFIX,
    SUPERSEDED_PREFIX,
    SWEEP_PROPOSALS_REFUSAL_PREFIX,
    VENUE_LIMIT_PREFIX,
    WINDOW_HELD_PREFIX,
    WRONG_HEAD_RETRY_PREFIX,
    FailureKind,
    Recovery,
    RecoveryStrategy,
    classify_failure,
    is_causeless,
    is_environmental,
    is_harness_fault,
    recovery_strategy,
    retries_spent,
)
from teatree.core.models.plan_decision import PLAN_MISSING_PREFIX
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from tests._owner_channel import OWNER_CARD, owner_stop

#: The environmental set as it stood before the table absorbed it. Spelled out literally rather than
#: derived, so the refactor cannot silently move the operator's diagnostic axis — which is also
#: ``stall_kinds``' filter.
_ENVIRONMENTAL_BEFORE = {
    FailureKind.LEASE_LOST,
    FailureKind.LEASE_EXPIRED,
    FailureKind.USAGE_LIMIT_PARKED,
    FailureKind.NO_SANDBOX_SLOT,
    FailureKind.CREDENTIAL_EXHAUSTED,
    FailureKind.HARNESS_CRASH,
    FailureKind.OUTAGE,
    FailureKind.RESULT_ERROR,
    FailureKind.PROVISION_FAILED,
    FailureKind.LANDING_UNVERIFIED,
}

#: Kinds added to the axis SINCE, one deliberate line each. The guard below still pins every
#: pre-existing kind exactly, so a silent move of the original set stays red; only a named
#: addition passes.
_ENVIRONMENTAL_ADDED = {
    FailureKind.CHECKPOINT_INTERRUPTED,
    # A moved PR head is not a fault in the work.
    FailureKind.HEAD_SUPERSEDED,
    # A base that moved under the plan is not a fault in the work either.
    FailureKind.PLAN_STALE,
    FailureKind.RESUME_REFUSED,
    # A writer collision on the control database frees by itself: reopening the work is safe.
    FailureKind.DATABASE_LOCKED,
    # An exhausted context was result_error before it had a name, and stays retried.
    FailureKind.CONTEXT_EXHAUSTED,
    # A run killed from outside (a deploy, a sibling's cleanup) says nothing about the work.
    FailureKind.INTERRUPTED,
    # A test site that refused the test login says nothing about the work, and is never retried.
    FailureKind.TEST_LOGIN_REFUSED,
    # A due task the factory has not admitted yet is waiting on capacity, not failing on its work.
    FailureKind.ADMISSION_HELD,
    # A checkout another holder occupies, or that cannot be checked, says nothing about the work.
    FailureKind.CHECKOUT_PARKED,
    # A checkout and a forge that disagree on the head say nothing about the work either.
    FailureKind.REVIEW_HELD,
    # A run held until its customer's gateway opens says nothing about the work.
    FailureKind.WINDOW_HELD,
}


class TestEveryKindHasAStrategy:
    def test_missing_eval_measurement_has_a_stable_halt_kind(self) -> None:
        error = "result_error: eval_measurement_absent: scenario count zero after child exit"
        kind = classify_failure(error)
        assert kind == FailureKind.UNCLASSIFIED
        assert recovery_strategy(kind) is RecoveryStrategy.HALT
        assert classify_failure("result_error: measured nothing: 0 of 2 scenarios graded") == kind

    def test_the_table_is_total_over_failure_kind(self) -> None:
        """Both directions: a new kind with no row is red, and so is a row for a deleted kind."""
        assert set(RECOVERY) == set(FailureKind)

    def test_every_retried_kind_carries_its_own_bound(self) -> None:
        unbounded = {
            kind
            for kind, recovery in RECOVERY.items()
            if recovery.strategy is RecoveryStrategy.RETRY and recovery.retries is None
        }
        assert unbounded == set()

    def test_a_retried_row_without_a_bound_cannot_be_written(self) -> None:
        with pytest.raises(ValueError, match="bound"):
            Recovery(RecoveryStrategy.RETRY, environmental=True)

    @pytest.mark.parametrize("kind", [FailureKind.LANDING_UNVERIFIED, FailureKind.HARNESS_CRASH])
    def test_a_failure_that_says_the_work_did_not_hold_is_retried_once(self, kind: FailureKind) -> None:
        assert RECOVERY[kind].retries == 1
        assert not retries_spent(kind, failures=1)
        assert retries_spent(kind, failures=2)

    def test_a_kind_that_is_not_retried_is_spent_once_it_repeats(self) -> None:
        assert not retries_spent(FailureKind.RECORDING_REFUSED, failures=1)
        assert retries_spent(FailureKind.RECORDING_REFUSED, failures=2)

    @pytest.mark.parametrize("kind", list(FailureKind))
    def test_each_kind_resolves_to_a_named_strategy(self, kind: FailureKind) -> None:
        assert recovery_strategy(kind) in set(RecoveryStrategy)

    def test_an_unknown_kind_never_auto_reopens(self) -> None:
        """A kind this build does not know is HALTed, never retried — the safe default."""
        assert recovery_strategy("some_kind_from_a_newer_build") is RecoveryStrategy.HALT
        assert recovery_strategy("") is RecoveryStrategy.HALT


class TestTheOneWayInvariant:
    """Everything the sweep retries is environmental; never the reverse (BLUEPRINT §4)."""

    def test_every_retried_kind_is_environmental(self) -> None:
        retried = {kind for kind, recovery in RECOVERY.items() if recovery.strategy is RecoveryStrategy.RETRY}
        assert retried <= {kind for kind, recovery in RECOVERY.items() if recovery.environmental}

    def test_the_reverse_does_not_hold(self) -> None:
        """LEASE_LOST is environmental yet must not be reopened: a failed one already spent its lease-loss parks."""
        assert is_environmental(FailureKind.LEASE_LOST)
        assert recovery_strategy(FailureKind.LEASE_LOST) is RecoveryStrategy.HALT


class TestTheEnvironmentalAxisIsUnmoved:
    def test_the_column_matches_the_pre_table_set(self) -> None:
        environmental = {kind for kind, recovery in RECOVERY.items() if recovery.environmental}
        assert environmental == _ENVIRONMENTAL_BEFORE | _ENVIRONMENTAL_ADDED

    @pytest.mark.parametrize("kind", sorted(_ENVIRONMENTAL_BEFORE))
    def test_is_environmental_still_answers_for_each(self, kind: str) -> None:
        assert is_environmental(kind)

    def test_an_unclassified_failure_is_not_environmental(self) -> None:
        assert not is_environmental(FailureKind.UNCLASSIFIED)


class TestStrategyOfARealErrorString:
    """The differential: the strategy a real error resolves to matches the deleted text predicate.

    Both corpora are the ones ``tests/test_failure_signatures.py`` used to assert ``is_transient_failure``
    against, so a drift between the old predicate and the new table shows up here rather than in
    production.
    """

    @pytest.mark.parametrize(
        "error",
        [
            "outage_death: connection refused",
            "provision_failed: db import returned 0 rows",
            "result_error: no terminal ResultMessage — the run ended without completing",
            "result_error: subtype=error_during_execution — api_error_status=529",
            "landing_unverified: no new commit on the branch",
            "Unable to connect to API",
            "API Error: connection reset by peer",
            "RESULT_ERROR: NO TERMINAL RESULTMESSAGE",
        ],
    )
    def test_an_interrupted_run_is_retried(self, error: str) -> None:
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.RETRY

    @pytest.mark.parametrize(
        "error",
        [
            "AssertionError: expected 3 got 4",
            "test_widget_renders FAILED: ValueError",
            "stuck_loop: turns ceiling exceeded",
            "Added API Error handling and retries",
            "",
            "cancelled: operator stopped the run",
            "lease_expired: lease held by worker-3 expired without a heartbeat and was reaped",
            "missing required evidence for phase 'coding': result must include one of [files_modified]",
            "Agent result contains unexpected keys: bogus",
            "review verdict recording refused: reviewer identity is a maker role",
        ],
    )
    def test_a_deterministic_failure_is_never_retried(self, error: str) -> None:
        assert recovery_strategy(classify_failure(error)) is not RecoveryStrategy.RETRY

    @pytest.mark.parametrize(
        "error",
        [
            "Traceback (most recent call last):\n  File ...\nException: boom",
            "ProcessError: the agent process exited with code 1",
        ],
    )
    def test_a_harness_crash_is_retried(self, error: str) -> None:
        """The evidence: environmental by classification, dropped by the old text predicate.

        This is the corpus ``tests/test_failure_signatures.py`` asserted ``is_transient_failure``
        against before an earlier change deleted that predicate. It is carried here, end to end from the error
        string, because the strategy — not the phrase table — is now what decides a requeue, and
        it covers BOTH markers: the earlier version exercised only the raw traceback, so a
        regression in the ``processerror`` half would not have been caught.
        """
        assert classify_failure(error) == FailureKind.HARNESS_CRASH
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.RETRY

    def test_a_control_request_timeout_is_not_retried(self) -> None:
        """The SDK's control timeout arrives AS a traceback but is not the crash it dresses as.

        It sat in the corpus above, asserted ``HARNESS_CRASH`` and therefore RETRY, because that
        corpus predates the kind having a name. Retrying walks straight back into the same
        session-start deadline, so the named kind HALTs, and the raw-traceback and ``processerror`` halves of
        the crash corpus above keep their retry.
        """
        error = "Traceback (most recent call last):\nException: Control request timeout: initialize"

        assert classify_failure(error) == FailureKind.HARNESS_CONTROL_TIMEOUT
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.HALT

    def test_an_api_error_with_a_connection_phrase_is_an_outage(self) -> None:
        """Classification reads the co-occurrence rule, so the router does not lose this outage class."""
        assert classify_failure("API Error: connection reset by peer") == FailureKind.OUTAGE

    def test_an_api_error_in_ordinary_prose_is_not_an_outage(self) -> None:
        assert classify_failure("Added API Error handling and retries") == FailureKind.UNCLASSIFIED


class TestCorrectableFailures:
    """Every kind whose failure a bounded correction can address is named CORRECTIVE_RETRY.

    The set must cover every error the sweep's corrective handlers accept, or the refactor silently
    removes a retry those failures earn today.
    """

    @pytest.mark.parametrize(
        "error",
        [
            "no_result_envelope: agent produced no JSON result envelope; refusing to record success",
            "missing required evidence for phase 'coding': result must include one of [files_modified]",
            "Agent result contains unexpected keys: bogus",
            "Agent result is not valid JSON",
            "Agent result must be a JSON object",
            "agent_harness_provider='anthropic' is not valid under agent_harness='pydantic_ai'",
        ],
    )
    def test_a_correctable_failure_is_named_corrective_retry(self, error: str) -> None:
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.CORRECTIVE_RETRY

    def test_a_withheld_verdict_shares_the_kind_but_not_the_correction(self) -> None:
        """The kind says a correction MAY apply; the sweep's own predicate decides whether it does.

        A verdict a gate withheld is a judgement to surface, so ``_corrective_note`` declines it and
        the router escalates — pinned end-to-end in ``tests/teatree_loop/test_transient_requeue.py``.
        """
        assert classify_failure("review verdict recording refused: reviewer identity is a maker role") == (
            FailureKind.RECORDING_REFUSED
        )

    def test_a_refused_owner_card_is_a_correctable_schema_error(self) -> None:
        error = validate_result_keys(owner_stop("Is widget_count ready for ticket 104?") | {"summary": "x"})
        assert "internal shorthand" in error
        assert classify_failure(error) == FailureKind.RESULT_SCHEMA_INVALID
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.CORRECTIVE_RETRY
        assert classify_failure("") == FailureKind.UNRECORDED

    @pytest.mark.parametrize(
        "detail",
        [
            "criteria 1 of ticket 2 are ungraded",
            "your verdict is merge_safe but you graded criteria 1 FAIL",
            "a returned grade is malformed",
        ],
    )
    def test_refused_rubric_grades_are_correctable_schema_errors(self, detail: str) -> None:
        error = f"{MALFORMED_RUBRIC_GRADES_PREFIX}{detail}"
        assert classify_failure(error) == FailureKind.RESULT_SCHEMA_INVALID
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.CORRECTIVE_RETRY

    @pytest.mark.parametrize("quoted_prefix", ["limit_parked:", PLAN_STALE_PREFIX])
    def test_a_refused_owner_card_quoting_another_matchers_phrase_is_still_a_schema_error(
        self, quoted_prefix: str
    ) -> None:
        options = [
            {"label": f"{quoted_prefix}{'x' * 40}", "description": "I go ahead.", "recommended": True},
            {"label": "No", "description": "I leave it as it is."},
        ]
        card = {"why": OWNER_CARD.why, "blocker": OWNER_CARD.blocker, "options": options}
        error = validate_result_keys(owner_stop("Is the budget approved?") | {"user_input_card": card, "summary": "x"})
        assert quoted_prefix in error
        assert classify_failure(error) == FailureKind.RESULT_SCHEMA_INVALID

    @pytest.mark.parametrize(
        "prefix",
        [
            OWNER_STOP_REFUSAL_PREFIX,
            MALFORMED_FIX_RECORD_PREFIX,
            MALFORMED_RUBRIC_GRADES_PREFIX,
            MALFORMED_TICKET_SWEEP_PREFIX,
            SWEEP_PROPOSALS_REFUSAL_PREFIX,
            REVIEW_CONTEXT_REFUSAL_PREFIX,
            ANTI_VACUITY_REFUSAL_PREFIX,
        ],
    )
    def test_every_recorder_refusal_prefix_earns_the_corrective_retry(self, prefix: str) -> None:
        error = f"{prefix}something is wrong"
        assert is_recorder_refusal(error)
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.CORRECTIVE_RETRY


class TestAProviderBudgetStopIsNamed:
    """A metered router refusing on its spend limit: parked, it is a window; recorded FAILED, a drained credential."""

    def test_a_terminal_budget_stop_is_an_exhausted_credential_that_halts(self) -> None:
        error = "provider_budget: insufficient_user_quota — metered provider spend limit reached"
        assert classify_failure(error) == FailureKind.CREDENTIAL_EXHAUSTED
        assert recovery_strategy(classify_failure(error)) is RecoveryStrategy.HALT

    def test_a_parked_budget_stop_is_a_usage_limit_park(self) -> None:
        error = "limit_parked: provider_budget: token cycle spend limit reached — metered provider spend limit reached"
        assert classify_failure(error) == FailureKind.USAGE_LIMIT_PARKED


class TestAFullSlotPoolIsNotAUsageWindow:
    def test_a_park_that_waits_for_a_sandbox_slot_is_named_for_that(self) -> None:
        error = "limit_parked: no idle sandbox slot for the launcher (exit 75)"
        assert classify_failure(error) == FailureKind.NO_SANDBOX_SLOT
        assert FailureKind.NO_SANDBOX_SLOT.label == "Waiting for a sandbox slot"

    def test_a_real_usage_window_park_keeps_its_kind(self) -> None:
        assert classify_failure("limit_parked: the 5h window is used up") == FailureKind.USAGE_LIMIT_PARKED


class TestAnAdmissionHoldIsNamed:
    @pytest.mark.parametrize(
        "reason",
        [
            "measured occupancy bound reached (4)",
            "measured occupancy 4 at/over bound 4",
            "measured seat unavailable (4)",
            "its ticket's checkout is held by session:live",
            "admission blocked: this worker is quiescing for a rolling deploy",
            "yield collapsed (1/12 terminal tasks completed)",
            "not claimable: Can't switch from state 'cancelled' using method 'claim'",
            "no coding-phase seat: already dispatched this window, or a racer took the last one",
        ],
    )
    def test_a_hold_is_an_environmental_halt_of_its_own_kind(self, reason: str) -> None:
        kind = classify_failure(f"{ADMISSION_HELD_PREFIX}{reason}")

        assert kind == FailureKind.ADMISSION_HELD
        assert is_environmental(kind)
        assert recovery_strategy(kind) is RecoveryStrategy.HALT

    def test_a_hold_that_quotes_a_full_slot_pool_stays_a_slot_wait(self) -> None:
        error = f"{ADMISSION_HELD_PREFIX}no idle sandbox slot under /run/factory-agent-run-sockets"
        assert classify_failure(error) == FailureKind.NO_SANDBOX_SLOT


class TestEveryParkPrefixIsNamed:
    @pytest.mark.parametrize(
        ("error", "kind", "environmental"),
        [
            (
                f"{CHECKOUT_PARKED_PREFIX}Checkout /w/t is already occupied by task:161, lease expires 10:00",
                FailureKind.CHECKOUT_PARKED,
                True,
            ),
            (
                f"{CHECKOUT_PARKED_PREFIX}checkout /w/t process table unavailable: containerised",
                FailureKind.CHECKOUT_PARKED,
                True,
            ),
            (f"{OPERATOR_PAUSED_PREFIX}paused by the operator", FailureKind.OPERATOR_PAUSED, False),
            (
                f"{REVIEW_HELD_PREFIX}the review of acme/app#7 waits because the checkout and the forge disagree",
                FailureKind.REVIEW_HELD,
                True,
            ),
            (
                f"the checkout /w/t stays at 2a2a2a2a2a2a while the open merge request is at 1a1a1a1a1a1a: "
                f"{CHECKOUT_AHEAD_OF_ITS_REQUEST}",
                FailureKind.REVIEW_HELD,
                True,
            ),
            (
                f"{WINDOW_HELD_PREFIX}run e2e for ticket 7 not before 2026-11-24T08:00+01:00",
                FailureKind.WINDOW_HELD,
                True,
            ),
        ],
    )
    def test_a_park_is_a_halt_of_its_own_kind(self, error: str, kind: FailureKind, *, environmental: bool) -> None:
        assert classify_failure(error) == kind
        assert is_environmental(kind) is environmental
        assert recovery_strategy(kind) is RecoveryStrategy.HALT

    @pytest.mark.parametrize(
        "prefix",
        [
            ADMISSION_HELD_PREFIX,
            CHECKOUT_PARKED_PREFIX,
            LEASE_LAPSED_PREFIX,
            OPERATOR_PAUSED_PREFIX,
            OUTAGE_PREFIX,
            REVIEW_HELD_PREFIX,
            WINDOW_HELD_PREFIX,
        ],
    )
    def test_the_prefix_is_written_in_one_module(self, prefix: str) -> None:
        src = Path(__file__).resolve().parents[3] / "src" / "teatree"
        homes = sorted(
            str(path.relative_to(src))
            for path in src.rglob("*.py")
            if "migrations" not in path.parts
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(prefix.strip())
        )

        assert homes == [str(Path(task_failure_taxonomy.__file__).relative_to(src))]


class TestALeakBlockIsNeverRetried:
    """A leak block's context must never be re-sent, whatever kind the reason resolves to."""

    def test_a_leak_block_halts(self) -> None:
        reason = LimitMatch(phrase="guardrail_blocked", cause=LimitCause.LEAK_BLOCKED).as_reason()
        assert recovery_strategy(classify_failure(reason)) is RecoveryStrategy.HALT

    def test_an_egress_block_halts(self) -> None:
        reason = LimitMatch(phrase="egress_blocked", cause=LimitCause.LEAK_BLOCKED).as_reason()
        assert recovery_strategy(classify_failure(reason)) is RecoveryStrategy.HALT


class TestResumeRefusalPrefix:
    @pytest.mark.parametrize(
        ("prefix", "expected"),
        [
            ("landing_unverified:", FailureKind.LANDING_UNVERIFIED),
            ("provision_failed:", FailureKind.PROVISION_FAILED),
        ],
    )
    def test_quoted_refusal_does_not_reclassify_a_different_failure(self, prefix: str, expected: str) -> None:
        reason = f"{prefix} detail quoted the resumed conversation ended without taking a turn"
        assert classify_failure(reason) == expected


class TestARowRecordedByTheRemovedSweepGateStaysRetried:
    """Attempts stored with this prefix are classified on read, so dropping the matcher would turn them into a HALT."""

    def test_the_stored_prefix_is_retried_not_halted(self) -> None:
        reason = "sweep_unpinned: no revert-sweep receipt for src/teatree/core/merge/x.py"

        assert classify_failure(reason) == FailureKind.LANDING_UNVERIFIED
        assert recovery_strategy(classify_failure(reason)) is RecoveryStrategy.RETRY


class TestThePlanGateRefusalIsNamed:
    """The refusal was ``unclassified``, so no recovery mechanism could see it."""

    def test_the_gates_own_prefix_classifies_as_plan_missing(self) -> None:
        """The drift detector: ``_MATCHERS`` spells the prefix literally, like its siblings."""
        assert classify_failure(f"{PLAN_MISSING_PREFIX}refusing to dispatch t3:coder for ticket 7 (coding)") == (
            FailureKind.PLAN_MISSING
        )

    def test_it_is_never_auto_reopened(self) -> None:
        """Re-running the SAME implementing phase reproduces it; the remedy is a different phase."""
        assert recovery_strategy(FailureKind.PLAN_MISSING) is RecoveryStrategy.HALT

    def test_it_is_not_environmental(self) -> None:
        assert is_environmental(FailureKind.PLAN_MISSING) is False


class TestAStalePlanRefusalIsNamed:
    _REFUSAL = (
        'Traceback (most recent call last):\n  File "tasks.py", line 141\n'
        "NoCurrentPlanError: Refusing to advance ticket 7 to CODED — its latest plan is not adequate."
    )

    def test_the_recorders_prefix_classifies_as_plan_stale_ahead_of_the_traceback(self) -> None:
        assert classify_failure(f"{PLAN_STALE_PREFIX}{self._REFUSAL}") == FailureKind.PLAN_STALE

    def test_the_plan_gate_keeps_priority_when_its_error_quotes_an_owner_stop_refusal(self) -> None:
        assert classify_failure(f"{PLAN_STALE_PREFIX}{OWNER_STOP_REFUSAL_PREFIX}quoted") == FailureKind.PLAN_STALE

    def test_the_same_traceback_without_the_prefix_is_still_a_harness_crash(self) -> None:
        assert classify_failure(self._REFUSAL) == FailureKind.HARNESS_CRASH

    def test_it_halts_as_an_environmental_non_repair_kind(self) -> None:
        assert recovery_strategy(FailureKind.PLAN_STALE) is RecoveryStrategy.HALT
        assert is_environmental(FailureKind.PLAN_STALE) is True
        assert FailureKind.PLAN_STALE in NON_REPAIR_KINDS


class TestTheUnrecordableReviewRefusalIsNamed:
    """The refusal was ``unclassified``, so nothing could recover from it.

    ``stall_kinds`` drops an UNNAMED kind, so the re-dispatch budget never saw two in a row.
    """

    _REFUSAL = (
        f"{REVIEW_UNRECORDABLE_PREFIX}refusing to dispatch the reviewer for souliane/teatree#4225 — "
        "no pull request head is recorded for it"
    )

    def test_the_gates_own_prefix_classifies_as_review_unrecordable(self) -> None:
        assert classify_failure(self._REFUSAL) == FailureKind.REVIEW_UNRECORDABLE

    def test_the_recorders_post_hoc_refusal_classifies_identically(self) -> None:
        """One defect, one name: the mid-run stamp race still records through the recorder."""
        post_hoc = (
            f"{REVIEW_UNRECORDABLE_PREFIX}review verdict cannot be persisted: this review is answerable "
            "for souliane/teatree#4225 but no pull request head is recorded for it"
        )
        assert classify_failure(post_hoc) == FailureKind.REVIEW_UNRECORDABLE

    def test_it_is_never_auto_reopened(self) -> None:
        """Nothing a reviewer does supplies a head it was never given, so a retry hits the same wall."""
        assert recovery_strategy(FailureKind.REVIEW_UNRECORDABLE) is RecoveryStrategy.HALT

    def test_it_is_not_environmental(self) -> None:
        assert is_environmental(FailureKind.REVIEW_UNRECORDABLE) is False

    def test_two_consecutive_refusals_reach_the_stall_check(self) -> None:
        """The whole point of naming it: an UNNAMED kind is dropped, so the budget never halted."""
        kinds = [FailureKind.REVIEW_UNRECORDABLE, FailureKind.REVIEW_UNRECORDABLE]
        assert stall_kinds(kinds) == kinds


class TestACliTooOldForTheConfiguredModelIsNamed:
    """A fallback forced by an outdated CLI is named, never a silent success."""

    _REASON = (
        f"{CLI_TOO_OLD_PREFIX}claude-opus-5-5 refused this Claude Code build; claude-sonnet-5 served the run"
        " — Switched to Sonnet 5 because claude-opus-5-5 returned an error that could not be retried (400"
        ' {"type":"error","error":{"type":"invalid_request_error","message":"Claude Code 2.1.277 does not'
        ' support this model; version 2.1.280 or newer is required.","details":{"error_code":'
        '"claude_code_version_too_old"}}})'
    )

    def test_the_stamped_prefix_classifies_as_its_own_kind(self) -> None:
        assert classify_failure(self._REASON) == FailureKind.CLI_TOO_OLD_FOR_MODEL

    def test_it_halts_because_only_a_redeploy_clears_it(self) -> None:
        assert recovery_strategy(FailureKind.CLI_TOO_OLD_FOR_MODEL) is RecoveryStrategy.HALT

    def test_it_is_not_environmental_because_it_never_clears_on_its_own(self) -> None:
        assert is_environmental(FailureKind.CLI_TOO_OLD_FOR_MODEL) is False

    def test_two_consecutive_ones_reach_the_stall_check(self) -> None:
        kinds = [FailureKind.CLI_TOO_OLD_FOR_MODEL, FailureKind.CLI_TOO_OLD_FOR_MODEL]
        assert stall_kinds(kinds) == kinds


class TestTheClosedIssueRefusalIsNamed:
    """The refusal needs a NAME so the redispatch sweep can HALT on it.

    Left ``unclassified`` it would be indistinguishable from any other unnamed
    failure, and the sweep would keep re-offering a ticket whose issue the owner
    already closed — the ten-cycle loop this gate exists to stop.
    """

    def test_the_gates_own_prefix_classifies_as_issue_closed(self) -> None:
        reason = f"{ISSUE_CLOSED_PREFIX}refusing to dispatch t3:coder for ticket 7 (coding)"
        assert classify_failure(reason) == FailureKind.ISSUE_CLOSED

    def test_it_is_never_auto_reopened(self) -> None:
        """The remedy is a DECISION (reopen or ignore), and the tick is already taking it."""
        assert recovery_strategy(FailureKind.ISSUE_CLOSED) is RecoveryStrategy.HALT

    def test_it_is_not_environmental(self) -> None:
        assert is_environmental(FailureKind.ISSUE_CLOSED) is False

    def test_it_is_not_causeless_so_a_repeat_is_a_real_stall(self) -> None:
        """It names a specific cause, so two of them ARE one defect recurring."""
        assert is_causeless(FailureKind.ISSUE_CLOSED) is False
        assert stall_kinds([FailureKind.ISSUE_CLOSED, FailureKind.ISSUE_CLOSED]) == [
            FailureKind.ISSUE_CLOSED,
            FailureKind.ISSUE_CLOSED,
        ]


class TestAMovedPrHeadIsItsOwnNamedCause:
    """Two legitimate pushes are two pushes, never one recurring defect.

    The refusal masks its SHAs, so every moved head fingerprints identically — which is
    how a refused verdict becomes a permanently parked phase.
    """

    _REASON = f"{HEAD_SUPERSEDED_PREFIX}souliane/teatree#4716 advanced from bf526560 to 21023d20"

    def test_the_reason_classifies_as_head_superseded(self) -> None:
        assert classify_failure(self._REASON) == FailureKind.HEAD_SUPERSEDED

    def test_the_generic_superseded_name_does_not_claim_it(self) -> None:
        # The reasons are matched by CONTAINMENT and "head_superseded: " contains
        # "superseded: ", so matcher ORDER is the whole guard here.
        assert classify_failure(f"{SUPERSEDED_PREFIX}ticket reworked") == FailureKind.SUPERSEDED
        assert classify_failure(self._REASON) != FailureKind.SUPERSEDED

    def test_it_never_reopens_the_task_that_pinned_the_old_head(self) -> None:
        assert recovery_strategy(FailureKind.HEAD_SUPERSEDED) is RecoveryStrategy.HALT

    def test_it_is_environmental_because_nothing_about_the_work_is_at_fault(self) -> None:
        assert is_environmental(FailureKind.HEAD_SUPERSEDED)
        assert FailureKind.HEAD_SUPERSEDED in RECOVERY

    def test_two_moved_heads_are_dropped_from_the_fingerprint_stall(self) -> None:
        fingerprint = "b0dff8325c76"
        pairs = [(FailureKind.HEAD_SUPERSEDED, fingerprint), (FailureKind.HEAD_SUPERSEDED, fingerprint)]

        assert stall_fingerprints(pairs) == []

    def test_two_moved_heads_are_dropped_from_the_named_cause_stall(self) -> None:
        assert stall_kinds([FailureKind.HEAD_SUPERSEDED, FailureKind.HEAD_SUPERSEDED]) == []

    def test_a_genuinely_repeating_defect_still_counts(self) -> None:
        # The control: the stall detector must not read as "nothing ever stalls".
        pairs = [(FailureKind.LANDING_UNVERIFIED, "aaaa"), (FailureKind.LANDING_UNVERIFIED, "aaaa")]

        assert stall_fingerprints(pairs) == ["aaaa", "aaaa"]

    def test_nit_publication_head_move_uses_the_same_fresh_head_path(self) -> None:
        assert classify_failure("NIT review head moved before publication") == FailureKind.HEAD_SUPERSEDED

    def test_comment_check_refusal_is_a_correctable_recording_refusal(self) -> None:
        kind = classify_failure("comment check — comment lacks an exact source line")
        assert kind == FailureKind.RECORDING_REFUSED
        assert recovery_strategy(kind) is RecoveryStrategy.CORRECTIVE_RETRY


class TestAReturnedVenueLimitIsNamed:
    """A reviewer that cannot read the evidence from its venue refused nothing: no gate said no."""

    def test_a_returned_venue_limit_is_the_venue_limit_kind(self) -> None:
        assert classify_failure(f"{VENUE_LIMIT_PREFIX}the CI logs cannot be read") == FailureKind.VENUE_LIMIT

    @pytest.mark.parametrize(
        "refusal",
        [
            "review_venue_limit requires nonempty limits",
            "review_venue_limit requires a venue-limit phase without review_verdict",
        ],
    )
    def test_a_malformed_venue_limit_is_not_one(self, refusal: str) -> None:
        assert classify_failure(refusal) != FailureKind.VENUE_LIMIT

    def test_the_wrong_head_retry_keeps_its_recording_refusal_name(self) -> None:
        error = f"{WRONG_HEAD_RETRY_PREFIX}0a1b2c; checkout resolved to 3d4e5f: the checkout moved"

        assert classify_failure(error) == FailureKind.RECORDING_REFUSED

    def test_the_sweep_reopens_it_and_two_in_a_row_are_a_named_stall(self) -> None:
        kind = FailureKind.VENUE_LIMIT

        assert recovery_strategy(kind) is RecoveryStrategy.CORRECTIVE_RETRY
        assert is_environmental(kind) is False
        assert stall_kinds([kind, kind]) == [kind, kind]


_KILLED_AT_SESSION_START = """Traceback (most recent call last):
  File "/src/vendor/teatree/src/teatree/agents/runner.py", line 343, in _run_ready_agent
    outcome = asyncio.run(
  File "/src/vendor/teatree/src/teatree/agents/runner_heartbeat.py", line 287, in drive_with_heartbeat
    harness.open(options) as session,
  File "/venv/site-packages/claude_agent_sdk/_internal/query.py", line 744, in _send_control_request
    raise result
  File "/venv/site-packages/claude_agent_sdk/_internal/transport/subprocess_cli.py", line 1162, in _read_messages_impl
    raise self._exit_error
claude_agent_sdk._errors.ProcessError: Command failed with exit code {code} (exit code: {code})
Error output: Check stderr output for details
"""

_MISSING_CONVERSATION = """Traceback (most recent call last):
  File "/venv/site-packages/claude_agent_sdk/_internal/transport/subprocess_cli.py", line 1162, in _read_messages_impl
    raise self._exit_error
claude_agent_sdk._errors.ProcessError: Command failed with exit code 1 (exit code: 1)
Error output: Check stderr output for details

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "/venv/site-packages/claude_agent_sdk/_internal/query.py", line 744, in _send_control_request
    raise result
claude_agent_sdk._errors.ResultError: Claude Code returned an error result: \
No conversation found with session ID: 01a1c89a (exit code: 1)
"""


class TestARunInterruptedFromOutside:
    """A run whose child was killed by a signal it did not send itself — a deploy, a sibling's cleanup.

    The SDK reports it as a ``ProcessError`` with a negative exit code. Nothing about the work, the
    route candidate or the plan failed, so it must not read as a harness crash that burns the route
    and the phase budget.
    """

    @pytest.mark.parametrize("code", ["-15", "-9"])
    def test_a_killed_child_names_its_own_kind(self, code: str) -> None:
        assert classify_failure(_KILLED_AT_SESSION_START.format(code=code)) == FailureKind.INTERRUPTED

    def test_the_bare_sdk_line_names_it_too(self) -> None:
        assert classify_failure("ProcessError: Command failed with exit code -15") == FailureKind.INTERRUPTED

    @pytest.mark.parametrize(("name", "code"), [("SIGTERM", "-15"), ("SIGKILL", "-9")])
    def test_a_kill_named_by_its_signal_names_its_own_kind(self, name: str, code: str) -> None:
        named = _KILLED_AT_SESSION_START.format(code=code).replace(
            f"Command failed with exit code {code} ", f"Command killed by {name} "
        )
        assert classify_failure(named) == FailureKind.INTERRUPTED

    @pytest.mark.parametrize("code", [-15, -9])
    def test_the_crash_report_of_a_killed_child_names_its_own_kind(self, code: int) -> None:
        report = (
            'Traceback (most recent call last):\n  File "runner.py", line 1, in run\n'
            f"claude_agent_sdk._errors.ProcessError: {exit_in_words(code)} (exit code: {code})\n"
            "Error output: the process wrote no error output"
        )
        assert classify_failure(report) == FailureKind.INTERRUPTED

    def test_a_crash_report_whose_child_output_quotes_a_kill_stays_a_harness_crash(self) -> None:
        report = (
            'Traceback (most recent call last):\n  File "runner.py", line 1, in run\n'
            f"claude_agent_sdk._errors.ProcessError: {exit_in_words(1)} (exit code: 1)\n"
            "Error output: ProcessError: Command killed by SIGKILL"
        )
        assert classify_failure(report) == FailureKind.HARNESS_CRASH

    @pytest.mark.parametrize(
        "error",
        [
            _MISSING_CONVERSATION,
            _KILLED_AT_SESSION_START.format(code="1"),
            "ProcessError: the agent process exited with code 1",
            "Traceback (most recent call last):\n  File ...\nException: boom",
        ],
    )
    def test_a_crash_with_a_real_exit_code_stays_a_harness_crash(self, error: str) -> None:
        assert classify_failure(error) == FailureKind.HARNESS_CRASH

    def test_an_earlier_named_cause_keeps_its_kind(self) -> None:
        quoted = f"cancelled: operator stopped it ({_KILLED_AT_SESSION_START.format(code='-15')})"
        assert classify_failure(quoted) == FailureKind.CANCELLED

    def test_it_is_retried_on_a_bounded_budget_of_its_own(self) -> None:
        recovery = RECOVERY[FailureKind.INTERRUPTED]

        assert recovery.strategy is RecoveryStrategy.RETRY
        assert recovery.retries is not None
        assert recovery.retries >= 1

    def test_it_is_environmental(self) -> None:
        assert is_environmental(FailureKind.INTERRUPTED)

    def test_it_still_counts_as_a_harness_fault_for_health_and_the_critic_re_arm(self) -> None:
        assert is_harness_fault(FailureKind.INTERRUPTED)

    def test_two_of_them_are_one_interruption_repeated_not_a_stall(self) -> None:
        fingerprint = "c0ffee"
        pairs = [(FailureKind.INTERRUPTED, fingerprint), (FailureKind.INTERRUPTED, fingerprint)]

        assert stall_fingerprints(pairs) == []
        assert stall_kinds([FailureKind.INTERRUPTED, FailureKind.INTERRUPTED]) == []
