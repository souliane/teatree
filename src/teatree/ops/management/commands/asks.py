"""``t3 teatree asks`` — the owner-ask store: what the owner asked, as pointer and summary, and its progress."""

import datetime as dt
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.ops.management.commands._asks_obligation_commands import ObligationCommands
from teatree.ops.management.commands._asks_obligation_commands import publish_snapshot as _publish
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError
from teatree.ops.models.owner_ask import Evidence, OwnerAsk, OwnerAskError, OwnerAskVersion
from teatree.ops.models.owner_ask_confirmation import Confirmation
from teatree.ops.models.owner_ask_confirmation import accept_version as put_in_force
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import (
    OWNER_WORD_KINDS,
    READ_BACK_KINDS,
    Actor,
    AskState,
    RefKind,
    VersionKind,
)
from teatree.ops.models.owner_proof import NotOwnerProofError, OwnerProof
from teatree.owner_asks import cards, snapshot, stall
from teatree.owner_asks import flush as ledger_flush
from teatree.owner_asks.dispatch import tick as dispatch_tick
from teatree.owner_asks.filing import file_request, message_for_filing
from teatree.owner_asks.importer import ImportReport, LedgerError, import_markdown, import_row, import_ticket, load_rows
from teatree.owner_asks.recording import file_new_ask
from teatree.owner_asks.report import build, detail, detail_lines, shown, status_lines
from teatree.owner_asks.restatement import restate as restate_ask
from teatree.owner_asks.verify import ReadBackError, absolute, read_back
from teatree.owner_asks.verify import verify as verify_asks
from teatree.seam_default.credentials import FACTORY_OVERLAY

_JSON_HELP = "Emit JSON."
_TICKET_HELP = "Link the ask to this ticket (pk)."
_ASKER_HELP = "The GitLab handle of the admin who asked; with none named it is the admin who holds the merge pool."
_SUMMARY_HELP = "Your own summary of the words, at most 240 characters; never a copy of them."


def _owner(asker: str = "") -> Operator:
    try:
        return Operator.objects.named_admin(asker)
    except OperatorRoleError as exc:
        raise CommandError(str(exc)) from exc


@contextmanager
def _refused() -> Iterator[None]:
    try:
        yield
    except (OwnerAskError, NotOwnerProofError, LedgerError, IntegrityError) as exc:
        msg = f"refused: {exc}"
        raise CommandError(msg) from exc


def _ask(ask_id: int) -> OwnerAsk:
    ask = OwnerAsk.objects.select_related("asker", "ticket").filter(pk=ask_id).first()
    if ask is None:
        msg = f"no ask:{ask_id}"
        raise CommandError(msg)
    return ask


class OwnerCommand(StrEnum):
    ACK = "ack"
    ACCEPT = "accept"
    WITHDRAW = "withdraw"
    FLAG = "flag"
    WAIT = "wait"


_VERB_PATTERN = {
    OwnerCommand.ACK: "ack(?:nowledge)?",
    OwnerCommand.ACCEPT: "accept",
    OwnerCommand.WITHDRAW: "withdraw",
    OwnerCommand.FLAG: "flag",
    OwnerCommand.WAIT: "wait",
}


@contextmanager
def _owner_word(ask: OwnerAsk, message_ts: str, command: OwnerCommand, tail: str = "") -> Iterator[OwnerProof]:
    row = PendingChatInjection.objects.filter(overlay=FACTORY_OVERLAY, slack_ts=message_ts).first()
    if row is None:
        msg = f"no direct message {message_ts} was received"
        raise CommandError(msg)
    typed = re.compile(rf"\s*{_VERB_PATTERN[command]}\s+ask[\s:#-]*{ask.pk}{re.escape(tail)}\s*[.!]?\s*", re.IGNORECASE)
    if not typed.fullmatch(row.text):
        msg = f"direct message {message_ts} is not the owner's own command: they type `{command} ask {ask.pk}{tail}`"
        raise CommandError(msg)
    with _refused(), transaction.atomic():
        message = OwnerAskMessage.objects.capture_pending_chat(row)
        if message is None:
            msg = f"direct message {message_ts} is not from the owner"
            raise NotOwnerProofError(msg)
        if message.is_filed_onto(ask):
            message.mark_as_owner_command(command)
        else:
            message.file(ask=ask, summary=f"owner command: {command}", reason=f"owner command: {command}")
        yield OwnerProof.from_direct_message(row)


