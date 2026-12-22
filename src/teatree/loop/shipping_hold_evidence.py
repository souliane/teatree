"""Disk and forge evidence for settling a held no-diff review."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from teatree.backends.loader import get_code_host_for_url
from teatree.config.branch_namespace import branch_prefix
from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend
from teatree.core.intake.ticket_repos import Claim, TicketRepos, checkout_claim
from teatree.core.models.shippable_work import worktree_holds_shippable_work
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.core.models.worktree import Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree.ticket_checkouts import checkouts_of, names_issue_number
from teatree.utils.forge import forge_from_remote
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_run import run_with_status
from teatree.utils.run import CommandFailedError, TimeoutExpired
from teatree.utils.url_slug import slug_from_issue_or_pr_url

GIT_READ_TIMEOUT = 5.0


@dataclass(frozen=True)
class Evidence:
    found: str = ""
    unverified: str = ""


def _issue_project(ticket: Ticket) -> tuple[str, str, str]:
    url = ticket.issue_url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    slug = slug_from_issue_or_pr_url(parsed.path) if parsed.scheme in {"http", "https"} else ""
    number = ticket.issue_number
    return slug, number, host


def has_issue_project(ticket: Ticket) -> bool:
    slug, number, _ = _issue_project(ticket)
    return bool(slug and number)


def _checkout_evidence(path: Path, *, named: bool, ticket: Ticket) -> Evidence:
    _, number, host = _issue_project(ticket)
    recorded = str((ticket.extra or {}).get("branch") or "")
    read_branch = run_with_status(repo=str(path), args=["rev-parse", "--abbrev-ref", "HEAD"], timeout=GIT_READ_TIMEOUT)
    if read_branch.returncode != 0:
        return (
            Evidence(unverified=f"git ({path.name}: {read_branch.stderr.strip()[:120]})")
            if named or recorded
            else Evidence()
        )
    branch = read_branch.stdout.strip()
    if not (named or (recorded and branch == recorded) or names_issue_number(number, branch)):
        return Evidence()
    read_remote = run_with_status(repo=str(path), args=["remote", "get-url", "origin"], timeout=GIT_READ_TIMEOUT)
    if read_remote.returncode != 0:
        return Evidence(unverified=f"git ({path.name}: no readable origin remote)")
    remote = read_remote.stdout.strip()
    if host_from_remote(remote) != host:
        return Evidence(unverified=f"git ({path.name}: origin host differs from issue host)")
    project = slug_from_remote(remote)
    claim = checkout_claim(ticket, repo=project, branch=branch)
    if claim is Claim.RIVAL:
        return Evidence()
    probe = Worktree(repo_path=project, branch=branch, extra={"worktree_path": str(path)})
    return _work_evidence(path, probe, contested_number=number if claim is Claim.CONTESTED else "")


def _work_evidence(path: Path, probe: Worktree, *, contested_number: str) -> Evidence:
    try:
        shippable = worktree_holds_shippable_work(probe)
    except (WorktreeProbeUnverifiableError, OSError, ValueError, RuntimeError) as exc:
        return Evidence(unverified=f"git ({type(exc).__name__}: {exc})")
    if not shippable:
        return Evidence()
    if contested_number:
        return Evidence(unverified=f"checkout {path} holds work and another ticket carries number {contested_number}")
    return Evidence(found=f"checkout {path}")


def disk_evidence(ticket: Ticket) -> Evidence:
    slug, number, _ = _issue_project(ticket)
    if not slug or not number:
        return Evidence(unverified="issue URL (no readable project or issue number)")
    try:
        paths = checkouts_of(ticket, number)
    except OSError as exc:
        return Evidence(unverified=f"workspaces root ({type(exc).__name__}: {exc})")
    for path, named in paths:
        try:
            evidence = _checkout_evidence(path, named=named, ticket=ticket)
        except (TimeoutExpired, OSError) as exc:
            return Evidence(unverified=f"git ({path.name}: {type(exc).__name__}: {exc})")
        if evidence.found or evidence.unverified:
            return evidence
    return Evidence()


def checkout_named_for(ticket: Ticket) -> Evidence:
    """A ticket with no issue is found only by its pk, never proved absent by it: any checkout named for it keeps it."""
    number = str(ticket.pk)
    try:
        named = [path for path, is_named in checkouts_of(ticket, number) if is_named]
    except OSError as exc:
        return Evidence(unverified=f"workspaces root ({type(exc).__name__}: {exc})")
    return Evidence(unverified=f"a checkout named for it ({named[0]})") if named else Evidence()


def _projects(ticket: Ticket, rows: list[Worktree]) -> tuple[list[str], str]:
    """The forge projects of the ticket's repositories, a row's read from its checkout when its name declares none."""
    repos = TicketRepos.of(ticket)
    projects = list(repos.projects)
    for row in rows:
        if "/" in repos.identity.declared(row.repo_path):
            continue
        checkout = str((row.extra or {}).get("worktree_path") or "")
        if not checkout:
            return [], f"forge (no recorded checkout for {row.repo_path})"
        read_remote = run_with_status(repo=checkout, args=["remote", "get-url", "origin"], timeout=GIT_READ_TIMEOUT)
        if read_remote.returncode != 0:
            return [], f"forge (unreadable origin for {row.repo_path})"
        projects.append(slug_from_remote(read_remote.stdout.strip()))
    return list(dict.fromkeys(filter(None, projects))), ""


def ticket_unshipped_branches(host: CodeHostBackend, *, slug: str, number: str, named: Iterable[str]) -> list[str]:
    """The ticket's branches on *slug* holding a change no merged request carried: numbered ones and *named* ones."""
    prefixes = (f"{number}-", f"{branch_prefix()}{number}-") if number else ()
    branches = [name for prefix in prefixes for name in host.list_unshipped_branches(repo=slug, prefix=prefix)]
    for candidate in dict.fromkeys(named):
        if candidate and not candidate.startswith(prefixes):
            branches.extend(n for n in host.list_unshipped_branches(repo=slug, prefix=candidate) if n == candidate)
    return branches


def forge_evidence(ticket: Ticket) -> Evidence:
    slug, number, issue_host = _issue_project(ticket)
    if not slug or not number or not forge_from_remote(ticket.issue_url):
        return Evidence(unverified="issue URL (no readable project or issue number)")
    try:
        overlay = get_overlay(ticket.overlay)
        recorded = str((ticket.extra or {}).get("branch") or "")
        rows = list(ticket.worktrees.all()) if ticket.pk else []
        projects, unreadable = _projects(ticket, rows)
        if unreadable or not projects:
            return Evidence(unverified=unreadable or "forge (no repository is recorded for the ticket)")
        named = (recorded, *(row.branch for row in rows))
        for project in projects:
            host = get_code_host_for_url(overlay, f"https://{issue_host}/{project}")
            if host is None:
                return Evidence(unverified="forge (no readable host)")
            if branches := ticket_unshipped_branches(host, slug=project, number=number, named=named):
                return Evidence(found=f"branch {branches[0]}")
    except (
        BackendResolutionError,
        CommandFailedError,
        httpx.HTTPError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        TimeoutExpired,
    ) as exc:
        return Evidence(unverified=f"forge ({type(exc).__name__}: {str(exc)[:160]})")
    return Evidence()
