"""Named failure kinds for a FAILED task — why it failed, not why it was scheduled.

``Task.execution_reason`` says why a task was DISPATCHED ("Auto-scheduled self-PR review
…"). This module says why it FAILED, so an operator can tell a genuine review defect
from a lost lease, a bad harness pin, or an exhausted credential. It extends
:mod:`teatree.agents.runner_failure_taxonomy`, which names a terminal run's outcome.
Every reason resolves to a NAME here, including the two names that exist to make a gap
visible: :attr:`FailureKind.UNRECORDED` (a failure path that stored nothing) and
:attr:`FailureKind.UNCLASSIFIED` (a real reason this vocabulary has no name for yet).

Both functions are pure functions of the recorded reason string, so the vocabulary is
testable without a task, a harness, or a database.

One table, two columns ---------------------------------------------- :data:`RECOVERY` maps
every kind to a :class:`Recovery` — what to DO about the failure (:class:`RecoveryStrategy`)
and whose fault it was (:func:`is_environmental`, the operator's diagnostic axis that makes a
review defect distinguishable from a harness fault on the card). Text markers feed
CLASSIFICATION only (:func:`classify_failure`); the strategy is a property of the kind.

The two columns stay distinct, and the invariant is one-way: everything the sweep retries is
environmental, never the reverse. :attr:`FailureKind.LEASE_LOST` is environmental (a concurrent
re-claim, not a defect in the diff) yet is HALTed: a run that loses its lease parks itself to
resume, so a failed one has spent its :data:`LEASE_LOSS_PARKS`. Collapsing
the columns would silently re-run one of them into a wall.

A third axis: causeless
-----------------------------------------------
:func:`is_causeless` answers a third question — "did this failure name a cause at all?".
A run that emitted no envelope, or that was cut off at its runtime ceiling, reported
NOTHING about why the work is unfinished, so two of them are one silence repeated rather
than one defect recurring. Feeding that to the repair loop's two-consecutive-identical
stall check makes "we learned nothing, twice" indistinguishable from "one defect recurred
twice" — and the corrective retry the loop itself schedules supplies the second strike, so
the halt is manufactured rather than observed. :func:`.failure_stalls.stall_fingerprints` therefore drops
them from the stall comparison; the attempt still burns iteration budget and still
escalates at the cap.

A fourth axis: harness fault
----------------------------
:func:`is_harness_fault` answers "did the harness even get the work running?". It feeds
:mod:`teatree.core.factory.operational_health`, which trips RED on a RUN of them (one is
noise, a run of them is a factory that dispatches and completes nothing), and
:class:`~teatree.core.models.critic_dispatch.CriticDispatch`, which re-arms a spent
merge-critic claim only when every attempt it spent was one. It is
NOT :func:`is_environmental` — :attr:`FailureKind.HARNESS_CONTROL_TIMEOUT` is a defect in
a path teatree owns, and calling it weather lets tasks die unattended.

Membership is decided by that absence-of-a-cause test, NOT by whether the recorded text
happens to repeat: ``no_result_envelope`` is a module constant
(:data:`teatree.agents.envelope_refusal.NO_ENVELOPE_ERROR`), so it always self-collides on
the fingerprint, but ``runtime_ceiling``'s reason interpolates the breach (``ran 3601s``
vs ``ran 3722s`` fingerprint differently) and so does NOT collide by construction — for it,
the KIND-level drop in :func:`.failure_stalls.stall_kinds` is what does the work, and the fingerprint
side is only sometimes redundant with it.

Deliberately NARROWER than :data:`.failure_stalls._UNNAMED`, the other set
:func:`.failure_stalls.stall_kinds` drops: those
two kinds fail to name a cause because classification could not place a reason that IS
there, so the text still carries the
defect and the fingerprint check discriminates it (``UNRECORDED`` is the one exception —
its text is blank by definition, so its fingerprint is empty and already dropped by the
existing empty-fingerprint guard). A causeless kind's reason, in contrast, IS the reason —
there is no defect-specific text underneath it for a check to discriminate.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from django.db import models

if TYPE_CHECKING:
    from django.db.models import QuerySet

from teatree.failure_signatures import (
    CAPABILITY_MISSING_MARKER,
    HARNESS_CRASH_MARKERS,
    cli_crash_words,
    outage_signature_in_text,
)
from teatree.llm.anthropic_limits import LOGIN_NOT_ALLOWED_MARKER

# Recovery summary marker read by doctor duplicate-execution and skill-gap checks.
NOOP_OVER_COMPLETED_MARKER = "the row had already completed — "
INTERRUPTION_SUMMARY_PREFIX = "Run interrupted: "
CLAIM_MOVED_ON_MARKER = " — the claim had moved on"
ROW_LEFT_ALONE_SUFFIX = ", so the row was left alone"

# Task failures remain current for this interval; board and incident ledger share the cutoff.
STALE_ERROR_AFTER = timedelta(days=2)

#: Prefix a lease-reaper failure carries, so the reaped row names its own cause.
LEASE_EXPIRED_PREFIX = "lease_expired: "

#: Prefix an operator-initiated cancellation carries.
CANCELLED_PREFIX = "cancelled: "

#: Prefix a task cancelled because its ticket was reworked carries.
SUPERSEDED_PREFIX = "superseded: "

#: Why a due task holds no seat and no claim: an admission refusal, a held checkout, a skipped execution job.
ADMISSION_HELD_PREFIX = "admission_held: "
#: A checkout fence's park: a scheduling event like a limit park, never a usage window.
CHECKOUT_PARKED_PREFIX = "checkout_parked: "
OPERATOR_PAUSED_PREFIX = "operator_paused: "
#: An own-PR review held before its harness opened because its checkout and the forge disagree on the head.
REVIEW_HELD_PREFIX = "review_held: "
#: Why a run does not open on a checkout ahead of its open merge request; a refusal that could not park keeps the name.
CHECKOUT_AHEAD_OF_ITS_REQUEST = "it holds commits that no remote has and the merge request head does not contain"
#: A run held until its target's open window.
WINDOW_HELD_PREFIX = "window_held: "
#: A completion that asked for more git than its write transaction reads ahead; retried like a transient lock failure.
GIT_READS_UNSETTLED_PREFIX = "git_reads_unsettled: "
OUTAGE_PREFIX = "outage_death:"

#: Prefix an agent-initiated failure that named no cause of its own carries.
AGENT_ABANDONED_PREFIX = "agent_abandoned: "

#: Prefix a review refused for a pull request with no recorded head carries — written by
#: both the pre-dispatch gate and the post-hoc recorder, so one defect keeps one name.
REVIEW_UNRECORDABLE_PREFIX = "review_unrecordable: "

#: What a recorded reason carries when the run's own CONVERSATION ran out rather than the work
#: failing: Claude Code reached for a compaction teatree blocks, or the context window had no room
#: left. The runner stamps its reasons FROM these, so the requeue decision in ``conversation_end``
#: cannot drift from the wording it reads.
COMPACTION_BLOCKED_MARKER = "compaction_blocked: "
CONTEXT_EXHAUSTED_MARKER = "context_exhausted"

#: The prefix the runner stamps on a failed run's recorded reason, and the anchor the markers
#: above sit immediately behind. Shared so ``teatree.agents.runner_failure_taxonomy`` stamps the
#: exact token the requeue decision below reads back.
RESULT_ERROR_MARKER = "result_error:"
TEST_LOGIN_REFUSED_MARKER = "test_login_refused:"
RESUME_REFUSED_PHRASE = "the resumed conversation ended without taking a turn"
#: How the ``claude`` CLI refuses a ``--resume`` whose transcript its home does not hold.
MISSING_CONVERSATION_PHRASE = "no conversation found with session id"

#: Prefix a review refusal carries when the PR head advanced past the tree the review
#: was dispatched for, so the reviewer judged neither.
HEAD_SUPERSEDED_PREFIX = "head_superseded: "
WRONG_HEAD_RETRY_PREFIX = "review_wrong_head: "
VENUE_LIMIT_PREFIX = "review_venue_limit: "
VENUE_LIMITED = (VENUE_LIMIT_PREFIX, "No available harness among the candidates")
COMMENT_CHECK_PREFIX = "comment check — "
#: What a wording refusal adds when its text is held for the owner: no rewrite of it is asked of the agent.
HELD_FOR_THE_OWNER = "the text stays with the owner and is not to be reworded"
NIT_HEAD_MOVED = "NIT review head moved before publication"

#: Prefix a run carries when the CLI fell back because its build cannot serve the requested model.
CLI_TOO_OLD_PREFIX = "cli_too_old_for_model: "

#: Prefix a finished coding run carries when its CODED transition was refused for plan currency.
PLAN_STALE_PREFIX = "plan_stale: "

#: The producer and the recovery classifier share these prefixes so their wording cannot drift.
OWNER_STOP_REFUSAL_PREFIX = "owner stop card refused: "
#: How a gate's refusal to record a result starts; a reason that starts with it is that kind whatever it quotes.
RECORDING_REFUSED_PREFIX = "recording refused"
EVAL_MEASUREMENT_ABSENT_MARKER = "eval_measurement_absent:"
MALFORMED_FIX_RECORD_PREFIX = "malformed fix_record: "
MALFORMED_RUBRIC_GRADES_PREFIX = "malformed rubric_grades: "
MALFORMED_TICKET_SWEEP_PREFIX = "malformed ticket_sweep: "
SWEEP_PROPOSALS_REFUSAL_PREFIX = "sweep_proposals_refused: "
ANTI_VACUITY_REFUSAL_PREFIX = "anti-vacuity recording refused: "
MISSING_ANTI_VACUITY_REFUSAL = (
    f"{ANTI_VACUITY_REFUSAL_PREFIX}missing anti_vacuity (ac_coverage, and proven_tests or no_new_tests)"
)
#: Prefix the route recorder stamps on a candidate that refused the dispatch before any side effect, e.g. a harness with
#: no executable or a held login; matched first, so the refusal's own text cannot rename it.
HARNESS_REFUSED_PREFIX = "harness_refused: "
#: Prefix of a 401 after the run's own credential lease ended: the task resumes on a fresh lease and no route is held.
LEASE_LAPSED_PREFIX = "lease_lapsed: "
#: The SDK's text for a CLI child stopped by SIGTERM or SIGKILL it did not send itself (a deploy, a sibling's cleanup).
INTERRUPTED_MARKERS = (
    "processerror: command failed with exit code -15",
    "processerror: command failed with exit code -9",
    # The same kills once the crash report names the signal instead of the negative exit code.
    "processerror: command killed by sigterm",
    "processerror: command killed by sigkill",
)
#: What the sandbox client says when every slot is busy; a park or failure whose reason quotes it is a slot wait.
NO_SANDBOX_SLOT_TEXT = "no idle sandbox slot"

#: Reopens a run killed from outside gets; it spends no phase budget, so this is its only bound.
INTERRUPTED_RETRIES = 5
#: Reopens for a failure that clears by itself (an outage, a database lock, a checkpoint).
SELF_CLEARING_RETRIES = 5
#: Parks a run that keeps losing its lease takes inside the window before it fails and a person is asked.
LEASE_LOSS_PARKS = 5
#: The window one ticket phase's failures of a kind are counted over, for the retry bound and for the triage.
FAILURE_REPEAT_WINDOW = timedelta(hours=24)


class FailureKind(models.TextChoices):
    """The named cause of a FAILED task, stamped on the attempt that failed it."""

    UNRECORDED = "unrecorded", "No reason recorded"
    UNCLASSIFIED = "unclassified", "Unclassified"
    LEASE_LOST = "lease_lost", "Lease lost to another worker"
    LEASE_EXPIRED = "lease_expired", "Lease expired and was reaped"
    RUNTIME_CEILING = "runtime_ceiling", "Runtime ceiling exceeded"
    USAGE_LIMIT_PARKED = "usage_limit_parked", "Halted on a usage window"
    NO_SANDBOX_SLOT = "no_sandbox_slot", "Waiting for a sandbox slot"
    CHECKPOINT_INTERRUPTED = "checkpoint_interrupted", "Interrupted for a deploy checkpoint"
    CREDENTIAL_EXHAUSTED = "credential_exhausted", "Credentials exhausted"
    CREDENTIAL_MISSING = "credential_missing", "No credential configured"
    HARNESS_CONFIG_INVALID = "harness_config_invalid", "Invalid harness configuration"
    OVERLAY_UNKNOWN = "overlay_unknown", "Overlay not installed or misnamed"
    HARNESS_CRASH = "harness_crash", "Harness crashed"
    HARNESS_CONTROL_TIMEOUT = "harness_control_timeout", "Harness control request timed out"
    OUTAGE = "outage", "Network or API outage"
    RESULT_ERROR = "result_error", "Run ended without a clean result"
    RESUME_REFUSED = "resume_refused", "Resume ended without taking a turn"
    RESULT_SCHEMA_INVALID = "result_schema_invalid", "Result envelope violated the schema"
    PROVISION_FAILED = "provision_failed", "Worktree provisioning failed"
    LANDING_UNVERIFIED = "landing_unverified", "Work never landed"
    NO_RESULT_ENVELOPE = "no_result_envelope", "No result envelope produced"
    EVIDENCE_MISSING = "evidence_missing", "Required evidence missing"
    RECORDING_REFUSED = "recording_refused", "Recording refused by a gate"
    VENUE_LIMIT = "venue_limit", "Reviewer venue could not read the evidence"
    PLAN_MISSING = "plan_missing", "No plan recorded before an implementing dispatch"
    REVIEW_UNRECORDABLE = "review_unrecordable", "Review verdict could not be recorded"
    ISSUE_CLOSED = "issue_closed", "Issue already closed on the forge"
    CANCELLED = "cancelled", "Cancelled by an operator"
    SUPERSEDED = "superseded", "Superseded by rework"
    AGENT_ABANDONED = "agent_abandoned", "Agent failed the task without a reason"
    HEAD_SUPERSEDED = "head_superseded", "PR head advanced past the reviewed tree"
    CLI_TOO_OLD_FOR_MODEL = "cli_too_old_for_model", "Claude Code too old for the configured model"
    PLAN_STALE = "plan_stale", "Plan not current at the CODED transition"
    DATABASE_LOCKED = "database_locked", "Control database was locked past the wait"
    CONTEXT_EXHAUSTED = "context_exhausted", "Context window exhausted"
    CAPABILITY_MISSING = "capability_missing", "No identity may perform the action"
    HARNESS_REFUSED = "harness_refused", "Harness refused the dispatch before any side effect"
    INTERRUPTED = "interrupted", "Run interrupted from outside"
    TEST_LOGIN_REFUSED = "test_login_refused", "The target refused the login"
    ADMISSION_HELD = "admission_held", "Waiting for admission"
    CHECKOUT_PARKED = "checkout_parked", "Waiting for its checkout"
    OPERATOR_PAUSED = "operator_paused", "Paused by an operator"
    REVIEW_HELD = "review_held", "Review held until the checkout and the forge agree on the head"
    WINDOW_HELD = "window_held", "Held until the target's open window"


class RecoveryStrategy(StrEnum):
    """What a FAILED task of a given kind has earned — the recovery half of :data:`RECOVERY`."""

    RETRY = "retry"
    CORRECTIVE_RETRY = "corrective_retry"
    HALT = "halt_and_escalate"


HALT_STAMP = "[repair-halt-parked]"
#: Stamped onto ``execution_reason`` when a FAILED task is parked because a newer,
#: still-active sibling Task holds its ``(ticket, phase)``. The row stays
#: FAILED — the phase has not completed — and drops out of the scan, so the stale
#: predecessor neither escalates nor advances the ticket's FSM.
LIVE_SUCCESSOR_STAMP = "[superseded-parked]"
#: Stamped onto ``execution_reason`` when a review is parked because the PR advanced past
#: the head it was armed for. The row stays FAILED — no verdict landed — and drops
#: out of the scan, because the recovery is the fresh dispatch at the NEW head that the
#: sweep arms by itself, so a question would cost the owner one prompt per push.
SUPERSEDED_HEAD_STAMP = "[head-superseded-parked]"
_PARKED_STAMPS = (HALT_STAMP, LIVE_SUCCESSOR_STAMP, SUPERSEDED_HEAD_STAMP)


def unparked[T: "QuerySet"](tasks: T) -> T:
    """*tasks* without the rows a stamp took out of the transient requeue for good."""
    for stamp in _PARKED_STAMPS:
        tasks = tasks.exclude(execution_reason__contains=stamp)
    return tasks


@dataclass(frozen=True)
class Recovery:
    """One kind's row: what to do about it, and whose fault it was.

    ``retries`` bounds a RETRY kind per ticket phase inside :data:`FAILURE_REPEAT_WINDOW`: past it the sweep
    halts the task and the repeat-failure triage reads the failures. Every RETRY row carries one.
    """

    strategy: RecoveryStrategy
    environmental: bool
    retries: int | None = None

    def __post_init__(self) -> None:
        if self.strategy is RecoveryStrategy.RETRY and (self.retries is None or self.retries < 1):
            msg = "a retried kind needs a bound of at least one retry"
            raise ValueError(msg)


_RETRY = RecoveryStrategy.RETRY
_CORRECT = RecoveryStrategy.CORRECTIVE_RETRY
_HALT = RecoveryStrategy.HALT

#: The one table both axes read. Total over :class:`FailureKind` — a kind added without
#: a row fails ``tests/teatree_core/modelkit/test_task_failure_taxonomy.py``.
RECOVERY: Mapping[str, Recovery] = {
    # It clears by itself, so the work is reopened until the bound.
    FailureKind.OUTAGE: Recovery(_RETRY, environmental=True, retries=SELF_CLEARING_RETRIES),
    FailureKind.CHECKPOINT_INTERRUPTED: Recovery(_RETRY, environmental=True, retries=SELF_CLEARING_RETRIES),
    FailureKind.RESUME_REFUSED: Recovery(_RETRY, environmental=True, retries=SELF_CLEARING_RETRIES),
    FailureKind.RESULT_ERROR: Recovery(_RETRY, environmental=True, retries=2),
    FailureKind.PROVISION_FAILED: Recovery(_RETRY, environmental=True, retries=2),
    # The run ended without holding work: one more run, then a model reads why.
    FailureKind.LANDING_UNVERIFIED: Recovery(_RETRY, environmental=True, retries=1),
    FailureKind.HARNESS_CRASH: Recovery(_RETRY, environmental=True, retries=1),
    # Spends no repair budget and no route candidate, so the row carries the only bound on a kill that repeats.
    FailureKind.INTERRUPTED: Recovery(_RETRY, environmental=True, retries=INTERRUPTED_RETRIES),
    # A bounded correction exists; whether THIS task earns it is the sweep's own one-shot decision.
    FailureKind.NO_RESULT_ENVELOPE: Recovery(_CORRECT, environmental=False),
    FailureKind.EVIDENCE_MISSING: Recovery(_CORRECT, environmental=False),
    FailureKind.RECORDING_REFUSED: Recovery(_CORRECT, environmental=False),
    # The sweep reopens the task, and two venue limits in a row are a named stall.
    FailureKind.VENUE_LIMIT: Recovery(_CORRECT, environmental=False),
    FailureKind.HARNESS_CONFIG_INVALID: Recovery(_CORRECT, environmental=False),
    FailureKind.RESULT_SCHEMA_INVALID: Recovery(_CORRECT, environmental=False),
    # A lost lease parks and resumes by itself; it fails only once its parks are spent, so a person is asked.
    FailureKind.LEASE_LOST: Recovery(_HALT, environmental=True),
    # Environmental, yet reopening races whoever already owns the work, or a window that has not
    # reset — so these page a human instead.
    FailureKind.LEASE_EXPIRED: Recovery(_HALT, environmental=True),
    FailureKind.USAGE_LIMIT_PARKED: Recovery(_HALT, environmental=True),
    FailureKind.NO_SANDBOX_SLOT: Recovery(_HALT, environmental=True),
    # The task stays PENDING and the drain re-admits it once capacity frees, so nothing reopens it.
    FailureKind.ADMISSION_HELD: Recovery(_HALT, environmental=True),
    # Parked with a retry time: the fence re-tries the checkout, the hold re-reads the forge head.
    FailureKind.CHECKOUT_PARKED: Recovery(_HALT, environmental=True),
    FailureKind.REVIEW_HELD: Recovery(_HALT, environmental=True),
    FailureKind.WINDOW_HELD: Recovery(_HALT, environmental=True),
    # A person's deliberate stop, like a cancellation; only a person resumes it.
    FailureKind.OPERATOR_PAUSED: Recovery(_HALT, environmental=False),
    FailureKind.CREDENTIAL_EXHAUSTED: Recovery(_HALT, environmental=True),
    # Another run would sign in again with the login the site just refused, and repeated refusals lock the account.
    FailureKind.TEST_LOGIN_REFUSED: Recovery(_HALT, environmental=True),
    # An exhausted account frees itself on a window reset; an UNCONFIGURED one never does, so it is
    # neither environmental nor retried — that pairing is the retry-into-the-same-wall it caused.
    FailureKind.CREDENTIAL_MISSING: Recovery(_HALT, environmental=False),
    # Same pairing: an outdated CLI never updates itself, so only a redeploy clears it.
    FailureKind.CLI_TOO_OLD_FOR_MODEL: Recovery(_HALT, environmental=False),
    # A defect, a deliberate stop, or a failure this vocabulary cannot name: never auto-reopened.
    # PLAN_MISSING is HALT because re-running the SAME implementing phase reproduces it exactly —
    # the remedy is a different phase (planning), which `unplanned_ticket_redispatch` schedules off
    # this very name rather than off the reason text.
    FailureKind.PLAN_MISSING: Recovery(_HALT, environmental=False),
    # Same shape, same reason: re-running the SAME phase on the SAME ticket reproduces it
    # exactly, because the missing pull-request head is a fact about the ticket rather than
    # about the run. Not CORRECTIVE_RETRY — nothing a reviewer does can supply a head it was
    # never given, so a correction here is the retry-into-the-same-wall this table forbids.
    FailureKind.REVIEW_UNRECORDABLE: Recovery(_HALT, environmental=False),
    # A control request the CLI child never answered: retrying walks into the same
    # session-start deadline, and the remedy is a path teatree owns — so it is neither
    # retried nor weather, which is what lets `stall_kinds` count two in a row.
    FailureKind.HARNESS_CONTROL_TIMEOUT: Recovery(_HALT, environmental=False),
    # ISSUE_CLOSED is HALT for the same reason and one more: the remedy is a DECISION
    # (reopen the issue, or ignore the ticket), and the tick's disposition scan takes
    # the ticket out of the population on its own — so a retry would burn budget racing
    # a sweep that is already resolving it.
    FailureKind.ISSUE_CLOSED: Recovery(_HALT, environmental=False),
    FailureKind.OVERLAY_UNKNOWN: Recovery(_HALT, environmental=False),
    FailureKind.UNRECORDED: Recovery(_HALT, environmental=False),
    FailureKind.UNCLASSIFIED: Recovery(_HALT, environmental=False),
    FailureKind.RUNTIME_CEILING: Recovery(_HALT, environmental=False),
    FailureKind.CANCELLED: Recovery(_HALT, environmental=False),
    FailureKind.SUPERSEDED: Recovery(_HALT, environmental=False),
    FailureKind.AGENT_ABANDONED: Recovery(_HALT, environmental=False),
    # Re-running re-reviews the head this task pinned; the recovery is a fresh dispatch.
    FailureKind.HEAD_SUPERSEDED: Recovery(_HALT, environmental=True),
    # Re-running reproduces the refusal; the base moving is the environment's, the remedy a planning pass.
    FailureKind.PLAN_STALE: Recovery(_HALT, environmental=True),
    # A writer collision on the control database: the lock frees by itself, so reopen the work.
    FailureKind.DATABASE_LOCKED: Recovery(_RETRY, environmental=True, retries=SELF_CLEARING_RETRIES),
    # One retry, in a new conversation on a compacted brief; a second exhaustion halts the task.
    FailureKind.CONTEXT_EXHAUSTED: Recovery(_RETRY, environmental=True, retries=1),
    # No rung of the identity ladder may do it: re-running reproduces the refusal, the remedy is a capability.
    FailureKind.CAPABILITY_MISSING: Recovery(_HALT, environmental=False),
    # The route already moved to its next candidate; re-running the same one walks into the same refusal until the
    # venue changes (an executable, a grant, a login), so it is never reopened on its own.
    FailureKind.HARNESS_REFUSED: Recovery(_HALT, environmental=False),
}

#: Kinds where the HARNESS itself failed to run the work — the agent never got to be
#: wrong about anything. Distinct from :data:`_ENVIRONMENTAL` on purpose: a control
#: timeout is a defect in a path teatree owns, so it is deterministic to the operator
#: while still being a harness fault to the health aggregator, which trips on a RUN of
#: them (a factory dispatching and crashing is a factory completing nothing), and to the merge critic's re-arm.
_HARNESS_FAULT: frozenset[str] = frozenset(
    {FailureKind.HARNESS_CRASH, FailureKind.HARNESS_CONTROL_TIMEOUT, FailureKind.INTERRUPTED}
)

#: Kinds that end a task WITHOUT the repair loop having failed on its own merits — an
#: operator cancellation, a supersede by rework, or a base that moved under the plan. Public
#: (not the environmental axis, which the first two are off). The failure-run detector uses
#: these kinds when classifying failures; the repair-budget and repair-burn queries check
#: their anchored prefixes to avoid substring collisions.
NON_REPAIR_KINDS: frozenset[str] = frozenset({FailureKind.CANCELLED, FailureKind.SUPERSEDED, FailureKind.PLAN_STALE})
#: Kinds whose run failed because its target moved under it: a PR head past the review, a base past the plan.
MOVED_TARGET_KINDS: frozenset[str] = frozenset({FailureKind.HEAD_SUPERSEDED, FailureKind.PLAN_STALE})

#: Kinds that are the ABSENCE of a cause rather than a cause. Membership is that test, NOT
#: fingerprint collision — ``no_result_envelope``'s constant reason self-collides,
#: ``runtime_ceiling``'s interpolated one does not. See the module docstring: dropped from
#: the stall comparison, never from the iteration budget.
_CAUSELESS: frozenset[str] = frozenset(
    {
        FailureKind.NO_RESULT_ENVELOPE,
        FailureKind.RUNTIME_CEILING,
    },
)

# Ordered most-specific-first: the first matching predicate names the failure. Order is
# load-bearing where prefixes overlap — a ``stuck_loop:`` reason is a LOST LEASE or a
# RUNTIME CEILING, and only the former is environmental, so the lease phrase must be
# tested before the generic prefix claims the reason.
_MATCHERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (FailureKind.HARNESS_REFUSED, (HARNESS_REFUSED_PREFIX,)),
    (FailureKind.CHECKPOINT_INTERRUPTED, ("checkpoint_parked:",)),
    # The recorder stamps it ahead of a NoCurrentPlanError message that may quote any other phrase.
    (FailureKind.PLAN_STALE, (PLAN_STALE_PREFIX,)),
    (FailureKind.HEAD_SUPERSEDED, (NIT_HEAD_MOVED,)),
    (FailureKind.RECORDING_REFUSED, (COMMENT_CHECK_PREFIX,)),
    (FailureKind.RECORDING_REFUSED, (WRONG_HEAD_RETRY_PREFIX,)),
    (FailureKind.VENUE_LIMIT, (VENUE_LIMIT_PREFIX,)),
    (FailureKind.RECORDING_REFUSED, (SWEEP_PROPOSALS_REFUSAL_PREFIX,)),
    (FailureKind.LEASE_EXPIRED, (LEASE_EXPIRED_PREFIX,)),
    (FailureKind.CANCELLED, (CANCELLED_PREFIX,)),
    # Ahead of SUPERSEDED: the reasons are tested by CONTAINMENT and "head_superseded: "
    # contains "superseded: ", so the generic name would claim the specific one's rows.
    (FailureKind.HEAD_SUPERSEDED, (HEAD_SUPERSEDED_PREFIX,)),
    (FailureKind.SUPERSEDED, (SUPERSEDED_PREFIX,)),
    (FailureKind.AGENT_ABANDONED, (AGENT_ABANDONED_PREFIX,)),
    (FailureKind.CLI_TOO_OLD_FOR_MODEL, (CLI_TOO_OLD_PREFIX,)),
    (FailureKind.LEASE_LOST, ("stuck_loop: lease lost",)),
    (FailureKind.RUNTIME_CEILING, ("stuck_loop:",)),
    # The ``LimitCause`` markers a limit-killed run records (``LimitMatch.as_reason``),
    # plus the legacy ``usage_limit:`` spelling still on stored rows. API-credit exhaustion
    # is a drained CREDENTIAL, not a usage window — its remedy is billing, not waiting.
    (FailureKind.CREDENTIAL_EXHAUSTED, ("api_credit:",)),
    (FailureKind.CREDENTIAL_EXHAUSTED, (LOGIN_NOT_ALLOWED_MARKER,)),
    # Ahead of the usage-window row: a park that waits for a sandbox slot is a full pool, not a spent window.
    (FailureKind.NO_SANDBOX_SLOT, (NO_SANDBOX_SLOT_TEXT,)),
    # Ahead of the usage-window row: a hold quotes the governor's refusal, which must not rename it.
    (FailureKind.ADMISSION_HELD, (ADMISSION_HELD_PREFIX,)),
    (FailureKind.CHECKOUT_PARKED, (CHECKOUT_PARKED_PREFIX,)),
    (FailureKind.OPERATOR_PAUSED, (OPERATOR_PAUSED_PREFIX,)),
    (FailureKind.REVIEW_HELD, (REVIEW_HELD_PREFIX, CHECKOUT_AHEAD_OF_ITS_REQUEST)),
    (FailureKind.WINDOW_HELD, (WINDOW_HELD_PREFIX,)),
    (
        FailureKind.USAGE_LIMIT_PARKED,
        ("limit_parked:", "subscription_session:", "subscription_weekly:", "rate_limit:", "usage_limit:"),
    ),
    # After the park row: a parked budget stop is a usage window, a terminal one a drained credential.
    (FailureKind.CREDENTIAL_EXHAUSTED, ("provider_budget:",)),
    (FailureKind.OUTAGE, (OUTAGE_PREFIX,)),
    (
        FailureKind.UNCLASSIFIED,
        (EVAL_MEASUREMENT_ABSENT_MARKER, "result_error: measured nothing:", "RuntimeError: measured nothing:"),
    ),
    # A refused resume keeps its own kind. A genuine exhaustion shares its "context_exhausted — subtype=" prefix, so
    # each needle runs from the marker to the refusal wording; a refused resume is a clean result, so its subtype is
    # "success". Anchored on the marker so a landing or provisioning reason that quotes the wording keeps its kind.
    (
        FailureKind.RESUME_REFUSED,
        (
            f"{CONTEXT_EXHAUSTED_MARKER} — subtype=success — {RESUME_REFUSED_PHRASE}",
            f"{CONTEXT_EXHAUSTED_MARKER} — {RESUME_REFUSED_PHRASE}",
            f"{CONTEXT_EXHAUSTED_MARKER} - {RESUME_REFUSED_PHRASE}",
        ),
    ),
    (FailureKind.CAPABILITY_MISSING, (CAPABILITY_MISSING_MARKER,)),
    (FailureKind.TEST_LOGIN_REFUSED, (TEST_LOGIN_REFUSED_MARKER,)),
    # Ahead of the generic result_error row: the runner stamps these two markers right behind RESULT_ERROR_MARKER.
    (
        FailureKind.CONTEXT_EXHAUSTED,
        (f"{RESULT_ERROR_MARKER} {COMPACTION_BLOCKED_MARKER}", f"{RESULT_ERROR_MARKER} {CONTEXT_EXHAUSTED_MARKER}"),
    ),
    (FailureKind.RESULT_ERROR, (RESULT_ERROR_MARKER,)),
    (FailureKind.PROVISION_FAILED, ("provision_failed:",)),
    # ``sweep_unpinned:`` is only found on stored attempts, which are classified on
    # read.
    (FailureKind.LANDING_UNVERIFIED, ("landing_unverified:", "sweep_unpinned:")),
    (FailureKind.NO_RESULT_ENVELOPE, ("no_result_envelope:",)),
    (FailureKind.PLAN_MISSING, ("plan_missing:",)),
    (FailureKind.REVIEW_UNRECORDABLE, (REVIEW_UNRECORDABLE_PREFIX,)),
    (FailureKind.ISSUE_CLOSED, ("issue_closed:",)),
    (FailureKind.CREDENTIAL_EXHAUSTED, ("accounts are exhausted", "credit balance is too low")),
    # ``CredentialSpec._missing_message`` — both its branches carry this phrase.
    (FailureKind.CREDENTIAL_MISSING, ("credential available",)),
    (FailureKind.HARNESS_CONFIG_INVALID, ("is not valid for agent_harness", "agent_harness_provider=")),
    # Ahead of the traceback matcher: an ``ImproperlyConfigured`` overlay lookup arrives AS a
    # traceback, and calling it a crash hides a config defect behind an environmental name.
    (FailureKind.OVERLAY_UNKNOWN, ("unknown overlay ", "not found. available:", "has no overlay")),
    # Same reason, same position: the SDK's own message for a CLI child that never answered
    # a control request. It arrives as a traceback, and the remedy is a slow session-start
    # path we own, not a wait — so ``harness_crash`` would file a config defect as weather.
    (FailureKind.HARNESS_CONTROL_TIMEOUT, ("control request timeout",)),
    (FailureKind.EVIDENCE_MISSING, ("missing required evidence",)),
    (
        FailureKind.RESULT_SCHEMA_INVALID,
        (
            "unexpected keys",
            "result is not valid json",
            "result must be a json object",
            MALFORMED_FIX_RECORD_PREFIX,
            MALFORMED_RUBRIC_GRADES_PREFIX,
            MALFORMED_TICKET_SWEEP_PREFIX,
        ),
    ),
    (FailureKind.RECORDING_REFUSED, (RECORDING_REFUSED_PREFIX,)),
    # Ahead of the crash markers: the traceback ends in the lock error, and calling it a crash hides the lock.
    (
        FailureKind.DATABASE_LOCKED,
        (
            "canceling statement due to lock timeout",
            "deadlock detected",
            "could not serialize access",
            GIT_READS_UNSETTLED_PREFIX,
        ),
    ),
    # Ahead of the crash markers it also carries: a signal the run did not send says nothing about the work.
    (FailureKind.INTERRUPTED, INTERRUPTED_MARKERS),
    (FailureKind.HARNESS_CRASH, HARNESS_CRASH_MARKERS),
)


def _cli_crash_kind(error: str) -> str | None:
    if (crash_words := cli_crash_words(error)) is None:
        return None
    if f"processerror: {crash_words.casefold()}" in INTERRUPTED_MARKERS:
        return FailureKind.INTERRUPTED
    return FailureKind.HARNESS_CRASH


def _kind_by_prefix(haystack: str) -> str | None:
    """The kind a reason's first words settle. A refusal quotes what the agent wrote, which must not rename it."""
    if haystack.startswith((OWNER_STOP_REFUSAL_PREFIX.casefold(), "malformed rubric_grades:")):
        return FailureKind.RESULT_SCHEMA_INVALID
    if haystack.startswith(RECORDING_REFUSED_PREFIX):
        return FailureKind.RECORDING_REFUSED
    return FailureKind.OUTAGE if haystack.startswith(OUTAGE_PREFIX) else None


