"""The ``Worktree`` row a filesystem path belongs to; importable before Django is set up."""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from django.apps import apps
from django.db import transaction
from django.db.models import Q

from teatree.core.modelkit.advisory_lock import advisory_session_claim, try_advisory_transaction_lock
from teatree.core.worktree.checkout_gitdir import checkout_generation
from teatree.core.worktree.worktree_paths import _candidate_paths

if TYPE_CHECKING:
    from teatree.core.managers import WorktreeQuerySet
    from teatree.core.models import Ticket, Worktree


class WorktreePathConflictError(RuntimeError):
    """A competing registration would leave two rows claiming the same checkout."""


def registration_keys(path: Path) -> list[str]:
    return [f"checkout-registration:{spelling}" for spelling in _candidate_paths(str(path))]


@contextmanager
def relocation_destination(path: Path) -> Generator[None]:
    """Keep the destination free across the Git move without an open write transaction."""
    with ExitStack() as locks:
        claimed = all(locks.enter_context(advisory_session_claim(key)) for key in registration_keys(path))
        if not claimed or WorktreePathLookup().match(str(path), ancestors=False):
            msg = f"Another registration holds the destination {path} — nothing moved"
            raise WorktreePathConflictError(msg)
        yield


def _reserve_path(path: Path) -> bool:
    # A replay can lock several tickets in one transaction. Never wait here with a ticket locked.
    return all(try_advisory_transaction_lock(key) for key in registration_keys(path))


def can_materialize_checkout(path: Path, row_pk: int) -> bool:
    if not _reserve_path(path):
        return False
    owner = WorktreePathLookup().match(str(path), ancestors=False)
    return owner is None or owner.pk == row_pk


@contextmanager
def checkout_registration(
    ticket: "Ticket",
    path: Path,
    branch: str | None,
    *,
    conflict: type[RuntimeError] = WorktreePathConflictError,
    expected: tuple[object, ...] | None = None,
) -> Generator[None]:
    """Lock the ticket and every spelling of a path even when it has no row yet."""
    generation = checkout_generation(path, branch) if expected is None else expected
    with reserved_checkout(ticket, path, conflict=conflict):
        if not generation or generation != checkout_generation(path, branch):
            msg = f"Ticket {ticket.pk}: checkout changed before registration at {path}"
            raise conflict(msg)
        yield


@contextmanager
def reserved_checkout(
    ticket: "Ticket", path: Path, *, conflict: type[RuntimeError] = WorktreePathConflictError
) -> Generator[None]:
    with transaction.atomic():
        type(ticket).objects.select_for_update().only("pk").get(pk=ticket.pk)
        if not _reserve_path(path):
            msg = f"Another ticket is registering checkout {path}."
            raise conflict(msg)
        yield


def _worktrees() -> "WorktreeQuerySet[Worktree]":
    return apps.get_model("core", "Worktree").objects.all()


def registered_checkouts() -> "WorktreeQuerySet":
    return _worktrees().filter(Q(extra__has_key="worktree_path") | Q(repo_path__startswith="/")).order_by("pk")


def _physical_registration(stored: str) -> str:
    if Path(stored).is_absolute():
        try:
            return str(Path(stored).resolve())
        except (OSError, ValueError, RuntimeError):
            pass
    return ""


class WorktreePathLookup:
    """Share the physical registrations across all path checks in one resolver call."""

    @cached_property
    def _registrations(self) -> dict[str, int]:
        literal: dict[str, int] = {}
        physical: dict[str, int] = {}
        for row in registered_checkouts().only("pk", "repo_path", "extra").iterator():
            if row.claims_a_path:
                literal.setdefault(row.checkout_path, row.pk)
                if resolved := _physical_registration(row.checkout_path):
                    physical.setdefault(resolved, row.pk)
        return physical | literal

    def _registered(self, candidates: list[str]) -> "Worktree | None":
        for candidate in candidates:
            if (pk := self._registrations.get(candidate)) is not None:
                return _worktrees().filter(pk=pk).first()
        return None

    def match(self, path: str, *, ancestors: bool = True) -> "Worktree | None":
        candidates = _candidate_paths(path)
        for candidate in candidates:
            if exact := _worktrees().filter(extra__worktree_path=candidate).first():
                return exact
        exact = self._registered(candidates)
        if exact or not ancestors:
            return exact
        for parent in Path(path).resolve().parents:
            if (owner := self._registered(_candidate_paths(str(parent)))) and owner.worktree_path:
                return owner
            if parent == Path.home():
                break
        return None


def match_worktree_by_path(path: str) -> "Worktree | None":
    """Find the registration for this checkout or its nearest registered ancestor."""
    return WorktreePathLookup().match(path)
