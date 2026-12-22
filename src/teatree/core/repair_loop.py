"""Pure repair-loop budget + stall policy.

The leaf policy half of two repair-loop robustness gaps; the model-touching
orchestration that applies it lives on the ``TaskAttempt`` / ``Task`` models
(``models/task.py``), keeping this module a dependency-free leaf both
``teatree.core.models`` and ``teatree.core.managers`` may depend on.

Visible iteration budget — :func:`max_phase_iterations` is the configurable
per-phase cap; :func:`requeue_verdict` raises :class:`MaxIterationsExceeded`
when a ticket-phase has spent it, so a phase cannot retry forever on the
time-based stale-task expiry alone.

Stall detection — :func:`terminal_reason_fingerprint` is a stable hash of a
terminal reason, normalized so transient noise (timestamps, pids, hex ids,
paths, bare numbers) does not defeat the "identical failure" check. Two
consecutive identical fingerprints is a stall: :func:`requeue_verdict` raises
:class:`IterationStalled` so the caller escalates to the user instead of
re-running the identical failure.

Both stall checks compare only what the CALLER hands them, and it is the caller's
job to withhold a comparison that cannot mean anything. A CAUSELESS failure — one
whose run reported nothing at all about why the work is unfinished — is withheld by
that absence-of-a-cause test, not by whether its text repeats:
:func:`~teatree.core.modelkit.failure_stalls.stall_fingerprints` drops it
before it reaches :func:`is_stalled`. ``no_result_envelope``'s reason is a
constant, so it does self-collide here; ``runtime_ceiling``'s interpolates the breach
and does not, and for it the kind-level drop is what does the work. That, like the
deterministic-kinds filter below, is what keeps this module a dependency-free leaf
with no import of the failure taxonomy.

Re-offer budget — :func:`reoffer_verdict` bounds how often ONE row may be reclaimed
and re-offered, counted on the row rather than on its attempts, so a unit whose
outcome nothing ever records still terminates instead of circulating forever.

Named-cause stall — a fingerprint compares FREE TEXT, so one deterministic
defect whose message carries a varying detail (a differing sha, a differing spec
name) produces two different fingerprints and never trips the check. A caller that
re-dispatches straight back into a live failure needs a coarser comparison, so
:func:`is_kind_stalled` applies the same two-consecutive-identical rule to the
recorded ``FailureKind`` names instead. It is the caller's job to pass only
the DETERMINISTIC kinds — an environmental fault is the environment's, not the
work's, and stays retryable — which is what keeps this module a dependency-free leaf
with no import of the failure taxonomy.
"""

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from django.conf import settings

DEFAULT_MAX_PHASE_ITERATIONS = 5

#: ``Ticket.extra`` key of the admin-answered cap lifts; only ``attempt_cap_lift.grant_lift`` writes it.
ADMIN_LIFT_KEY = "admin_attempt_cap_lifts"

# Re-offers one Task row may take before the loop stops handing it out and escalates.
MAX_REOFFERS = 3

# Two consecutive identical fingerprints on the same phase ⇒ stall.
STALL_REPEAT_THRESHOLD = 2

STALL_ERROR_EXCERPT = 300

_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}[ t]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"),  # ISO timestamp
    re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"),  # bare clock time
    re.compile(r"\bpid[=:\s]+\d+\b", re.IGNORECASE),  # pid=12345
    re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE),  # 0xdeadbeef
    re.compile(r"\b[0-9a-f]{12,}\b", re.IGNORECASE),  # long hex / uuid-ish ids
    re.compile(r"(?:/[\w.+-]+){2,}"),  # volatile absolute fs paths (tmp dirs, worktrees)
    re.compile(r"\b\d+\b"),  # residual bare numbers (line/port/counts)
)


@dataclass(frozen=True, slots=True)
class RecoveryRoute:
    candidate: tuple[str, str] | None = None
    unavailable: str = ""
    unread: str = ""

    @property
    def sentence(self) -> str:
        if self.candidate:
            return f"Another route: {' '.join(filter(None, self.candidate))}."
        if self.unread:
            why = f"The configured routes could not be read ({self.unread})."
        elif self.unavailable:
            why = f"No other route can run: {self.unavailable}."
        else:
            why = "No other route is configured for this step."
        return f"{why} Automatic recovery will recheck this step."


