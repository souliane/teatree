"""What a branch changes as a whole: every commit of its own and every path it touches since the target's live tip."""

from dataclasses import dataclass

from teatree.utils import git
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import read_only_diff, replace_free_runner

_FIELD = "\x1f"
_RECORD = "\x1e"


@dataclass(frozen=True, slots=True)
class BranchCommit:
    subject: str
    body: str = ""


@dataclass(frozen=True, slots=True)
class BranchChange:
    """*branch*'s own non-merge commits, oldest first, and the paths it changes, from its merge base with *target*.

    *target* is ``<remote>/<branch>``; *base* is ``""`` when no merge base with its live tip could be read.
    """

    branch: str
    target: str
    base: str = ""
    head: str = ""
    tree: str = ""
    commits: tuple[BranchCommit, ...] = ()
    paths: tuple[str, ...] = ()

    @property
    def subjects(self) -> tuple[str, ...]:
        return tuple(commit.subject for commit in self.commits)

    def checked(self) -> str:
        """One sentence naming what was read, so a section nobody judged says what it rests on."""
        if not self.base:
            return f"no merge base of {self.branch} with {self.target} could be read"
        return (
            f"{len(self.commits)} commits and {len(self.paths)} changed files of {self.branch} against "
            f"{self.target} as the remote lists it now, from the merge base {self.base[:12]}"
        )


def _commits(repo: str, span: str) -> tuple[BranchCommit, ...]:
    log = git.run(repo=repo, args=["log", "--reverse", "--no-merges", f"--format=%s{_FIELD}%b{_RECORD}", span])
    rows = (record.strip().partition(_FIELD) for record in log.split(_RECORD) if record.strip())
    return tuple(BranchCommit(subject.strip(), body.strip()) for subject, _, body in rows)


def read_branch_change(repo: str, branch: str, target: str) -> BranchChange:
    """*branch*'s whole change against *target* (``<remote>/<branch>``) as the remote's push address lists it now."""
    remote, _, name = target.partition("/")
    base = ForgeGit(repo, remote).branch_tip(name).base_of(replace_free_runner(repo), branch)
    head = git.run(repo=repo, args=["rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"])
    tree = git.run(repo=repo, args=["rev-parse", "--verify", "--quiet", f"{branch}^{{tree}}"])
    if not base:
        return BranchChange(branch, target, base, head, tree)
    paths = git.run(repo=repo, args=read_only_diff("--name-only", base, branch)).splitlines()
    commits = _commits(repo, f"{base}..{branch}")
    return BranchChange(branch, target, base, head, tree, commits, tuple(path for path in paths if path))
