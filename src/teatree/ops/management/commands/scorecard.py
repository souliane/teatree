"""``t3 teatree scorecard`` — the stored scorecard of a ticket or a merge request, read from the database only."""

import json
import re
from datetime import UTC, datetime
from typing import Annotated, TypedDict, cast

import typer
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.models import Ticket
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_proof import NotOwnerProofError, OwnerProof
from teatree.scorecard.constants import MR_KEY, TICKET_KEY, WAITS_KEY
from teatree.scorecard.inputs import task_facts
from teatree.scorecard.merge_time import MergeTimeUnreadableError, forge_merged_at
from teatree.scorecard.ticket_card import lifetime_end, lifetime_start
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.stdin_text import text_or_stdin

_JSON_HELP = "Print the stored card as JSON."
_MESSAGE_HELP = (
    "Slack ts of the owner's direct message `wait ticket N START END REASON` (N: number or id) stating this wait."
)


def _owner_wait_words(row: Ticket, external_wait: tuple[str, str], reason: str) -> re.Pattern[str]:
    named = "|".join(re.escape(name) for name in sorted({row.ticket_number, str(row.pk)}))
    start, end = (re.escape(value.strip()) for value in external_wait)
    words = r"\s+".join(re.escape(word) for word in reason.split())
    return re.compile(rf"\s*wait\s+ticket\s+#?(?:{named})\s+{start}\s+{end}\s+{words}\s*[.!]?\s*", re.IGNORECASE)


def _owner_word(message_ts: str, typed: re.Pattern[str]) -> OwnerProof:
    """The owner's proof that they asked for this wait: their own direct message, stating it word for word."""
    row = PendingChatInjection.objects.filter(overlay=FACTORY_OVERLAY, slack_ts=message_ts).first()
    if row is None:
        msg = f"no direct message {message_ts} was received"
        raise NotOwnerProofError(msg)
    if not typed.fullmatch(row.text):
        msg = f"direct message {message_ts} does not state this wait: they type `wait ticket N START END REASON`"
        raise NotOwnerProofError(msg)
    message = OwnerAskMessage.objects.capture_pending_chat(row)
    if message is None:
        msg = f"direct message {message_ts} is not from the owner"
        raise NotOwnerProofError(msg)
    proof = OwnerProof.from_direct_message(row)
    proof.require()
    if message.disposition == Disposition.UNFILED:
        message.mark_not_an_ask("owner command: scorecard wait")
    return proof


