"""Worktree resolution from the user's original CWD.

Resolution order:

0. Match CWD exactly against ``Worktree.extra["worktree_path"]``
1. Walk up from CWD to the worktree's out-of-repo ``.t3-cache/`` sibling
    holding the env cache → parse ``TICKET_DIR`` → match against
    ``Worktree.extra["worktree_path"]``
2. Match CWD directly against ``Worktree.extra["worktree_path"]``
3. Detect git worktree from filesystem and auto-register in DB

The CWD itself is resolved by :func:`_get_user_cwd`: the container-translated
``FACTORY_INVOCATION_CWD`` first (the only value that survives
``docker compose exec``), then ``T3_ORIG_CWD`` (set by the host-native CLI to
preserve the user's shell CWD across the ``uv --directory`` subprocess chain),
then ``PWD``.
"""

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from teatree.core.forge_url import PLACEHOLDER_ROW_PREFIX, PlaceholderRow
from teatree.core.intake.auto_ticket import synthetic_branch_ticket
from teatree.core.intake.run_worktree import worktree_of_this_run
from teatree.core.intake.worktree_refusal import unresolvable_worktree_message
from teatree.core.invocation_cwd import caller_cwd
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay_for_repo, overlay_name_of
from teatree.core.worktree.checkout_gitdir import checkout_generation
from teatree.core.worktree.path_lookup import (
    WorktreePathConflictError,
    WorktreePathLookup,
    checkout_registration,
    registered_checkouts,
    reserved_checkout,
)
from teatree.core.worktree.ticket_workspace import assert_joins_ticket_workspace
from teatree.core.worktree.venue_safe_registry import registrations
from teatree.core.worktree.worktree_env import CACHE_DIRNAME, CACHE_FILENAME
from teatree.core.worktree.worktree_paths import _candidate_paths
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout
from teatree.utils import git
from teatree.utils.git_worktree_query import repo_name_for_checkout
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.types import WorktreeExtra, WorktreeSiblingFields

logger = logging.getLogger(__name__)

# Leading ``<number>`` of a ``<number>-<slug>`` branch (after an optional
# ``<scope>/``); digits buried later in the slug never match (see the parser).
_LEADING_TICKET_NUMBER = re.compile(r"^(?:[^/]*/)?(\d+)(?:-|$)")


class WorktreeNotFoundError(RuntimeError):
    """Raised when no worktree can be resolved from the current context."""


class TicketIdentityCollisionError(RuntimeError):
    """Raised when a derived ``ticket_number`` resolves to more than one ticket.

    ``ticket_number`` is a DERIVED, non-unique key (trailing digits of
    ``issue_url``, else the pk), so two tickets on different repos/forges can
    share one. Returning an arbitrary ``.first()`` silently cross-attaches a
    worktree to the wrong ticket; failing loud surfaces the ambiguity instead.
    """


class WorkspaceOwnerCollisionError(RuntimeError):
    """Raised when one workspace dir is owned by worktrees of more than one ticket.

    The one-ticket-per-workspace-dir invariant is violated. Picking an
    arbitrary owner mis-attributes a sibling worktree; failing loud tells the
    operator to run the command from a specific worktree subdir.
    """


