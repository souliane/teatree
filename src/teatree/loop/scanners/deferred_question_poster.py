"""Scanner that composes, then mirrors, un-mirrored ``DeferredQuestion`` rows to Slack.

A card built from a fixed template is first worded by the model (``owner_card_composer``) or dropped;
only composed cards are posted.

The tick-level outbound poster for the headless ask-loop. A headless
``needs_user_input`` STOP parks a ``DeferredQuestion`` with no ``slack_ts`` (the SDK
lane has no human at the harness). This scanner runs in the global dispatch set (once
per tick in the orchestrator loop, which has a working backend) and posts each
un-mirrored row via
:func:`teatree.core.notify_question_drains.drain_unmirrored_deferred_questions`,
stamping the delivered Slack coordinates so the reply scanner can later bind a reply.

It is the cross-tick peer of :class:`UndeliveredNotifyScanner`: same
durable-row-then-drain shape, different durability trigger (no-mirror at
ask time vs. no-backend at post time). It emits a :class:`ScanSignal` only
when it actually mirrors something.
"""

import importlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import OperationalError, ProgrammingError

from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.scan_deadline import current_scan_deadline

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DeferredQuestionPosterScanner:
    overlay: str = ""
    # An explicit messaging backend + user id so the GLOBAL dispatch tick (which
    # runs with no ``T3_OVERLAY_NAME``) can actually DELIVER the mirror DM instead
    # of no-opping on an unresolved overlay backend. ``None``/empty falls
    # back to ``notify_user``'s overlay resolution, unchanged.
    backend: "MessagingBackend | None" = None
    user_id: str = ""
    name: str = "deferred_question_poster"

    @staticmethod
    def _compose() -> None:
        """Word the cards and route the held ones, after withdrawing healed ones; an error keeps no worded card back."""
        try:
            importlib.import_module("teatree.core.question_heal").live_owner_questions()
            importlib.import_module("teatree.loop.owner_card_composer").compose_pending(
                deadline=current_scan_deadline()
            )
            importlib.import_module("teatree.loop.owner_card_hold").route_held_cards()
        except (OperationalError, ProgrammingError):
            raise
        except Exception:
            logger.exception("DeferredQuestionPosterScanner: composing failed; posting the cards already worded")

    def _follow_up_settled_cards(self) -> None:
        from teatree.core.notify import resolve_owner_dm_backend
        from teatree.core.owner_dm.card_followups import announce_acted_cards, close_withdrawn_cards

        backend = self.backend or resolve_owner_dm_backend()[0]
        announce_acted_cards(backend)
        if backend is not None:
            close_withdrawn_cards(backend)

    def scan(self) -> list[ScanSignal]:
        from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions

        try:
            self._compose()
            mirrored, total = drain_unmirrored_deferred_questions(
                overlay=self.overlay, backend=self.backend, user_id=self.user_id, deadline=current_scan_deadline()
            )
            self._follow_up_settled_cards()
        except (OperationalError, ProgrammingError):
            logger.info("DeferredQuestionPosterScanner: DeferredQuestion unavailable (DB not migrated yet) — skipping")
            return []
        if mirrored == 0:
            return []
        return [
            ScanSignal(
                kind="deferred_question.mirrored",
                summary=f"posted {mirrored}/{total} pending question(s) to Slack",
                payload={"mirrored": mirrored, "total": total},
            ),
        ]
