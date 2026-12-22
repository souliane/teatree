"""Ticket state management: transitions and listing for the loop and CLI."""

import dataclasses
import datetime as dt
from typing import Annotated, NoReturn, TypedDict

import typer
from django.db import transaction
from django.utils import timezone
from django_fsm import TransitionNotAllowed
from django_typer.management import command

from teatree.core import session_identity
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.gates.e2e_waiver import ask_owner_for_e2e_waiver, overlay_accepts_a_waiver
from teatree.core.gates.merge_critic_arm import arm_for_recorded_review
from teatree.core.gates.schema_guard import SelfDbMigrationError, require_current_schema
from teatree.core.machine_output import MachineOutputCommand
from teatree.core.management.commands._attachment_commands import AttachmentCommands
from teatree.core.management.commands._clear_backfill_commands import ClearBackfillCommands
from teatree.core.management.commands._clear_preflight import clear_e2e_refusal, clear_local_refusal, counted_reviewer
from teatree.core.management.commands._clear_repository_scope import clear_repository_slugs
from teatree.core.management.commands._close_commands import CloseCommands
from teatree.core.management.commands._context_commands import ContextCommands
from teatree.core.management.commands._create_sub import CreateSubResult, SubItem, create_sub_item
from teatree.core.management.commands._critic_record_commands import CriticRecordCommands
from teatree.core.management.commands._e2e_need_commands import E2eNeedCommands
from teatree.core.management.commands._hand_merge_record_commands import HandMergeRecordCommands
from teatree.core.management.commands._merge_keystone_commands import MergeKeystoneCommands
from teatree.core.management.commands._note_commands import NoteCommands
from teatree.core.management.commands._partial_merge_report import PartialMergeReportCommands
from teatree.core.management.commands._partial_merge_unsettle import PartialMergeUnsettleCommands
from teatree.core.management.commands._plan_commands import PlanCommands
from teatree.core.management.commands._rework_hold_commands import ReworkHoldCommands
from teatree.core.management.commands._rubric_commands import RubricCommands
from teatree.core.management.commands._shipping_hold_commands import ShippingHoldCommands
from teatree.core.management.commands._sweep_commands import SweepCommands
from teatree.core.management.commands._target_branch_commands import TargetBranchCommands
from teatree.core.management.commands._ticket_show import TicketShowCommands
from teatree.core.management.commands._transition_names import ALLOWED_TRANSITIONS, REASON_HELP, TRANSITION_HELP
from teatree.core.management.commands._transition_refusals import reason_refusal, review_context_refusal, who_and_why
from teatree.core.management.refusal_exit import RefusalExitTyperCommand
from teatree.core.merge import MergePreconditionError, resolve_host_kind, resolve_pr_repo_slug
from teatree.core.models import ClearIssuanceError, ClearRequest, MergeClear, ReviewVerdict, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.external_delivery import refresh_external_delivery_if_active
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.ticket_e2e_heads import e2e_bypass_heads
from teatree.utils.os_login import os_login
from teatree.utils.stdin_text import text_or_stdin


class ClearIssueResult(TypedDict, total=False):
    issued: bool
    clear_id: int
    pr_id: int
    slug: str
    host_kind: str
    blast_class: str
    human_authorizer: str
    ticket_id: int
    recorded_verdict_id: int


class TransitionResult(TypedDict):
    ticket_id: int
    state: str


class DodOverrideResult(TypedDict, total=False):
    ticket_id: int
    reason: str
    heads: list[str]
    cards: list[int]


class E2EBypassResult(TypedDict, total=False):
    recorded: bool
    error: str
    ticket_id: int
    head_sha: str
    asked: bool
    card: int


