"""A push from the worker: the image's own gates, then any pre-push hooks the repository declares, in a slot."""

import os
import sys
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from teatree.agent_sandbox.bot_forge_read import ci_config_path
from teatree.agent_sandbox.credential_scan import FROM_REF_NAME, TO_REF_NAME
from teatree.agent_sandbox.placement import CaptureLimits
from teatree.agent_sandbox.slot_hooks import (
    NO_VERDICT_STATUS,
    PASSED,
    PRE_PUSH_HOOKS,
    PUSH_GATES,
    HooksNeverRanError,
    SlotHooks,
    aborted,
    refused,
    tail,
)
from teatree.agent_sandbox.slot_jobs import GateHooks, JobRefusedError, PrePushHooks
from teatree.core.forge_push import PUSH_TIMEOUT_SECONDS
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.deploy_roles import in_control_plane
from teatree.forge_writer.rules.push import (
    NOTE_PREFIX,
    CiFindings,
    FastForwardUnknownError,
    fast_forwards,
    pushed_ci_findings,
    pushed_refusal,
)
from teatree.utils.default_tip import RemoteTip
from teatree.utils.env import environ
from teatree.utils.git_containment.argv import NO_REPLACE
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import replace_free_runner, run_with_status
from teatree.utils.prek_config import PREK_CONFIG_NAMES
from teatree.utils.run import TimeoutExpired, run_bounded_group

GATES_DIR_SETTING = "FACTORY_PUSH_GATES_DIR"
DEFAULT_GATES_DIR = "/src/scripts/hooks"
TRUSTED_GATES = ("refuse-push-to-foreign-mr.sh", "scan-pushed-commits.py")
SAFE_PATH_NAME = "PYTHONSAFEPATH"
SLOT_WAIT_SECONDS = 120.0
TRUSTED_GATE_SECONDS = 300.0
TREE_READ_SECONDS = 30.0
HOOKS_RUN_SECONDS = PUSH_TIMEOUT_SECONDS
GATES_BUDGET_SECONDS = (
    TRUSTED_GATE_SECONDS * len(TRUSTED_GATES) + 2 * TREE_READ_SECONDS + SLOT_WAIT_SECONDS + HOOKS_RUN_SECONDS
)
ZERO = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
GATE_HOOKS_SECONDS = 600.0


class PushGateRefusedError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PushedRange:
    forge: ForgeGit
    ref: str
    local_sha: str
    remote_sha: str
    #: The remote default branch's tip as the remote lists it now; where every gate's range starts.
    target: RemoteTip = field(default_factory=RemoteTip)
    #: Refs outside the namespace the pushing ticket's open merge request carries; only a fast-forward of one counts.
    carried: frozenset[str] = frozenset()

    @property
    def repo(self) -> str:
        return self.forge.checkout

    @property
    def remote(self) -> str:
        return self.forge.remote

    @property
    def url(self) -> str:
        return self.forge.push_url()

    @property
    def pre_push_input(self) -> str:
        return f"{self.ref} {self.local_sha} {self.ref} {self.remote_sha}\n"


def _from_ref(pushed: PushedRange) -> str:
    """The live default tip, so a merge of it is never the branch's change; a remote listing none gates every commit."""
    return pushed.target.sha or EMPTY_TREE


def _unread_target(tip: RemoteTip) -> str:
    """Why the range cannot start where the remote's default branch is now, else ``""``: no local ref stands in."""
    if tip.listing_failed:
        return "the remote's default branch could not be listed, so the pushed range cannot be read"
    if tip.sha and not tip.held:
        return f"the remote's default branch tip {tip.sha[:12]} could not be fetched into the checkout"
    return ""


def _in(repo: str, argv: list[str]) -> list[str]:
    return ["/bin/sh", "-c", 'cd "$1" && shift && exec "$@"', "gate", repo, *argv]


