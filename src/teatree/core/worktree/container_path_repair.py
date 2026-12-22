"""Repoint registered rows whose recorded checkout or clone is a directory holding other runs.

Such a row (an ``--adopt`` run from the home directory registered it) sends every run of its
ticket into that directory and makes the run's exit settle every process under it. The row
is kept — it is the only record of its branch — with the bogus paths dropped and ``repo_path``
/ ``clone_path`` pointed at the clone of the repo its ticket names. A row a live run holds is
reported and left alone. Planning is read-only; ``apply`` re-plans nothing and moves only
rows still unheld at write time.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from teatree.config.loader import clone_root
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.checkout_scope import (
    RegisteredPaths,
    checkout_scope_refusal,
    container_path_reason,
    registered_paths,
)
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.core.worktree.dev_repo import issue_url_slug


@dataclass(frozen=True, slots=True)
class ContainerPathRepair:
    worktree_pk: int
    ticket_id: int
    branch: str
    reason: str
    repo_path: str
    clone_path: str
    occupied_by: str

    def render(self, *, apply: bool, moved: bool) -> str:
        subject = f"worktree {self.worktree_pk} (ticket {self.ticket_id}, branch '{self.branch}')"
        if self.occupied_by:
            return f"KEPT {subject}: a run holds it ({self.occupied_by}); {self.reason}"
        if apply and not moved:
            return f"KEPT {subject}: a run took it before the write; {self.reason}"
        target = f"repo '{self.repo_path}' at {self.clone_path or 'no clone (checkout and clone paths cleared)'}"
        return f"{'REPOINTED' if moved else 'WOULD REPOINT'} {subject} to {target}: {self.reason}"


def plan_container_path_repairs() -> list[ContainerPathRepair]:
    """Every registered row whose checkout or clone path holds other runs, with the clone it should point at."""
    repairs = []
    registered = registered_paths()
    for row in Worktree.objects.select_related("ticket").order_by("pk"):
        if not (reason := _container_reason(row, registered)):
            continue
        repo_path, clone = _ticket_clone(row)
        repairs.append(
            ContainerPathRepair(
                worktree_pk=int(row.pk),
                ticket_id=row.ticket_id,
                branch=row.branch,
                reason=reason,
                repo_path=repo_path,
                clone_path=str(clone) if clone is not None else "",
                occupied_by=row.occupied_by,
            )
        )
    return repairs


def apply_container_path_repairs(repairs: list[ContainerPathRepair]) -> frozenset[int]:
    """Repoint each unheld planned row; answers the pks actually moved."""
    moved = set()
    for repair in repairs:
        if repair.occupied_by:
            continue
        row = Worktree.objects.filter(pk=repair.worktree_pk).first()
        if row is None:
            continue
        old_checkout = str((row.extra or {}).get("worktree_path") or "")
        if row.repoint_to_clone(repo_path=repair.repo_path, clone_path=repair.clone_path):
            moved.add(repair.worktree_pk)
            _forget_ticket_paths(row.ticket, old_checkout)
    return frozenset(moved)


def _forget_ticket_paths(ticket: Ticket, checkout: str) -> None:
    """Drop *checkout* from the ticket's adopt and provision maps, or the next provisioning re-registers it."""
    if not checkout:
        return
    spellings = {checkout, os.path.normpath(checkout), str(Path(checkout).resolve())}
    ticket.refresh_from_db(fields=["extra"])
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    changed = {}
    for key in ("adopt", "provision"):
        recorded = extra.get(key)
        if not isinstance(recorded, dict):
            continue
        kept = {repo: path for repo, path in recorded.items() if str(path) not in spellings}
        if kept != recorded:
            changed[key] = kept
    if changed:
        ticket.merge_extra(set_keys=changed)


def _container_reason(row: Worktree, registered: RegisteredPaths) -> str:
    extra = row.extra if isinstance(row.extra, dict) else {}
    checkout, clone = extra.get("worktree_path", ""), extra.get("clone_path", "")
    if checkout and (reason := checkout_scope_refusal(Path(checkout), ticket_id=row.ticket_id, registered=registered)):
        return f"checkout {reason}"
    if clone and (reason := container_path_reason(Path(clone))):
        return f"clone {reason}"
    return ""


def _named_after_its_container(row: Worktree, name: str) -> bool:
    """Whether the row's repository name is only the basename of the shared directory it was registered at.

    Only a recorded path that is itself such a directory counts: an ordinary clone path that ends in the
    repository's name says nothing against the name.
    """
    extra = row.extra if isinstance(row.extra, dict) else {}
    recorded = (extra.get("worktree_path", ""), extra.get("clone_path", ""))
    return any(path and Path(path).name == name and container_path_reason(Path(path)) for path in recorded)


def _ticket_clone(row: Worktree) -> tuple[str, Path | None]:
    """The repo to point the row at: its own, else one its ticket lists, else the issue tracker's, whose clone is free.

    The row's own repository comes first and the issue tracker's last: a ticket filed in a tracker-only project
    is worked in another repository, and pointing the row at the tracker would mismatch its branch and database.
    """
    ticket: Ticket = row.ticket
    taken = set(Worktree.objects.filter(ticket=ticket).exclude(pk=row.pk).values_list("repo_path", flat=True))
    own = Path(row.repo_path).name
    if own and not _named_after_its_container(row, own):
        # A row that names a real repository keeps it: with no clone of it, only the shared paths are cleared.
        clone = find_clone_path(clone_root(), own)
        usable = clone is not None and clone.name not in taken and not container_path_reason(clone)
        return (clone.name, clone) if usable else (row.repo_path, None)
    listed = [name for name in ticket.repos or [] if isinstance(name, str)]
    names = [*listed, issue_url_slug(ticket.issue_url)]
    for name in filter(None, names):
        clone = find_clone_path(clone_root(), name)
        if clone is not None and clone.name not in taken and not container_path_reason(clone):
            return clone.name, clone
    return row.repo_path, None
