"""Lifecycle and session phase operations."""

import logging
from collections.abc import Callable
from contextlib import nullcontext
from typing import Annotated, NoReturn, TypedDict

import click
import typer
from django.db import transaction
from django_fsm import TransitionNotAllowed
from django_typer.management import DTCommand, command, initialize

from teatree.core.gates.anti_vacuity_gate import AntiVacuityAttestationError, check_anti_vacuity_attestation
from teatree.core.gates.review_context_gate import ReviewContextError, check_review_context
from teatree.core.management.commands._test_plan.evidence_note_check import require_posted_evidence
from teatree.core.management.refusal_exit import RefusalExitTyperCommand
from teatree.core.modelkit.phases import normalize_phase, phase_spellings, phase_transition
from teatree.core.models import Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.newest_task import newest_of
from teatree.core.models.review_checkout import review_checkout, review_pull_requests
from teatree.core.models.review_target import review_target_for_task, review_target_for_ticket
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity, unrecognised_reviewer_message
from teatree.core.models.ticket_checkouts import CheckoutHeadReader
from teatree.core.models.ticket_ledger import retire_phase_ledger
from teatree.core.overlay_loader import get_overlay
from teatree.core.review import live_head
from teatree.core.runners.testing_evidence import manual_testing_refusal

logger = logging.getLogger(__name__)

__all__ = ["Command", "ReviewContextError", "ReviewerAttestationError"]


def _names_one_spec_file(spec: str) -> bool:
    """A directory, a pattern or a suffixless name is not a spec that ran, so it is no evidence of one."""
    return not any(char in spec for char in "*?[ ") and not spec.endswith("/") and "." in spec.rsplit("/", 1)[-1]


class RecordE2ERunResult(TypedDict, total=False):
    """Result of ``lifecycle record-e2e-run``."""

    recorded: bool
    error: str
    ticket_id: int
    head_sha: str
    result: str
    target: str
    tenant: str
    posted_url: str
    lane: str
    screenshots: list[str]


class ReviewerAttestationError(RuntimeError):
    """A ``reviewing`` phase visit was attempted without a valid reviewer identity."""


def _capture_e2e(key: str) -> Callable[[click.Context, click.Parameter, str], str]:
    """Keep an option in Click's context under *key* for the grouped evidence write."""

    def capture(ctx: click.Context, _param: click.Parameter, value: str) -> str:
        ctx.meta[key] = value
        return value

    return capture


class _RecordE2ERunCommand(DTCommand):
    """Expose target and tenant provenance without widening the command callback."""

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        return [
            *super().get_params(ctx),
            click.Option(
                ["--target"],
                default="unknown",
                callback=_capture_e2e("e2e_target"),
                expose_value=False,
                help="Environment target where the E2E run executed: dev, qa, local, or stack.",
            ),
            click.Option(
                ["--tenant"],
                default="",
                callback=_capture_e2e("e2e_tenant"),
                expose_value=False,
                help="Tenant the E2E run signed in as, e.g. acme; a changed spec's lane names the one it needs.",
            ),
        ]


