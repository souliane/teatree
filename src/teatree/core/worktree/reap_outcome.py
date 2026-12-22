"""What one worktree's reap comes to, and the checks that settle it before any git probe runs."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from teatree.core.cleanup.cleanup_emit import CleanupEmitRecord
from teatree.core.cleanup.reap_pre_gates import ReapPreGate, ReapPreGateVerdict, reap_pre_gate
from teatree.core.models import Worktree
from teatree.core.worktree.clone_paths import resolve_clone_path
from teatree.core.worktree.worktree_emit import _build_emit_record
from teatree.core.worktree.worktree_location import resolve_worktree_path
from teatree.generation import CLONE_DIR_ENV


@dataclass(frozen=True, slots=True)
class ReapOutcome:
    """The disposition of one worktree under :func:`reap_done_worktree`.

    ``action`` is ``wiped`` / ``kept`` / ``would-wipe`` (dry-run) /
    ``excluded`` (colleague-owned) / ``active`` (live). ``label``
    is the human-readable result line. ``errors`` carries any non-fatal
    teardown-step failure surfaced by :func:`cleanup_worktree`. ``emit`` is the
    structured handoff record for the judgment skill, set on every item the CLI
    did NOT auto-delete (``None`` for wiped / would-wipe).
    """

    action: str
    label: str
    errors: list[str] = field(default_factory=list)
    emit: CleanupEmitRecord | None = None


def _pre_gate_outcome(worktree: Worktree, *, workspace: Path, verdict: ReapPreGateVerdict) -> ReapOutcome:
    """Render a shared :func:`reap_pre_gate` verdict in this pass's own vocabulary.

    An EXCLUDED or ACTIVE item carries an emit record, so it still reaches the judgment skill.
    """
    if verdict.gate is ReapPreGate.OWNERSHIP:
        return ReapOutcome(
            "excluded",
            f"EXCLUDED '{worktree.branch}': {verdict.reason}",
            emit=_build_emit_record(worktree, workspace=workspace, liveness=""),
        )
    return ReapOutcome(
        "active",
        f"ACTIVE '{worktree.branch}': {verdict.reason} — skipping (do not wipe a live item)",
        emit=_build_emit_record(worktree, workspace=workspace, liveness=verdict.reason),
    )


def early_outcome(worktree: Worktree, *, workspace: Path, fsm_terminal: bool) -> ReapOutcome | None:
    pre_gate = reap_pre_gate(worktree, workspace=workspace, fsm_terminal=fsm_terminal)
    if pre_gate is not None:
        return _pre_gate_outcome(worktree, workspace=workspace, verdict=pre_gate)
    if reason := _source_tree_reason(worktree, workspace=workspace):
        return ReapOutcome("kept", f"KEPT '{worktree.branch}': {reason}")
    return None


def _source_tree_reason(worktree: Worktree, *, workspace: Path) -> str:
    checkout = Path(resolve_worktree_path(workspace, worktree)).resolve()
    clone = resolve_clone_path(workspace, worktree)
    if clone is not None and checkout == clone.resolve():
        return "its checkout is its clone's main working tree, never a reapable worktree"
    image_source = os.environ.get(CLONE_DIR_ENV, "").strip()
    if image_source and checkout == Path(image_source).resolve():
        return "its checkout is the running image's source tree, never a reapable worktree"
    return ""
