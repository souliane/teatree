"""Push failure types and classification, separate from push orchestration."""

import os
import re
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Self

from django.core.exceptions import ImproperlyConfigured

from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.overlays.sandbox import sandbox
from teatree.core.prek_hook import harden_hooks
from teatree.forge_credentials import ForgeTokenState, forge_token_env
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import run as git_read
from teatree.utils.ram_scope import cgroup_v2_oom_kills
from teatree.utils.run import CompletedProcess

_CREDENTIAL_FAILURE_MARKERS: tuple[str, ...] = (
    "terminal prompts disabled",
    "could not read username",
    "could not read password",
    "authentication failed",
)
_NON_FAST_FORWARD_MARKERS: tuple[str, ...] = ("non-fast-forward", "fetch first", "[rejected]")
_REMOTE_REJECTION_MARKERS: tuple[str, ...] = ("[remote rejected]", "hook declined")
_REMOTE_CONTACT_PREFIXES: tuple[str, ...] = ("To ", "remote:")
_GIT_PUSH_ABORTED = "error: failed to push some refs"
_GATE_REFUSAL_RC = 1
_GIT_OUTER_PUSH_NOISE: tuple[str, ...] = ("error: failed to push some refs", "hint:", "To ")
#: ``bash: line 3: fork: `` / ``caused by: `` — a label never holds ``:``, a bracket or a quote, so never a node id.
_EMITTER_LABELS = r"(?:-?[\w./()][\w./()-]*(?: [\w./()-]+)*: )*"
#: Every pattern starts at the stripped line's TRUE start, so a test report line naming the marker never matches.
_GATE_ABORT_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^worker '[^']+' crashed while running '"),  # xdist dsession
    re.compile(r"^replacing crashed worker \S+$"),  # xdist dsession
    re.compile(rf"^(?:E\s+)?{_EMITTER_LABELS}(?:\[Errno 12\] )?Cannot allocate memory\b"),  # OSError, bash, git, prek
    re.compile(r"^(?:E\s+)?MemoryError\b"),  # a traceback's last line
)


class CredentialSource(StrEnum):
    """Where the forge-write credential came from, in resolution order."""

    OVERLAY_ROUTE = "overlay credential route"
    AMBIENT = "ambient git credential helper"


class PushFailure(StrEnum):
    """Why a push did not deliver, at the granularity the operator's next action needs."""

    NONE = ""
    CONFIG = "config"
    CREDENTIAL = "credential"
    GATE_REFUSED = "gate-refused"
    NON_FAST_FORWARD = "non-fast-forward"
    REMOTE_REJECTED = "remote-rejected"
    TRANSPORT = "transport"
    NOT_ON_REMOTE = "not-on-remote"
    REMOTE_SHA_MISMATCH = "remote-sha-mismatch"
    UNVERIFIABLE = "unverifiable"
    GATE_ABORTED = "gate-aborted"


PUSH_EXIT_CODES: dict[PushFailure, int] = {
    PushFailure.NONE: 0,
    PushFailure.TRANSPORT: 1,
    PushFailure.CONFIG: 2,
    PushFailure.CREDENTIAL: 3,
    PushFailure.GATE_REFUSED: 4,
    PushFailure.NON_FAST_FORWARD: 5,
    PushFailure.NOT_ON_REMOTE: 6,
    PushFailure.REMOTE_SHA_MISMATCH: 6,
    PushFailure.UNVERIFIABLE: 7,
    PushFailure.REMOTE_REJECTED: 8,
    PushFailure.GATE_ABORTED: 9,
}


@dataclass(frozen=True)
class PushVerdict:
    """One failure kind and the sentence that tells the operator what to do about it."""

    failure: PushFailure
    detail: str
    push_option: str = ""
    #: The gates already judged this push: its pre-push hooks ran in a slot, or its commit declares none.
    hooks_judged_elsewhere: bool = False
    #: The guard's key of the project whose open merge request the forge confirmed this branch the source of.
    carried: str = ""


@dataclass(frozen=True)
class ForgeCredential:
    """A resolved forge-write token plus the source it came from."""

    token: str
    source: CredentialSource
    state: ForgeTokenState = ForgeTokenState.TOKEN
    detail: str = ""

    @property
    def is_available(self) -> bool:
        return self.state is ForgeTokenState.TOKEN and bool(self.token)

    def git_env(self, forge: str) -> dict[str, str]:
        return forge_token_env(forge, self.token)


