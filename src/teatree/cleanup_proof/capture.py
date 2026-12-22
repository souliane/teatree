"""The salvage capture holds what the proof judges: commits on no live ref and every file nothing regenerates."""

import tempfile
from pathlib import Path

from teatree.cleanup_proof import live_remote, working_files
from teatree.core.cleanup.unshipped_work import UnshippedWork
from teatree.utils import git
from teatree.utils.git_run import git_env_without_overrides
from teatree.utils.run import CommandFailedError, run_checked


def probe_what_the_proof_judges(checkout: Path) -> UnshippedWork:
    base = working_files.base_revision(checkout)
    if not base:
        return UnshippedWork(unreadable=f"{checkout}: no resolvable HEAD to diff against")
    try:
        ignored = list(working_files.unproven_ignored(checkout).unproven)
        commits = _commits_on_no_live_ref(checkout, base)
        return UnshippedWork(
            dirty_paths=sorted({*working_files.changed_paths(checkout, base), *ignored}),
            uncommitted_patch=_patch_or_tracked_only(checkout, base, ignored),
            unpushed_commits=commits,
            commits_patch=_commits_patch(checkout, commits),
        )
    except (CommandFailedError, OSError) as exc:
        return UnshippedWork(unreadable=f"{checkout}: could not read unshipped work ({exc})")


def _commits_on_no_live_ref(checkout: Path, base: str) -> list[str]:
    live = live_remote.read_live_remote(str(checkout), max_age=live_remote.REUSABLE_FOR_SECONDS)
    if live.failure:
        return git.commits_absent_from_all_remotes(
            str(checkout), base
        )  # no remote answered: the local refs are all there is
    return live_remote.commits_on_no_live_ref(str(checkout), base, live)


def _patch_or_tracked_only(checkout: Path, base: str, ignored: list[str]) -> str:
    try:
        return _working_tree_patch(checkout, base, ignored)
    except CommandFailedError:  # the throwaway-index route was refused: the tracked delta beats an unreadable checkout
        staged = git.run_strict_verbatim(
            repo=str(checkout), args=["diff", "--cached", base, "--binary", "--src-prefix=a/", "--dst-prefix=b/"]
        )
        working = git.run_strict_verbatim(
            repo=str(checkout), args=["diff", base, "--binary", "--src-prefix=a/", "--dst-prefix=b/"]
        )
        return staged + working


def _working_tree_patch(checkout: Path, base: str, ignored: list[str]) -> str:
    """Tracked, staged, untracked and unregenerable ignored changes, via a throwaway index the checkout never sees."""
    repo = ["git", "-C", str(checkout)]
    with tempfile.TemporaryDirectory(prefix="t3-diff-index-") as scratch:
        scratch_index = Path(scratch) / "index"
        env = git_env_without_overrides() | {
            "GIT_INDEX_FILE": str(scratch_index),
            "GIT_LITERAL_PATHSPECS": "1",
        }
        live_tree = git.run_strict(repo=str(checkout), args=["write-tree"])
        staged = git.run_strict_verbatim(
            repo=str(checkout), args=["diff", base, live_tree, "--binary", "--src-prefix=a/", "--dst-prefix=b/"]
        )
        run_checked([*repo, "read-tree", base], env=env)
        run_checked([*repo, "add", "-A"], env=env)
        if ignored:
            run_checked(
                [*repo, "add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
                env=env,
                stdin_text="".join(f"{path}\0" for path in ignored),
            )
        working_tree = run_checked([*repo, "write-tree"], env=env).stdout.strip()
        working = run_checked(
            [*repo, "diff", live_tree, working_tree, "--binary", "--src-prefix=a/", "--dst-prefix=b/"], env=env
        ).stdout
        return staged + working


def _commits_patch(checkout: Path, commits: list[str]) -> str:
    shas = [line.split(maxsplit=1)[0] for line in commits]
    if not shas:
        return ""
    return git.run_strict_verbatim(
        repo=str(checkout),
        args=["log", "-p", "--binary", "--no-walk", "--reverse", *shas, "--src-prefix=a/", "--dst-prefix=b/"],
    )
