"""Say an intake hold once where the owner reads it, and note an issue passed over for a day on the issue itself."""

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from typing import ClassVar

from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_url import is_forge_url
from teatree.core.issue_hygiene import NotePurpose, record_issue_note
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.reask_cadence import owner_quiet_at
from teatree.core.models import Ticket, UnclaimedIntakeCandidate
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import NotifyKind
from teatree.core.ref_render import render_ref
from teatree.core.self_forge_identities import NOT_SELF_AUTHORED_REASON, ExternalIssueRefusedError
from teatree.loop.preset_resolution import owner_zone
from teatree.loop.scanners.base import ScanSignal
from teatree.ops.models import IntakeHoldEpisode, IntakeWaitingNote
from teatree.started_tickets.intake import IntakeAssessment, assess
from teatree.started_tickets.issue_ref import issue_label
from teatree.started_tickets.signals import INTAKE_HOLD_SIGNAL
from teatree.started_tickets.verdict import IDLE_GRACE
from teatree.ticket_intake.intake_refusal_notice import TICKET_NOTE_ACTION, RefusalNoticeDelivery
from teatree.visibility import stealth

logger = logging.getLogger(__name__)

NOTES_PER_PASS = 3
LISTED_REFS = 5
_NOT_STARTED_ASKS_FIRST = (
    "The factory has not started it, and starts no issue on its own: "
    "when an intake slot is free it asks the owner first."
)


def _ref(issue_url: str, title: str = "") -> str:
    return render_ref(issue_label(issue_url), title=title, url=issue_url)


def _listed(refs: list[str]) -> str:
    shown = ", ".join(refs[:LISTED_REFS])
    return f"{shown} and {len(refs) - LISTED_REFS} more" if len(refs) > LISTED_REFS else shown


@dataclass(slots=True)
class IntakeNoticeScanner:
    host: CodeHostBackend
    overlay_name: str
    limit: int
    colleague_action: ClassVar[str] = TICKET_NOTE_ACTION
    name: str = "factory_intake_notice"
    clock: Callable[[], dt.datetime] = timezone.now

    def scan(self) -> list[ScanSignal]:
        now = self.clock()
        RefusalNoticeDelivery(self.host, self.overlay_name).deliver(now)
        assessment = assess(self.overlay_name, self.limit)
        self._note_starved(now, assessment)
        oldest = UnclaimedIntakeCandidate.objects.filter(overlay=self.overlay_name).order_by("first_seen_at").first()
        if assessment.holds and oldest is not None:
            episode = IntakeHoldEpisode.objects.begin(self.overlay_name, now)
            if now - episode.since >= IDLE_GRACE and not owner_quiet_at(now.astimezone(owner_zone()).time()):
                self._tell_owner(assessment, episode, oldest, now)
        else:
            IntakeHoldEpisode.objects.clear(self.overlay_name)
        return []

    def _tell_owner(
        self,
        assessment: IntakeAssessment,
        episode: IntakeHoldEpisode,
        oldest: UnclaimedIntakeCandidate,
        now: dt.datetime,
    ) -> None:
        outcome = notify_user_outcome(
            self._message(assessment, oldest, now),
            kind=NotifyKind.INFO,
            idempotency_key=f"{INTAKE_HOLD_SIGNAL}:{self.overlay_name}:{int(episode.since.timestamp())}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
        if not outcome.sent:
            logger.warning("intake hold on %s: owner message not sent (%s)", self.overlay_name, outcome.detail)

    def _message(self, assessment: IntakeAssessment, oldest: UnclaimedIntakeCandidate, now: dt.datetime) -> str:
        waiting = UnclaimedIntakeCandidate.objects.filter(overlay=self.overlay_name).count()
        parts = [
            f"Intake is holding: {assessment.reason}.",
            (
                f"{waiting} admissible issue(s) wait; the oldest is {_ref(oldest.issue_url, oldest.title)}, "
                f"passed over for {oldest.waited_label(now=now)}."
            ),
        ]
        if named := self._named(assessment):
            parts.append(f"{named[0].upper()}{named[1:]}.")
        if refused := IntakeWaitingNote.objects.refused(self.overlay_name):
            parts.append(f"Not filed by us, so they got no status note: {_listed([_ref(url) for url in refused])}.")
        parts.append("`t3 doctor check` lists every waiting issue.")
        return " ".join(parts)

    def _named(self, assessment: IntakeAssessment) -> str:
        if assessment.moves_on_first:
            return f"started work goes first: {self._holders(assessment.moves_on_first)}"
        return f"holding the slots: {self._holders(assessment.holders)}" if assessment.holders else ""

    @staticmethod
    def _holders(seats: tuple[str, ...]) -> str:
        titles = dict(Ticket.objects.filter(issue_url__in=seats).values_list("issue_url", "short_description"))
        return _listed([_ref(seat, titles.get(seat, "")) if is_forge_url(seat) else seat for seat in seats])

    def _note_starved(self, now: dt.datetime, assessment: IntakeAssessment) -> None:
        if stealth() or not colleague_action_allowed(TICKET_NOTE_ACTION, now):
            return
        awaiting = IntakeWaitingNote.objects.awaiting_note(self.overlay_name, now)
        not_started = awaiting.exclude(issue_url__in=Ticket.objects.values("issue_url"))
        for candidate in islice(not_started, NOTES_PER_PASS):
            try:
                outcome = record_issue_note(
                    host=self.host,
                    issue_url=candidate.issue_url,
                    purpose=NotePurpose.STATUS,
                    content=self._note(candidate, assessment, now),
                )
            except ExternalIssueRefusedError as refusal:
                if refusal.reason == NOT_SELF_AUTHORED_REASON:
                    IntakeWaitingNote.objects.record(self.overlay_name, candidate.issue_url, refused=refusal.reason)
                else:
                    logger.warning(
                        "intake note on %s not posted (%s); the next pass retries", candidate.issue_url, refusal
                    )
            except Exception:
                logger.exception("intake note on %s not posted; the next pass retries", candidate.issue_url)
            else:
                IntakeWaitingNote.objects.record(self.overlay_name, candidate.issue_url, comment_id=outcome.comment_id)

    def _note(self, candidate: UnclaimedIntakeCandidate, assessment: IntakeAssessment, now: dt.datetime) -> str:
        why = "; ".join(
            filter(None, (assessment.reason or "no pass has reached it with a free slot yet", self._named(assessment)))
        )
        return (
            f"This issue is admissible and has been waiting {candidate.waited_label(now=now)}. "
            f"{_NOT_STARTED_ASKS_FIRST} "
            f"Why it waits: {why}."
        )
