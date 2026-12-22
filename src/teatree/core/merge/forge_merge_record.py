"""The one record of a merge the forge reports on a ticket: the request, the commit it landed at, who and when."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models.pull_request import PullRequest
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

EVIDENCE_KEY = "forge_merge_evidence"
#: The other merges a poll observed, beside the one the ticket is settled on.
ALSO_MERGED_KEY = "also_merged"
MERGED_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\Z")

type Evidence = dict[str, object]


@dataclass(frozen=True, slots=True)
class ForgeMerge:
    ref: PrRef
    merged_sha: str
    merged_by: str = ""
    merged_at: str = ""

    @classmethod
    def of(cls, ref: PrRef, state: PrMergeState) -> "ForgeMerge | None":
        """The merge *state* reports for *ref*; ``None`` unless it names one at a full commit sha."""
        sha = state.merge_commit_oid.strip()
        if not state.is_merged or not MERGED_SHA.fullmatch(sha):
            return None
        return cls(ref, sha, state.merger_at(sha), state.merged_at.strip())

    @staticmethod
    def recorded_ref(evidence: object) -> PrRef | None:
        """The request a stored record names, host included when it was recorded; ``None`` for no record."""
        if not isinstance(evidence, Mapping) or not isinstance(pr_id := evidence.get("pr_id"), int):
            return None
        return PrRef(slug=str(evidence.get("slug", "")), pr_id=pr_id, host_kind="", host=str(evidence.get("host", "")))

    @classmethod
    def recorded(cls, ticket: "Ticket") -> "ForgeMerge | None":
        """The merge *ticket* records at a full commit sha; ``None`` for no record or one naming no such commit."""
        evidence = (ticket.extra or {}).get(EVIDENCE_KEY)
        ref = cls.recorded_ref(evidence)
        if ref is None or not isinstance(evidence, Mapping):
            return None
        sha = str(evidence.get("merged_sha", ""))
        merged_by, merged_at = evidence.get("merged_by"), evidence.get("merged_at")
        if not MERGED_SHA.fullmatch(sha):
            return None
        return cls(
            ref,
            sha,
            merged_by if isinstance(merged_by, str) else "",
            merged_at if isinstance(merged_at, str) else "",
        )

    def evidence(self) -> Evidence:
        known = {"host": self.ref.host, "merged_by": self.merged_by, "merged_at": self.merged_at}
        recorded: Evidence = {"slug": self.ref.slug, "pr_id": self.ref.pr_id, "merged_sha": self.merged_sha}
        return recorded | {key: value for key, value in known.items() if value}

    def names(self, recorded: object) -> bool:
        """Whether *recorded* evidence is about this same request."""
        return (ref := self.recorded_ref(recorded)) is not None and ref.same_pr(self.ref)

    def record_rows(self, ticket: "Ticket", *, url: str = "") -> int:
        """The request's live rows marked merged; *url* opens its row on *ticket* when the ticket records none."""
        with transaction.atomic():
            if url and not PullRequest.objects.filter(ticket=ticket).of_request(self.ref).exists():
                PullRequest.objects.record_opened(ticket=ticket, url=url, overlay=ticket.overlay)
            return PullRequest.objects.record_forge_merge(slug=self.ref.slug, pr_id=self.ref.pr_id, host=self.ref.host)

    def record_on(
        self, ticket: "Ticket", *, also: Mapping[str, str] | None = None, stamp: Mapping[str, str] | None = None
    ) -> bool:
        """This merge alone on *ticket*'s record; see :meth:`record_all`."""
        return self.record_all(ticket, [self], also=also, stamp=stamp)

    @staticmethod
    def record_all(
        ticket: "Ticket",
        merges: Sequence["ForgeMerge"],
        *,
        also: Mapping[str, str] | None = None,
        stamp: Mapping[str, str] | None = None,
    ) -> bool:
        """The first of *merges* is the record the ticket settles on, the others kept with it; ``False`` if unchanged.

        It is kept beside an earlier record of the same request and replaces one of another; *also* and the other
        merges are compared, so a later record names only the others it saw, and *stamp* (who recorded it, when) is
        written only with a change.
        """
        first, *others = merges
        recorded = (type(ticket).objects.values_list("extra", flat=True).get(pk=ticket.pk) or {}).get(EVIDENCE_KEY)
        wanted = first.evidence() | dict(also or {})
        also_merged = [merge.evidence() for merge in others]
        same = recorded if isinstance(recorded, dict) and first.names(recorded) else None
        if (
            same is not None
            and all(same.get(key) == value for key, value in wanted.items())
            and same.get(ALSO_MERGED_KEY, []) == also_merged
        ):
            return False
        evidence = wanted | ({ALSO_MERGED_KEY: also_merged} if also_merged else {}) | dict(stamp or {})
        if same is None:
            ticket.merge_extra(set_keys={EVIDENCE_KEY: evidence})
        else:
            stale = [] if also_merged else [(EVIDENCE_KEY, ALSO_MERGED_KEY)]
            ticket.merge_extra(merge_into_dicts={EVIDENCE_KEY: evidence}, pop_keys=stale)
        return True


__all__ = ["ALSO_MERGED_KEY", "EVIDENCE_KEY", "MERGED_SHA", "ForgeMerge"]
