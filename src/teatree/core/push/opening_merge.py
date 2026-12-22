"""The merge of its target a push makes first when only a new commit lets it open the branch's merge request."""

from dataclasses import dataclass, replace
from typing import Self

from teatree.core.forge_pr_probe import probe_open_pr
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.utils.git_containment import gated_write
from teatree.utils.git_run import run as git_run
from teatree.utils.run import CommandFailedError, CompletedProcess


@dataclass(frozen=True, slots=True)
class OpeningMerge:
    """The merge commit made in the checkout of *repo*, kept there only once it is pushed."""

    repo: str
    branch: BranchRef
    before: str = ""
    merged: str = ""
    refused: PushVerdict | None = None

    @classmethod
    def made(cls, repo: str, branch: BranchRef, merge_from: str) -> Self:
        """Merge *merge_from* into *branch*, which then names the merge; nothing to merge leaves both as they are."""
        if not merge_from:
            return cls(repo, branch)
        before = local_tip(repo=repo, ref=branch.tip_source)
        if branch.commit and branch.commit != before:
            return cls(repo, branch)
        try:
            merging = gated_write.merge(repo, ["--no-edit", merge_from])
        except CommandFailedError as exc:
            merging = CompletedProcess([], 1, "", str(exc))
        if merging.returncode:
            gated_write.abort_merge(repo)
            why = merging.stderr.strip() or merging.stdout.strip() or "no reason given"
            refusal = f"refuse: merging {merge_from} into {branch.name} to open its merge request was refused: {why}"
            return cls(repo, branch, refused=PushVerdict(PushFailure.GATE_REFUSED, refusal))
        merged = local_tip(repo=repo, ref=branch.tip_source)
        return cls(repo, branch.pinned(merged) if branch.commit else branch, before, merged)

    def held_after_checks(self, judged: BranchRef) -> tuple[str, BranchRef, Self]:
        """Why the push may no longer open the request once its checks ran, what it then sends, and what is left here.

        A request opened meanwhile, or a forge that does not say, takes the merge back out.
        """
        probe = probe_open_pr(self.repo, judged.name)
        if probe.is_found:
            held = f"{HELD_MERGE_REQUEST}nothing: {probe.url} opened while the push was checked"
        elif probe.is_unknown:
            held = f"{HELD_MERGE_REQUEST}the forge to say whether {judged.name} has an open merge request"
        else:
            return "", judged, self
        if not self.merged:
            return held, judged, self
        self.take_back()
        return held, judged.pinned(self.before), replace(self, merged="")

    def take_back(self) -> None:
        """Leave the checkout at the commit it had before: only a pushed merge stays."""
        if self.merged:
            git_run(repo=self.repo, args=["reset", "--keep", self.before])
