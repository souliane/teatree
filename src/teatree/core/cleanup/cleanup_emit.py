"""Structured EMIT records for items the CLI did NOT auto-delete.

The architecture seam: the CLI auto-deletes ONLY provably-redundant items; every
other item (unique content, a secret, uncertain, live, colleague-owned) it
EMITS as a machine-readable record for the separate judgment SKILL to route
(superseded / relevant / salvage-to-fresh-PR). The CLI never makes the subjective
keep-forever call — "not-proven-redundant → emit", the terminal state is the
skill, not silent retention.

JSON SCHEMA (one object per emitted item; the skill consumes a JSON array of
these). ``schema_version`` is bumped on any breaking field change.

```jsonc
{
    "schema_version": 5,
    "path": "/abs/path/to/worktree-or-clone",       // on-disk location, "" for a bare branch/stash
    "branch": "feat-x",                             // the branch (or "stash@{N}" for a stash)
    "kind": "worktree",                             // "worktree" | "orphan-worktree" | "branch" | "stash"
    "unique_commit_shas": ["<sha>", ...],           // commits whose CONTENT is not provably on target
    "uncommitted_paths": ["src/gate.py", ...],      // work-bearing files on NO ref: staged/modified/untracked
    "merged_with_post_merge_work": true,            // forge-merged BUT current tip has unique content
    "content_verified": true,                       // a content probe actually RAN and its answer stands
    "verdict_source": "cherry-zero-unique",         // the deciding layer, or why nothing decided
    "credential_scan": "contains",                  // "clean" | "contains" | "unknown" (a credential shape)
    "liveness": "",                                 // "" when not live, else the keep-reason phrase
    "last_commit_date": "2026-06-27T10:00:00+00:00",// ISO-8601 of the tip commit, "" if unknown
    "owner": "octocat"                              // resolved tip author identity, "" if unknown
}
```

The skill reads ``unique_commit_shas`` + ``merged_with_post_merge_work`` to decide
salvage-to-fresh-PR, ``credential_scan`` to know whether a credential must be removed
before salvage, and ``liveness`` to defer a live item.

``kind: "orphan-worktree"`` (schema 4) marks a checkout with no ``Worktree`` row — a
dispatched agent's bare ``git worktree add``. Its DISPOSAL differs from a ledger row's
(``git worktree remove`` / ``clean-all``, never a row teardown), and neither ``path`` nor
``branch`` reveals that, so a consumer switching on ``"worktree"`` would silently mis-route
it. Only work-bearing ones are emitted (:mod:`teatree.core.worktree.orphan_emit`); a clean
one stays absent so the signal keeps its meaning.

``uncommitted_paths`` (schema 3) is the second half of "what would be lost". A checkout
whose entire delta is staged-but-uncommitted has an empty ``unique_commit_shas``, so any
work-bearing path on no ref is named here, and :meth:`CleanupEmitRecord.to_dict` refuses
to serialise such a record as verified.

``content_verified`` gates all of that (schema 2). An empty ``unique_commit_shas`` can
mean "the probe proved the tip holds nothing unique" or "no probe could run". It is
``false`` for every verdict nothing proved, and ``verdict_source`` names which layer
decided (``cherry-zero-unique`` / ``synthetic-squash`` / ``branch-merged`` /
``content-landed`` / ``forge-merged-tip`` / ``not-redundant``) or why none could
(``inconclusive`` / ``clone-unresolvable``). An unverified record routes to KEEP, never
DELETE.
"""

from dataclasses import dataclass, field
from typing import TypedDict

from teatree.hooks.publish_surface import contains_secret

EMIT_SCHEMA_VERSION = 5

#: The ``verdict_source`` a record naming uncommitted work always carries: no commit
#: probe can speak for a delta that was never committed.
UNCOMMITTED_WORK_SOURCE = "uncommitted-work"


class EmitRecordDict(TypedDict):
    """The JSON shape of one emitted record (see the module docstring for field semantics)."""

    schema_version: int
    path: str
    branch: str
    kind: str
    unique_commit_shas: list[str]
    uncommitted_paths: list[str]
    merged_with_post_merge_work: bool
    content_verified: bool
    verdict_source: str
    credential_scan: str
    liveness: str
    last_commit_date: str
    owner: str


def credential_scan(texts: list[str]) -> str:
    """``"unknown"`` with nothing to scan, ``"contains"`` when a text carries a credential shape, else ``"clean"``."""
    scannable = [text for text in texts if text.strip()]
    if not scannable:
        return "unknown"
    return "contains" if any(contains_secret(text) for text in scannable) else "clean"


@dataclass(frozen=True, slots=True)
class CleanupEmitRecord:
    """One machine-readable record for an item the CLI did NOT auto-delete.

    See the module docstring for the JSON schema. :meth:`to_dict` is the single
    serialization point (the skill consumes a JSON array of these).
    """

    path: str
    branch: str
    kind: str
    unique_commit_shas: list[str] = field(default_factory=list)
    uncommitted_paths: list[str] = field(default_factory=list)
    merged_with_post_merge_work: bool = False
    # Fail closed: a record nobody proved must never read as a verified-redundant one.
    content_verified: bool = False
    verdict_source: str = "inconclusive"
    credential_scan: str = "unknown"
    liveness: str = ""
    last_commit_date: str = ""
    owner: str = ""

    def to_dict(self) -> EmitRecordDict:
        """JSON-serializable record including the schema version.

        The one place the record reaches a machine, so it is where the record is
        made to agree with itself: a record naming ``uncommitted_paths`` describes
        work that exists on no ref, which no commit probe can have proven
        redundant. It serialises as UNVERIFIED with
        :data:`UNCOMMITTED_WORK_SOURCE`, and an unverified record routes to KEEP.
        """
        holds_uncommitted_work = bool(self.uncommitted_paths)
        return {
            "schema_version": EMIT_SCHEMA_VERSION,
            "path": self.path,
            "branch": self.branch,
            "kind": self.kind,
            "unique_commit_shas": list(self.unique_commit_shas),
            "uncommitted_paths": list(self.uncommitted_paths),
            "merged_with_post_merge_work": self.merged_with_post_merge_work,
            "content_verified": self.content_verified and not holds_uncommitted_work,
            "verdict_source": UNCOMMITTED_WORK_SOURCE if holds_uncommitted_work else self.verdict_source,
            "credential_scan": self.credential_scan,
            "liveness": self.liveness,
            "last_commit_date": self.last_commit_date,
            "owner": self.owner,
        }
