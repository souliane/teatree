"""Only a change to the cited file can support a blocking review finding on the branch.

The forge supplies repository paths. A reviewer may cite a path with line and column numbers or a checkout prefix.
When the forge cannot list the whole diff, or the reviewer has measured the merge result, the recorded finding stands.
"""

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Protocol


class FindingLike(Protocol):
    """The one field the gate reads off a finding; the caller hands over only the findings that hold."""

    @property
    def file(self) -> str: ...  # pragma: no cover — Protocol declaration


def _citation_paths(cited: str) -> Iterator[str]:
    """Try the literal name before interpreting a final line, range or column as a location."""
    yield cited
    path = cited.strip().lstrip("/").removeprefix("./")
    yield path
    for _ in range(2):
        prefix, _, position = path.rpartition(":")
        if not prefix or not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", position):
            return
        yield prefix
        path = prefix


@dataclass(frozen=True, slots=True)
class ChangedFileSet:
    """The PR's changed-file set, three-valued: known-and-non-empty, or unavailable.

    ``available`` is the whole point: a caller that could not read the diff
    hands back :meth:`unavailable`, and every predicate below then declines to
    judge rather than treating an unread diff as an empty one.
    """

    paths: tuple[str, ...] = ()
    available: bool = False

    @classmethod
    def known(cls, paths: Iterable[str]) -> "ChangedFileSet":
        """The set the forge reported — UNAVAILABLE when empty or sentinel-marked.

        A NUL byte is what makes ``backend_protocols.CHANGED_PATHS_UNAVAILABLE``
        un-collidable with a real forge path, and POSIX forbids one in a filename,
        so a NUL-bearing entry is read here as "this list is not a diff" without
        this pure leaf needing to know the sentinel's spelling.
        """
        listed = tuple(path.removeprefix("./") for path in paths)
        if not listed or any(not path or "\x00" in path for path in listed):
            return cls.unavailable()
        return cls(paths=listed, available=True)

    @classmethod
    def unavailable(cls) -> "ChangedFileSet":
        """The diff could not be read to completion — the gate declines to judge."""
        return cls()

    def covers(self, cited: str) -> bool:
        """True iff *cited* names one of the changed paths, matched component-aligned.

        A citation and a forge path can differ by a leading segment (a monorepo
        prefix, a repo-relative form), so a suffix match is accepted — but only
        on a ``/`` boundary, so ``src/other_paths.py`` never matches
        ``src/paths.py``.
        """
        return any(_same_or_suffix(needle, path) for needle in _citation_paths(cited) if needle for path in self.paths)


def forge_listed(paths: list[str]) -> list[str]:
    """*paths* as the forge listed them, raising ``ValueError`` when :meth:`ChangedFileSet.known` finds no diff."""
    if not ChangedFileSet.known(paths).available:
        msg = "the forge listed no changed file, so the diff is unread"
        raise ValueError(msg)
    return paths


def _same_or_suffix(left: str, right: str) -> bool:
    """True iff one path equals the other or is a ``/``-aligned tail of it."""
    return left == right or left.endswith(f"/{right}") or right.endswith(f"/{left}")


def cites_a_file(findings: Iterable[FindingLike]) -> bool:
    """True iff some finding cites a file — the only case the gate can fire.

    The caller's cue for whether the changed-file set is worth a forge read at
    all: a clean verdict, or one whose holding findings are PR-level, can
    never trip the gate, so it never pays for the diff.
    """
    return any(finding.file.strip() for finding in findings)


def out_of_scope_findings(findings: Iterable[FindingLike], changed: ChangedFileSet) -> tuple[FindingLike, ...]:
    """The findings citing a file *changed* proves the PR does not touch.

    Empty when the changed set is unavailable (nothing is proven) and for a
    PR-level finding that cites no file at all.
    """
    if not changed.available:
        return ()
    return tuple(finding for finding in findings if finding.file.strip() and not changed.covers(finding.file))


def out_of_scope_refusal(findings: Sequence[FindingLike], changed: ChangedFileSet, *, merge_result_retake: bool) -> str:
    """The refusal for a verdict blocking on code the PR does not touch, or ``""``.

    *merge_result_retake* is the reviewer's attestation that the finding was
    re-taken against the materialised merge result rather than the branch
    checkout alone — the one thing that makes an out-of-diff blocking claim
    admissible, so it clears the refusal.
    """
    if merge_result_retake:
        return ""
    offenders = out_of_scope_findings(findings, changed)
    if not offenders:
        return ""
    cited = ", ".join(sorted({finding.file.strip() for finding in offenders}))
    return (
        f"{len(offenders)} blocking finding(s) cite a file this PR does not change ({cited}) — the "
        f"PR's changed-file set has {len(changed.paths)} path(s), none of them these. A branch-only "
        f"probe reports what main did to that file since the branch was cut, so the finding cannot "
        f"be true of this PR until it has been re-taken against the MERGE RESULT: extract one with "
        f"`t3 review merge-tree` (a plain directory, never a git worktree) and re-measure there. "
        f"Re-record with the re-take attested (`--merge-result-retake`) if the finding survives, or "
        f"drop it below blocking severity."
    )