def is_comment_check_refusal(error: str, *, rewordable: bool = False) -> bool:
    """Whether *error* is a wording refusal; *rewordable* leaves out one whose text is held for the owner."""
    folded = error.casefold()
    return COMMENT_CHECK_PREFIX.casefold() in folded and not (rewordable and HELD_FOR_THE_OWNER.casefold() in folded)


def classify_failure(error: str) -> str:
    """Name the cause recorded in *error* — always a :class:`FailureKind`, never blank.

    A blank reason is :attr:`FailureKind.UNRECORDED`: the failure path that produced it
    stored nothing, which is a defect in that path rather than a property of the failure,
    and naming it is what makes it findable instead of invisible.

    An unmatched non-blank reason, or a known failure without a dedicated persisted kind,
    is :attr:`FailureKind.UNCLASSIFIED` — deliberately NOT environmental, so it cannot
    be presented as a harness fault the operator can dismiss.
    """
    haystack = error.casefold().strip()
    if not haystack:
        return FailureKind.UNRECORDED
    if kind := _kind_by_prefix(haystack) or _cli_crash_kind(error):
        return kind
    for kind, needles in _MATCHERS:
        if (
            kind == FailureKind.RESULT_ERROR
            and haystack.startswith(RESULT_ERROR_MARKER)
            and RESUME_REFUSED_PHRASE in haystack
        ):
            return FailureKind.RESUME_REFUSED
        if any(needle.casefold() in haystack for needle in needles):
            return kind
    if outage_signature_in_text(error):
        return FailureKind.OUTAGE
    return FailureKind.UNCLASSIFIED