class StoredCard(TypedDict, total=False):
    """The keys the text view reads; the stored card holds more, and ``--json`` prints all of them."""

    url: str
    number: int
    elapsed_hours: float
    push_to_merge_hours: float
    scored_hours: float
    hours: dict[str, float]


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Scorecards: computed once when a merge request or ticket has merged, then only read."""

    @command()
    def show(
        self,
        *,
        ticket: Annotated[int | None, typer.Option("--ticket", help="Ticket id.")] = None,
        mr: Annotated[str | None, typer.Option("--mr", help="Merge request URL.")] = None,
        as_json: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False,
    ) -> None:
        """Print one stored card; a card that was never computed is an error."""
        if (ticket is None) == (mr is None):
            msg = "name exactly one of --ticket and --mr"
            raise CommandError(msg)
        card = self._ticket_card(ticket) if ticket is not None else self._mr_card(mr or "")
        if as_json:
            self.stdout.write(json.dumps(card, indent=2, sort_keys=True))
            return
        self.stdout.write(self._text(card))

    @command()
    def annotate(
        self,
        *,
        ticket: Annotated[int, typer.Option("--ticket", help="Ticket id.")],
        external_wait: Annotated[
            tuple[str, str], typer.Option("--external-wait", help="START END as ISO times; a wait outside the factory.")
        ],
        reason: Annotated[str, typer.Option("--reason", help="Why the ticket waited.")],
        message: Annotated[str, typer.Option("--message", help=_MESSAGE_HELP)],
    ) -> None:
        """Record a dated wait outside the factory (the owner paused the ticket) before the ticket merges.

        Only the owner annotates waits: the wait is recorded on their own direct message to the factory,
        which states it word for word, so an agent or loop process cannot record one.
        """
        reason = text_or_stdin(reason)
        if not reason.strip():
            msg = "a reason is required"
            raise CommandError(msg)
        start, end = (self._moment(value) for value in external_wait)
        if end <= start:
            msg = "the wait must end after it starts"
            raise CommandError(msg)
        try:
            with transaction.atomic():
                row = Ticket.objects.select_for_update().filter(pk=ticket).first()
                if row is None:
                    msg = f"no ticket {ticket}"
                    raise CommandError(msg)
                proof = _owner_word(message, _owner_wait_words(row, external_wait, reason))
                if TICKET_KEY in (row.extra or {}):
                    msg = f"ticket {ticket} already has its scorecard: it is computed once, when the ticket merged"
                    raise CommandError(msg)
                self._check_within_lifetime(row, start, end)
                self._check_no_overlap(row, start, end)
                entry = {
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "reason": reason.strip(),
                    "by": proof.slack_id,
                    "message": proof.ref,
                }
                row.merge_extra(append_to_lists={WAITS_KEY: [entry]})
        except (NotOwnerProofError, OwnerAskError) as refusal:
            msg = f"a wait is annotated from the owner's reply on Slack or a recorded owner grant: {refusal}"
            raise CommandError(msg) from refusal
        self.stdout.write(f"ticket {ticket}: recorded an external wait of {(end - start).total_seconds() / 3600:.1f} h")

    @staticmethod
    def _check_within_lifetime(row: Ticket, start: datetime, end: datetime) -> None:
        began = lifetime_start(row.pk, task_facts(row.pk))
        if began is None:
            msg = f"ticket {row.pk} has not started: a wait must fall inside its lifetime"
            raise CommandError(msg)
        ended = lifetime_end(row, timezone.now(), merge_time=_forge_merge_time)
        if start < began or end > ended:
            msg = f"the wait must fall inside the ticket's lifetime, from {began.isoformat()} to {ended.isoformat()}"
            raise CommandError(msg)

    @staticmethod
    def _check_no_overlap(row: Ticket, start: datetime, end: datetime) -> None:
        for recorded in (row.extra or {}).get(WAITS_KEY) or []:
            if not isinstance(recorded, dict):
                continue
            if (
                start < datetime.fromisoformat(str(recorded["end"]))
                and datetime.fromisoformat(str(recorded["start"])) < end
            ):
                msg = f"the wait overlaps the recorded wait {recorded['start']} to {recorded['end']}"
                raise CommandError(msg)

    @staticmethod
    def _moment(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as unreadable:
            msg = f"not an ISO time: {value!r}"
            raise CommandError(msg) from unreadable
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    @staticmethod
    def _ticket_card(ticket_id: int) -> StoredCard:
        row = Ticket.objects.filter(pk=ticket_id).first()
        card = (row.extra or {}).get(TICKET_KEY) if row else None
        if not isinstance(card, dict):
            msg = f"no scorecard is stored for ticket {ticket_id}: it is computed once, when its last MR merged"
            raise CommandError(msg)
        return cast("StoredCard", card)

    @staticmethod
    def _mr_card(url: str) -> StoredCard:
        for extra in Ticket.objects.filter(**{f"extra__{MR_KEY}__has_key": url}).values_list("extra", flat=True):
            if isinstance(card := extra[MR_KEY][url], dict):
                return cast("StoredCard", card)
        msg = f"no scorecard is stored for {url}: it is computed once, when the merge request merged"
        raise CommandError(msg)

    @staticmethod
    def _text(card: StoredCard) -> str:
        pairs = ", ".join(f"{cause} {value}" for cause, value in card.get("hours", {}).items())
        subject = card.get("url") or f"ticket {card.get('number')}"
        elapsed = card.get("elapsed_hours", card.get("push_to_merge_hours"))
        return f"{subject}: elapsed {elapsed} h, scored {card.get('scored_hours')} h; {pairs}"


def _forge_merge_time(url: str) -> datetime:
    try:
        return forge_merged_at(url)
    except MergeTimeUnreadableError as unreadable:
        raise CommandError(str(unreadable)) from unreadable
