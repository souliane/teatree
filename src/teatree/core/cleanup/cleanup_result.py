"""The value objects of a single worktree teardown: its resolved target and its result.

Split out of :mod:`teatree.core.cleanup.cleanup` to keep that module under the
module-health LOC cap. :class:`CleanupResult` is the structured outcome of
:func:`teatree.core.cleanup.cleanup.cleanup_worktree` — a human-readable
``label`` plus the machine-readable ``errors`` channel every teardown-step
failure appends to — re-exported from ``cleanup`` for its callers.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class _EffectiveTarget:
    """The worktree's ACTUAL teardown target, resolved from git — not the DB row.

    ``Worktree.branch`` (the DB-recorded slug) can drift from the branch actually
    checked out in the on-disk worktree: provisioning records the ticket slug
    while a later checkout/rename inside the worktree leaves the slug ref pointing
    elsewhere (or gone). Trusting the slug makes the data-loss probe interrogate
    the wrong branch (missing the real unpushed work, or erroring with "unknown
    revision") and makes ``branch -D`` no-op on a non-existent slug, leaving the
    REAL branch dangling after its worktree is removed.

    This resolves the truth at the teardown seam:

    - ``ref`` is the revision to probe for unpushed work: the literal ``HEAD``
        in the worktree dir when present (robust to drift AND detached HEAD), or
        the DB slug in the main clone when the dir is gone.
    - ``probe_repo`` is where to run the probe: the worktree dir when present
        (``HEAD`` is meaningful there), else the main clone.
    - ``branch_to_delete`` is the named branch to ``branch -D``: the real
        checked-out branch when present and named, the DB slug as fallback, or
        ``None`` when detached (no branch to delete).
    - ``label`` is the branch/ref shown in refusal messages and forge probes.
    """

    ref: str
    probe_repo: str
    branch_to_delete: str | None
    label: str


@dataclass(slots=True)
class CleanupResult:
    """Outcome of a single :func:`cleanup_worktree` teardown.

    ``label`` is the human-readable summary (still printed by the
    interactive ``clean-all`` / ``clean-merged`` callers and surfaced as
    the runner ``detail``). ``errors`` is the structured, machine-readable
    channel: every teardown step that failed appends a descriptive string
    here instead of crashing mid-teardown or being swallowed by a
    ``suppress(Exception)``.

    Sync backends push ``errors`` into ``SyncResult.errors`` and runners fold it into
    their failure detail, so a teardown failure actually reaches the operator/exit path.
    """

    label: str
    errors: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """True when every teardown step succeeded."""
        return not self.errors

    def __str__(self) -> str:
        if self.errors:
            return f"{self.label} [with errors: {'; '.join(self.errors)}]"
        return self.label