# `record-e2e-run` RETURNS its refusal so the MCP twin keeps the dict; the base
# class stops the shell reading an unrecorded attestation as recorded.
class Command(RefusalExitTyperCommand):
    """Session lifecycle: phase visits, E2E attestations, and ticket state reporting."""

    def _refuse(self, reason: str) -> NoReturn:
        self.stderr.write(reason)
        raise SystemExit(1)

    @initialize()
    def init(self) -> None:
        """Group root — forces sub-commands to be addressed by name."""

    @command(name="visit-phase")
    def visit_phase(
        self,
        ticket_id: str,
        phase: str,
        agent_id: Annotated[
            str,
            typer.Option(help="Recording agent identity stamped into phase_visits (audit trail)."),
        ] = "",
        *,
        schedule_followup: Annotated[
            bool,
            typer.Option(
                help="Queue the next worker after planning, coding, testing or reviewing; disable for manual delivery."
            ),
        ] = True,
    ) -> str:
        """Mark a phase as visited and advance the ticket FSM if applicable.

        ``ticket_id`` accepts the same identifier set as ``pr create`` — DB
        pk, forge issue number, or full issue URL. The phase is
        normalized to the canonical vocabulary so both the short verbs the
        skills emit (``code``, ``test``, ``review``, ``ship``, ``retro``,
        ``scope``) and the older gerunds advance the FSM. The resulting
        ``ticket.state`` is included in the output so a skipped or refused
        transition is visible rather than silently swallowed.

        ``--agent-id`` records the recording agent's identity into the
        ``phase_visits`` audit trail. Resolution is delegated to
        ``Session.recording_identity`` so the attribution is **never
        empty** even when neither ``--agent-id`` nor ``Session.agent_id``
        is set.
        """
        ticket = Ticket.objects.resolve(ticket_id)
        canonical = normalize_phase(phase)
        if not schedule_followup and canonical not in {"planning", "coding", "testing", "reviewing"}:
            self.stderr.write("--no-schedule-followup applies only to planning, coding, testing and reviewing")
            raise SystemExit(1)
        if canonical == "testing" and (refusal := manual_testing_refusal(ticket)):
            self.stderr.write(refusal)
            raise SystemExit(1)
        # §17.6 enforcement candidate (13): a `reviewing` visit is the
        # independent cold-review attestation — it MUST carry an explicit
        # reviewer `--agent-id`, and that identity must not be a maker /
        # coding-agent / loop role (the author rubber-stamping their own
        # work). Never idempotent-silent: an existing `reviewing` key is
        # overwritten with the new reviewer + a loud log, never a silent
        # false-success.
        if canonical == "reviewing":
            _assert_reviewer_attestation(ticket, agent_id)
            # Gate D: deep-retrieval evidence on ``reviewing``.
            check_review_context(ticket)
            if ticket.role == Ticket.Role.AUTHOR and ticket.has_shippable_diff():
                head = _review_head(ticket, agent_id)
                try:
                    check_anti_vacuity_attestation(ticket, head, transition="review")
                except AntiVacuityAttestationError as exc:
                    self.stderr.write(str(exc))
                    raise SystemExit(1) from exc
        # The canonical policy: the earliest session, under the lock. The explicit
        # --agent-id seeds a created session's identity.
        session = ticket.ensure_session(agent_id=agent_id or "loop")
        if canonical == "reviewing" and canonical in (session.phase_visits or {}):
            logger.warning(
                "Overwriting existing 'reviewing' attestation on session %s for ticket %s "
                "(was %s, now %s) — explicit re-review, not idempotent silent success",
                session.pk,
                ticket.pk,
                (session.phase_visits or {}).get("reviewing"),
                agent_id,
            )
            visits = dict(session.phase_visits or {})
            visits.pop("reviewing", None)
            session.phase_visits = visits
            session.save(update_fields=["phase_visits"])
        session.visit_phase(canonical, agent_id=session.recording_identity(agent_id))

        transition_name = phase_transition(canonical)
        if transition_name:
            # The transition and what it schedules read git; read now, none of it runs inside the write window.
            ahead = ticket.read_git_before_completing(canonical) if schedule_followup else nullcontext()
            with ahead:
                _try_advance(ticket, transition_name, schedule_followup=schedule_followup)

        return f"Phase '{canonical}' marked as visited on session {session.pk} (ticket state: {ticket.state})"

    @command(name="clear-ledger")
    def clear_ledger(
        self,
        ticket_id: str,
        *,
        confirm: Annotated[
            bool,
            typer.Option(help="Required: confirm the destructive phase-ledger clear."),
        ] = False,
    ) -> str:
        """Clear a reused ticket's stale phase ledger (sanctioned session-retire).

        Reused tickets accumulate a stale phase ledger from a prior workstream — the
        shipping gate then sees a passing aggregate that no longer reflects the new
        work. Hand-editing ``phase_visits`` / ``visited_phases`` is the out-of-band state
        mutation invariant 8 prohibits. This is the sanctioned ``t3`` path: it retires
        every session's phase ledger for the ticket in one transaction so the next
        workstream re-earns its attestations from scratch. Requires ``--confirm``
        (destructive).
        """
        ticket = Ticket.objects.resolve(ticket_id)
        if not confirm:
            self._refuse(
                f"Refusing to clear ticket {ticket.pk}'s phase ledger without --confirm "
                f"(destructive: every session's visited_phases/phase_visits is wiped)"
            )
        # Delegate to the canonical ``retire_phase_ledger`` helper so the
        # CLI and the ``reopen()`` FSM workstream-boundary call retire the ledger
        # the same way. One source of truth, no drift if the retire policy ever
        # has to learn a new column.
        cleared = ticket.sessions.count()
        retire_phase_ledger(ticket)
        logger.warning(
            "Phase ledger cleared for ticket %s across %d session(s) — sanctioned session-retire",
            ticket.pk,
            cleared,
        )
        return f"Cleared phase ledger for ticket {ticket.pk} across {cleared} session(s)"

    @command(name="record-review-context")
    def record_review_context(
        self,
        ticket_id: str,
        work_item: Annotated[
            str,
            typer.Option(help="The work item / ticket URL fetched from its source (Notion / GitLab / tracker)."),
        ] = "",
        documents: Annotated[
            str,
            typer.Option(help="Comma-separated referenced documents downloaded and read (spec, design doc, schedule)."),
        ] = "",
        analysis: Annotated[
            str,
            typer.Option(help="How the implementation was analyzed against the specified requirements + rules."),
        ] = "",
    ) -> str:
        """Record durable evidence the referenced context was retrieved + analyzed.

        Reviewing carries the same responsibility as implementing: this stamps
        ``ticket.extra['review_context']`` so the ``-> reviewing`` deep-retrieval
        gate can attest the work item was fetched from its source, its links
        followed, and each referenced document downloaded + analyzed against the
        diff before ``visit-phase ... reviewing`` records the attestation. A
        record missing the work item, any document, or the analysis does not
        satisfy the gate.
        """
        ticket = Ticket.objects.resolve(ticket_id)
        document_list = [doc.strip() for doc in documents.split(",") if doc.strip()]
        if not work_item.strip() or not document_list or not analysis.strip():
            self._refuse(
                f"record-review-context refused for ticket {ticket.pk}: --work-item, at least one "
                f"--documents entry, and --analysis are all required (a partial record never satisfies "
                f"the deep-retrieval gate)"
            )
        ticket.record_review_context(work_item, document_list, analysis)
        return f"Recorded review context for ticket {ticket.pk} ({len(document_list)} document(s))"

    @command(name="record-e2e-run", cls=_RecordE2ERunCommand)
    def record_e2e_run(
        self,
        ticket_id: str,
        *,
        spec: Annotated[str, typer.Option(help="Path to the E2E spec that ran.")] = "",
        result: Annotated[str, typer.Option(help="Run result: green or red.")] = "green",
        head_sha: Annotated[
            str,
            typer.Option("--head-sha", help="Full 40-char hex SHA of the reviewed tree the run executed against."),
        ] = "",
        posted_url: Annotated[
            str,
            typer.Option(
                "--posted-url",
                help=(
                    "The `posted_url` that `pr post-test-plan` returned (a forge note's link); "
                    "required for a green run."
                ),
            ),
        ] = "",
    ) -> "RecordE2ERunResult":
        """Record SHA-bound, PUBLISHED E2E evidence for the mandatory-E2E gate.

        Writes an :class:`~teatree.core.models.e2e_mandatory_run.E2eMandatoryRun`
        for the ticket at ``--head-sha``. A green run satisfies the mandatory-E2E
        gate at ``pr create`` and the §17.4 CLEAR **only when** ``--posted-url``
        links a forge note — a run recorded only in the teatree DB is not enough,
        its evidence must live where reviewers read it. The note is read back
        first: it must be the test plan ``pr post-test-plan`` posted on this
        ticket's own issue or merge request, and it must name ``--head-sha``; any
        other note link is refused. A named lane uses the runner receipt linked to its merge request note.
        For a change that shows in the application, the pictures the note embeds
        that resolve on the forge are the run's screenshots, however they were
        uploaded; a note with none is refused.
        Unnamed evidence can carry across plan-only commits.
        Re-recording the same spec, lane, tenant and target at the same tree updates the row in place,
        except that a recorded red run stays. A red run, or a green run with no
        ``--posted-url``, records provenance without satisfying the gate.
        """
        from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun, E2eRunEvidence
        from teatree.core.models.merge_clear import is_commit_sha
        from teatree.core.models.worktree import Worktree

        ticket = Ticket.objects.resolve(ticket_id)
        if not spec.strip():
            self.stderr.write("  record-e2e-run refused: --spec is required (the E2E spec path that ran).")
            raise SystemExit(1)
        if not _names_one_spec_file(spec.strip()):
            self.stderr.write(
                f"  record-e2e-run refused: --spec {spec.strip()!r} names no single spec file; "
                "record each spec file that ran, one run per file."
            )
            raise SystemExit(1)
        if not is_commit_sha(head_sha):
            self.stderr.write(
                "  record-e2e-run refused: --head-sha must be a full 40-char hex SHA of the reviewed tree."
            )
            raise SystemExit(1)
        meta = click.get_current_context().meta
        flagged_target = str(meta.get("e2e_target", ""))
        try:
            get_overlay(ticket.overlay or None).prepare_e2e_evidence(ticket)
            stated = require_posted_evidence(ticket, head_sha=head_sha, posted_url=posted_url)
            tenant, target = stated.settle(
                tenant=str(meta.get("e2e_tenant", "")),
                target="" if flagged_target == E2eMandatoryRun.Target.UNKNOWN else flagged_target,
            )
            lane = stated.executed_lane(spec, result)
            run = E2eMandatoryRun.record_evidence(
                ticket=ticket,
                head_sha=head_sha,
                spec=spec,
                evidence=E2eRunEvidence(
                    result=result,
                    posted_url=posted_url,
                    target=target,
                    tenant=tenant,
                    lane=lane,
                    receipt=stated.receipt,
                ),
            )
        except ValueError as exc:
            self.stderr.write(f"  record-e2e-run refused: {exc}")
            raise SystemExit(1) from exc
        Worktree.objects.stamp_e2e_run(int(ticket.pk))
        posted_note = "" if run.evidence_published else " (UNPUBLISHED — --posted-url must link the forge note)"
        shots = f", {len(stated.screenshots)} screenshot(s) in the note" if stated.screenshots else ""
        self.stdout.write(
            f"  recorded E2E run ({run.result}, lane={run.lane or '-'}, tenant={run.tenant or '-'}, "
            f"target={run.target}{shots}) for ticket {ticket.pk} @ {run.head_sha[:8]} ({run.spec}){posted_note}"
        )
        if ticket.release_opened_mr():
            ticket.save()
            self.stdout.write(f"  ticket {ticket.pk} is {ticket.state}: its opened MR now carries E2E evidence")
        return {
            "recorded": True,
            "ticket_id": int(ticket.pk),
            "head_sha": run.head_sha,
            "result": run.result,
            "target": run.target,
            "tenant": run.tenant,
            "lane": run.lane,
            "posted_url": run.posted_url,
            "screenshots": list(stated.screenshots),
        }

    @command(name="record-anti-vacuity")
    def record_anti_vacuity(
        self,
        ticket_id: str,
        *,
        head_sha: Annotated[
            str,
            typer.Option(help="Full 40-char head SHA the attestation binds to (re-attest when it moves)."),
        ] = "",
        ac_coverage: Annotated[
            str,
            typer.Option(help="How the diff was mapped against the ticket/spec acceptance criteria."),
        ] = "",
        proven_test: Annotated[
            list[str] | None,
            typer.Option(help="A new regression test proven anti-vacuous (revert fix -> RED). Repeatable."),
        ] = None,
        no_new_tests: Annotated[
            bool,
            typer.Option(help="The diff genuinely adds no new regression test (so --proven-test is empty)."),
        ] = False,
    ) -> str:
        """Record the SHA-bound anti-vacuity attestation backing review-request/merge.

        Stamps ``ticket.extra['anti_vacuity_attestation']`` so the anti-vacuity
        gate (``teatree.core.gates.anti_vacuity_gate``) can attest, before the
        ``request review`` / merge transition, that the diff was mapped to the
        acceptance criteria AND every new regression test was proven
        anti-vacuous (revert the production fix -> the test goes RED). The
        attestation binds to ``--head-sha``; the gate drops it when the live
        head moves. A record missing the head SHA, AC-coverage, or (a proven
        test OR ``--no-new-tests``) does not satisfy the gate.
        """
        ticket = Ticket.objects.resolve(ticket_id)
        proven = [test.strip() for test in (proven_test or []) if test.strip()]
        if not head_sha.strip() or not ac_coverage.strip() or (not proven and not no_new_tests):
            self._refuse(
                f"record-anti-vacuity refused for ticket {ticket.pk}: --head-sha and --ac-coverage are "
                f"required, plus at least one --proven-test OR --no-new-tests (a partial record never "
                f"satisfies the anti-vacuity gate)"
            )
        ticket.record_anti_vacuity_attestation(head_sha, ac_coverage, proven, no_new_tests=no_new_tests)
        proven_summary = f"{len(proven)} proven test(s)" if proven else "no new tests"
        return f"Recorded anti-vacuity attestation for ticket {ticket.pk} ({proven_summary})"