def retry_bound(kind: str) -> int | None:
    """How many automatic reopens *kind* gets on one ticket phase inside the window; ``None`` when it has none."""
    recovery = RECOVERY.get(kind)
    return recovery.retries if recovery is not None else None


def retries_spent(kind: str, *, failures: int) -> bool:
    """Whether *failures* of *kind* used up its retries; one failure is never a repeat, so it spends nothing."""
    return failures > max(retry_bound(kind) or 0, 1)


def recovery_strategy(kind: str) -> RecoveryStrategy:
    """What *kind* has earned. A kind this build cannot place HALTs — never auto-reopened."""
    recovery = RECOVERY.get(kind)
    return recovery.strategy if recovery is not None else RecoveryStrategy.HALT


def is_environmental(kind: str) -> bool:
    """Whether *kind* is an environment/infrastructure fault rather than a defect.

    The operator axis only — see the module docstring on why this is deliberately a
    superset of the retried set and must not be substituted for it.
    """
    recovery = RECOVERY.get(kind)
    return recovery is not None and recovery.environmental


def is_harness_fault(kind: str) -> bool:
    """Whether *kind* means the harness never got the work running.

    The health and critic re-arm axis only — see :data:`_HARNESS_FAULT` on why this is neither the
    operator axis nor the requeue predicate.
    """
    return kind in _HARNESS_FAULT


