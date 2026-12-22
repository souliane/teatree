"""Ticket-intake concern for ``t3 teatree workspace ticket``.

Split from :mod:`workspace` to keep the command module under the per-module
LOC cap. Holds the get-or-create + scope/start transaction, the flat
``<number>-<slug>`` branch-name builder, and the filesystem-evidence
double-dispatch guard that runs inside that transaction so a refusal rolls the
freshly-created ticket back and leaves no DB trace.
"""

import json
import logging
import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
from django.db import transaction

from teatree.backends.errors import IssueNotFoundError
from teatree.backends.loader import get_code_host_for_url
from teatree.config import OverlayEntry, worktree_root
from teatree.config.branch_namespace import ticket_dir_for
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.intake.issue_ref import InvalidIssueRefError, canonicalize_issue_ref
from teatree.core.intake.resolve import _get_user_cwd
from teatree.core.intake.ticket_branch import first_branch
from teatree.core.intake.ticket_kind_classification import classify_ticket_kind, parse_kind
from teatree.core.intake.ticket_repos import add_repos, requested_repo_names
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV, ORIG_CWD_ENV, declared_invocation_cwd
from teatree.core.management.commands._workspace import helpers as _wh
from teatree.core.models import Ticket
from teatree.core.models.external_delivery import mark_external_delivery
from teatree.core.models.project_learning import ProjectLearning
from teatree.core.models.ticket_display import format_intake_summary
from teatree.core.overlay_loader import get_overlay, overlay_name_of
from teatree.core.provision.worktree_adopt import WorktreeAdoptError, assert_adoptable, assert_ticket_checkout
from teatree.core.runners import WorktreeProvisioner
from teatree.core.worktree.checkout_scope import container_path_reason
from teatree.core.worktree.dev_repo import parse_repo_branch_map
from teatree.core.worktree.ticket_workspace import ticket_workspace_dir
from teatree.core.worktree.worktree_collision import find_foreign_issue_worktrees
from teatree.utils import git
from teatree.utils.forge import forge_from_remote
from teatree.utils.run import CommandFailedError, TimeoutExpired
from teatree.utils.url_slug import project_slug_from_ref

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


class ForeignIssueWorktreeRefusedError(Exception):
    """Rolls back the ticket transaction when the foreign-dir guard refuses.

    Raised inside :func:`build_ticket`'s ``transaction.atomic()`` so a refusal
    leaves no ticket row behind; the ``ticket`` command catches it and exits 1
    (the refusal message was already written to stderr).
    """


class TerminalTicketRefusedError(Exception):
    """Raised by :func:`build_ticket` for a shipped ticket; the ``ticket`` command exits 1 on it."""


class InvalidTicketKindError(ValueError):
    """Raised by :func:`build_intake` when ``--kind`` is not a valid Ticket.Kind."""


class RepoExpansionRefusedError(ValueError):
    """An existing ticket gained repos without an expansion reason."""


class AdoptRefusedError(ValueError):
    """``--adopt`` was run from a directory that is not one checkout of its own."""


@dataclass(frozen=True)
class AdoptContext:
    """An existing branch + on-disk worktree to register verbatim.

    Set when ``workspace ticket --adopt`` / ``--adopt-branch`` registers a Ticket
    against work that originated OUTSIDE the derive-``<number>-<slug>`` flow. The
    operator runs the command from inside the checkout they want to adopt, so
    ``branch``, ``worktree_path`` (the checkout's on-disk root), and ``repo`` (its
    slug) are read from git. The provisioner records ``worktree_path`` instead of
    ``git worktree add`` so no second worktree dir is created.
    """

    branch: str
    worktree_path: str
    repo: str


@dataclass(frozen=True)
class TicketIntake:
    """The ``workspace ticket`` inputs that get-or-create + scope/start a ticket."""

    issue_url: str
    variant: str
    repo_names: list[str]
    description: str
    take_over: bool
    # Per-repo branch map (repo -> branch). The ticket DIR is still the
    # single ``extra['branch']``; only the per-repo git branch differs, so split
    # branches provision as SIBLINGS in one dir. A repo absent from the map
    # falls back to ``extra['branch']`` in the provisioner. Empty = uniform.
    branches: dict[str, str] = field(default_factory=dict)
    adopt: "AdoptContext | None" = None
    # Explicit ``--kind`` (``fix``/``feature``). Blank defers to inference.
    kind: str = ""
    reason: str = ""
    explicit_repos: bool = False