def gate_aborted_verdict(*, oom_kill_delta: int | None, output: str = "") -> PushVerdict:
    oom_delta = str(oom_kill_delta) if oom_kill_delta is not None else "unknown"
    output_detail = f" Gate output:\n{output}" if output else ""
    return PushVerdict(
        PushFailure.GATE_ABORTED,
        "the pre-push gate did not reach a verdict; this is an infrastructure failure, not a finding "
        "against the branch. Nothing was verified and nothing was rejected. "
        f"cgroup oom_kill delta: {oom_delta}.{output_detail}",
    )


def hooks_repair_verdict(repo: str) -> PushVerdict:
    """Re-probe the prek binary another venue baked into the shared hooks; a hook file it cannot rewrite refuses."""
    try:
        harden_hooks(repo)
    except OSError as exc:
        return PushVerdict(
            PushFailure.CONFIG,
            f"could not repair the shared prek hooks this push would run ({exc}) — make them writable and "
            "re-run `t3 push`",
        )
    return PushVerdict(PushFailure.NONE, "")


def gate_hooks_judgement(repo: str, verb: str, message: str) -> str:
    """``""`` once a slot ran the repository's *verb* hooks on *repo* and they passed, else why it is not made."""
    overlay = sandbox()
    verdict = None if overlay is None else overlay.gate_hooks_verdict(repo, verb=verb, message=message)
    if verdict is None:
        return f"no slot runs the repository's {verb} hooks for this role, so the {verb} is not made"
    return verdict.detail if verdict.failure else ""


def hooks_verdict(forge: ForgeGit, *, resolved_branch: BranchRef, gates_waived: bool) -> PushVerdict:
    """The gates, then the credential scan; the shared hooks are repaired where no gate ran.

    Each reaches the remote through *forge*, the push's own, bound to the address the push was judged on.
    """
    overlay, repo = sandbox(), forge.checkout
    if overlay is None:
        return hooks_repair_verdict(repo)
    gated = overlay.push_verdict(repo, branch=resolved_branch, forge=forge, gates_waived=gates_waived)
    if gated.failure:
        return gated
    looked = overlay.push_seam().looked_at(repo, resolved_branch, forge=forge, gated=gated)
    if looked.failure:
        return looked
    verdict = gated if gated.hooks_judged_elsewhere else hooks_repair_verdict(repo)
    return replace(verdict, push_option=looked.push_option) if looked.push_option and not verdict.failure else verdict


def ci_definition_pending(repo: str, branch: str) -> str:
    """Why a merge request of *branch* must not open on its own; ``""`` when nothing holds it or it is approved."""
    try:
        overlay = sandbox()
    except ImproperlyConfigured:
        return "the overlay registry cannot be read, so whether the branch changes the CI definition is unknown"
    if overlay is None:
        return ""
    if not (sha := local_tip(repo=repo, ref=f"refs/heads/{branch}")):
        return f"the tip of {branch} cannot be read, so whether it changes the CI definition is unknown"
    return overlay.push_seam().ci_definition_pending(repo, branch, sha)


def is_credential_failure(git_output: str) -> bool:
    """Whether git's *git_output* says it failed for want of a usable credential."""
    return any(marker in git_output.lower() for marker in _CREDENTIAL_FAILURE_MARKERS)


def credential_failure_hint(git_stderr: str, credential: ForgeCredential) -> str:
    """The actionable next step when git failed for want of a credential; ``""`` otherwise."""
    if not is_credential_failure(git_stderr):
        return ""
    if credential.state is not ForgeTokenState.TOKEN:
        return (
            f"no routed forge token resolved ({credential.state.value}: {credential.detail}) — "
            "configure the routed pass key named above for the repository's owning overlay, then re-run `t3 push`"
        )
    return (
        f"a {credential.source.value} token was supplied but git could not use it — "
        "check that the routed token has write access to the repository, then re-run `t3 push`"
    )