def _review_head(ticket: Ticket, agent_id: str) -> str:
    task = newest_of(ticket.tasks.filter(phase__in=phase_spellings("reviewing"), session__agent_id=agent_id))
    target = review_target_for_task(task) if task else review_target_for_ticket(ticket, include_recorded_pr=True)
    if target:
        return live_head.live_head_at(
            slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind, url=target.pr_url
        ).sha
    if review_pull_requests(ticket, task):
        return ""
    return CheckoutHeadReader.read(review_checkout(ticket, task))[0]


def _assert_reviewer_attestation(ticket: Ticket, agent_id: str) -> None:
    """Refuse a ``reviewing`` visit without an explicit, positively-identified reviewer id.

    §17.6 enforcement candidate (13): the reviewing attestation is the
    independent cold-review signal. An empty ``--agent-id`` (it would fall
    back to the session's own maker identity) or an id that does not identify
    an independent reviewer is the author attesting their own review — refused.
    """
    explicit = agent_id.strip()
    if not explicit:
        msg = (
            f"`lifecycle visit-phase {ticket.pk} reviewing` requires an explicit "
            f"--agent-id naming the independent reviewer (§17.6 candidate 13); "
            f"an empty id would fall back to the maker session identity"
        )
        raise ReviewerAttestationError(msg)
    if not is_independent_reviewer_identity(explicit):
        raise ReviewerAttestationError(
            unrecognised_reviewer_message(explicit, subject="a `reviewing` attestation", verb="recorded")
        )