def _interpreter(script: Path) -> list[str]:
    """A Python gate runs on the worker's own interpreter, whatever ``python3`` the role's PATH finds first."""
    return [sys.executable, "-P"] if script.suffix == ".py" else []


def _trusted_gate(script: Path, pushed: PushedRange) -> PushVerdict:
    if not os.access(script, os.X_OK):
        return aborted(f"{script} is not an executable gate")
    try:
        result = run_bounded_group(
            _in(pushed.repo, [*_interpreter(script), str(script), pushed.remote, pushed.url]),
            expected_codes=None,
            env={**environ(), SAFE_PATH_NAME: "1", FROM_REF_NAME: _from_ref(pushed), TO_REF_NAME: pushed.local_sha},
            stdin_text=pushed.pre_push_input,
            timeout=TRUSTED_GATE_SECONDS,
        )
    except TimeoutExpired:
        return aborted(f"{script.name} ran past {TRUSTED_GATE_SECONDS:g}s and was killed")
    if result.returncode < 0 or result.returncode >= NO_VERDICT_STATUS:
        output = tail(result.stdout + result.stderr) or "no output"
        return aborted(f"{script.name} ended with status {result.returncode} before a verdict: {output}")
    return PASSED if result.returncode == 0 else refused(script.name, result.stdout + result.stderr)


def _undeclared_hooks_verdict(pushed: PushedRange) -> PushVerdict | None:
    """A noted pass when the pushed commit holds no config prek reads, an abort when it is unread, else ``None``."""
    read = partial(run_with_status, repo=pushed.repo, timeout=TREE_READ_SECONDS)
    try:
        prefix = read(args=[NO_REPLACE, "rev-parse", "--show-prefix"])
        tree = read(args=[NO_REPLACE, "ls-tree", "--format=%(objecttype)", pushed.local_sha, "--", *PREK_CONFIG_NAMES])
    except TimeoutExpired:
        return aborted(f"the pushed commit's tree was not read within {TREE_READ_SECONDS:g}s")
    if failed := next((done for done in (prefix, tree) if done.returncode), None):
        cause = tail(failed.stderr) or f"git ended with status {failed.returncode}"
        return aborted(f"the pushed commit's tree could not be read: {cause}")
    # Prek searches above subdirectories and resolves symlinks, which Git reports as blobs alongside regular files.
    if prefix.stdout.strip() or "blob" in tree.stdout.splitlines():
        return None
    declared = f"the commit declares no pre-push hooks (no root config file among {', '.join(PREK_CONFIG_NAMES)})"
    return PushVerdict(PushFailure.NONE, f"{NOTE_PREFIX}{declared}")


def _hooks_in_a_slot(pushed: PushedRange) -> PushVerdict:
    skipped = tuple(Path(script).stem for script in TRUSTED_GATES)
    # Built first: it refuses a pushed name that is not an object name before git reads it.
    request = PrePushHooks(_from_ref(pushed), pushed.local_sha, skipped)
    if (verdict := _undeclared_hooks_verdict(pushed)) is not None:
        return verdict
    limits = CaptureLimits(SLOT_WAIT_SECONDS, HOOKS_RUN_SECONDS)
    hooks = SlotHooks(PRE_PUSH_HOOKS, "the push", PUSH_GATES, "prek", limits)
    return hooks.verdict(pushed.repo, request)


def _writer_rules_verdict(pushed: PushedRange) -> PushVerdict:
    run = replace_free_runner(pushed.repo)
    reason = pushed_refusal(run, remote=pushed.forge.destination, ref=pushed.ref, carried=pushed.carried)
    return PushVerdict(PushFailure.GATE_REFUSED, f"the writer rules refused the push: {reason}") if reason else PASSED


def ci_findings(repo: str, *, remote: str, local_sha: str, forge: ForgeGit | None = None) -> CiFindings:
    """*forge* is the push's own, bound to its judged address; without one the checkout's remote is read."""
    through = forge if forge is not None else ForgeGit(repo, remote)
    return pushed_ci_findings(through.reads(), remote=through.destination, local_sha=local_sha, ci_path=ci_config_path)