@dataclass(frozen=True)
class RawTicketInputs:
    """The raw ``workspace ticket`` CLI flags, before repo/branch resolution."""

    issue_url: str
    repos: str
    variant: str
    description: str
    take_over: bool
    adopt: "AdoptContext | None" = None
    kind: str = ""
    reason: str = ""


def prepare_ticket_reference(
    write: Callable[[str], None],
    issue_url: str,
    *,
    adopt: bool,
    adopt_branch: str,
    adopt_closed: bool,
) -> tuple["OverlayBase", str, AdoptContext | None]:
    overlay = get_overlay(_wh.resolve_overlay_name_for_url(issue_url))
    try:
        issue_url = canonicalize_issue_ref(overlay, issue_url)
    except InvalidIssueRefError as exc:
        write(f"  Refused: {exc}")
        raise SystemExit(1) from exc
    try:
        adopt_ctx = resolve_adopt_context(adopt=adopt, adopt_branch=adopt_branch)
    except AdoptRefusedError as exc:
        write(f"  Refused: {exc}")
        raise SystemExit(1) from exc
    refusal = adopt_preflight_refusal(overlay, issue_url, adopt_ctx, allow_closed=adopt_closed)
    if refusal is not None:
        write(refusal)
        raise SystemExit(1)
    return overlay, issue_url, adopt_ctx


def resolve_adopt_context(*, adopt: bool, adopt_branch: str) -> AdoptContext | None:
    """Read the branch/worktree/repo to adopt from the current git worktree.

    Returns ``None`` when neither flag is set (not adopting). Otherwise runs from
    inside the checkout the operator wants to register: *adopt_branch* overrides
    the branch, else the currently-checked-out branch is auto-detected; the
    worktree's on-disk root and repo slug are read from git so the provisioner
    records the existing checkout verbatim rather than creating a second dir.
    """
    if not (adopt or adopt_branch):
        return None
    if declared_invocation_cwd() is None and not os.environ.get(ORIG_CWD_ENV):
        msg = (
            "--adopt registers the checkout the caller stands in, and this call declared none "
            f"({INVOCATION_CWD_ENV} and {ORIG_CWD_ENV} are unset), so it would read {Path.cwd()}, the directory "
            "of this process. Name the repository and its branch instead: --repos <repo>:<branch>."
        )
        raise AdoptRefusedError(msg)
    cwd = _get_user_cwd()
    worktree_path = git.run(repo=cwd, args=["rev-parse", "--show-toplevel"])
    if not worktree_path:
        msg = f"{Path(cwd).resolve()} is not inside a git checkout; run --adopt from the checkout to register."
        raise AdoptRefusedError(msg)
    if reason := container_path_reason(Path(worktree_path)):
        msg = f"--adopt would register a directory that holds other checkouts: {reason}."
        raise AdoptRefusedError(msg)
    branch = adopt_branch or git.current_branch(repo=worktree_path)
    detached = not branch or branch == git.DETACHED_HEAD
    try:
        # A detached HEAD keeps its own refusal below, which says how to name the branch.
        assert_adoptable(Path(worktree_path)) if detached else assert_ticket_checkout(Path(worktree_path), branch)
    except WorktreeAdoptError as exc:
        raise AdoptRefusedError(str(exc)) from exc
    repo = git.remote_slug(repo=worktree_path) or Path(worktree_path).name
    return AdoptContext(branch=branch, worktree_path=worktree_path, repo=repo)