def _proposed_version(ask: OwnerAsk, number: int) -> OwnerAskVersion:
    version = ask.versions.filter(number=number).first()
    if version is None:
        msg = f"ask:{ask.pk} has no version {number}"
        raise CommandError(msg)
    return version


def _ticket(ticket_pk: int | None) -> Ticket | None:
    if ticket_pk is None:
        return None
    ticket = Ticket.objects.filter(pk=ticket_pk).first()
    if ticket is None:
        msg = f"no ticket {ticket_pk}"
        raise CommandError(msg)
    return ticket


class ProposalKind(StrEnum):
    NARROW = VersionKind.NARROW
    DEFER = VersionKind.DEFER
    REWORD = VersionKind.REWORD


class Command(ObligationCommands, TyperCommand):
    @initialize()
    def init(self) -> None:
        """What the owner asked, as pointer and summary, and how far each ask has come; forward only, with evidence.

        `status` exits 1 while any ask is stale, STALLED or UNATTENDED,
        has changed evidence, or an owner message outside transcript capture is unfiled.
        An ask closes and a changed version takes effect only on the owner's own word (`ack`, `withdraw`).
        """

    @command()
    def status(
        self,
        *,
        as_json: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False,
        done_check: Annotated[bool, typer.Option(help="Also exit 1 while any ask is still open.")] = False,
        local_work: Annotated[str, typer.Option(help="With --done-check: a manifest path on the box.")] = "",
    ) -> None:
        """Counts per state, open asks with idle time and versions, unfiled requests and held fallbacks."""
        OwnerAskMessage.objects.backfill_from_pending_chat()
        report = build(timezone.now())
        snapshot.publish(report.document)
        if as_json:
            self.stdout.write(json.dumps(report.document, indent=2))
        else:
            self.stdout.write("\n".join(status_lines(report.document)))
        with _refused():
            done = ledger_flush.done_check(report.document, local_work) if done_check else ledger_flush.FlushVerdict()
        if done.lines and not as_json:
            self.stdout.write("\n".join(done.lines))
        if report.needs_attention or done.refused:
            raise SystemExit(1)

    @command()
    def flush(
        self, *, file: Annotated[str, typer.Option(help="A manifest path on the box; without it, stdin.")] = ""
    ) -> None:
        """Refuse while anything the session still runs is not in the ledger."""
        with _refused():
            verdict = ledger_flush.flush(file)
        self.stdout.write("\n".join(verdict.lines))
        if verdict.refused:
            raise SystemExit(1)

    @command(name="list")
    def list_asks(
        self, *, all_states: Annotated[bool, typer.Option("--all", help="Include closed asks.")] = False
    ) -> None:
        """One line per ask."""
        asks = (OwnerAsk.objects.all() if all_states else OwnerAsk.objects.open()).with_times_asked()
        unattended = {ask.pk for ask in stall.unattended()}
        for ask in asks:
            repeat = f" x{ask.times_asked}" if ask.times_asked > 1 else ""
            marker = "\tUNATTENDED" if ask.pk in unattended else ""
            self.stdout.write(f"ask:{ask.pk}{repeat}\t{ask.state}\t{shown(ask.title)}{marker}")

    @command()
    def show(self, ask_id: int, *, as_json: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False) -> None:
        """One ask in full: every version, message and event."""
        try:
            document = detail(ask_id)
        except OwnerAskError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(document, indent=2) if as_json else "\n".join(detail_lines(document)))

    @command()
    def add(
        self,
        words: str,
        *,
        summary: Annotated[str, typer.Option(help=_SUMMARY_HELP)],
        ticket: Annotated[int | None, typer.Option(help=_TICKET_HELP)] = None,
        asker: Annotated[str, typer.Option(help=_ASKER_HELP)] = "",
    ) -> None:
        """Record an ask the owner gave outside Slack and the transcripts: only a digest and your summary are kept."""
        try:
            ask = file_new_ask(words, summary=summary, ticket=ticket, asker=asker)
        except OwnerAskError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"ask:{ask.pk}")
        _publish()

    @command()
    def propose(
        self,
        ask_id: int,
        words: str,
        *,
        kind: Annotated[ProposalKind, typer.Option(help="How it differs.")],
        summary: Annotated[str, typer.Option(help="A shorter line for it, at most 240 characters.")] = "",
    ) -> None:
        """Propose narrowing, deferring or rewording an ask; nothing changes until the owner accepts it."""
        ask = _ask(ask_id)
        with _refused():
            version = ask.propose_version(kind.value, words, author=Actor.AGENT, summary=summary)
        _publish()
        self.stdout.write(f"ask:{ask.pk} v{version.number} proposed; the owner's version stays in force")

    @command()
    def restate(
        self,
        ask_id: int,
        *,
        does: Annotated[str, typer.Option(help="What you will do, in your own words.")] = "",
        does_not: Annotated[str, typer.Option(help="What you will not do.")] = "",
        touches: Annotated[str, typer.Option(help="The tickets and repositories it touches.")] = "",
        summary: Annotated[str, typer.Option(help="A shorter line for it, at most 240 characters.")] = "",
    ) -> None:
        """Write the factory's reading of an owner ask: the person confirms it on a card before anything is built."""
        ask = _ask(ask_id)
        with _refused():
            version = restate_ask(ask, does=does, does_not=does_not, touches=touches, summary=summary)
        _publish()
        self.stdout.write(f"ask:{ask.pk} v{version.number} restated; nothing is built until the person confirms it")

    @command()
    def file(
        self,
        message_id: int,
        *,
        summary: Annotated[str, typer.Option(help=_SUMMARY_HELP)] = "",
        ask: Annotated[int | None, typer.Option(help="File it to this existing ask.")] = None,
        not_an_ask: Annotated[str | None, typer.Option(help="It is no ask, for this reason.")] = None,
        card: Annotated[int | None, typer.Option(help="It answers this question card (pk).")] = None,
    ) -> None:
        """Give an owner message its one disposition: a new ask, an existing ask, a card answer, or no ask.

        Filing needs your summary: read the message at its source_ref (`asks show`) and write it in your own words.
        A new ask for a message sent before owner messages were filed waits on one card to the owner.
        """
        chosen = (not_an_ask is not None, card is not None, ask is not None)
        if sum(chosen) > 1:
            msg = "refused: a message gets exactly one disposition: give only one of --ask, --card or --not-an-ask"
            raise CommandError(msg)
        if not_an_ask is not None and not not_an_ask.strip():
            msg = "refused: --not-an-ask needs a reason"
            raise CommandError(msg)
        with _refused():
            message = message_for_filing(message_id)
            if not_an_ask is not None:
                message.mark_not_an_ask(not_an_ask)
                self.stdout.write(f"message:{message.pk} is not an ask")
            elif card is not None:
                question = DeferredQuestion.objects.filter(pk=card).first()
                if question is None:
                    msg = f"no question {card}"
                    raise CommandError(msg)
                message.mark_card_answer(question)
                self.stdout.write(f"message:{message.pk} answers question {card}")
            elif ask is not None:
                filed = message.file(summary=summary, ask=_ask(ask))
                self.stdout.write(f"message:{message.pk} filed to ask:{filed.pk}")
            else:
                receipt = file_request(message, summary)
                if (question_id := receipt["question_id"]) is not None:
                    self.stdout.write(
                        f"message:{message.pk} waits on question {question_id}: it is filed only on a yes"
                    )
                else:
                    self.stdout.write(f"message:{message.pk} filed to ask:{receipt['ask_id']}")
        _publish()

    @command()
    def evidence(
        self,
        ask_id: int,
        *,
        kind: Annotated[RefKind, typer.Option(help="What the reference points at.")],
        ref: Annotated[str, typer.Option(help="The URL, path, path:line or id.")],
        to: Annotated[AskState | None, typer.Option(help="Move the ask to this state with this evidence.")] = None,
        observed: Annotated[str, typer.Option(help="What was seen (task and note references).")] = "",
    ) -> None:
        """Record evidence for an ask, and optionally move it one step forward with it."""
        if kind in OWNER_WORD_KINDS:
            msg = f"{kind} is the owner's word, which an agent cannot record as its evidence"
            raise CommandError(msg)
        ask = _ask(ask_id)
        ref = absolute(kind, ref)
        with _refused():
            ask.require_open()
            if (
                refusal := Confirmation(ask).evidence_refusal(kind, ref, delivers=to == AskState.DELIVERED)
            ) is not None:
                raise OwnerAskError(refusal)
            try:
                seen = read_back(kind, ref) if kind in READ_BACK_KINDS else observed
                if to is None:
                    ask.record_evidence(Evidence(kind, ref, seen), actor=Actor.AGENT)
                else:
                    ask.advance(to, Evidence(kind, ref, seen), actor=Actor.AGENT)
            except ReadBackError as exc:
                msg = f"no evidence without a read-back: {exc}"
                raise CommandError(msg) from exc
        _publish()
        self.stdout.write(f"ask:{ask.pk} {ask.state}; read back {shown(seen)}")

    @command()
    def ack(
        self,
        ask_id: int,
        *,
        message: Annotated[str, typer.Option(help="Slack ts of the owner's direct message that says so.")],
        accept_version: Annotated[int | None, typer.Option(help="Put this proposed version in force instead.")] = None,
    ) -> None:
        """Acknowledge a delivered ask, or put a proposed version in force, on the owner's own direct message."""
        ask = _ask(ask_id)
        verb = OwnerCommand.ACK if accept_version is None else OwnerCommand.ACCEPT
        tail = f" v{accept_version}" if accept_version is not None else ""
        with _owner_word(ask, message, verb, tail) as proof:
            if accept_version is None:
                ask.acknowledge(proof)
            else:
                put_in_force(_proposed_version(ask, accept_version), proof, confirmer=f"slack:{proof.slack_id}")
        _publish()
        self.stdout.write(f"ask:{ask.pk} {'acknowledged' if accept_version is None else f'v{accept_version} in force'}")

    @command()
    def withdraw(
        self, ask_id: int, *, message: Annotated[str, typer.Option(help="Slack ts of the owner's DM.")]
    ) -> None:
        """Withdraw an ask on the owner's own direct message."""
        ask = _ask(ask_id)
        with _owner_word(ask, message, OwnerCommand.WITHDRAW) as proof:
            ask.withdraw(proof)
        _publish()
        self.stdout.write(f"ask:{ask.pk} withdrawn")

    @command()
    def flag(
        self, ask_id: int, *, message: Annotated[str, typer.Option(help="Slack ts of the owner's DM `flag ask N`.")]
    ) -> None:
        """Flag an ask on the owner's own direct message, so the stalled-work alarm watches it."""
        ask = _ask(ask_id)
        with _owner_word(ask, message, OwnerCommand.FLAG) as proof:
            ask.flag(proof)
        _publish()
        self.stdout.write(f"ask:{ask.pk} flagged")

    @command()
    def wait(
        self,
        ask_id: int,
        *,
        until: Annotated[str, typer.Option(help="The last day of the wait, YYYY-MM-DD.")],
        message: Annotated[str, typer.Option(help="Slack ts of the owner's DM `wait ask N until YYYY-MM-DD`.")],
    ) -> None:
        """Accept a wait on the owner's own direct message: the stalled-work alarm stays quiet through that day."""
        ask = _ask(ask_id)
        try:
            day = dt.date.fromisoformat(until)
        except ValueError as exc:
            msg = f"refused: {until!r} is not a YYYY-MM-DD date"
            raise CommandError(msg) from exc
        with _owner_word(ask, message, OwnerCommand.WAIT, f" until {day.isoformat()}") as proof:
            ask.accept_wait(proof, until=day)
        _publish()
        self.stdout.write(f"ask:{ask.pk} waits until {day.isoformat()}")

    @command(name="import")
    def import_ledger(
        self,
        *,
        file: Annotated[
            str, typer.Option(help='The ledger export: {"asks": [{text, summary, state, evidence, ...}]}.')
        ] = "",
        markdown: Annotated[str, typer.Option(help="Read a markdown ledger; one unfiled message per owner line.")] = "",
        day: Annotated[str, typer.Option(help="UTC day to import from markdown, YYYY-MM-DD.")] = "",
        dry_run: Annotated[bool, typer.Option(help="Count markdown entries without writing.")] = False,
        ticket: Annotated[
            list[int] | None, typer.Option(help="A ticket born from an owner DM (pk), repeatable.")
        ] = None,
    ) -> None:
        """Import JSON or markdown (--markdown PATH --day YYYY-MM-DD) and DM tickets: digests and summaries only."""
        owner = _owner()
        if markdown:
            if file or ticket or not day:
                msg = "--markdown needs --day and cannot be combined with --file or --ticket"
                raise CommandError(msg)
            try:
                selected_day = dt.date.fromisoformat(day)
            except ValueError as exc:
                msg = "--day must be YYYY-MM-DD"
                raise CommandError(msg) from exc
            with _refused():
                imported = import_markdown(Path(markdown), selected_day, owner, dry_run=dry_run)
            if not dry_run:
                _publish()
            self.stdout.write(
                f"lines read={imported.lines_read} entries matched={imported.entries_matched} "
                f"unfiled={imported.unfiled} already present={imported.already_present} "
                f"unrecognised owner bullets={imported.unrecognised}"
            )
            return
        if day or dry_run:
            msg = "--day and --dry-run require --markdown"
            raise CommandError(msg)
        report = ImportReport(source=file)
        with _refused(), transaction.atomic():
            for number, row in enumerate(load_rows(file) if file else [], start=1):
                import_row(number, row, owner, report)
            for pk in ticket or []:
                import_ticket(_ticket(pk), report)
        _publish()
        self.stdout.write(
            f"created {[f'ask:{pk}' for pk in report.created]}; {report.already_imported} already imported; "
            f"{report.closed} closed rows left to the owner's ledger"
        )

    @command()
    def link(
        self, ask_id: int, *, agent_id: Annotated[str, typer.Option(help="The harness agent id working it.")]
    ) -> None:
        """Name the interactive agent working an ask, so the loop starts no second worker until it goes stale."""
        ask = _ask(ask_id)
        with _refused():
            ask.require_open()
            if (refusal := Confirmation(ask).build_refusal) is not None:
                raise OwnerAskError(refusal)
            ask.link_agent(agent_id)
        _publish()
        self.stdout.write(f"ask:{ask.pk} is worked by agent:{agent_id}")

    @command()
    def need(self, ask_id: int, question: str) -> None:
        """Ask the owner for an input the work cannot go on without: one card, answered in their own DMs."""
        ask = _ask(ask_id)
        with _refused():
            card = cards.ask_for_input(ask, question)
        _publish()
        self.stdout.write(f"ask:{ask.pk} waits on question {card.pk}")

    @command()
    def tick(self) -> None:
        """Run message filing on every pass and dispatch ask workers while the ask loop is on."""
        report = dispatch_tick(timezone.now())
        if not report.enabled:
            self.stdout.write("owner_asks_loop_enabled is off: switched off, no ask worker dispatched")
        self.stdout.write(report.line)
        for line in report.unreadable:
            self.stdout.write(f"UNREADABLE {line}")
        _publish()

    @command()
    def verify(self, *, ask: Annotated[int | None, typer.Option(help="Only this ask.")] = None) -> None:
        """Re-read every forge, file and snippet reference and flag the asks whose artefact changed; exits 1 on any."""
        if ask is None:
            asks = list(OwnerAsk.objects.open())
        else:
            named = _ask(ask)
            with _refused():
                named.require_open()
            asks = [named]
        mismatches, unreadable = verify_asks(asks)
        _publish()
        for event in mismatches:
            self.stdout.write(f"ask:{event.ask_id} STALE {shown(event.ref)}: {shown(event.observed)}")
        for line in unreadable:
            self.stdout.write(f"UNREADABLE {line}")
        if mismatches or unreadable:
            raise SystemExit(1)