# The 12-mixin base list is a django-typer requirement, not a composition-bar
# violation: django-typer discovers ``@command``-decorated methods by walking the
# Command class's own MRO, so each cohesive command group (rubric, plan, show,
# context, close, attachment, merge-keystone, note, sweep, target-branch, clear-backfill, rework-hold) MUST be a base
# class of the single ``Command`` rather than a plain collaborator it delegates to — a helper
# object's methods would never register as CLI subcommands. The mixins stay
# single-concern; only their registration is inheritance-shaped.
class Command(
    RubricCommands,
    PlanCommands,
    TicketShowCommands,
    PartialMergeReportCommands,
    PartialMergeUnsettleCommands,
    ContextCommands,
    E2eNeedCommands,
    CloseCommands,
    AttachmentCommands,
    MergeKeystoneCommands,
    CriticRecordCommands,
    NoteCommands,
    SweepCommands,
    TargetBranchCommands,
    ClearBackfillCommands,
    ReworkHoldCommands,
    HandMergeRecordCommands,
    ShippingHoldCommands,
    MachineOutputCommand,
    # Every refusal below is RETURNED so the loop can route on it —
    # `CallCommandMergeKeystone.merge_clear` reads five keys off `merge`. The base class
    # is what stops a `ship && clear` chain reading a refused CLEAR as an authorised one.
    RefusalExitTyperCommand,
):
    """Ticket lifecycle: transitions, CLEAR issuance, the merge keystone, and issue writes."""

    @command(help=TRANSITION_HELP)
    def transition(
        self,
        ticket_id: int,
        transition_name: str,
        *,
        reason: Annotated[str, typer.Option(help=REASON_HELP)] = "",
    ) -> TransitionResult:
        """Transition a ticket to a new state; see ``--help`` for the allowed names."""
        reason = text_or_stdin(reason)
        if transition_name not in ALLOWED_TRANSITIONS:
            self._refuse(f"Unknown transition: {transition_name}")
        if refused := reason_refusal(transition_name, reason):
            self._refuse(refused)

        ticket = self._resolve_ticket(ticket_id)

        method = getattr(ticket, transition_name, None)
        if method is None:
            self._refuse(f"Invalid transition: {transition_name}")

        try:
            with transaction.atomic():
                method(**who_and_why(transition_name, reason))
                ticket.save()
                # External-owner FSM seam — refresh a LIVE lease so a long
                # hand delivery never lapses mid-delivery (no-op without one).
                refresh_external_delivery_if_active(ticket)
        except TransitionNotAllowed:
            # Surface the deep-retrieval refusal reason when that blocked the
            # `review` transition, else the generic not-allowed message.
            context_refusal = review_context_refusal(ticket, transition_name)
            generic = f"Transition '{transition_name}' not allowed from state '{ticket.state}'"
            self._refuse(context_refusal or generic)
        except InvalidTransitionError as exc:
            # Dirty-worktree / missing-E2E DoD refusals: the FSM stays put
            # (the gate keeps blocking) and the refusal reason reaches the caller
            # instead of a raw traceback.
            self._refuse(f"Transition '{transition_name}' refused from state '{ticket.state}': {exc}")

        return TransitionResult(ticket_id=int(ticket.pk), state=ticket.state)

    @command(name="dod-override")
    def dod_override(
        self,
        ticket_id: int,
        *,
        reason: Annotated[
            str,
            typer.Option(help="Why this UI-visible ticket may ship without its E2E run; shown on the owner's card."),
        ] = "",
    ) -> DodOverrideResult:
        """Ask the owner, on one card per head of the ticket, to waive its E2E run; only the owner's answer waives."""
        reason = text_or_stdin(reason)
        if not reason.strip():
            self._refuse("refused: --reason is required (the owner's card shows why the E2E should be waived).")
        ticket = self._resolve_ticket(ticket_id)
        heads = e2e_bypass_heads(ticket)
        if not heads:
            self._refuse(f"refused: ticket {ticket.pk} has no checkout or merge request head a waiver could bind to.")
        cards = [card.pk for head in heads if (card := ask_owner_for_e2e_waiver(ticket, head, reason.strip()))]
        self.stdout.write(f"  asked the owner to waive the E2E of ticket {ticket.pk} on card(s) {cards}")
        return DodOverrideResult(ticket_id=int(ticket.pk), reason=reason.strip(), heads=list(heads), cards=cards)

    @command(name="e2e-bypass")
    def e2e_bypass(
        self,
        ticket_id: int,
        *,
        head_sha: Annotated[
            str,
            typer.Option("--head-sha", help="Full 40-char hex SHA of the reviewed tree the waiver would cover."),
        ] = "",
    ) -> "E2EBypassResult":
        """Ask the owner on a card to waive the mandatory E2E at one head; only the owner's approval records it."""
        head = head_sha.strip().lower()
        if not head:
            self._refuse("e2e-bypass refused: --head-sha is required.")
        if not is_commit_sha(head):
            self.stderr.write("  e2e-bypass refused: --head-sha must be a full 40-char hex commit SHA.")
            return {"recorded": False, "error": f"head_sha {head_sha!r} is not a full commit SHA"}
        ticket = self._resolve_ticket(ticket_id)
        if not overlay_accepts_a_waiver(ticket):
            error = f"the overlay of ticket {ticket.pk} accepts no bypass of the mandatory E2E run"
            self.stderr.write(f"  e2e-bypass refused: {error}")
            return {"recorded": False, "error": error}
        card = ask_owner_for_e2e_waiver(ticket, head)
        if card is None:
            error = "the owner's card for this commit was already answered and no approval of it is in force"
            self.stderr.write(f"  e2e-bypass refused: {error}")
            return {"recorded": False, "error": error}
        self.stdout.write(f"  asked the owner to waive the E2E of ticket {ticket.pk} @ {head[:8]} on card {card.pk}")
        return {"recorded": False, "asked": True, "ticket_id": int(ticket.pk), "head_sha": head, "card": int(card.pk)}

    def _refuse(self, reason: str) -> NoReturn:
        """Stop on *reason* with a nonzero exit — an ``{"error": …}`` return prints and exits 0."""
        self.stderr.write(f"  {reason}")
        raise SystemExit(1)

    def _resolve_ticket(self, ticket_id: int) -> Ticket:
        try:
            return Ticket.objects.get(pk=ticket_id)
        except Ticket.DoesNotExist:
            self._refuse(f"Ticket {ticket_id} not found")

    @command()
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def clear(  # noqa: PLR0913 — django-typer command: every param is a CLI flag mapped 1:1 to a §17.4.2 CLEAR field; the arg list IS the public CLI surface (same rationale as the file-wide PLR6301 ignore), not an internal design smell.
        self,
        pr_id: int,
        slug: str,
        *,
        reviewed_sha: Annotated[str, typer.Option("--reviewed-sha", help="Hex commit id (§17.4.2).")] = "",
        reviewer_identity: Annotated[
            str,
            typer.Option(
                help="Independent cold reviewer identity (NOT a maker/coding-agent/loop role — §17.8 clause 3)."
            ),
        ] = "",
        gh_verify_result: Annotated[
            str,
            typer.Option(help="Audit-only snapshot of gh checks at review time: green / pending / failed."),
        ] = "green",
        blast_class: Annotated[
            str,
            typer.Option(help="Orchestrator judgment: substrate / logic / docs (§17.4.2)."),
        ] = "logic",
        forge: Annotated[
            str,
            typer.Option(
                "--forge",
                help=(
                    "The forge hosting the PR/MR: gitlab. Required when the CLEAR has no "
                    "ticket and the repo is not the running clone — an owner/repo slug carries no host."
                ),
            ),
        ] = "",
        ticket_id: Annotated[
            int,
            typer.Option(help="Optional teatree Ticket id this CLEAR authorises the merge for."),
        ] = 0,
        human_authorize: Annotated[
            str,
            typer.Option(
                help="ONLY for blast_class=substrate: the human/owner id authorising the substrate merge.",
            ),
        ] = "",
        actor_kind: Annotated[
            str,
            typer.Option(help="Clearance issuer: factory_loop or hand_session (must match the issuing session)."),
        ] = "",
        delegation: Annotated[
            str,
            typer.Option(help="Authorization source; 'none' when no delegation applies."),
        ] = "",
        expedite_authorize: Annotated[
            str,
            typer.Option(
                "--expedite-authorize",
                help=(
                    "PENDING-checks waiver: the human/owner id authorising a merge on queued "
                    "(never FAILED) required checks. Requires a ticket flagged expedited AND "
                    "--local-ci-green-sha bound to the reviewed tree."
                ),
            ),
        ] = "",
        local_ci_green_sha: Annotated[
            str,
            typer.Option(
                "--local-ci-green-sha",
                help=(
                    "Attestation that the local full CI lane (dev/test-cov.sh + ruff, tree-wide "
                    "gates) ran green at exactly this reviewed SHA — must equal --reviewed-sha."
                ),
            ),
        ] = "",
        executing_loop_identity: Annotated[
            str,
            typer.Option(
                help="The loop that will execute the merge; the reviewer must differ (§17.8 clause 3).",
            ),
        ] = "merge-loop",
    ) -> ClearIssueResult:
        """Issue a per-diff CLEAR — the orchestrator's only merge output (BLUEPRINT §17.4.2).

        Records the orchestrator's reviewed/verified judgment as a durable
        ``MergeClear`` row the durable loop later acts on by id via
        ``ticket merge``. This is the issuance seam: ``ticket merge`` is the
        consume side, and no other command creates the row. The CLEAR is the
        compaction-surviving handoff — the orchestrator may be restarted
        before the loop picks it up, so it lives in the DB, not a session
        file.

        §17.8 clause 3 is enforced here: ``--reviewer-identity`` must name an
        independent cold reviewer — a maker/coding-agent/loop role is refused
        (the author cannot rubber-stamp their own CLEAR). ``reviewed_sha``
        must be a hex commit id (not a branch ref) so the loop can bind the
        merge to the exact reviewed tree.

        ``--human-authorize`` is valid ONLY with ``--blast-class substrate``:
        it records *who approved* a substrate merge (the gate) so the
        otherwise approval-gated / draft-locked substrate change can be
        merged BY THE AGENT through the SAME sanctioned ``ticket merge``
        transition (invariant 8 — never raw ``gh``, never a human-performed
        merge), with the human approval durably on the CLEAR.
        """
        if not reviewed_sha.strip():
            # ``--reviewed-sha`` is the canonical named option; the
            # default keeps ``call_command`` happy, this guard enforces it.
            self._refuse("CLEAR refused: --reviewed-sha is required (hex commit id of the reviewed tree)")
        try:
            require_current_schema()
        except SelfDbMigrationError as exc:
            self._refuse(f"CLEAR refused: {exc}")

        resolved_ticket = self._resolve_ticket(ticket_id) if ticket_id else None

        runner = session_identity.runner_principal()
        session_actor_kind = (
            "factory_loop" if runner and session_identity.is_loop_runner_session(runner[0]) else "hand_session"
        )
        if actor_kind and actor_kind != session_actor_kind:
            self._refuse("CLEAR refused: actor kind must match the issuing session")
        default_delegation = "factory_session" if session_actor_kind == "factory_loop" else "none"
        clear_delegation = delegation or (
            f"per_clear:{human_authorize.strip()}" if human_authorize.strip() else default_delegation
        )

        if (local_refusal := clear_local_refusal(reviewed_sha, resolved_ticket)) is not None:
            self._refuse(f"CLEAR refused: {local_refusal}")

        request = ClearRequest(
            pr_id=pr_id,
            # Strip so the by-product verdict keys off the same normalized slug the
            # merge gate resolves — whitespace can otherwise flip _looks_like_owner_repo.
            slug=slug.strip(),
            reviewed_sha=reviewed_sha,
            reviewer_identity=reviewer_identity,
            gh_verify_result=gh_verify_result,
            blast_class=blast_class,
            ticket=resolved_ticket,
            human_authorizer=human_authorize,
            actor_kind=session_actor_kind,
            delegation=clear_delegation,
            expedite_authorizer=expedite_authorize,
            local_ci_green_sha=local_ci_green_sha,
            executing_loop_identity=executing_loop_identity,
            host_kind=forge,
        )

        # Resolve the verdict's owner/repo AND the forge BEFORE issuing:
        # resolve_pr_repo_slug fails closed in a degenerate environment (workstream
        # slug, no ticket issue_url, no clone origin) and resolve_host_kind fails
        # closed when nothing names the forge (a ticketless CLEAR for a repo the
        # running clone is not). Resolving either after MergeClear.issue() persisted
        # the row would orphan an already-issued CLEAR behind a traceback — an
        # unconsumable row that ratchets the S4 stale-CLEAR signal hard-red after
        # 48h. Issue runs only when BOTH resolve, so neither failure persists a row,
        # and the resolved forge is stamped on the CLEAR so the loop that executes
        # it later needs no ambient context.
        #
        # Issue + record the sibling verdict inside ONE transaction: the
        # CLEAR and its read-side ReviewVerdict are two halves of one atomic
        # keystone step. If ``ReviewVerdict.record`` raises AFTER ``issue()``
        # persisted the row, the outer atomic rolls the CLEAR back too — so a
        # verdict failure can never leave an issued CLEAR with no matching verdict
        # (a phantom that `review status` would later read as merge-safe).
        try:
            verdict_slug = resolve_pr_repo_slug(request)
            request = dataclasses.replace(request, host_kind=resolve_host_kind(request, repo_slug=verdict_slug))
            verdict_slug, scope_slug = clear_repository_slugs(request, verdict_slug)
            request = counted_reviewer(request, verdict_slug)
            e2e_refusal = clear_e2e_refusal(reviewed_sha, resolved_ticket, slug=scope_slug, pr_id=pr_id)
            if e2e_refusal is not None:
                self._refuse(f"CLEAR refused: {e2e_refusal}")
            with transaction.atomic():
                ReviewVerdict.objects.assert_no_standing_hold_at(
                    slug=verdict_slug, pr_id=request.pr_id, head_sha=request.reviewed_sha
                )
                clear = MergeClear.issue(request)
                # Record the durable read-side sibling (a merge-safe judgment by
                # construction — issuance refused any non-green verdict) so a later
                # `review status` answers "safe to approve at the current head?".
                # Key it under verdict_slug — where the merge gate queries — not
                # the workstream slug.
                verdict = ReviewVerdict.record(
                    pr_id=clear.pr_id,
                    slug=verdict_slug,
                    reviewed_sha=clear.reviewed_sha,
                    verdict=ReviewVerdict.Verdict.MERGE_SAFE,
                    reviewer_identity=clear.reviewer_identity,
                    blast_class=clear.blast_class,
                    gh_verify_result=clear.gh_verify_result,
                    ticket=resolved_ticket,
                    # A pending expedite CLEAR records the sibling merge_safe verdict
                    # on PENDING checks; the flag lets ``record`` accept it
                    # (§17.4.3).
                    expedited=bool(clear.expedite_authorizer),
                    approved_at_head=request.approved_at_head,
                )
        except (MergePreconditionError, ClearIssuanceError, BackendResolutionError) as exc:
            self._refuse(f"CLEAR refused: {exc}")

        # ``--ticket-id`` is optional and no caller passes it, so a CLEAR is routinely
        # born with no ticket for the merge keystone to advance. The PR knows its own
        # ticket — adopt it AFTER issuance, so the issuance contract sees exactly the
        # inputs the caller supplied. Keyed on verdict_slug for the same reason the
        # verdict is: ``clear.slug`` is a workstream name that matches no PR row.
        if resolved_ticket is None:
            resolved_ticket = clear.adopt_owning_ticket(verdict_slug)
        arm_for_recorded_review(verdict)
        self.stdout.write(
            f"  issued CLEAR {clear.pk} for {clear.slug}#{clear.pr_id}@{clear.reviewed_sha[:8]} on {clear.host_kind}"
        )
        result: ClearIssueResult = {
            "issued": True,
            "clear_id": int(clear.pk),
            "pr_id": int(clear.pr_id),
            "slug": clear.slug,
            "host_kind": clear.host_kind,
            "blast_class": clear.blast_class,
            "human_authorizer": clear.human_authorizer,
            "recorded_verdict_id": int(verdict.pk),
        }
        if resolved_ticket is not None:
            result["ticket_id"] = int(resolved_ticket.pk)
        return result

    @command(name="create-sub")
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def create_sub(  # noqa: PLR0913 — django-typer command: every param is a CLI flag mapped 1:1 to the public --parent/--title/--description/--description-file/--labels/--type surface (same rationale as `clear`), not an internal design smell.
        self,
        *,
        parent: Annotated[str, typer.Option(help="Parent issue/work-item URL the child is nested under.")] = "",
        title: Annotated[str, typer.Option(help="Title of the child work item.")] = "",
        description: Annotated[str, typer.Option(help="Child description text.")] = "",
        description_file: Annotated[str, typer.Option(help="Path to a file containing the child description.")] = "",
        labels: Annotated[str, typer.Option(help="Comma-separated labels for the child.")] = "",
        type: Annotated[str, typer.Option(help="Child work-item type: Task (default), Incident, or Issue.")] = "Task",  # noqa: A002 — the public CLI flag is ``--type``; shadowing the builtin here is the option name, not a usage.
    ) -> CreateSubResult:
        """Create a child work item nested under a parent issue/work item.

        Resolves the code host per-URL across all registered overlays (the
        same resolver ``comment`` uses). On GitLab the child is created, then
        converted to ``--type`` and linked under ``--parent`` as one operation
        — an Issue→Issue parent link is forbidden, so the default ``Task`` is
        the natural sub-item. Pass the description inline with ``--description``
        or from a file with ``--description-file``. Prints the child IID and URL
        for chaining into dispatch prompts.
        """
        description = text_or_stdin(description)
        from pathlib import Path

        if not parent.strip() or not title.strip():
            return {"error": "create-sub refused: --parent and --title are both required"}
        body = Path(description_file).read_text(encoding="utf-8") if description_file else description
        label_list = [label.strip() for label in labels.split(",") if label.strip()]
        return create_sub_item(SubItem(parent, title, body, label_list, type), self.stdout.write)

    @command(name="wait")
    def wait(
        self,
        ticket_id: int,
        *,
        reason: Annotated[str, typer.Option(help="The dependency or person this ticket waits for.")],
        until: Annotated[str, typer.Option(help="When the wait expires, as an ISO time with a timezone.")],
    ) -> dict[str, object]:
        """Record a named, expiring wait without changing the ticket's phase."""
        reason = text_or_stdin(reason)
        cleaned = reason.strip()
        if not cleaned:
            self._refuse("wait refused: --reason must name what the ticket waits for")
        try:
            expiry = dt.datetime.fromisoformat(until)
        except ValueError:
            self._refuse("wait refused: --until must be an ISO time with a timezone")
        if timezone.is_naive(expiry) or expiry <= timezone.now():
            self._refuse("wait refused: --until must be a future time with a timezone")
        ticket = self._resolve_ticket(ticket_id)
        recorded = ticket.record_wait(cleaned, until=expiry, set_by=session_identity.current_session_id() or os_login())
        self.print_result = False
        self.stdout.write(f"  ticket {ticket.pk} waits until {recorded['until']}: {cleaned}")
        return {"ticket_id": int(ticket.pk), "recorded_wait": recorded}

    @command(name="list")
    def list_tickets(self, state: str = "", overlay: str = "") -> list[dict[str, object]]:
        """List tickets, optionally filtered by state and/or overlay."""
        qs = Ticket.objects.order_by("-pk")
        if state:
            qs = qs.filter(state=state)
        if overlay:
            qs = qs.filter(overlay=overlay)
        return [
            {
                "id": int(ticket.pk),
                "state": ticket.state,
                "overlay": ticket.overlay,
                "issue_url": ticket.issue_url,
                "variant": ticket.variant,
            }
            for ticket in qs
        ]