def adopt_preflight_refusal(
    overlay: "OverlayBase", issue_url: str, adopt_ctx: AdoptContext | None, *, allow_closed: bool
) -> str | None:
    """The full ``--adopt`` precondition check: refusal message, or ``None`` to proceed.

    Not adopting (``adopt_ctx is None``) is always fine. Otherwise the branch
    must be checked out (a detached HEAD has nothing to register), and the
    target issue/PR must not be CLOSED or nonexistent (:func:`adopt_target_refusal`).
    """
    if adopt_ctx is None:
        return None
    if not adopt_ctx.branch or adopt_ctx.branch == git.DETACHED_HEAD:
        return "  Refused: --adopt needs a checked-out branch (HEAD is detached); pass --adopt-branch <branch>."
    return adopt_target_refusal(overlay, issue_url, allow_closed=allow_closed)


def adopt_target_refusal(overlay: "OverlayBase", issue_url: str, *, allow_closed: bool) -> str | None:
    """Refusal message when ``--adopt``'s target issue/PR is CLOSED or nonexistent, else ``None``.

    ``--adopt`` binds a Ticket to whatever ``issue_url`` the operator typed, and a
    mistyped number can resolve to a CLOSED, unrelated PR. We resolve the URL's live
    state through the per-URL code host and refuse a closed or not-found target; the
    ``--adopt-closed`` override (``allow_closed``) is the explicit escape.

    Fail-open on the ambiguous cases — a URL no code host can resolve (an
    unknown tracker), a transient forge error, or an error dict from a host that
    could not parse the URL as an issue (a PR/MR URL) is NOT proof
    of a bad target, so it proceeds. The refusal fires only on a POSITIVE signal:
    a genuine 404 (``IssueNotFoundError``) or a resolvable-but-CLOSED target.
    """
    try:
        host = get_code_host_for_url(overlay, issue_url)
        data = None if host is None else host.get_issue(issue_url)
    except BackendResolutionError as exc:
        return f"  Refused: --adopt target {issue_url} cannot be validated: {exc}"
    except IssueNotFoundError:
        return f"  Refused: --adopt target {issue_url} does not exist (HTTP 404). Check the issue/PR URL."
    except (httpx.HTTPError, CommandFailedError, TimeoutExpired, json.JSONDecodeError, OSError) as exc:
        logger.warning("adopt-target validation could not resolve %s: %s", issue_url, exc)
        return None
    if not isinstance(data, dict) or data.get("error"):
        # An error dict means the host could not PARSE/resolve the URL as an issue
        # (e.g. a PR/MR URL, which the issue-only ref parser rejects) —
        # ambiguity, not a positive bad signal. Fail open like the transient case;
        # only a genuine 404 (IssueNotFoundError, above) or a resolvable-closed
        # target refuses.
        return None
    if overlay.is_issue_done(data) and not allow_closed:
        return (
            f"  Refused: --adopt target {issue_url} is CLOSED. Adopting a closed issue/PR is the "
            "recorded mis-adoption failure; pass --adopt-closed to override if this is intentional."
        )
    return None


def build_intake(overlay: "OverlayBase", raw: RawTicketInputs) -> TicketIntake:
    """Resolve the raw ``workspace ticket`` CLI inputs into a :class:`TicketIntake`.

    Splits the ``--repos`` string into bare repo names and, the
    per-repo ``repo:branch`` override map — both derived from the one string
    so the CLI command body stays thin. In adopt mode the repo set is
    the single adopted repo read from git, not the overlay/issue derivation.
    """
    if raw.kind.strip():
        try:
            parse_kind(raw.kind)
        except ValueError as exc:
            raise InvalidTicketKindError(str(exc)) from exc
    repo_names = [raw.adopt.repo] if raw.adopt else requested_repo_names(overlay, raw.issue_url, raw.repos)
    return TicketIntake(
        issue_url=raw.issue_url,
        variant=raw.variant,
        repo_names=repo_names,
        description=raw.description,
        take_over=raw.take_over,
        branches=parse_repo_branch_map(raw.repos),
        adopt=raw.adopt,
        kind=raw.kind,
        reason=raw.reason,
        explicit_repos=bool(raw.repos.strip() or raw.adopt),
    )