def _try_advance(ticket: Ticket, transition_name: str, *, schedule_followup: bool = True) -> None:
    # ``phase_transition`` only ever returns the name of a real ``Ticket``
    # FSM transition, so ``getattr`` always resolves here.
    method = getattr(ticket, transition_name)
    try:
        with transaction.atomic():
            if transition_name == "test":
                # ``manual_testing_refusal`` read a passing run of the tests at every checkout's head.
                ticket.test(passed=True, schedule_followup=schedule_followup)
            elif transition_name in {"plan", "code", "review"}:
                method(schedule_followup=schedule_followup)
            else:
                method()
            ticket.save()
    except (TransitionNotAllowed, InvalidTransitionError) as exc:
        # Loud, not swallowed: an out-of-order / skipped transition would otherwise only
        # surface as a raw TransitionNotAllowed at `pr create`. The phase visit is still
        # recorded; the shipping gate reconciles the FSM from it later.
        # InvalidTransitionError (dirty-worktree / missing-E2E DoD refusals) is handled
        # identically: the FSM stays put, so the gate keeps blocking, but the operator
        # sees the refusal reason instead of a raw traceback.
        logger.warning(
            "Transition '%s' not valid from state '%s' for ticket %s — "
            "FSM unchanged; phase visit recorded, gate will reconcile (%s)",
            transition_name,
            ticket.state,
            ticket.pk,
            exc,
        )
