"""``t3 <overlay> ticket assess-e2e`` — record whether a change the path rules cannot judge shows in the application.

An :class:`E2eNeedCommands` mixin the ``ticket`` command inherits (the same MRO split as ``CloseCommands``), so
its LOC stays out of the cap-bound ``ticket.py``.

The overlay's path rules answer YES or NO for most diffs. For the rest (``E2eNeed.UNCERTAIN``) this command hands
the overlay each such file's diff, and stores the answer in ``Ticket.extra['e2e_need_assessment']`` bound to the
checkout heads and the changed files it judged. The ship gate, the CLEAR gate and the e2e scheduling only read that
record (:func:`teatree.core.evidence.e2e_need.assessed_not_visible`); none of them runs a model, because they run
inside a lock. A head that moves after the assessment makes the record stale, so the change needs e2e again.
"""

from typing import IO, Annotated, TypedDict, cast

import typer
from django_typer.management import TyperCommand, command

from teatree.core.evidence.e2e_block_statement import E2eBlock, state_block
from teatree.core.evidence.e2e_need_record import E2eNeedUnassessableError, record_e2e_need
from teatree.core.machine_output import emit
from teatree.core.models import Ticket
from teatree.core.models.e2e_blocked_outside import RECORDED_CAUSES, blocked_entry_at
from teatree.core.models.merge_clear import is_commit_sha


class AssessE2eResult(TypedDict, total=False):
    ticket_id: int
    need: str
    recorded: bool
    visible: bool
    confident: bool
    reason: str


class E2eBlockedResult(TypedDict, total=False):
    ticket_id: int
    head_sha: str
    cause: str
    noted: bool


def _blocked_refusal(*, head: str, cause: str, spec: str, detail: str) -> str:
    if not is_commit_sha(head) or not spec or not detail:
        return "--head-sha (40 hex), --spec and --detail are required"
    if cause not in RECORDED_CAUSES:
        causes = ", ".join(RECORDED_CAUSES)
        return f"{cause!r} is not a cause an e2e block records ({causes}); an e2e that can run must pass"
    return ""


class E2eNeedCommands(TyperCommand):
    """The ``ticket assess-e2e`` command, mounted via MRO inheritance."""

    @command(name="e2e-blocked")
    def e2e_blocked(
        self,
        ticket_id: int,
        *,
        head_sha: Annotated[
            str,
            typer.Option(
                "--head-sha", help="The 40-char head, optionally prefixed by the E2E task's request row and a colon."
            ),
        ] = "",
        cause: Annotated[str, typer.Option(help=f"One of {', '.join(RECORDED_CAUSES)}.")] = "",
        spec: Annotated[str, typer.Option(help="The e2e that was not run.")] = "",
        detail: Annotated[str, typer.Option(help="What was observed, in one line.")] = "",
    ) -> E2eBlockedResult:
        """Record that an e2e could not run, and for a cause outside the factory leave one note on the MR.

        ``--cause stack`` is the factory's own stack that did not come up: recorded with no note, it waives nothing.
        Refused for any other cause, and once an e2e was recorded at that head: an e2e that can run must pass.
        """
        ticket = Ticket.objects.filter(pk=ticket_id).first()
        request, separator, head = head_sha.strip().lower().rpartition(":")
        try:
            request_id = int(request) if separator else 0
        except ValueError:
            request_id = 0
        if separator and request_id <= 0:
            self.stderr.write("  e2e-blocked refused: prefix the head with a positive request row number")
            raise SystemExit(1)
        refusal = (
            f"ticket {ticket_id} not found"
            if ticket is None
            else _blocked_refusal(head=head, cause=cause.strip(), spec=spec.strip(), detail=detail.strip())
        )
        if not refusal and ticket is not None:
            refusal = state_block(
                ticket, head, E2eBlock(cause.strip(), spec.strip(), detail.strip()), request_id=request_id
            )
        if refusal or ticket is None:
            self.stderr.write(f"  e2e-blocked refused: {refusal}")
            raise SystemExit(1)
        ticket.refresh_from_db()
        entry = blocked_entry_at(ticket, head, request_id=request_id) or {}
        noted = bool(entry.get("noted"))
        if noted and ticket.release_opened_mr():
            ticket.save()
        recorded = entry.get("cause", cause.strip())
        result = E2eBlockedResult(ticket_id=int(ticket.pk), head_sha=head, cause=recorded, noted=noted)
        self.print_result = False
        human = (
            f"  ticket {ticket.pk}: the e2e is blocked from outside ({recorded}); the MR carries the note\n"
            if noted
            else f"  ticket {ticket.pk}: the e2e stack did not come up at {head[:8]}; the e2e still has to pass\n"
        )
        emit(
            result,
            json_output=False,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=human,
        )
        return result

    @command(name="assess-e2e")
    def assess_e2e(
        self,
        ticket_id: int,
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit the outcome as JSON.")] = False,
    ) -> AssessE2eResult:
        """Record whether the ticket's change shows in the application, when its paths could not say.

        Only a confident NO lifts the e2e requirement; every other answer, a failed assessor included, is recorded
        as needing e2e. A change the paths already settle is reported and nothing is recorded.
        """
        try:
            ticket = Ticket.objects.get(pk=ticket_id)
        except Ticket.DoesNotExist:
            self.stderr.write(f"  Ticket {ticket_id} not found")
            raise SystemExit(1) from None
        try:
            outcome = record_e2e_need(ticket)
        except E2eNeedUnassessableError as exc:
            self.stderr.write(f"  assess-e2e refused: {exc}.")
            raise SystemExit(1) from exc
        result = AssessE2eResult(ticket_id=int(ticket.pk), need=outcome.need.value, recorded=False)
        human = f"  ticket {ticket.pk}: the paths settle it as {outcome.need.value}; nothing to assess"
        if (assessment := outcome.assessment) is not None:
            result.update(
                recorded=True, visible=assessment.visible, confident=assessment.confident, reason=assessment.reason
            )
            human = (
                f"  ticket {ticket.pk}: {'no e2e needed' if assessment.settles_as_no else 'e2e needed'}"
                f" ({'confident' if assessment.confident else 'unsure'}): {assessment.reason}"
            )
        self.print_result = False
        emit(
            result,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=human,
        )
        return result