def _issue_requester_key(overlay: "OverlayBase", issue_url: str) -> str:
    """The ``platform:handle`` key of the issue's author, or ``""`` when the forge cannot name one."""
    host = get_code_host_for_url(overlay, issue_url) if forge_from_remote(issue_url) == "gitlab" else None
    if host is None:
        return ""
    try:
        issue = host.get_issue(issue_url)
    except (
        IssueNotFoundError,
        httpx.HTTPError,
        CommandFailedError,
        TimeoutExpired,
        json.JSONDecodeError,
        OSError,
    ) as exc:
        logger.warning("requester read failed for %s: %s", issue_url, exc)
        return ""
    author = issue.get("author") if isinstance(issue, dict) else None
    handle = author.get("username") if isinstance(author, dict) else None
    return f"gitlab:{handle}" if isinstance(handle, str) and handle else ""


def _record_requester(ticket: Ticket, requester: str) -> None:
    if requester:
        ticket.record_requester(requester)


def locked_get_or_create_ticket(
    issue_url: str,
    variant: str,
    repo_names: list[str],
    *,
    kind: Ticket.Kind = Ticket.Kind.FEATURE,
    overlay_name: str = "",
) -> tuple[Ticket, bool]:
    """Get-or-create the ticket and lock it for the provisioning RMW.

    ``get_or_create`` does not lock the row; the subsequent
    ``scope()`` + ``repos`` + ``extra`` + full ``save()`` is a
    read-modify-write that a concurrent provisioner for the same
    ``issue_url`` would lost-update. On an existing row we re-fetch it
    ``select_for_update``-locked (the ``ensure_session()`` pattern,
    ``ticket.py``); a freshly-created row is already exclusive to this
    transaction. Caller must be inside ``transaction.atomic()``.

    ``kind`` and ``overlay_name`` are stamped only on a freshly-created
    row (its create fields), so re-running ``workspace ticket`` never reclassifies
    an existing ticket nor re-attributes it to another overlay. Stamping the
    INVOKING overlay is what keeps attribution independent of
    ``Ticket.save()``'s URL inference, which returns blank for an issue filed
    in a tracker repo no overlay declares among its workspace repos.
    """
    ticket, created = Ticket.objects.get_or_create_for_issue(
        issue_url, overlay=overlay_name, variant=variant, repos=repo_names, kind=kind
    )
    if created:
        return ticket, True
    return Ticket.objects.select_for_update().get(pk=ticket.pk), False  # select-for-update: caller-atomic


