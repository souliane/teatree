"""Record an independent critic and read the critic evidence for a commit."""

import json
from pathlib import Path
from typing import IO, Annotated, NotRequired, TypedDict, cast

import typer
from django.core.management import CommandError
from django_typer.management import TyperCommand, command

from teatree.core.backend_protocols import PrOpenState
from teatree.core.gates.critic_gate import CriticRecorder, ExistingCriticVerdictError
from teatree.core.machine_output import emit
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.critic_dispatch import CriticDispatch
from teatree.core.models.critic_finding import CriticFinding
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.merge_clear import is_commit_sha
from teatree.utils.url_slug import pr_ref_from_url


class CriticRecordReceipt(TypedDict):
    recorded: bool
    error: NotRequired[str]
    existing: NotRequired[bool]
    verdict_id: NotRequired[int]
    head_sha: NotRequired[str]


class CriticRecordCommands(TyperCommand):
    @command()
    def critic_findings(
        self,
        head_sha: str,
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON on stdout.")] = False,
    ) -> None:
        """Read stored critic findings and verdicts for the exact commit across tickets and transitions."""
        head = head_sha.strip().lower()
        if not is_commit_sha(head):
            msg = "Supply a full commit SHA."
            raise CommandError(msg)
        findings = list(
            CriticFinding.objects.filter(head_sha__iexact=head)
            .order_by("ticket_id", "transition", "rubric_item")
            .values("ticket_id", "transition", "rubric_item", "status", "detail", "adversarial_question")
        )
        verdicts = [
            {
                "ticket_id": verdict.ticket_id,
                "transition": verdict.transition,
                "grader": verdict.grader_identity,
                "recorded_at": verdict.recorded_at.isoformat(),
                "items": [item.as_dict() for item in verdict.item_verdicts()],
            }
            for verdict in CriticVerdict.objects.filter(head_sha=head).order_by(
                "ticket_id", "transition", "recorded_at", "pk"
            )
        ]
        if not (findings or verdicts):
            msg = f"No critic evidence recorded for {head}."
            raise CommandError(msg)
        result = {"head_sha": head, "findings": findings, "verdicts": verdicts}
        emit(
            result,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=None if json_output else json.dumps(result, indent=2, ensure_ascii=False),
        )

    @command()
    def critic_record(
        self,
        ticket_id: int,
        head_sha: str,
        envelope_file: Path,
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit the receipt as JSON.")] = False,
    ) -> CriticRecordReceipt:
        """Record an independent merge critic for a dispatched or current owned PR head."""
        self.print_result = False
        result = self._record_critic(ticket_id, head_sha, envelope_file)
        emit(
            result,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=str(result),
        )
        return result

    def _record_critic(self, ticket_id: int, head_sha: str, envelope_file: Path) -> CriticRecordReceipt:
        try:
            result = json.loads(envelope_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"recorded": False, "error": str(exc)}
        if not isinstance(result, dict) or not isinstance(result.get("critic_verdict"), dict):
            return {"recorded": False, "error": "file must contain a critic_verdict object"}
        dispatch = (
            CriticDispatch.objects.filter(ticket_id=ticket_id, transition="merge", head_sha=head_sha.lower())
            .select_related("task")
            .first()
        )
        if dispatch is None or dispatch.task is None:
            return self._record_hand_critic(ticket_id, head_sha.strip().lower(), result)
        return self._record_subject_critic(dispatch.ticket, dispatch.head_sha, result)

    def _record_hand_critic(self, ticket_id: int, head_sha: str, result: dict) -> CriticRecordReceipt:
        ticket = Ticket.objects.filter(pk=ticket_id).first()
        if ticket is None or not is_commit_sha(head_sha):
            return {"recorded": False, "error": "a known ticket and full current head SHA are required"}
        refs = {
            ref: url
            for url in PullRequest.objects.filter(ticket=ticket)
            .exclude(state__in=[PullRequest.State.MERGED, PullRequest.State.CLOSED])
            .values_list("url", flat=True)
            if (ref := pr_ref_from_url(url)) is not None
        }
        ref = next(iter(refs)) if len(refs) == 1 else None
        owner = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id) if ref is not None else None
        if ref is None or owner is None or owner.pk != ticket.pk:
            return {"recorded": False, "error": "ticket must uniquely own one active PR"}
        query = CodeHostQuery.for_ref(ref)
        live = query.live_head_read()
        if (
            query.backend.get_pr_open_state(pr_url=refs[ref]) != PrOpenState.OPEN
            or live.unreadable
            or live.sha != head_sha
        ):
            return {"recorded": False, "error": "owned PR must be open and readable at the supplied full head"}
        return self._record_subject_critic(ticket, head_sha, result)

    @staticmethod
    def _record_subject_critic(ticket: Ticket, head_sha: str, result: dict) -> CriticRecordReceipt:
        try:
            error = CriticRecorder(ticket, "merge", head_sha).record(result, require_new=True)
        except ExistingCriticVerdictError as exc:
            return {
                "recorded": False,
                "existing": True,
                "verdict_id": exc.verdict.pk,
                "head_sha": exc.verdict.head_sha,
                "error": str(exc),
            }
        if error:
            return {"recorded": False, "error": error}
        verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=head_sha)
        return (
            {"recorded": False, "error": "critic verdict was not persisted"}
            if verdict is None
            else {"recorded": True, "verdict_id": verdict.pk, "head_sha": verdict.head_sha}
        )