@dataclass(frozen=True, slots=True)
class StallFacts:
    error: str
    route: RecoveryRoute

    @property
    def error_sentence(self) -> str:
        first_line = next((line.strip() for line in self.error.splitlines() if line.strip()), "")
        excerpt = first_line if len(first_line) <= STALL_ERROR_EXCERPT else f"{first_line[:STALL_ERROR_EXCERPT]}…"
        return f'It failed with "{excerpt}".' if excerpt else "It left no error text."

    def sentences(self) -> str:
        return f"{self.error_sentence} {self.route.sentence}"

    def route_first(self) -> str:
        """Both facts for a notice that may be cut short: the route survives a clipped error."""
        return f"{self.route.sentence} {self.error_sentence}"


@dataclass(frozen=True, slots=True)
class RepairHalt:
    reason: str
    stall: StallFacts | None = None

    @property
    def notice(self) -> str:
        return f"{self.reason} {self.stall.sentences()}" if self.stall else self.reason


class RepairLoopError(RuntimeError):
    """Base for repair-loop budget / stall refusals."""

    def __init__(self, message: str, *, ticket_id: int, phase: str, stall: StallFacts | None = None) -> None:
        super().__init__(message)
        self.ticket_id = ticket_id
        self.phase = phase
        self.halt = RepairHalt(message, stall)


# The ticket-mandated public names of the two terminal repair-loop refusals;
# they are the contract callers catch, so they keep
# the domain names rather than an ``…Error`` suffix.
class MaxIterationsExceeded(RepairLoopError):  # noqa: N818 — ticket-mandated name
    """A ticket-phase reached its configured iteration cap and may not re-queue."""


class IterationStalled(RepairLoopError):  # noqa: N818 — ticket-mandated name
    """A ticket-phase failed identically twice in a row — escalate, do not re-queue."""


class ReofferBudgetExceeded(RepairLoopError):  # noqa: N818 — sibling of the two names above
    """One Task row was re-offered too often without ever terminalizing."""


def reoffer_verdict(*, ticket_id: int, phase: str, reclaim_count: int) -> None:
    """Raise if a ROW has spent its re-offer budget; a no-op while it has one left.

    The bound the iteration budget below cannot supply. That budget counts recorded
    ``TaskAttempt`` rows, so a dispatch that never records its outcome leaves the
    ledger frozen: the count stays put, the cap is never reached, and the same unit
    is reclaimed and re-offered forever behind a completed counter that never moves.
    Counting the RE-OFFERS themselves is independent of the ledger the failure
    freezes, so it terminates even when nothing is ever recorded.
    """
    if reclaim_count >= MAX_REOFFERS:
        msg = (
            f"phase {phase!r} on ticket {ticket_id} was re-offered {reclaim_count} time(s) "
            f"without terminalizing (budget {MAX_REOFFERS})."
        )
        raise ReofferBudgetExceeded(msg, ticket_id=ticket_id, phase=phase)


class CountedAttempt(Protocol):
    @property
    def pk(self) -> int: ...


def adjacent_work_attempts[Attempt: CountedAttempt](work: list[Attempt], observations: list[Attempt]) -> list[Attempt]:
    """The last two observations only when both are counted work attempts."""
    pair = observations[-2:]
    work_ids = {attempt.pk for attempt in work[-2:]}
    return pair if len(pair) == STALL_REPEAT_THRESHOLD and all(attempt.pk in work_ids for attempt in pair) else []


class CappedTicket(Protocol):
    """What the cap reads of a ticket, structurally, so this leaf imports no model."""

    state: str

    @property
    def extra(self) -> Mapping[str, object]: ...

    def inactive_states(self) -> frozenset[str]: ...


