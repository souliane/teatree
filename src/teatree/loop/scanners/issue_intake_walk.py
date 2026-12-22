import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q

from teatree.core.intake.forge_payload import created_at_of, web_url_of
from teatree.core.models import IntakeScanCursor, UnclaimedIntakeCandidate, WaitingCandidate
from teatree.loop.scanners.scan_deadline import scan_deadline_near
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

CHECKPOINT_EVERY = 10


@dataclass(slots=True)
class IntakeWalk:
    overlay: str
    candidates: list[RawAPIDict]
    discovery_complete: bool
    examined: frozenset[str] = field(init=False)
    saved: int = field(default=0, init=False)
    deadline: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.examined = IntakeScanCursor.objects.examined_urls(self.overlay)

    @staticmethod
    def begin(overlay: str) -> None:
        IntakeScanCursor.objects.begin_pass(overlay)

    def remaining(self, *, retry_deferred: bool) -> list[RawAPIDict]:
        deferred = (
            set(UnclaimedIntakeCandidate.objects.filter(overlay=self.overlay).values_list("issue_url", flat=True))
            if retry_deferred
            else set()
        )
        return [
            issue
            for issue in self.candidates
            if web_url_of(issue) not in self.examined or web_url_of(issue) in deferred
        ]

    def out_of_time(self, examined: list[RawAPIDict], url: str, clock: Callable[[], float], budget: float) -> bool:
        """Retrying deferred candidates does not consume the budget for reaching new ones."""
        if examined and scan_deadline_near(clock):
            return True
        if url in self.examined:
            return False
        if self.deadline is None:
            self.deadline = clock() + budget
        return clock() >= self.deadline

    def checkpoint_if_due(
        self, examined: list[RawAPIDict], waiting: list[WaitingCandidate], decided_urls: set[str]
    ) -> None:
        if len(examined) - self.saved < CHECKPOINT_EVERY:
            return
        with transaction.atomic():
            self._record_waiting(waiting, decided_urls, complete=False)
            self._save_coverage(examined)
        self.saved = len(examined)

    @transaction.atomic
    def finish(self, examined: list[RawAPIDict], waiting: list[WaitingCandidate], decided_urls: set[str]) -> None:
        """Evict unseen waits only after reading every identity and covering every issue."""
        covered = self.examined | {web_url_of(issue) for issue in examined}
        complete = self.discovery_complete and all(web_url_of(issue) in covered for issue in self.candidates)
        self._record_waiting(waiting, decided_urls, complete=complete)
        if complete:
            IntakeScanCursor.objects.record_batch(
                self.overlay,
                last_issue_created_at=created_at_of(examined[-1]) if examined else None,
                examined_issue_urls=tuple(web_url_of(issue) for issue in examined),
                complete=True,
            )
        elif examined:
            self._save_coverage(examined)

    def _record_waiting(self, waiting: list[WaitingCandidate], decided_urls: set[str], *, complete: bool) -> None:
        UnclaimedIntakeCandidate.objects.sync(self.overlay, waiting, complete=False)
        obsolete = Q(issue_url__in=decided_urls)
        if complete:
            obsolete |= ~Q(issue_url__in=[web_url_of(issue) for issue in self.candidates])
        UnclaimedIntakeCandidate.objects.filter(overlay=self.overlay).filter(obsolete).exclude(
            issue_url__in=[candidate.issue_url for candidate in waiting]
        ).delete()

    def _save_coverage(self, examined: list[RawAPIDict]) -> None:
        IntakeScanCursor.objects.checkpoint(
            self.overlay,
            examined_issue_urls=tuple(web_url_of(issue) for issue in examined),
            last_issue_created_at=created_at_of(examined[-1]),
        )

    @staticmethod
    def report_incomplete(walk: list[RawAPIDict], position: int) -> None:
        unreached = walk[position:]
        logger.warning(
            "IssueIntakeScanner ran out of budget after %d/%d candidates; %d unreached, oldest %s",
            position,
            len(walk),
            len(unreached),
            web_url_of(unreached[0]) if unreached else "",
        )
