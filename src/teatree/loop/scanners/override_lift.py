"""Propose lifting a manual override whose reason has cleared, and lift it only when the owner says so.

An override is a person's decision, so the factory's whole job is to notice when the
condition that justified it is gone and ASK; its applier hands the owner's own "Lift it"
answer, on an owner channel or by their recorded rule (:data:`OVERRIDE_LIFT_RULE`), to the one
lift (``Loop.objects.lift_override``) for the very override it was asked about. Asking is
only possible because an override carries the REASON it was set: without one the only policy
available is a timer.

Two classes of reason, two behaviours. A MACHINE-CHECKABLE reason names a condition this
box can re-read from its own tables — ``pr:<url>`` settled, ``issue:<url>`` done — so when
the condition clears, one deduped question goes out. A PROSE reason cannot be judged, so
it earns an AGED reminder instead: how long the override has stood, and that it is still
standing — raised at its ``--lift-by`` time when one was given. Ageing is a reason to ask, never to clear.

:data:`_CHECKERS` is the extension point. A prefix belongs there only when the condition
is answerable WITHOUT a forge round-trip, because this runs on the hourly housekeeping
pass and a network read per override would make the reminder cost more than it saves.

``auto:``-prefixed reasons are skipped whole: the system set those and the system clears
them on its own signal (the usage-window re-arm), so proposing a lift would be the
factory asking the owner to confirm its own bookkeeping.

The scanner and the proposal logic share one module deliberately: the scanner is a
four-line wrapper, and a separate one would have to sit in the orchestration layer the
scanner package may not import.
"""

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.recorded_rule import RecordedRule
from teatree.loop.scanners.base import ScanSignal
from teatree.types import OVERRIDE_LIFT_CARD

if TYPE_CHECKING:
    from teatree.core.models import DeferredQuestion, Loop
    from teatree.core.models.loop import OverrideLift

logger = logging.getLogger(__name__)

#: A reason the system set for itself — its own clearing path already exists.
SYSTEM_REASON_PREFIX = "auto:"

#: How long a prose-reasoned override may stand before it earns a reminder.
PROSE_REMINDER_AGE = dt.timedelta(days=7)


@dataclass(frozen=True, slots=True)
class OverrideProposal:
    """One override the owner should be asked about, and why it is being raised now."""

    loop_name: str
    runs: bool
    reason: str
    summary: str
    question: str
    set_at: dt.datetime | None
    card: QuestionCard

    @property
    def dedupe_marker(self) -> str:
        return _marker(self.loop_name, self.set_at)


def _marker(loop_name: str, set_at: dt.datetime | None) -> str:
    stamp = f"{set_at.timestamp():.0f}" if set_at else ""
    return f"{OVERRIDE_LIFT_CARD}{loop_name}@{stamp}"


def override_lift_proposals(now: dt.datetime | None = None) -> list[OverrideProposal]:
    """Every standing manual override the owner should be asked about, in loop order.

    Pure over the DB read — it decides nothing and writes nothing. The caller records the
    questions; this answers only "which overrides look liftable, and how do I say so".
    """
    from teatree.core.models import Loop

    moment = now or timezone.now()
    proposals = []
    for row in Loop.objects.exclude(enabled=None).order_by("name"):
        proposal = _proposal_for(row, now=moment)
        if proposal is not None:
            proposals.append(proposal)
    return proposals


def raise_override_lift_questions(now: dt.datetime | None = None) -> int:
    """Ask about each liftable override exactly once; return how many questions are open.

    Deduped per override (its loop and when it was set), so an override that stands for months
    costs one question rather than one per pass, and only a newly set override is asked again.
    """
    from teatree.core.models.deferred_question import DeferredQuestion

    proposals = override_lift_proposals(now)
    for proposal in proposals:
        try:
            DeferredQuestion.record(
                proposal.question,
                dedupe_marker=proposal.dedupe_marker,
                card=proposal.card,
            )
        except Exception:
            logger.exception("override-lift question failed for %r — the override is untouched", proposal.loop_name)
    return len(proposals)


def _lifted(row: "DeferredQuestion", name: str) -> "OverrideLift":
    from teatree.core.models import Loop
    from teatree.core.models.loop import OverrideLift

    standing = Loop.objects.filter(name=name).first()
    if standing is not None and _marker(name, standing.override_set_at) == row.dedupe_marker:
        return Loop.objects.lift_override(name, set_at=standing.override_set_at, answer=row)
    return OverrideLift.NONE_STANDS if standing is None or standing.enabled is None else OverrideLift.ANOTHER_STANDS


def apply_answer(row: "DeferredQuestion") -> bool:
    """The applier of every override-lift card: "Lift it" lifts the override the card was raised about."""
    from teatree.core.models.loop import OverrideLift
    from teatree.core.owner_dm.card_send import tell_after_commit

    name = row.dedupe_marker.removeprefix(OVERRIDE_LIFT_CARD).rpartition("@")[0]
    plain = name.replace("_", " ")
    if option_label(row.answer_text).casefold() != _LIFT.label.casefold():
        said = f"The override on the {plain} stays as it is."
    else:
        said = {
            OverrideLift.LIFTED: f"The override on the {plain} is lifted: the presets decide again whether it runs.",
            OverrideLift.ANOTHER_STANDS: f"A newer override on the {plain} stands, so nothing was changed.",
            OverrideLift.NONE_STANDS: f"No override holds the {plain} any more, so nothing was changed.",
            OverrideLift.NOT_AN_ADMIN: "Nothing was done: this answer is not an admin's own.",
        }[_lifted(row, name)]
    tell_after_commit(row, said, key=f"override-lift-applied:{row.pk}")
    return True


