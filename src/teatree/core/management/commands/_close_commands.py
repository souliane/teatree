"""``t3 <overlay> ticket bulk-close`` / ``fold`` / ``fold-check`` / ``attach-gaps`` / the two gate overrides.

Factored out of ``ticket.py`` as a :class:`CloseCommands` mixin (the module-health
LOC cap), exactly like ``RubricCommands`` / ``ContextCommands``: django-typer
collects ``@command`` methods from every ``TyperCommand`` base in the MRO, so
these mount under ``t3 <overlay> ticket bulk-close`` / ``fold`` / ``fold-check`` /
``integration-review-override`` / ``fix-record-override`` with the CLI surface unchanged.

``bulk-close`` closes (``ignore``) a batch of tickets behind the no-bulk-close
guard (:func:`teatree.core.gates.bulk_close_gate.check_bulk_close`); ``fold`` and
``fold-check`` are the close's precondition under the backlog sweep's group-first
posture — a member's body moves into its host verbatim, and the host is
re-read and proved to carry it before the standalone row is retired;
``attach-gaps`` is the same fold for the dream gaps a pass left pending on the umbrella host;
``integration-review-override`` records the audited escape hatch for the
cross-repo integration-review gate, and ``fix-record-override`` the one for the
fix-ticket FixRecord DoD gate, whose refusal prescribes this command.
"""

import json
from pathlib import Path
from typing import Annotated, TypedDict

import typer
from django.db import transaction
from django_fsm import TransitionNotAllowed
from django_typer.management import TyperCommand, command

from teatree.core.gates.bulk_close_gate import check_bulk_close
from teatree.core.gates.fold_preservation import check_fold_preserved, fold_body
from teatree.core.issue_writes.close_hold import ticket_hold
from teatree.core.issue_writes.sweep_attribution import SweepScopeRefusedError, refuse_unattributed_sweep_write
from teatree.core.models import Ticket
from teatree.core.models.dream_gap_ledger import (
    DreamGapLedgerError,
    dream_umbrella_url,
    return_member_gaps,
    umbrella_ticket,
)
from teatree.core.models.types import DreamGapEntry
from teatree.loops.dream.gap_attach import GapAttachError, attach_dream_gaps
from teatree.loops.dream.umbrella_ledger import code_host_for
from teatree.utils.stdin_text import text_or_stdin


class BulkCloseResult(TypedDict, total=False):
    closed: bool
    closed_ids: list[int]
    refused: bool
    reason: str


class ReturnGapsResult(TypedDict):
    returned: bool
    ticket_ids: list[int]
    gap_keys: dict[int, list[str]]


class FoldResult(TypedDict, total=False):
    folded: bool
    member_ref: str
    out: str


class FoldCheckResult(TypedDict, total=False):
    preserved: bool
    reason: str


class AttachGapsResult(TypedDict, total=False):
    host_id: int
    attached: list[str]
    task_id: int | None


def _manifest_items(raw: str) -> list[DreamGapEntry]:
    """A JSON list of ``{"gap_key", "theme"?}`` objects or bare gap keys; ``[]`` for anything else."""
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    return [{"gap_key": item} if isinstance(item, str) else item for item in items if isinstance(item, str | dict)]


class IntegrationReviewOverrideResult(TypedDict, total=False):
    ticket_id: int
    reason: str


class FixRecordOverrideResult(TypedDict, total=False):
    ticket_id: int
    reason: str