def is_causeless(kind: str) -> bool:
    """Whether *kind* is the absence of a cause, so two of them are not one repeating defect.

    The stall axis only — see the module docstring on why this is narrower than the
    "absence of a NAME" set the kind check drops.
    """
    return kind in _CAUSELESS


#: Kinds where a route candidate ran and did not deliver, or refused the dispatch before it opened, so the task's next
#: dispatch skips it. Outage and provisioning failures are deliberately
#: absent (no other candidate fixes them), as are the evidence and recording kinds, which earn their one
#: corrective retry on the same candidate.
CANDIDATE_FAULT_KINDS = frozenset(
    {
        FailureKind.HARNESS_CRASH,
        FailureKind.LANDING_UNVERIFIED,
        FailureKind.RESULT_ERROR,
        FailureKind.RESUME_REFUSED,
        FailureKind.CONTEXT_EXHAUSTED,
        FailureKind.HARNESS_REFUSED,
    }
)


__all__ = [
    "ADMISSION_HELD_PREFIX",
    "AGENT_ABANDONED_PREFIX",
    "ANTI_VACUITY_REFUSAL_PREFIX",
    "CANCELLED_PREFIX",
    "CANDIDATE_FAULT_KINDS",
    "CHECKOUT_AHEAD_OF_ITS_REQUEST",
    "CHECKOUT_PARKED_PREFIX",
    "CLI_TOO_OLD_PREFIX",
    "GIT_READS_UNSETTLED_PREFIX",
    "HALT_STAMP",
    "LEASE_EXPIRED_PREFIX",
    "LIVE_SUCCESSOR_STAMP",
    "MISSING_ANTI_VACUITY_REFUSAL",
    "MISSING_CONVERSATION_PHRASE",
    "NON_REPAIR_KINDS",
    "OPERATOR_PAUSED_PREFIX",
    "PLAN_STALE_PREFIX",
    "RECOVERY",
    "RESUME_REFUSED_PHRASE",
    "REVIEW_HELD_PREFIX",
    "REVIEW_UNRECORDABLE_PREFIX",
    "STALE_ERROR_AFTER",
    "SUPERSEDED_HEAD_STAMP",
    "SUPERSEDED_PREFIX",
    "WINDOW_HELD_PREFIX",
    "FailureKind",
    "Recovery",
    "RecoveryStrategy",
    "classify_failure",
    "is_causeless",
    "is_environmental",
    "is_harness_fault",
    "recovery_strategy",
]