@dataclass(frozen=True)
class GitPushError:
    """A non-zero ``git push``, classified into the failure the operator must act on."""

    returncode: int
    stderr: str
    pre_push_hook: str
    credential: ForgeCredential
    oom_kill_delta: int | None = None

    @classmethod
    def of(
        cls,
        result: CompletedProcess[str],
        *,
        repo: str,
        credential: ForgeCredential,
        oom_kills_before: int | None,
    ) -> Self:
        hook = Path(repo) / git_read(repo=repo, args=["rev-parse", "--git-path", "hooks/pre-push"])
        oom_kills_after = cgroup_v2_oom_kills()
        oom_delta = (
            oom_kills_after - oom_kills_before if oom_kills_before is not None and oom_kills_after is not None else None
        )
        streams = [stream.strip() for stream in (result.stdout, result.stderr) if stream.strip()]
        return cls(
            returncode=result.returncode,
            stderr="\n".join(streams),
            pre_push_hook=str(hook) if os.access(hook, os.X_OK) else "",
            credential=credential,
            oom_kill_delta=oom_delta,
        )

    @property
    def gate_output(self) -> str:
        kept = [line for line in self.stderr.splitlines() if not line.startswith(_GIT_OUTER_PUSH_NOISE)]
        return "\n".join(kept).strip()

    @property
    def reached_the_remote(self) -> bool:
        return any(line.startswith(_REMOTE_CONTACT_PREFIXES) for line in self.stderr.splitlines())

    @property
    def refused_by_a_gate(self) -> bool:
        """Positive evidence a LOCAL hook aborted the push — never mere absence of evidence.

        Every teatree checkout has an executable pre-push hook, and an unreachable
        network produces no remote-contact lines either, so inferring the gate from
        absence would blame it for every transport outage. git prints its aborted-push
        summary only for a push it started and could not finish, and exits 1 rather than
        128.
        """
        return (
            bool(self.pre_push_hook)
            and self.returncode == _GATE_REFUSAL_RC
            and any(line.startswith(_GIT_PUSH_ABORTED) for line in self.stderr.splitlines())
            and not self.reached_the_remote
        )

    @property
    def gate_aborted(self) -> bool:
        lines = [line.strip() for line in self.stderr.splitlines()]
        marker_found = any(pattern.search(line) for pattern in _GATE_ABORT_LINES for line in lines)
        oom_killed = self.oom_kill_delta is not None and self.oom_kill_delta > 0
        return self.refused_by_a_gate and (not self.gate_output or oom_killed or marker_found)

    @property
    def failure(self) -> PushFailure:
        lowered = self.stderr.lower()
        if self.gate_aborted:
            return PushFailure.GATE_ABORTED
        if self.refused_by_a_gate:
            return PushFailure.GATE_REFUSED
        if any(marker in lowered for marker in _REMOTE_REJECTION_MARKERS):
            return PushFailure.REMOTE_REJECTED
        if is_credential_failure(lowered):
            return PushFailure.CREDENTIAL
        if any(marker in lowered for marker in _NON_FAST_FORWARD_MARKERS):
            return PushFailure.NON_FAST_FORWARD
        return PushFailure.TRANSPORT

    @property
    def verdict(self) -> PushVerdict:
        failure = self.failure
        if failure is PushFailure.GATE_ABORTED:
            return PushVerdict(failure, self._gate_aborted_detail())
        if failure is PushFailure.GATE_REFUSED:
            return PushVerdict(failure, self._gate_detail())
        if failure is PushFailure.CREDENTIAL:
            hint = credential_failure_hint(self.stderr, self.credential)
            return PushVerdict(failure, f"git push failed (rc={self.returncode}): {self.stderr} — {hint}")
        if failure is PushFailure.NON_FAST_FORWARD:
            return PushVerdict(
                failure,
                f"the remote branch has commits this clone does not (rc={self.returncode}) — fetch and "
                f"integrate them, then re-run `t3 push`: {self.stderr}",
            )
        if failure is PushFailure.REMOTE_REJECTED:
            return PushVerdict(
                failure,
                f"the remote's own policy declined this update (rc={self.returncode}) — a branch "
                f"protection rule or a server-side hook, which no retry from here changes: {self.stderr}",
            )
        return PushVerdict(failure, f"git push failed (rc={self.returncode}): {self.stderr}")

    def _gate_detail(self) -> str:
        return (
            f"the pre-push gate refused this push (rc={self.returncode}); "
            f"{self.pre_push_hook} said:\n{self.gate_output}"
        )

    def _gate_aborted_detail(self) -> str:
        return gate_aborted_verdict(
            oom_kill_delta=self.oom_kill_delta,
            output=self.gate_output,
        ).detail


__all__ = [
    "PUSH_EXIT_CODES",
    "CredentialSource",
    "ForgeCredential",
    "GitPushError",
    "PushFailure",
    "PushVerdict",
    "credential_failure_hint",
    "gate_aborted_verdict",
    "is_credential_failure",
]
