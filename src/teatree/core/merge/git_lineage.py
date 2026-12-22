"""The git facts behind a head carry-over, decided once for every forge (§17.4).

A forge or a local clone supplies each head's commit list and diff; everything decided from them lives here:
whether the commits added since the old head are all merges, whether each equals Git's automatic merge of its
parents, and the patch id of the PR's diff. ``git patch-id --verbatim`` keeps indentation and trailing spaces in
the identity, and the patch id covers context lines too, so main editing text next to a PR hunk refuses the carry.

Every uncertainty is explicit. A read that failed raises :class:`LineageUnreadableError` (retried, never read as a
verdict); a binary diff or a history the forge truncates raises :class:`LineageRefusedError` naming the reason,
because a patch id over partial data would carry a verdict onto code nobody graded.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.core.merge.head_carry_over import PatchLineage
from teatree.utils.git_run import read_only_diff, run_with_status
from teatree.utils.run import SUBPROCESS_UNREACHABLE, run_allowed_to_fail

DIFF_UNAVAILABLE = "diff_unavailable"
MERGE_TREE_UNAVAILABLE = "merge_tree_unavailable"
_MERGE_PARENT_COUNT = 2
_BINARY_DIFF = re.compile(r"^(?:Binary files .* differ|GIT binary patch)$", re.MULTILINE)

type Commits = Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class HeadCommits:
    """One head of a PR with its commits since the base, each with its parents."""

    sha: str
    commits: Commits


class LineageUnreadableError(Exception):
    """A read failed or the head moved again: no verdict, retry."""


class LineageRefusedError(Exception):
    """The answer was not complete enough to decide: refuse, naming why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def read_lineage(
    *, old: HeadCommits, new: HeadCommits, diff_of: Callable[[str], str], repo: Path | None
) -> PatchLineage:
    """The lineage of one PR from its *old* head to its *new* one."""
    added = {sha: parents for sha, parents in new.commits.items() if sha not in old.commits}
    descends = old.sha in new.commits
    added_all_merges = all(len(parents) == _MERGE_PARENT_COUNT for parents in added.values())
    if not descends or not added_all_merges:
        return PatchLineage("", "", descends=descends, added_all_merges=added_all_merges)
    return PatchLineage(
        old_patch_id=patch_id(diff_of(old.sha)),
        new_patch_id=patch_id(diff_of(new.sha)),
        descends=descends,
        added_all_merges=added_all_merges,
        refusal=merge_replay_refusal(repo, new.sha, added),
    )


def local_lineage(repo: Path, base: str, old_head: str, new_head: str) -> PatchLineage:
    """The lineage between two heads of *repo*, each measured against its *base* ref."""
    return read_lineage(
        old=HeadCommits(old_head, local_commits(repo, base, old_head)),
        new=HeadCommits(new_head, local_commits(repo, base, new_head)),
        diff_of=lambda head: local_diff(repo, base, head),
        repo=repo,
    )


def unchanged_since_ancestor(repo: Path, ancestor: str, head: str, files: list[str]) -> bool:
    """Whether *head* descends from *ancestor* with none of *files* changed in between; unreadable is ``False``."""
    return (
        run_with_status(repo=str(repo), args=["merge-base", "--is-ancestor", ancestor, head], timeout=20).returncode
        == 0
        and run_with_status(
            repo=str(repo), args=["diff", "--quiet", ancestor, head, "--", *files], timeout=20
        ).returncode
        == 0
    )


def patch_id(diff: str) -> str:
    if _BINARY_DIFF.search(diff):
        raise LineageRefusedError(DIFF_UNAVAILABLE)
    result = run_allowed_to_fail(["git", "patch-id", "--verbatim"], expected_codes=None, stdin_text=diff)
    if result.returncode != 0:
        msg = f"git patch-id exited {result.returncode}: {result.stderr.strip()[:200]}"
        raise LineageUnreadableError(msg)
    return result.stdout.split(maxsplit=1)[0] if result.stdout.strip() else ""


def merge_replay_refusal(repo: Path | None, new_head: str, added: Commits) -> str:
    """Why an added merge is not Git's own merge of its parents, or ``""`` when every one is."""
    if repo is None:
        return MERGE_TREE_UNAVAILABLE
    try:
        if not _has_commit(repo, new_head):
            return MERGE_TREE_UNAVAILABLE
        for sha, parents in added.items():
            merged = run_with_status(repo=str(repo), args=["merge-tree", "--write-tree", *parents], timeout=20)
            actual = run_with_status(repo=str(repo), args=["show", "-s", "--format=%T", sha], timeout=20)
            if (
                merged.returncode != 0
                or actual.returncode != 0
                or merged.stdout.partition("\n")[0] != actual.stdout.strip()
            ):
                return "merge_tree_differs"
    except SUBPROCESS_UNREACHABLE:
        return MERGE_TREE_UNAVAILABLE
    return ""


def fetch_base_and_heads(repo: Path, target: str, heads: tuple[str, ...]) -> str:
    """Fetch *target* and each head into *repo*, and name the ref the heads are measured against.

    A shallow clone cannot say what lies below its boundary, so it is unreadable rather than a verdict.
    """
    ref = f"refs/remotes/origin/{target}"
    try:
        if (
            run_with_status(repo=str(repo), args=["rev-parse", "--is-shallow-repository"], timeout=20).stdout.strip()
            == "true"
        ):
            msg = f"{repo} is a shallow clone"
            raise LineageUnreadableError(msg)
        if (
            run_with_status(
                repo=str(repo), args=["fetch", "--no-tags", "origin", f"+refs/heads/{target}:{ref}"], timeout=60
            ).returncode
            != 0
        ):
            msg = f"{target} could not be fetched into {repo}"
            raise LineageUnreadableError(msg)
        for head in heads:
            if not _has_commit(repo, head):
                msg = f"{head[:8]} could not be fetched into {repo}"
                raise LineageUnreadableError(msg)
    except SUBPROCESS_UNREACHABLE as exc:
        msg = f"git could not run in {repo}: {exc}"
        raise LineageUnreadableError(msg) from exc
    return ref


def local_commits(repo: Path, base: str, head: str) -> Commits:
    """The commits of *head* that *base* lacks, each with its parents."""
    listed = run_with_status(repo=str(repo), args=["rev-list", "--parents", f"{base}..{head}"], timeout=20)
    if listed.returncode != 0:
        msg = f"git rev-list {base}..{head[:8]} exited {listed.returncode}: {listed.stderr.strip()[:200]}"
        raise LineageUnreadableError(msg)
    return {sha: tuple(parents) for sha, *parents in (line.split() for line in listed.stdout.splitlines())}


def local_diff(repo: Path, base: str, head: str) -> str:
    diff = run_with_status(
        repo=str(repo),
        args=read_only_diff(f"{base}...{head}"),
        timeout=20,
    )
    if diff.returncode != 0:
        msg = f"git diff {base}...{head[:8]} exited {diff.returncode}: {diff.stderr.strip()[:200]}"
        raise LineageUnreadableError(msg)
    return diff.stdout


def _has_commit(repo: Path, sha: str) -> bool:
    if run_with_status(repo=str(repo), args=["cat-file", "-e", f"{sha}^{{commit}}"], timeout=5).returncode == 0:
        return True
    return run_with_status(repo=str(repo), args=["fetch", "--no-tags", "origin", sha], timeout=30).returncode == 0
