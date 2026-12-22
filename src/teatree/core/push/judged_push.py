"""The one place a branch push is sent: the commit the gates judged, by its id, never what the branch reads later.

Before the network write it refuses a branch with no judged commit, a branch whose tip moved off that commit, a
default branch (:mod:`teatree.utils.default_branches`), and, where runs write the checkouts, a push address that
names another repository than the checkout's worktree; that address is read once and every remote call uses it.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Self

from django.core.exceptions import ImproperlyConfigured

from teatree.config.repos_row import RemoteRepository, RepoAction
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure, PushVerdict, is_credential_failure
from teatree.core.overlays.sandbox import sandbox
from teatree.hooks.push_options import CI_SKIP_OPTION, OPEN_MR_OPTION
from teatree.utils.default_branches import default_branch_refusal
from teatree.utils.default_tip import remote_default_branch
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import PUSH_REMOTE, REMOTE, REMOTE_READ_SECONDS, ForgeAddress, ForgeGit
from teatree.utils.run import CompletedProcess, TimeoutExpired

VERIFY_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class PushRefusal:
    detail: str
    failure: PushFailure = PushFailure.CONFIG


@dataclass(frozen=True, slots=True)
class PinnedAddress:
    """The push address read once and judged, used for every remote call after; ``None`` where none is pinned."""

    address: ForgeAddress | None = None
    refusal: str = ""


@dataclass(frozen=True, slots=True)
class JudgedPush:
    process: CompletedProcess[str]
    verified_sha: str = ""


@dataclass(frozen=True)
class ObservedRemoteRef:
    remote: str
    branch: BranchRef
    reachable: bool
    sha: str

    @classmethod
    def observe(cls, forge: ForgeGit, *, branch: BranchRef, env: dict[str, str] | None = None) -> Self:
        """Read the live ref at the push address, including when a pushurl sets it apart."""
        try:
            result = forge.run(["ls-remote", PUSH_REMOTE, branch.qualified], env=env, timeout=VERIFY_TIMEOUT_SECONDS)
        except TimeoutExpired:
            return cls(remote=forge.remote, branch=branch, reachable=False, sha="")
        if result.returncode != 0:
            return cls(remote=forge.remote, branch=branch, reachable=False, sha="")
        line = result.stdout.strip()
        return cls(remote=forge.remote, branch=branch, reachable=True, sha=line.split()[0] if line else "")

    def verdict(self, local_sha: str) -> PushVerdict:
        if not self.reachable:
            return PushVerdict(
                PushFailure.UNVERIFIABLE,
                f"git push exited 0 but '{self.remote}' could not be read back, so nothing confirms "
                f"'{self.branch.name}' landed — treat it as unlanded and re-run `t3 push` once the remote answers",
            )
        if not self.sha:
            return PushVerdict(
                PushFailure.NOT_ON_REMOTE,
                f"git push exited 0 but '{self.remote}' has no {self.branch.qualified} — nothing landed",
            )
        if self.sha != local_sha:
            return PushVerdict(
                PushFailure.REMOTE_SHA_MISMATCH,
                f"git push exited 0 but '{self.remote}' holds {self.branch.qualified} at {self.sha}, "
                f"not the judged commit {local_sha} — fetch and compare before re-running `t3 push`",
            )
        return PushVerdict(PushFailure.NONE, "")


def listed_remote_default(forge: ForgeGit, *, env: dict[str, str] | None = None) -> str | PushRefusal:
    """The default branch where *forge*'s push goes, as that repository lists it; ``""`` when it lists none.

    A listing that cannot be read refuses the push, naming why: a default that cannot be read is never "no default".
    """
    said: list[str] = []

    def run(*argv: str) -> tuple[int, str]:
        done = forge.run(list(argv), env=env, timeout=REMOTE_READ_SECONDS)
        said.append((done.stderr or done.stdout).strip() or "no output")
        return done.returncode, done.stdout

    try:
        listed = remote_default_branch(run, PUSH_REMOTE)
    except TimeoutExpired:
        unread = f"listing the remote's default branch timed out after {REMOTE_READ_SECONDS:g}s, so nothing is pushed"
        return PushRefusal(unread, PushFailure.TRANSPORT)
    if listed is not None:
        return listed
    kind = PushFailure.CREDENTIAL if is_credential_failure(said[-1]) else PushFailure.TRANSPORT
    return PushRefusal(f"the remote's default branch could not be listed, so nothing is pushed: {said[-1]}", kind)


def judged_address(forge: ForgeGit) -> PinnedAddress:
    """*forge*'s push address as the agent sandbox judges it against the checkout's worktree."""
    try:
        overlay = sandbox()
    except ImproperlyConfigured:
        return PinnedAddress()
    return PinnedAddress() if overlay is None else overlay.push_seam().judged_address(forge)


def checked_forge(forge: ForgeGit, *, env: dict[str, str] | None = None) -> ForgeGit | PushRefusal:
    """*forge* bound to the push address judged for it, so no later read of the checkout can send the push elsewhere."""
    try:
        url = forge.checked_push_url(env=env)
    except MirrorRefusalError as exc:
        return PushRefusal(str(exc))
    if forge.push_to is not None:
        return forge
    pinned = judged_address(forge)
    if pinned.refusal:
        return PushRefusal(pinned.refusal)
    if pinned.address is None:
        return replace(forge, push_to=ForgeAddress(url, ""))
    try:
        forge.match_push_url(url, pinned.address.url)
    except MirrorRefusalError as exc:
        return PushRefusal(str(exc))
    return replace(forge, push_to=pinned.address)


@dataclass(frozen=True, slots=True)
class PushExecution:
    hooks: Hooks | None = None
    env: dict[str, str] | None = None
    timeout: float | None = None


DEFAULT_EXECUTION = PushExecution()


def push_judged(
    forge: ForgeGit,
    branch: BranchRef,
    *,
    options: Sequence[str] = (),
    execution: PushExecution = DEFAULT_EXECUTION,
) -> JudgedPush | PushRefusal:
    """Send the judged commit and verify it through the forge that sent it."""
    if moved := branch.moved_refusal(forge.checkout):
        return PushRefusal(moved)
    if isinstance(pinned := checked_forge(forge, env=execution.env), PushRefusal):
        return pinned
    if isinstance(admitted := _push_options(pinned, branch, options, env=execution.env), PushRefusal):
        return admitted
    argv = [
        "push",
        *branch.lease_flags(),
        *admitted,
        "--no-follow-tags",
        "--no-recurse-submodules",
        "--set-upstream",
        REMOTE,
        branch.refspec,
    ]
    hooks = execution.hooks
    process = pinned.run(argv if hooks is None else hooks.on(argv), env=execution.env, timeout=execution.timeout)
    return _verify_push(process, pinned, branch, execution.env)


_MERGE_KEYS = frozenset({"merge_request.merge_when_pipeline_succeeds", "merge_request.auto_merge"})
#: What :func:`new_merge_request` vets before the opening push carries it; any other key goes through the writer.
_OPENING_KEYS = frozenset({OPEN_MR_OPTION, "merge_request.target", "merge_request.title", "merge_request.description"})


def _merge_request_option(repository: RemoteRepository | None, option: str) -> str:
    key = option.removeprefix("--push-option=").partition("=")[0]
    if repository is None or not key.startswith("merge_request."):
        return "the push option cannot be admitted for this destination"
    action = RepoAction.MERGE if key in _MERGE_KEYS else RepoAction.OPEN_MR
    if refusal := action.write_refusal(repository.project, forge=repository.forge):
        return refusal
    if repository.forge != "gitlab" or key not in _OPENING_KEYS:
        return "this merge request action goes through the forge writer"
    return ""


def _ci_option(forge: ForgeGit, branch: BranchRef, repository: RemoteRepository | None) -> str | PushRefusal:
    if repository is None or not (reason := repository.refusal(RepoAction.CHANGE_CI)):
        return ""
    try:
        overlay = sandbox()
    except ImproperlyConfigured:
        overlay = None
    if overlay is None:
        return PushRefusal(f"the CI definition could not be judged: {reason}")
    verdict = overlay.push_seam().ci_definition_verdict(forge, branch)
    return PushRefusal(verdict.detail, verdict.failure) if verdict.failure else verdict.push_option


def _push_options(
    forge: ForgeGit, branch: BranchRef, options: Sequence[str], *, env: dict[str, str] | None
) -> tuple[str, ...] | PushRefusal:
    repository = RemoteRepository.from_url(forge.push_url())
    admitted: list[str] = []
    for option in filter(None, options):
        if option in {"--no-follow-tags", CI_SKIP_OPTION}:
            continue
        if refusal := _merge_request_option(repository, option):
            return PushRefusal(refusal)
        admitted.append(option)
    if isinstance(ci := _ci_option(forge, branch, repository), PushRefusal):
        return ci
    if ci and (admitted or (repository is not None and repository.forge != "gitlab")):
        return PushRefusal("the CI definition needs approval before this push can run its pipeline")
    if isinstance(listed := _validated_branch(forge, branch, env=env), PushRefusal):
        return listed
    return tuple(admitted) or ((ci,) if ci else ())


def _validated_branch(forge: ForgeGit, branch: BranchRef, *, env: dict[str, str] | None) -> str | PushRefusal:
    listed = listed_remote_default(forge, env=env)
    if isinstance(listed, PushRefusal):
        return listed
    return PushRefusal(reason) if (reason := default_branch_refusal(branch.name, remote_default=listed)) else listed


def _verify_push(
    process: CompletedProcess[str], forge: ForgeGit, branch: BranchRef, env: dict[str, str] | None
) -> JudgedPush | PushRefusal:
    if process.returncode:
        return JudgedPush(process)
    observed = ObservedRemoteRef.observe(forge, branch=branch, env=env)
    if (verdict := observed.verdict(branch.commit)).failure:
        return PushRefusal(verdict.detail, verdict.failure)
    return JudgedPush(process, observed.sha)