def _verdict_of(pushed: PushedRange, *, gates_waived: bool) -> PushVerdict:
    if unread := _unread_target(pushed.target):
        return aborted(unread)
    gates = Path(os.environ.get(GATES_DIR_SETTING, DEFAULT_GATES_DIR))
    for script in TRUSTED_GATES:
        if (verdict := _trusted_gate(gates / script, pushed)) is not PASSED:
            return verdict
    if gates_waived:
        return PASSED
    try:
        return _hooks_in_a_slot(pushed)
    except (HooksNeverRanError, JobRefusedError) as exc:
        return aborted(f"the repository's pre-push hooks could not run: {exc}")


def _range(forge: ForgeGit, *, ref: str, local_sha: str, carried: frozenset[str] = frozenset()) -> PushedRange:
    branch_name = ref.removeprefix("refs/heads/")
    return PushedRange(
        forge=forge,
        ref=ref,
        local_sha=local_sha,
        remote_sha=local_tip(repo=forge.checkout, ref=f"refs/remotes/{forge.remote}/{branch_name}") or ZERO,
        carried=carried,
    )


def _against_the_target(pushed: PushedRange) -> PushedRange:
    return replace(pushed, target=pushed.forge.default_tip())


def _verdict(pushed: PushedRange, *, gates_waived: bool = False) -> PushVerdict | None:
    if (verdict := _writer_rules_verdict(pushed)) is not PASSED:
        return verdict
    return _verdict_of(_against_the_target(pushed), gates_waived=gates_waived) if in_control_plane() else None


def sandbox_push_verdict(
    *, forge: ForgeGit, branch: BranchRef, gates_waived: bool = False, carried: frozenset[str] = frozenset()
) -> PushVerdict | None:
    """*forge* is the push's own, bound to its judged address."""
    local_sha = local_tip(repo=forge.checkout, ref=branch.source)
    if not local_sha:
        return aborted(f"{branch.source} resolves to nothing in {forge.checkout}") if in_control_plane() else None
    if branch.lease:
        carried = frozenset()
    if carried:
        try:
            if not fast_forwards(
                replace_free_runner(forge.checkout), forge.branch_tip(branch.name), ref=branch.qualified, sha=local_sha
            ):
                return PushVerdict(
                    PushFailure.NON_FAST_FORWARD,
                    f"the remote tip of {branch.name} cannot fast-forward to {local_sha}",
                )
        except (FastForwardUnknownError, TimeoutExpired, OSError) as exc:
            return PushVerdict(PushFailure.UNVERIFIABLE, f"could not confirm the remote tip of {branch.name}: {exc}")
    return _verdict(
        _range(forge, ref=branch.qualified, local_sha=local_sha, carried=carried), gates_waived=gates_waived
    )


def refuse_ungated_push(repo: str, *, remote: str, ref: str, local_sha: str) -> None:
    verdict = _verdict(_range(ForgeGit(repo, remote), ref=ref, local_sha=local_sha))
    if verdict is not None and verdict.failure:
        raise PushGateRefusedError(verdict.detail)


def gate_hooks_verdict(repo: str, *, verb: str, message: str = "") -> PushVerdict | None:
    """A commit's or a merge's gate hooks run in a slot on *repo* as it stands; ``None`` where no slot runs them."""
    if not in_control_plane():
        return None
    hooks = SlotHooks(
        f"the repository's {verb} hooks",
        f"the {verb}",
        f"the gates of the {verb}",
        "git hook run",
        CaptureLimits(SLOT_WAIT_SECONDS, GATE_HOOKS_SECONDS),
    )
    try:
        return hooks.verdict(repo, GateHooks(verb, message))
    except (HooksNeverRanError, JobRefusedError) as exc:
        return aborted(f"the repository's {verb} hooks could not run: {exc}", gates=hooks.gates)