_LIFT = CardOption("Lift it", "The presets decide again whether the job runs.")
_KEEP = CardOption("Keep it", "The override stays exactly as it is.")
_LIFT_RECOMMENDED = (replace(_LIFT, recommended=True), _KEEP)


def _proposal_for(row: "Loop", *, now: dt.datetime) -> OverrideProposal | None:
    loop_name, runs, reason = row.name, bool(row.enabled), row.override_reason
    set_at, lift_at = row.override_set_at, row.override_expected_lift_at
    if reason.startswith(SYSTEM_REASON_PREFIX):
        return None
    forced = "on" if runs else "off"
    machine_checkable = _reason_is_machine_checkable(reason)
    if machine_checkable and not _condition_cleared(reason):
        return None
    remind_at = lift_at or (set_at + PROSE_REMINDER_AGE if set_at else None)
    if not machine_checkable and (remind_at is None or now < remind_at):
        return None
    days = (now - set_at).days if set_at else 0
    if machine_checkable:
        summary = (
            f"The manual override forcing {loop_name!r} {forced} says {reason!r}, and that condition "
            "now reads as resolved. Lift the override so the preset decides again?"
        )
        question = f"Can I lift the manual override that forces a background job {forced}?"
        why = "The reason you gave for the override now reads as resolved."
        checked = ("The reason given for the override reads as resolved on this box.",)
        options = _LIFT_RECOMMENDED
    else:
        summary = (
            f"The manual override forcing {loop_name!r} {forced} has stood for {days} days ({reason!r})"
            f"{f', past its lift time {lift_at:%Y-%m-%d %H:%M} UTC' if lift_at else ''}. "
            "Nothing here can judge whether it still applies — lift it, or leave it standing?"
        )
        question = f"Should the manual override that forces a background job {forced} stay in place?"
        why = f"The override has stood for {days} days, and nothing here can judge whether it still applies."
        checked = ("The reason given for the override cannot be checked here.", f"It has stood for {days} days.")
        options = (replace(_KEEP, recommended=True), _LIFT)
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=checked,
        blocker="Only the owner can say whether the override still applies.",
        why=why,
        options=options,
        about=CardSubject.factory(f"The manual override forcing a background job {forced}"),
    ).with_quote(question, reason)
    return OverrideProposal(
        loop_name=loop_name, runs=runs, reason=reason, summary=summary, question=question, set_at=set_at, card=card
    )


def _reason_is_machine_checkable(reason: str) -> bool:
    return bool(_checker_for(reason))


def _condition_cleared(reason: str) -> bool:
    checker = _checker_for(reason)
    if checker is None:
        return False
    try:
        return checker(reason)
    except Exception:
        logger.warning("override-reason check failed for %r — treating it as still standing", reason, exc_info=True)
        return False


def _pr_is_settled(reason: str) -> bool:
    from teatree.core.models import PullRequest

    settled = (PullRequest.State.MERGED, PullRequest.State.CLOSED)
    return PullRequest.objects.filter(url=_url_of(reason), state__in=settled).exists()


def _issue_is_done(reason: str) -> bool:
    from teatree.core.models import Ticket

    return Ticket.objects.filter(issue_url=_url_of(reason), state__in=Ticket.marker_release_states()).exists()


def _url_of(reason: str) -> str:
    return reason.split(":", 1)[1].strip()


#: Prefix → the predicate that answers "has the condition cleared?". A reason outside this
#: table is prose: unjudgeable here, so it earns an aged reminder rather than a proposal.
_CHECKERS: dict[str, Callable[[str], bool]] = {
    "pr:": _pr_is_settled,
    "issue:": _issue_is_done,
}


def _checker_for(reason: str) -> Callable[[str], bool] | None:
    return next((check for prefix, check in _CHECKERS.items() if reason.startswith(prefix)), None)


def _machine_checkable_override_stands(marker: str) -> bool:
    return any(
        proposal.dedupe_marker == marker and _reason_is_machine_checkable(proposal.reason)
        for proposal in override_lift_proposals()
    )


#: The owner's rule for the card raised when an override's machine-checkable reason cleared.
OVERRIDE_LIFT_RULE = RecordedRule(
    key="override-lift:reason-cleared",
    marker_prefix=OVERRIDE_LIFT_CARD,
    options=_LIFT_RECOMMENDED,
    answer=_LIFT.label,
    still_holds=_machine_checkable_override_stands,
)


@dataclass(slots=True)
class OverrideLiftScanner:
    """Raise one deduped lift question per standing manual override whose reason cleared.

    Hosted on ``housekeeping`` (hourly, non-colleague-facing) because the question is
    about the owner's own factory rather than anyone else's work, so it must keep being
    raised in every posture that runs at all.
    """

    name: str = "override_lift"

    @staticmethod
    def scan() -> list[ScanSignal]:
        proposals = override_lift_proposals()
        raise_override_lift_questions()
        return [
            ScanSignal(
                kind="override.lift_candidate",
                summary=proposal.summary,
                payload={"loop": proposal.loop_name, "runs": proposal.runs, "reason": proposal.reason},
            )
            for proposal in proposals
        ]


__all__ = [
    "OVERRIDE_LIFT_RULE",
    "PROSE_REMINDER_AGE",
    "OverrideLiftScanner",
    "OverrideProposal",
    "apply_answer",
    "override_lift_proposals",
    "raise_override_lift_questions",
]
