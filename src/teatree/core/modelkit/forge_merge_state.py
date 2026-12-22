from dataclasses import dataclass
from enum import StrEnum


class MergeConflictState(StrEnum):
    CONFLICTED = "conflicted"
    CLEAN = "clean"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PrMergeState:
    state: str
    merge_commit_oid: str
    conflict: MergeConflictState = MergeConflictState.UNKNOWN
    merged_by: str = ""
    merged_at: str = ""
    squash_commit_oid: str = ""
    raw_merge_commit_oid: str = ""

    @property
    def is_merged(self) -> bool:
        return self.state.upper() == "MERGED"

    def has_merge_commit(self, sha: str) -> bool:
        landed = (self.merge_commit_oid, self.squash_commit_oid, self.raw_merge_commit_oid)
        wanted = sha.strip().casefold()
        return self.is_merged and bool(wanted) and wanted in {oid.strip().casefold() for oid in landed}

    def merger_at(self, sha: str) -> str:
        # merge_commit_oid is excluded: GitLab fills it from the MR head sha when it names no merge or squash sha
        wanted = sha.strip().casefold()
        made = {oid.strip().casefold() for oid in (self.raw_merge_commit_oid, self.squash_commit_oid)}
        return self.merged_by.strip() if self.is_merged and wanted and wanted in made else ""