def _get_user_cwd() -> str:
    """Return the user's original CWD, surviving the container boundary and subprocess chains.

    The DECLARED invocation cwd wins: the host launcher translates the operator's host
    cwd into container coordinates and exports it, and it is the only value that
    survives ``docker compose exec`` — which starts the process in the image's own
    WORKDIR, so inside the container ``T3_ORIG_CWD``/``PWD``/``Path.cwd()`` all
    report ``/home/teatree`` no matter where ``t3`` was typed. Consulting them
    first made every cwd-based worktree resolution fail identically from every
    worktree.

    ``T3_ORIG_CWD`` (set by the host-native CLI to survive the ``uv --directory``
    subprocess chain) then ``PWD`` remain the host-native chain, unchanged.
    """
    return str(caller_cwd())


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file (no shell expansion)."""
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def _find_env_cache(cwd: str) -> Path | None:
    """Walk up from *cwd* looking for the repo's env cache.

    The env cache lives at ``<ticket_dir>/.t3-cache/<repo>/.t3-env.cache`` —
    under the out-of-repo ``.t3-cache/`` sibling of the repo working tree,
    keyed per repo so sibling repos of one ticket do not share one file.
    Each walked directory is treated as a candidate
    repo worktree dir: its cache is ``<parent>/.t3-cache/<dir-name>/.t3-env.cache``.
    Walking up from inside a repo reaches the repo dir and finds its own cache;
    a sibling repo's cache is never returned. ``is_file()`` is False for a
    worktree whose cache was never generated, so it is naturally skipped.
    """
    cwd_path = Path(cwd).resolve()
    for parent in [cwd_path, *cwd_path.parents]:
        candidate = parent.parent / CACHE_DIRNAME / parent.name / CACHE_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _ticket_number_from_branch(branch: str) -> str | None:
    """Return the ticket number a ``<number>-<slug>`` branch encodes, or None.

    Mirrors ``teatree.core.intake.ticket_branch.build_branch_name``: the number is the
    leading segment (optionally after a ``<scope>/`` prefix). Digits that appear
    later in the slug are not a ticket number and must not match.
    """
    match = _LEADING_TICKET_NUMBER.match(branch)
    return match.group(1) if match else None


def _ticket_by_number(number: str, *, overlay: str | None = None) -> Ticket | None:
    """Return the non-synthetic ticket whose ``ticket_number`` is *number*.

    ``ticket_number`` is a DERIVED, non-unique key (trailing digits of ``issue_url``,
    else the pk), so two tickets on different repos/forges can share one. The
    forge-number branch is served by the indexed ``issue_number`` column (denormalized
    on ``save``); the pk-fallback branch — a real ticket whose ``issue_url`` carries no
    forge number, so ``ticket_number`` degrades to ``str(pk)`` — is matched by pk. Both
    exclude synthetic ``auto:`` rows so a hint never resolves back to a placeholder.
    Together they are an indexed lookup instead of a scan over all tickets.

    When *overlay* is known (inferred from the resolving repo's remote) the
    candidates are narrowed to that overlay, so a same-number ticket in a
    DIFFERENT overlay never competes.
    Critically, a resolved overlay with NO same-overlay candidate is treated as
    NO MATCH — the branch number belongs to a foreign overlay's ticket, so
    returning that foreign ticket would silently cross-attach the worktree to the
    wrong overlay. More than one surviving candidate raises
    :class:`TicketIdentityCollisionError` (fail loud) rather than returning an
    arbitrary ``.first()`` that would cross-attach the worktree to the wrong
    ticket.
    """
    if not number:
        # A blank hint is not a ticket number: an empty ``issue_number`` filter
        # would fan out to EVERY pk-fallback ticket (blank ``issue_number``) and
        # then fail loud as a false collision, so refuse it up front.
        return None
    real = Ticket.objects.exclude(issue_url="").exclude(issue_url__startswith=PLACEHOLDER_ROW_PREFIX)
    matches = list(real.filter(issue_number=number))
    if number.isdigit():
        # ``issue_number`` is blank exactly when ``ticket_number`` falls back to
        # ``str(pk)``, so the pk lookup is the fallback branch (never double-counts
        # a row already matched above, whose ``issue_number`` is non-blank).
        matches += list(real.filter(issue_number="", pk=int(number)))
    if overlay:
        # Narrow to this overlay and NEVER fall back to the global list: a resolved overlay whose scoped set
        # is empty means only foreign-overlay tickets share the number, so no
        # match is the correct answer — never a silent cross-overlay attach.
        matches = [ticket for ticket in matches if ticket.overlay == overlay]
    if len(matches) > 1:
        msg = (
            f"ticket_number {number!r} resolves to {len(matches)} tickets "
            f"(pks {sorted(ticket.pk for ticket in matches)}); refusing to attach a "
            "worktree to an arbitrary one. Pass --ticket to disambiguate."
        )
        raise TicketIdentityCollisionError(msg)
    return matches[0] if matches else None


def _ticket_owning_branch(branch: str, *, overlay: str | None = None) -> Ticket | None:
    """Return the ticket whose ``ticket_number`` the branch encodes, or None.

    A manually-added worktree (``git worktree add`` without ``workspace
    ticket``) has no Worktree row yet, but its branch already names the
    ticket. Matching on that number attaches the worktree to the correct
    ticket instead of the most-recent workspace sibling. *overlay* scopes the
    number lookup (see :func:`_ticket_by_number`).
    """
    number = _ticket_number_from_branch(branch)
    if number is None:
        return None
    return _ticket_by_number(number, overlay=overlay)


def ticket_for_branch(branch: str, *, overlay: str | None = None) -> Ticket | None:
    """Public wrapper over :func:`_ticket_owning_branch` for callers outside worktree adoption.

    Reuses the same number-encoded-in-branch resolver the worktree-adoption path
    already trusts, rather than a second branch→ticket lookup. A branch naming no
    ticket, or one whose number collides across overlays, is a refusal: callers
    outside this module treat ``None`` and a propagated
    :class:`TicketIdentityCollisionError` the same way — no ticket to attach to.
    """
    return _ticket_owning_branch(branch, overlay=overlay)


def _overlay_name_for_cwd(cwd_path: Path) -> str | None:
    """Best-effort overlay name owning the repo at *cwd_path* (or ``None``).

    Scopes ``_ticket_by_number`` so a same-number ticket in another overlay
    never collides. Resolution is via the repo's ``origin`` remote
    (:func:`get_overlay_for_repo`); a repo with no recognised remote yields
    ``None`` and the number match stays global (still fail-loud on >1).
    """
    try:
        overlay = get_overlay_for_repo(str(cwd_path))
    except ImproperlyConfigured:
        return None
    return overlay_name_of(overlay) or None


def _linked_worktree_root(cwd: str) -> Path | None:
    """The linked-worktree root *cwd* sits in, or ``None`` when it is not in one.

    Only the root carries ``.git`` as a file, so testing *cwd* itself saw nothing
    for every invocation made from a subdirectory of the worktree.
    """
    here = Path(cwd).resolve()
    if (here / ".git").is_file():
        return here
    toplevel = git.run(repo=cwd, args=["rev-parse", "--show-toplevel"])
    if not toplevel:
        return None
    root = Path(toplevel).resolve()
    return root if (root / ".git").is_file() else None


def _auto_register_from_git(cwd: str, ticket_hint: Ticket | None = None) -> Worktree | None:
    """Detect a git worktree from the filesystem and auto-register it in the DB.

    Ticket attribution for a manually-added worktree resolves in order:
    an explicit *ticket_hint* (the ``--ticket`` flag), the branch-encoded
    ticket number (``_ticket_owning_branch``, overlay-scoped), then the
    workspace-dir owner (``_workspace_owner_ticket``). The attribution chain
    runs FIRST so a real signal always wins over a foreign row that merely
    shares this branch + repo basename — the cross-attach that bound a worktree
    to a merged ticket.

    Only when the chain yields nothing does the legacy branch+repo reuse fire, as a LAST
    resort before forking a fresh ``auto:<branch>`` ticket — it rescues a moved or
    stale-``worktree_path`` worktree of a non-numbered branch without forking a
    duplicate, and never out-votes real attribution.

    The workspace-owner hint is best-effort and DECLINES (returns ``None``) on
    an ambiguous parent rather than aborting: an ad-hoc worktree under a
    shared parent that already holds several tickets' worktrees must still reach
    the branch+repo reuse and the ``auto:`` fork below, not raise out of the
    single CLI entry point and route the caller onto a raw script.
    """
    cwd_path = _linked_worktree_root(cwd)
    if cwd_path is None:
        return None

    expected = checkout_generation(cwd_path, None)
    branch = git.current_branch(repo=cwd)
    if not branch:
        return None

    repo_name = repo_name_for_checkout(cwd_path)
    overlay_name = _overlay_name_for_cwd(cwd_path)
    ticket = ticket_hint or _ticket_owning_branch(branch, overlay=overlay_name) or _workspace_owner_ticket(cwd_path)
    if ticket is not None:
        return _get_or_refresh_worktree(ticket, repo_name, branch, cwd_path, expected=expected)

    existing = _row_free_to_repoint(Worktree.objects.filter(branch=branch, repo_path=repo_name), cwd_path)
    if existing is not None:
        return _refresh_reused_row(existing, branch, cwd_path, expected=expected)

    ticket = synthetic_branch_ticket(branch, repo_name=repo_name, overlay_name=overlay_name or "")
    return _get_or_refresh_worktree(ticket, repo_name, branch, cwd_path, expected=expected)


class _ResolvedCheckout(NamedTuple):
    path: Path
    branch: str
    expected: tuple[object, ...] | None


def _get_or_refresh_worktree(
    ticket: Ticket, repo_name: str, branch: str, cwd_path: Path, *, expected: tuple[object, ...] | None = None
) -> Worktree:
    """Probe the previous location before locking, then verify the row still names that location."""
    reused = _row_free_to_repoint(Worktree.objects.filter(ticket=ticket, repo_path=repo_name), cwd_path)
    return _record_checkout(ticket, repo_name, _ResolvedCheckout(cwd_path, branch, expected), reuse=reused)


def _record_checkout(
    ticket: Ticket, repo_name: str, checkout: _ResolvedCheckout, *, reuse: Worktree | None
) -> Worktree:
    cwd_path, branch, expected = checkout
    with checkout_registration(ticket, cwd_path, branch, expected=expected), transaction.atomic():
        if owner := WorktreePathLookup().match(str(cwd_path), ancestors=False):
            if owner.ticket_id != ticket.pk or (reuse is not None and owner.pk != reuse.pk):
                msg = f"Worktree #{owner.pk} (ticket {owner.ticket_id}) already owns {cwd_path}."
                raise WorktreePathConflictError(msg)
            reuse = owner
        elif reuse is not None:
            current = Worktree.objects.select_for_update().filter(pk=reuse.pk).first()
            if current is None or (current.ticket_id, current.repo_path, current.worktree_path, current.branch) != (
                ticket.pk,
                repo_name,
                reuse.worktree_path,
                reuse.branch,
            ):
                reuse = None

        if reuse is None or reuse.worktree_path != str(cwd_path):
            assert_joins_ticket_workspace(ticket, cwd_path)
        if reuse is None:
            return Worktree.objects.create(
                ticket=ticket,
                repo_path=repo_name,
                overlay=ticket.overlay,
                branch=branch,
                extra={"worktree_path": str(cwd_path)},
            )
        set_keys: WorktreeExtra = {} if reuse.worktree_path == str(cwd_path) else {"worktree_path": str(cwd_path)}
        also_set: WorktreeSiblingFields = {} if reuse.branch == branch else {"branch": branch}
        if set_keys or also_set:
            reuse.merge_extra(set_keys=set_keys, pop_keys=("slot",), also_set=also_set)
        return reuse


def _row_free_to_repoint(rows: "QuerySet[Worktree]", cwd_path: Path) -> Worktree | None:
    """Reuse an unbound row, the same checkout, or a checkout proved gone from this venue."""
    spellings = _candidate_paths(str(cwd_path))
    for row in rows.order_by("pk"):
        recorded = row.worktree_path
        if not recorded or recorded in spellings:
            return row
        path = Path(recorded)
        state = probe_checkout(path)
        if state is CheckoutState.NOT_A_CHECKOUT or (
            state is CheckoutState.INCONCLUSIVE and _removed_sibling(path, cwd_path, row.branch)
        ):
            return row
    return None


def _removed_sibling(path: Path, cwd_path: Path, branch: str) -> bool:
    """The current checkout's parent and clone must both agree that its former sibling is gone."""
    try:
        if not path.parent.samefile(cwd_path.parent) or any(
            entry.name == path.name for entry in cwd_path.parent.iterdir()
        ):
            return False
        entries = registrations(str(cwd_path))
        current = set(_candidate_paths(str(cwd_path)))
        former = set(_candidate_paths(str(path)))
        return any(entry.path in current for entry in entries) and not any(
            entry.path in former or (entry.branch == branch and entry.path not in current) for entry in entries
        )
    except (OSError, CommandFailedError):
        return False


def _refresh_reused_row(
    worktree: Worktree, branch: str, cwd_path: Path, *, expected: tuple[object, ...] | None = None
) -> Worktree:
    return _record_checkout(
        worktree.ticket, worktree.repo_path, _ResolvedCheckout(cwd_path, branch, expected), reuse=worktree
    )


def tickets_owning_workspace_dir(workspace_dir: Path) -> list[Ticket]:
    """Return the distinct tickets whose worktrees live directly under *workspace_dir*.

    A per-ticket workspace dir holds one repo worktree per affected repo
    (``<workspace>/<ticket>/<repoA>``, ``…/<repoB>``). A worktree belongs to
    *workspace_dir* when its stored ``worktree_path``'s parent matches it.

    Stored ``worktree_path`` values are written unresolved (provision uses
    ``config.worktree_root()`` verbatim) while callers pass a ``.resolve()``-d
    dir, so comparison goes through ``_candidate_paths`` — the same
    symlink-variant set ``match_worktree_by_path`` uses. This is the single source of truth for workspace-dir →
    ticket attribution, routed through by both the auto-register attribution
    chain and the ``workspace`` command resolver.
    """
    workspace_candidates = set(_candidate_paths(str(workspace_dir)))
    owners: dict[int, Ticket] = {}
    for wt in registered_checkouts():
        if (recorded := wt.worktree_path) and workspace_candidates.intersection(
            _candidate_paths(str(Path(recorded).resolve().parent))
        ):
            owners.setdefault(wt.ticket_id, wt.ticket)
    return list(owners.values())


def workspace_owner_ticket(workspace_dir: Path) -> Ticket | None:
    """Return the single ticket owning *workspace_dir*, or ``None``; fail loud on >1.

    The one-ticket-per-workspace-dir invariant: at most one ticket's worktrees
    share a workspace dir. More than one owner means the invariant is
    violated; raising :class:`WorkspaceOwnerCollisionError` is the fail-loud
    policy for the ``workspace`` command resolver, where an operator explicitly
    named a workspace dir — an arbitrary pick there would be a real
    mis-attribution. The auto-register attribution chain consults the
    best-effort private wrapper :func:`_workspace_owner_ticket` instead, which
    demotes this raise to ``None`` so its own designed fallbacks stay
    reachable for an ad-hoc worktree under a shared parent.
    """
    owners = tickets_owning_workspace_dir(workspace_dir)
    if len(owners) > 1:
        msg = (
            f"{workspace_dir} holds worktrees from {len(owners)} tickets "
            f"(pks {sorted(ticket.pk for ticket in owners)}). Run the command "
            "from a specific worktree subdir."
        )
        raise WorkspaceOwnerCollisionError(msg)
    return owners[0] if owners else None


def _workspace_owner_ticket(cwd_path: Path) -> Ticket | None:
    """Return the ticket that owns *cwd_path*'s workspace dir, or ``None`` when ambiguous.

    Thin wrapper resolving the workspace dir (the parent that holds the repo
    subdirs) and delegating to :func:`workspace_owner_ticket`. It is the LAST,
    best-effort hint of the ``_auto_register_from_git`` attribution chain,
    keyed on the parent directory — a signal core already documents as unreliable
    for a worktree added ad-hoc straight into a SHARED workspace parent (that
    parent legitimately holds unrelated repos, so ``tickets_owning_workspace_dir``
    sees many owners that do not describe this worktree).

    A best-effort hint whose empty answer the chain already handles (branch+repo
    reuse, then an ``auto:<branch>`` fork) must DECLINE, not abort its caller: a
    multi-owner parent yields ``None`` here so those designed fallbacks stay
    reachable. The public :func:`workspace_owner_ticket` keeps failing loud for
    the ``workspace`` command resolver, where an operator explicitly named a
    workspace dir and an arbitrary pick would be a real mis-attribution. A lone ``auto:`` owner declines too.
    """
    try:
        owner = workspace_owner_ticket(cwd_path.parent)
    except WorkspaceOwnerCollisionError:
        logger.debug(
            "Ambiguous workspace parent %s (multiple ticket owners); declining the "
            "best-effort hint so the attribution chain's own fallbacks run.",
            cwd_path.parent,
        )
        return None
    return None if owner is not None and PlaceholderRow.holds(owner.issue_url) else owner


def _is_main_clone(path: str) -> bool:
    """Return True if *path* is a main git clone (not a worktree).

    Git worktrees have ``.git`` as a file pointing to the main repo's
    ``.git/worktrees/<name>`` directory. Main clones have ``.git`` as a
    directory.
    """
    git_marker = Path(path) / ".git"
    return git_marker.is_dir()


def _reject_main_clone(worktree: Worktree) -> None:
    """Raise ``WorktreeNotFoundError`` if *worktree* points at a main clone.

    Single source of truth for the main-clone refusal. Every
    ``resolve_worktree()`` return path that hands back a DB-matched
    ``Worktree`` must pass through this — a stale or mis-recorded env
    cache / row whose ``worktree_path`` is a main clone would otherwise
    route destructive consumers (db reset, teardown, cleanup) at the
    main clone instead of an isolated worktree.
    """
    wt_path = worktree.checkout_path
    if worktree.claims_a_path and _is_main_clone(wt_path):
        msg = (
            f"Refusing to operate on main clone at {wt_path}.\n"
            "Create a worktree first: t3 <overlay> workspace ticket <issue_url>"
        )
        raise WorktreeNotFoundError(msg)


def _warn_cwd_mismatch(worktree: Worktree, cwd: str) -> None:
    """Log a warning when the resolved worktree path and user's CWD are unrelated.

    Either CWD should be inside the worktree path (running from a
    subdirectory), or the worktree path should be inside CWD (running
    from the ticket directory that contains the worktree).
    """
    if not worktree.claims_a_path:
        return
    wt_path = worktree.checkout_path
    cwd_resolved = str(Path(cwd).resolve())
    wt_resolved = str(Path(wt_path).resolve())
    if not cwd_resolved.startswith(wt_resolved) and not wt_resolved.startswith(cwd_resolved):
        logger.warning(
            "Resolved worktree path %s does not match CWD %s. You may be operating on the wrong worktree.",
            wt_resolved,
            cwd_resolved,
        )


def _rebind_ticket_if_synthetic(worktree: Worktree, ticket_hint: Ticket) -> None:
    """Re-attach *worktree* to *ticket_hint* when its current ticket is synthetic.

    An explicit ``--ticket`` correction only overrides auto-registration: a
    worktree already bound to a real ticket is left alone (the caller's hint
    cannot silently steal a correctly-attributed worktree), but one stuck on
    a placeholder ``auto:`` ticket is rebound to the named ticket.
    """
    current = worktree.ticket
    if current.pk == ticket_hint.pk:
        return
    if not PlaceholderRow.holds(current.issue_url):
        return
    path = Path(worktree.checkout_path).resolve()
    with reserved_checkout(ticket_hint, path), transaction.atomic():
        live = Worktree.objects.select_for_update().filter(pk=worktree.pk).first()
        if (
            live is None
            or live.ticket_id != current.pk
            or not PlaceholderRow.holds(live.ticket.issue_url)
            or live.branch != worktree.branch
            or Path(live.checkout_path).resolve() != path
        ):
            msg = f"Worktree #{worktree.pk} changed while assigning {path}."
            raise WorktreePathConflictError(msg)
        assert_joins_ticket_workspace(ticket_hint, path)
        live.ticket = ticket_hint
        live.save(update_fields=["ticket"])
        worktree.ticket = ticket_hint


def _finalize_matched(worktree: Worktree, cwd: str, ticket_hint: Ticket | None) -> Worktree:
    """Apply the guards + optional ticket rebind shared by every DB-matched path."""
    _reject_main_clone(worktree)
    _warn_cwd_mismatch(worktree, cwd)
    if ticket_hint is not None:
        _rebind_ticket_if_synthetic(worktree, ticket_hint)
    return worktree


def resolve_worktree(path: str = "", ticket_hint: Ticket | None = None, *, read_only: bool = False) -> Worktree:
    """Resolve a worktree from *path* or the user's CWD.

    Raises ``WorktreeNotFoundError`` if no worktree can be found or if
    the resolved path is a main repo clone (not a worktree).

    Logs a warning when the resolved worktree path doesn't contain the
    user's CWD, which may indicate the wrong worktree was matched.

    *ticket_hint* (the ``worktree provision --ticket`` flag) pins the ticket
    a newly-auto-registered worktree attaches to, and rebinds an already-
    resolved worktree that is stuck on a synthetic ``auto:`` ticket.

    *read_only* (a verb that removes what it resolves) writes nothing: no
    auto-registration and no re-pointing of a reused row, so the row it answers
    still records its own checkout, which the caller can compare with the path
    it was asked about. A checkout no row matches is not found.
    """
    cwd = str(Path(path).resolve()) if path else _get_user_cwd()
    if (in_run := worktree_of_this_run(cwd)) is not None:
        return in_run

    ticket_hint = None if read_only else ticket_hint
    lookup = WorktreePathLookup()
    exact = lookup.match(cwd, ancestors=False)
    if exact is not None:
        return _finalize_matched(exact, cwd, ticket_hint)

    # 1. Walk up from CWD to the .t3-cache/ sibling holding the env cache
    #    (out-of-repo, never copied into a repo tree).
    envfile = _find_env_cache(cwd)
    if envfile is not None:
        env = _parse_env_file(envfile)
        ticket_dir = env.get("TICKET_DIR", "")
        if ticket_dir:
            wt = lookup.match(ticket_dir)
            if wt is not None:
                return _finalize_matched(wt, cwd, ticket_hint)
            # A stale env cache can name a TICKET_DIR whose worktree row is gone
            # (removed / never registered); fall through to the CWD-direct and
            # git-auto-register paths rather than treating the cache as truth.

    # 2. Match CWD directly against stored worktree paths
    wt = lookup.match(cwd)
    if wt is not None:
        return _finalize_matched(wt, cwd, ticket_hint)

    # 3. Detect git worktree from filesystem and auto-register (it writes, so a read-only resolve stops here)
    if read_only:
        raise WorktreeNotFoundError(unresolvable_worktree_message(cwd, explicit_path=bool(path)))
    wt = _auto_register_from_git(cwd, ticket_hint=ticket_hint)
    if wt is not None:
        return wt

    raise WorktreeNotFoundError(unresolvable_worktree_message(cwd, explicit_path=bool(path)))