def build_ticket(
    write: Callable[[str], None],
    overlay: "OverlayBase",
    intake: TicketIntake,
    workspace_root: Path,
) -> Ticket:
    """Get-or-create + scope/start the ticket inside one transaction, guarding the seam.

    Raises :class:`ForeignIssueWorktreeRefusedError` when the foreign-dir guard
    refuses, :class:`TerminalTicketRefusedError` for a MERGED/DELIVERED ticket, or
    :class:`RepoExpansionRefusedError` for repos added without a reason. A refusal
    inside ``transaction.atomic()`` rolls back any freshly-created
    ticket so a refusal leaves zero DB trace.
    """
    # Classify BEFORE the get-or-create so the FIX/FEATURE kind is stamped
    # in the row's create fields (create-only, never reclassifying an existing
    # ticket). The title feeds the inference; an explicit ``--kind`` wins.
    # Read before ``atomic()``: inside it the forge's latency would keep the transaction and its row locks open.
    description = intake.description or overlay.get_issue_title(intake.issue_url)
    requester = _issue_requester_key(overlay, intake.issue_url)
    with transaction.atomic():
        ticket, created = locked_get_or_create_ticket(
            intake.issue_url,
            intake.variant,
            intake.repo_names,
            kind=classify_ticket_kind(title=description, explicit=intake.kind),
            overlay_name=overlay_name_of(overlay),
        )
        _record_requester(ticket, requester)

        _refuse_a_shipped_ticket(write, ticket, overlay_name_of(overlay))

        # Refuse a silent rebind when --variant disagrees with the existing ticket's variant.
        _wh.reject_variant_mismatch(write, ticket, intake.variant)

        prior = [] if created else list(ticket.repos or [])
        requested = (
            intake.repo_names if created or not prior or intake.explicit_repos or intake.reason.strip() else prior
        )
        added = list(dict.fromkeys(name for name in requested if name not in prior))
        if prior and added and not intake.reason.strip():
            write(f"  Refused: adding {', '.join(added)} requires --reason <why>.")
            raise RepoExpansionRefusedError

        if ticket.state == Ticket.State.NOT_STARTED:
            ticket.scope(variant=intake.variant or None)

        add_repos(ticket, requested, reason=intake.reason)

        extra = cast("TicketExtra", ticket.extra or {})
        if intake.adopt:
            # Adopt: register the ticket against the EXISTING branch the
            # operator handed us, not a derived ``<number>-<slug>``, and record
            # the on-disk worktree path so the provisioner reuses it (no second
            # dir). ``adopt`` maps repo -> existing worktree_path.
            extra["branch"] = intake.adopt.branch
            adopt_map = dict(extra.get("adopt") or {})
            adopt_map[intake.adopt.repo] = intake.adopt.worktree_path
            extra["adopt"] = adopt_map
        elif not extra.get("branch"):
            extra["branch"] = first_branch(ticket, description)
        if description and not extra.get("description"):
            extra["description"] = description
        # Merge any per-repo branch overrides so a split-branch ticket
        # provisions each repo on its own branch while sharing one ticket dir.
        # Merge (not replace) so re-running ``ticket`` to add a repo's branch
        # keeps the branches already recorded for sibling repos.
        if intake.branches:
            merged = dict(extra.get("branches") or {})
            merged.update(intake.branches)
            extra["branches"] = merged
        ticket.extra = extra
        ticket.save()

        # Filesystem-evidence double-dispatch guard, inside the transaction
        # so a refusal ROLLS BACK any freshly-created ticket — we leave no
        # stranded row for a unit someone else is already provisioning. The DB
        # lease cannot see a race that left no ticket, but the `N-*`
        # worktree dir on disk is unambiguous. ticket_dir is the ticket's OWN dir,
        # so re-provisioning it is idempotent; --take-over opts out. Runs before
        # the on-disk worktree and the delivery-ownership claim so neither side
        # effect survives a refusal.
        # Adopt is an explicit "use this existing checkout" intent, so it
        # opts out of the foreign-dir guard exactly like --take-over.
        if not intake.take_over and not intake.adopt:
            _refuse_on_foreign_issue_worktree(
                write, ticket, workspace_root, ticket_dir_for(workspace_root, extra["branch"])
            )

        # This CLI IS the hand-dispatched external-delivery entry — a
        # directly-implementing delivery agent (per /t3:wip) runs it, the
        # loop's own FSM never does. Claim delivery ownership so the loop's
        # scheduling chokepoints (execute_provision before schedule_planning; the
        # pr_sweep review-arm) skip the auto-planner / duplicate review-arm the
        # external owner will never consume.
        mark_external_delivery(ticket)

        if ticket.state == Ticket.State.SCOPED:
            ticket.start()
            ticket.save()

        # Every entry point converges on a durable session so the shipping
        # gate has a phase-attestation home regardless of which path created the
        # ticket.
        ticket.ensure_session()
    return ticket


def _refuse_a_shipped_ticket(write: Callable[[str], None], ticket: Ticket, overlay_name: str) -> None:
    """Refuse re-running intake on a shipped ticket: it would skip scope/start and exit 0 having changed nothing."""
    if ticket.state not in {Ticket.State.MERGED, Ticket.State.DELIVERED}:
        return
    transition = OverlayEntry.t3_command(overlay_name, f"ticket transition {ticket.pk}")
    write(
        f"  Refused: ticket #{ticket.pk} is {ticket.state} (already shipped); --take-over only overrides "
        f"worktree occupancy. Reopen it first — `{transition} reopen_for_followup` (to reviewed, for a "
        f"follow-up MR) or `{transition} reopen` (to started, restarting the lifecycle) — then re-run."
    )
    raise TerminalTicketRefusedError