def max_phase_iterations(ticket: CappedTicket | None = None, phase: str = "") -> int:
    """The per-phase iteration cap: ``MAX_PHASE_ITERATIONS`` (floor 1), or an admin's lift for this ticket-phase.

    A non-positive or absent setting degrades to :data:`DEFAULT_MAX_PHASE_ITERATIONS`
    so a fat-fingered ``0`` can never trap a phase the instant it starts. A lift exists
    only where an admin answered the ticket's card (``attempt_cap_lift.grant_lift``),
    and it stops counting once the ticket is merged or closed.
    """
    raw = getattr(settings, "MAX_PHASE_ITERATIONS", DEFAULT_MAX_PHASE_ITERATIONS)
    try:
        cap = max(1, int(raw))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_PHASE_ITERATIONS
    if ticket is None or not phase.strip() or ticket.state in ticket.inactive_states():
        return cap
    lifts = cast("list[object]", (ticket.extra or {}).get(ADMIN_LIFT_KEY) or [])
    wanted = phase.strip().lower()
    ceilings = [
        int(lift["ceiling"])
        for lift in lifts
        if isinstance(lift, dict)
        if wanted in (lift.get("phases") or []) and isinstance(lift.get("ceiling"), int)
    ]
    return max([cap, *ceilings])


def normalize_terminal_reason(reason: str) -> str:
    """Collapse a terminal reason to a stable canonical string.

    Masks transient noise (timestamps, pids, hex ids, paths, bare numbers) and
    folds case + whitespace, so two runs of the *same* failure normalize
    identically while two genuinely different failures stay distinct.
    """
    text = reason.strip().lower()
    if not text:
        return ""
    for pattern in _NOISE_PATTERNS:
        text = pattern.sub("\x00", text)
    return " ".join(text.split())


def terminal_reason_fingerprint(reason: str) -> str:
    """Stable hex hash of the normalized terminal reason; ``""`` for an empty reason."""
    normalized = normalize_terminal_reason(reason)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_stalled(last_two_fingerprints: list[str]) -> bool:
    """True iff the last two non-empty fingerprints are identical (a stall)."""
    return len(last_two_fingerprints) == STALL_REPEAT_THRESHOLD and len(set(last_two_fingerprints)) == 1


def is_kind_stalled(last_two_deterministic_kinds: list[str]) -> bool:
    """True iff the last two DETERMINISTIC failure kinds are identical (a named-cause stall).

    The same rule as :func:`is_stalled` over a coarser key — see the module docstring
    on why a fingerprint alone under-detects a repeating deterministic defect.
    """
    return len(last_two_deterministic_kinds) == STALL_REPEAT_THRESHOLD and len(set(last_two_deterministic_kinds)) == 1


def requeue_verdict(  # noqa: PLR0913  # gate-relax[complexity_suppression]: the facts one verdict is reached on, each read by its caller.
    *,
    ticket_id: int,
    phase: str,
    iteration_count: int,
    last_two_fingerprints: list[str],
    last_two_deterministic_kinds: list[str] | None = None,
    ticket: CappedTicket | None = None,
    stall_facts: Callable[[], StallFacts] | None = None,
) -> None:
    """Raise if a ticket-phase may NOT be re-queued; a no-op when it may.

    The pure decision over primitives the model layer supplies. Both stall checks
    are evaluated FIRST so an identical double-failure escalates even before the
    raw cap is reached:

    * **Stall** — two consecutive identical fingerprints → :class:`IterationStalled`.
    * **Named-cause stall** — two consecutive identical deterministic kinds →
        :class:`IterationStalled`. Opt-in: the default ``None`` leaves a caller's
        verdict identical to the fingerprint-only one.
    * **Cap** — at or over :func:`max_phase_iterations` → :class:`MaxIterationsExceeded`.

    *stall_facts* is read only when a stall is raised.
    """
    stalled = ""
    if is_stalled(last_two_fingerprints):
        stalled = f"identical failures (fingerprint {last_two_fingerprints[0][:12]})."
    elif is_kind_stalled(kinds := last_two_deterministic_kinds or []):
        stalled = f"{kinds[0]!r} failures, a deterministic cause re-dispatch would reproduce."
    if stalled:
        msg = f"phase {phase!r} on ticket {ticket_id} stalled: two consecutive {stalled}"
        raise IterationStalled(msg, ticket_id=ticket_id, phase=phase, stall=stall_facts() if stall_facts else None)
    cap = max_phase_iterations(ticket, phase)
    if iteration_count >= cap:
        msg = f"phase {phase!r} on ticket {ticket_id} hit the iteration cap ({iteration_count}/{cap})."
        raise MaxIterationsExceeded(msg, ticket_id=ticket_id, phase=phase)