class CloseCommands(TyperCommand):
    """Mixin holding the close-flow commands."""

    @command(name="bulk-close")
    def bulk_close(
        self,
        *,
        ids: Annotated[str, typer.Option("--ids", help="Comma-separated ticket ids to close (ignore).")] = "",
        confirm: Annotated[
            str,
            typer.Option("--confirm", help="Comma-separated per-item confirmation tokens (each an id)."),
        ] = "",
        sweep_run_id: Annotated[
            str, typer.Option(help="Active `ticket sweep-begin` run the retirement belongs to.")
        ] = "",
    ) -> BulkCloseResult:
        """Close (``ignore``) a batch of tickets, gated by the no-bulk-close guard.

        A batch of more than ``BULK_CLOSE_THRESHOLD`` tickets is refused unless
        every id is echoed in ``--confirm`` — so a mis-scoped sweep cannot
        mass-close silently. A batch at or under the threshold needs no
        confirmation.
        """
        target_ids = [chunk.strip() for chunk in ids.split(",") if chunk.strip()]
        confirmed = [chunk.strip() for chunk in confirm.split(",") if chunk.strip()]
        if not target_ids:
            self.stderr.write("  bulk-close refused: --ids is required (comma-separated ticket ids)")
            raise SystemExit(1)

        refusal = check_bulk_close(items=target_ids, confirmed_tokens=confirmed)
        if refusal:
            self.stdout.write(f"  {refusal}")
            return {"refused": True, "reason": refusal}

        live, unswept = [], []
        for ticket in Ticket.objects.filter(pk__in=target_ids):
            held = ticket_hold(ticket)
            if held:
                live.append(f"{ticket.pk} ({held})")
            try:
                refuse_unattributed_sweep_write(ticket.issue_url, sweep_run_id)
            except SweepScopeRefusedError as exc:
                unswept.append(f"{ticket.pk} ({exc})")
        if live:
            return self._bulk_close_refused(f"live ticket(s) are not closed by a sweep: {', '.join(live)}")
        if unswept:
            return self._bulk_close_refused(f"ticket(s) this sweep may not retire: {', '.join(unswept)}")

        closed: list[int] = []
        try:
            with transaction.atomic():
                for raw_id in target_ids:
                    ticket = self._resolve(int(raw_id))
                    ticket.ignore()
                    ticket.save()
                    closed.append(int(ticket.pk))
        except TransitionNotAllowed as exc:
            # The atomic block already rolled back, so nothing was closed — a
            # ticket in the batch (e.g. an already-DELIVERED/IGNORED one) cannot
            # transition to IGNORED. Surface it cleanly instead of a traceback.
            return self._bulk_close_refused(f"a ticket cannot be closed from its current state ({exc})")
        self.stdout.write(f"  closed {len(closed)} ticket(s): {', '.join(str(cid) for cid in closed)}")
        return {"closed": True, "closed_ids": closed}

    @command(name="return-gaps")
    def return_gaps(
        self,
        *,
        ids: Annotated[str, typer.Option("--ids", help="Comma-separated legacy member ticket ids.")] = "",
        confirm: Annotated[str, typer.Option("--confirm", help="Per-id confirmation above the bulk threshold.")] = "",
        advanced: Annotated[str, typer.Option("--advanced", help="Per-id permission for progressed tickets.")] = "",
    ) -> ReturnGapsResult:
        """Return guarded legacy gap members to the dream umbrella."""
        target_ids = [chunk.strip() for chunk in ids.split(",") if chunk.strip()]
        confirmed = [chunk.strip() for chunk in confirm.split(",") if chunk.strip()]
        advanced_ids = {chunk.strip() for chunk in advanced.split(",") if chunk.strip()}
        if not target_ids or any(not raw.isdigit() for raw in target_ids) or len(target_ids) != len(set(target_ids)):
            self.stderr.write("  return-gaps refused: --ids needs unique numeric ticket ids")
            raise SystemExit(1)
        if any(not raw.isdigit() for raw in advanced_ids):
            self.stderr.write("  return-gaps refused: --advanced needs numeric ticket ids")
            raise SystemExit(1)
        if not advanced_ids.issubset(target_ids):
            self.stderr.write("  return-gaps refused: --advanced ids must appear in --ids")
            raise SystemExit(1)
        refusal = check_bulk_close(items=target_ids, confirmed_tokens=confirmed)
        if refusal:
            self.stderr.write(f"  return-gaps refused: {refusal}")
            raise SystemExit(1)
        try:
            with transaction.atomic():
                returned = {
                    int(raw): return_member_gaps(self._resolve(int(raw)), advanced=raw in advanced_ids)
                    for raw in target_ids
                }
        except (DreamGapLedgerError, TransitionNotAllowed) as exc:
            self.stderr.write(f"  return-gaps refused: {exc}")
            raise SystemExit(1) from None
        self.print_result = False
        self.stdout.write(f"  returned gaps from {len(returned)} ticket(s)")
        return {"returned": True, "ticket_ids": list(returned), "gap_keys": returned}

    @command(name="fold")
    def fold(
        self,
        *,
        host_body: Annotated[str, typer.Option("--host-body", help="Path to the host ticket's current body.")] = "",
        member_body: Annotated[str, typer.Option("--member-body", help="Path to the folded member's body.")] = "",
        member_ref: Annotated[str, typer.Option("--member-ref", help="The member's ref, e.g. `#4247`.")] = "",
        member_title: Annotated[str, typer.Option("--member-title", help="The member's title.")] = "",
        out: Annotated[str, typer.Option("--out", help="Where to write the merged host body.")] = "",
    ) -> FoldResult:
        """Merge a member ticket's body into its host's, verbatim.

        The sweep groups aggressively and closes nothing for real, so a member row is
        retired only after this has moved its substance into an existing host. The copy
        is verbatim and idempotent per ``--member-ref``, which is what makes the
        ``fold-check`` re-read afterwards a real proof rather than a formality.
        """
        missing = [
            flag
            for flag, value in (
                ("--host-body", host_body),
                ("--member-body", member_body),
                ("--member-ref", member_ref),
            )
            if not value.strip()
        ]
        if missing or not out.strip():
            required = ", ".join([*missing, *([] if out.strip() else ["--out"])])
            self.stderr.write(f"  fold refused: {required} is required")
            raise SystemExit(1)

        merged = fold_body(
            host_body=self._read(host_body),
            member_ref=member_ref.strip(),
            member_title=member_title,
            member_body=self._read(member_body),
        )
        Path(out).write_text(merged, encoding="utf-8")
        # django-typer str()-es a handler's return onto stdout unless this is pinned, which
        # would put a Python repr on the data channel beside the human line below.
        self.print_result = False
        self.stdout.write(f"  folded {member_ref.strip()} into the host body -> {out}")
        return {"folded": True, "member_ref": member_ref.strip(), "out": out}

    @command(name="fold-check")
    def fold_check(
        self,
        *,
        host_body: Annotated[str, typer.Option("--host-body", help="Path to the host body to prove.")] = "",
        member_body: Annotated[str, typer.Option("--member-body", help="Path to the folded member's body.")] = "",
        strict: Annotated[
            bool,
            typer.Option(
                "--strict",
                help=(
                    "Require every line of the member's body to be in the host: the literal proof for an "
                    "unedited fold (a rewritten host fails it). Default: check the member's links, "
                    "acceptance-criteria bullets and file:line citations."
                ),
            ),
        ] = False,
    ) -> FoldCheckResult:
        """Prove a host body still carries the folded member's substance.

        Run it against the host body re-read off the forge, before retiring the member's
        row: a host that summarised instead of moving the body fails here, so the close
        that would have discarded the idea never happens. Exits non-zero on a loss.

        The default fits a host rewritten into one current description, whose lines
        are reflowed by construction: it checks the member's links, acceptance-criteria
        bullets and file:line citations, and refuses a member that has none of them. Pass
        ``--strict`` for the literal proof that every line of the member's body is in the host.
        """
        if not host_body.strip() or not member_body.strip():
            self.stderr.write("  fold-check refused: --host-body and --member-body are required")
            raise SystemExit(1)

        refusal = check_fold_preserved(
            member_body=self._read(member_body), host_body=self._read(host_body), strict=strict
        )
        if refusal:
            self.stdout.write(f"  {refusal}")
            raise SystemExit(1)
        self.print_result = False
        if strict:
            self.stdout.write("  fold preserved: every line of the member's body is in the host body")
        else:
            self.stdout.write(
                "  fold preserved (evergreen): every link, acceptance criterion and file:line citation of the "
                "member's body is in the host body; prose was not compared, so read the rewrite"
            )
        return {"preserved": True}

    @command(name="attach-gaps")
    def attach_gaps(
        self,
        host_id: int,
        *,
        manifest: Annotated[
            str,
            typer.Option("--manifest", help='JSON list of {"gap_key": ..., "theme": ...} objects or bare gap keys.'),
        ] = "",
        sweep_run_id: Annotated[
            str, typer.Option(help="Active `ticket sweep-begin` run the fold is counted against.")
        ] = "",
    ) -> AttachGapsResult:
        """Fold pending dream gaps into an existing host ticket, proved on the forge.

        The backlog sweep picks the host; this moves the gaps. Each gap's substance is folded
        into the host issue and re-read before anything is recorded, so a fold the forge did
        not keep attaches nothing and the gaps stay pending. Exits non-zero on any refusal.
        """
        host = Ticket.objects.filter(pk=host_id).first()
        umbrella = umbrella_ticket(dream_umbrella_url())
        items = _manifest_items(manifest)
        if not items:
            self.stderr.write("  attach-gaps refused: --manifest must be a non-empty JSON list of gap keys")
            raise SystemExit(1)
        code_host = code_host_for(host.issue_url) if host is not None else None
        if host is None or umbrella is None or code_host is None:
            reason = "no such host ticket" if host is None else "no umbrella ticket or no code host for the host issue"
            self.stderr.write(f"  attach-gaps refused: {reason}")
            raise SystemExit(1)
        try:
            outcome = attach_dream_gaps(host, items, umbrella=umbrella, code_host=code_host, sweep_run_id=sweep_run_id)
        except GapAttachError as exc:
            self.stderr.write(f"  attach-gaps refused: {exc}")
            raise SystemExit(1) from exc
        if outcome.refusal:
            self.stderr.write(f"  attach-gaps refused: {outcome.refusal}")
            raise SystemExit(1)
        self.print_result = False
        self.stdout.write(f"  attached {len(outcome.attached)} gap(s) to ticket {host.pk}")
        return {"host_id": host.pk, "attached": outcome.attached, "task_id": outcome.task.pk if outcome.task else None}

    @command(name="integration-review-override")
    def integration_review_override(
        self,
        ticket_id: int,
        *,
        reason: Annotated[str, typer.Option("--reason", help="Why this >=2-repo ticket is exempt.")] = "",
    ) -> IntegrationReviewOverrideResult:
        """Record the audited escape hatch for the cross-repo integration-review gate.

        Sets ``extra['integration_review_override']`` so ``mark_delivered`` lets a
        legitimately-exempt >=2-repo ticket close without an integration-review
        artifact. A blank reason is refused — the override must be attributable.
        """
        reason = text_or_stdin(reason)
        if not reason.strip():
            self.stderr.write("  integration-review-override refused: --reason is required")
            raise SystemExit(1)
        ticket = self._resolve(ticket_id)
        ticket.merge_extra(set_keys={"integration_review_override": {"reason": reason.strip()}})
        self.stdout.write(f"  recorded integration-review override for ticket {ticket_id}")
        return {"ticket_id": ticket_id, "reason": reason.strip()}

    @command(name="fix-record-override")
    def fix_record_override(
        self,
        ticket_id: int,
        *,
        reason: Annotated[str, typer.Option("--reason", help="Why this fix needs no FixRecord.")] = "",
    ) -> FixRecordOverrideResult:
        """Record the audited exception for the fix-ticket FixRecord DoD gate.

        The ROUTE through that gate is the fixing agent's ``fix_record`` result-envelope
        member, which ``agents.fix_record_recorder`` validates and writes. This is the
        EXCEPTION beside it — a fix the kind heuristic mis-classifies, or a genuinely
        trivial one with no root cause to state. A blank reason is refused: a
        self-authored exception that names no reason is indistinguishable from a bypass.
        """
        reason = text_or_stdin(reason)
        if not reason.strip():
            self.stderr.write("  fix-record-override refused: --reason is required")
            raise SystemExit(1)
        ticket = self._resolve(ticket_id)
        ticket.record_fix_record_override(reason.strip())
        self.print_result = False
        self.stdout.write(f"  recorded FixRecord override for ticket {ticket_id}")
        return {"ticket_id": ticket_id, "reason": reason.strip()}

    def _bulk_close_refused(self, why: str) -> BulkCloseResult:
        refusal = f"{why}; no tickets were closed"
        self.stdout.write(f"  bulk-close refused: {refusal}")
        return {"refused": True, "reason": refusal}

    def _read(self, path: str) -> str:
        """Read a body file or abort the subcommand with a nonzero exit."""
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            self.stderr.write(f"  cannot read {path}: {exc}")
            raise SystemExit(1) from None

    def _resolve(self, ticket_id: int) -> Ticket:
        """Fetch a ticket or abort the subcommand with a nonzero exit."""
        try:
            return Ticket.objects.get(pk=ticket_id)
        except Ticket.DoesNotExist:
            self.stderr.write(f"  Ticket {ticket_id} not found")
            raise SystemExit(1) from None
