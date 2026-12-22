import logging
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from teatree.config.branch_namespace import worktree_slot
from teatree.config.checkout_roots import checkout_roots
from teatree.core import overlay_loader
from teatree.core.cleanup.cleanup_busy_guards import checkout_removal_lock
from teatree.core.models import Ticket, Worktree
from teatree.core.runners.base import RunnerResult
from teatree.core.worktree.checkout_disposal import disposal_refusal
from teatree.core.worktree.worktree_paths import paths_match

logger = logging.getLogger(__name__)


def unique_slots(ticket_dir: Path, repos: list[str], adopt: Mapping[str, str]) -> dict[str, Path]:
    slots = {repo: Path(adopt[repo]) if repo in adopt else worktree_slot(ticket_dir, repo) for repo in repos}
    return {name: path for name, path in slots.items() if list(slots.values()).count(path) == 1}


def recorded_row(rows: dict[str, Worktree], repo: str, slot: Path | None) -> Worktree | None:
    if repo in rows or slot is None:
        return rows.get(repo)
    return next(
        (
            row
            for key, row in rows.items()
            if Path(key).is_absolute() and row.worktree_path and paths_match(slot, row.worktree_path)
        ),
        None,
    )


def placement_refusal(ticket_dir: Path, rows: Iterable[Worktree]) -> RunnerResult | None:
    """Refuse cutting under a disallowed root; point at ``workspace relocate`` when a recorded row is outside them."""
    policy = checkout_roots()
    if not (reason := policy.refusal(ticket_dir, durable=True)):
        return None
    outside = any(row.worktree_path and not policy.allows(Path(row.worktree_path), durable=True) for row in rows)
    remedy = " Run `workspace relocate` for the recorded checkout before retrying." if outside else ""
    return RunnerResult(
        ok=False,
        detail=f"outside_allowed_roots: {reason}{remedy}",
        code="outside_allowed_roots",
    )


def provisioning_proof_refusal(clone: Path, checkout: Path, branch: str) -> str:
    try:
        offered = (overlay.cleanup_proof for overlay in overlay_loader.get_all_overlays().values())
        proof = next((hook for hook in offered if hook is not None), None)
    except ImproperlyConfigured:
        return "the overlay registry is unreadable, so the removal proof cannot be judged"
    return proof.provisioning_refusal(clone, checkout, branch) if proof is not None else ""


def clear_partial_checkout(clone: Path, checkout: Path, branch: str, *, ticket_id: int | None) -> str:
    if not checkout.is_dir():
        return ""
    with checkout_removal_lock(checkout):
        refusal = provisioning_proof_refusal(clone, checkout, branch) or disposal_refusal(
            checkout, clone=clone, requesting_ticket_id=ticket_id
        )
        if not refusal:
            logger.warning("Removing a partial non-worktree directory left at %s before provisioning", checkout)
            shutil.rmtree(checkout, ignore_errors=True)
    return refusal


@dataclass(frozen=True)
class ProvisioningSlot:
    row: Worktree
    provisional: bool

    @classmethod
    def take(cls, ticket: Ticket, repo: str, branch: str, path: Path, existing: Worktree | None) -> "ProvisioningSlot":
        if existing is not None:
            return cls(existing, provisional=False)
        row = Worktree.objects.create(
            ticket=ticket, repo_path=repo, branch=branch, overlay=ticket.overlay, extra={"slot": str(path)}
        )
        return cls(row, provisional=True)

    @transaction.atomic
    def discard(self) -> None:
        if self.provisional:
            # The removal guard may have materialized the slot before refusing its contents.
            placeholder = self.row.extra or {}
            current = (
                Worktree.objects.select_for_update()
                .filter(
                    pk=self.row.pk,
                    ticket_id=self.row.ticket_id,
                    repo_path=self.row.repo_path,
                    branch=self.row.branch,
                    occupied_by="",
                    extra__in=[placeholder, {**placeholder, "worktree_path": placeholder["slot"]}],
                )
                .first()
            )
            if current is not None:
                current.delete()