def _refuse_on_foreign_issue_worktree(
    write: Callable[[str], None], ticket: Ticket, workspace_root: Path, ticket_dir: Path
) -> None:
    """Raise :class:`ForeignIssueWorktreeRefusedError` on a foreign-dir collision, else proceed.

    Globs the workspace for a ``<issue>-*`` worktree dir at a path other than the
    ticket's own, naming any collision so the operator can investigate.
    """
    foreign = find_foreign_issue_worktrees(
        ticket.ticket_number,
        own_path=ticket_dir,
        workspace_dir=workspace_root,
        issue_project=project_slug_from_ref(ticket.issue_url),
    )
    if not foreign:
        return
    paths = ", ".join(str(p) for p in foreign)
    write(
        f"  Refused: issue #{ticket.ticket_number} already has a worktree at {paths}; "
        "someone may already be working it. Re-run with --take-over to proceed."
    )
    raise ForeignIssueWorktreeRefusedError


def _project_learnings_for_ticket(ticket: Ticket) -> str:
    """Durable per-repo learnings for *ticket*'s repo, or "" when none recorded."""
    slug = project_slug_from_ref(ticket.issue_url)
    return ProjectLearning.objects.content_for_slug(slug) if slug else ""


def finalize_ticket_provision(
    write_out: Callable[[str], None],
    write_err: Callable[[str], None],
    ticket: Ticket,
    adopt_ctx: AdoptContext | None,
) -> int:
    """Provision the ticket's worktrees, discard an unattested failure, print the summary.

    The second half of ``workspace ticket``, split from the command module to
    keep it under the per-module LOC cap. Returns the ticket pk on success (or a
    soft-failure warning), or 0 when nothing was provisioned: the unattested
    ticket is discarded, unless the refusal is one the worker's queued
    ``execute_provision`` retries.
    """
    branch = cast("TicketExtra", ticket.extra)["branch"]
    # Re-derived from the TICKET as the provisioner derives it, so the dir printed
    # here is the dir the worktrees actually landed in.
    ticket_dir = (
        Path(adopt_ctx.worktree_path).parent
        if adopt_ctx
        else ticket_dir_for(worktree_root(overlay=ticket.overlay or None), branch)
    )

    # Run the provisioner synchronously so the CLI gives immediate feedback; the
    # worker that ``start()`` enqueued is idempotent and no-ops when it finds the
    # worktrees already in place. Single source of truth: the runner.
    result = WorktreeProvisioner(ticket).run()
    if not result.ok and result.code == "outside_allowed_roots":
        write_err(f"  Provisioning refused: {result.detail}")
        write_err(f"  Ticket #{ticket.pk} kept; place the checkout under the worktree base and retry.")
        return 0
    if not result.ok and not ticket.worktrees.exists():
        if not ticket.repos:
            write_err("  No repository is named for this ticket yet, so nothing was checked out.")
            write_err("  Pass --repos <repo> to name each repository the work is in; the issue's project names none.")
            write_err(f"  Ticket #{ticket.pk} kept.")
            return 0
        if result.retryable:
            write_err(f"  Provisioning deferred: {result.detail}")
            write_err(f"  Ticket #{ticket.pk} kept: the worker retries provisioning, then asks the owner.")
            return 0
        write_err(f"  Provisioning failed: {result.detail}")
        # Only discard the ticket if it carries NO phase attestation.
        # ``get_or_create`` may have resolved an existing loop/coordinator-built
        # ticket whose sessions hold genuinely-completed-work phase records;
        # ``Session.ticket`` is ``on_delete=CASCADE``, so ``ticket.delete()``
        # here would cascade-reap that attestation. A failed provision must never
        # destroy attested work — leave the ticket + sessions intact.
        visited, _ = ticket.aggregate_phase_records()
        if not visited:
            ticket.delete()
            with suppress(OSError):
                ticket_dir.rmdir()
        return 0
    if not result.ok:
        write_err(f"  WARNING: {result.detail}")
    learnings = _project_learnings_for_ticket(ticket)
    # An empty path must never reach ``git -C ""``, which reads the current directory's repo.
    checked_out = {
        wt.pk: git.current_branch(wt.worktree_path) if wt.worktree_path else "" for wt in ticket.worktrees.all()
    }
    landed_in = ticket_workspace_dir(ticket) or ticket_dir
    write_out(format_intake_summary(ticket, str(landed_in), checked_out, project_learnings=learnings))
    return int(ticket.pk)
