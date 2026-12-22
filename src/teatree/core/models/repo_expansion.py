from typing import NotRequired, TypedDict


class RepoExpansion(TypedDict):
    repos: list[str]
    reason: str
    by: NotRequired[str]
    at: NotRequired[str]


class PartialMergeRemainder(TypedDict):
    merged_pr: str
    unmet: list[str]


class TicketRepoExtra(TypedDict, total=False):
    mr_source: dict[str, str]
    branches: dict[str, str]
    repo_expansions: list[RepoExpansion]
    partial_merge_hold: PartialMergeRemainder
