"""The one supported push path from the worker container.

Without a named seam every agent improvises, and the two forms it reaches for
first are the ones that hurt: a bare ``git push`` without an owning-overlay
credential route blocks on git's interactive credential prompt until something
kills it, and the "fix" for that
— writing the token into ``remote.origin.url`` — persists the credential in the
``.git/config`` of a host-bind-mounted worktree, where it outlives the session.

:func:`push_branch` closes both: the credential is resolved from the repository's
owning overlay and handed to git as env only (``forge_credentials.GIT_TOKEN_ENV``, https remotes), every
interactive prompt is disabled so a missing credential fails in milliseconds
with a readable reason, and a remote that already embeds a secret is refused
rather than pushed to. The pre-push hooks gate every push: in the push itself — after
:func:`~teatree.core.prek_hook.harden_hooks` has replaced whatever prek binary another venue baked into the shared
hooks — or, where runs write the checkouts, in a slot first, and only then does the push say so (``Hooks``). It
offers ``--force-with-lease`` but no bare ``--force``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TypedDict

from django.core.exceptions import ImproperlyConfigured

from teatree.core import overlay_loader
from teatree.core.forge_push_refs import (
    BranchRef,
    detached_head_detail,
    is_checkout,
    local_tip,
    operation_in_progress,
    stranding_detail,
)
from teatree.core.forge_push_verdict import PUSH_EXIT_CODES as _PUSH_EXIT_CODES
from teatree.core.forge_push_verdict import CredentialSource as _CredentialSource
from teatree.core.forge_push_verdict import ForgeCredential as _ForgeCredential
from teatree.core.forge_push_verdict import GitPushError as _GitPushError
from teatree.core.forge_push_verdict import PushFailure as _PushFailure
from teatree.core.forge_push_verdict import PushVerdict as _PushVerdict
from teatree.core.forge_push_verdict import hooks_verdict, sandbox
from teatree.core.push.judged_push import (
    VERIFY_TIMEOUT_SECONDS,
    JudgedPush,
    ObservedRemoteRef,
    PushExecution,
    PushRefusal,
    checked_forge,
    push_judged,
)
from teatree.core.push.new_commit_gate import NewCommits
from teatree.core.push.remote_urls import RemoteUrls, credential_forge_of
from teatree.forge_credentials import (
    ForgeTokenState,
    forge_token_env,
    resolve_repo_token,
    resolve_slug_token,
    with_forge_token,
)
from teatree.utils.forge import FORGE_TOKEN_CREDENTIALS
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.ram_scope import cgroup_v2_oom_kills
from teatree.utils.run import CompletedProcess, TimeoutExpired

#: The single ``git push`` subprocess call runs the WHOLE pre-push hook chain before any byte reaches the
#: network — hooks run as a child of git itself, so one Python-level timeout
#: necessarily covers both phases; splitting them would mean running the hooks a
#: second time standalone and pushing with ``--no-verify``, defeating the "hooks
#: always gate the push" guarantee this module exists for.
#: The hook precedes transfer and receive-pack updates refs atomically, so a deadline
#: can leave an unchanged or fully-landed ref, never a half-pushed ref.
#: 2700s stays a genuinely-enforced, finite bound: a real transport hang is still caught, just not mistaken
#: for a hook chain that is merely slow under load.
PUSH_TIMEOUT_SECONDS = 2700.0

REDACTION = "<redacted>"

#: Marks a push whose caller opens the PR itself; the ensure-pr hook skips it.
SHIP_PUSH_ENV = "FACTORY_SHIP_PUSH"


class PushReport(TypedDict):
    """The JSON document ``t3 push --json`` emits — the machine-readable contract."""

    ok: bool
    branch: str
    remote: str
    credential_source: str
    pushed_sha: str
    detail: str
    failure: str
    exit_code: int


@dataclass(frozen=True)
class PushOutcome:
    """The result of one :func:`push_branch` call — the sub-agent return contract.

    ``pushed_sha`` is only ever a sha read back off the remote, so on an ``ok``
    outcome it is an observation rather than a restatement of what was asked for.
    """

    ok: bool
    branch: str
    remote: str
    credential_source: _CredentialSource
    pushed_sha: str = ""
    detail: str = ""
    failure: _PushFailure = _PushFailure.NONE
    retry_fetch: Callable[[str, str], CompletedProcess[str]] | None = field(default=None, repr=False, compare=False)
    #: Why this push did not open the merge request only a push may open, "" when it did; ``None`` where the API may.
    push_only_hold: str | None = None
    #: The merge of its target the push made and sent to open the merge request.
    opening_merge: str = ""

    @property
    def exit_code(self) -> int:
        """The status ``t3 push`` exits with — never 0 while ``ok`` is false.

        A refusal that reached here with no kind set is a bug in the producer, and
        the one resolution that cannot repeat is to fail closed.
        """
        if self.ok:
            return 0
        return _PUSH_EXIT_CODES[self.failure] or _PUSH_EXIT_CODES[_PushFailure.TRANSPORT]

    def as_dict(self) -> PushReport:
        return {
            "ok": self.ok,
            "branch": self.branch,
            "remote": self.remote,
            "credential_source": self.credential_source.value,
            "pushed_sha": self.pushed_sha,
            "detail": self.detail,
            "failure": self.failure.value,
            "exit_code": self.exit_code,
        }


@dataclass(frozen=True)
class _PushAttempt:
    forge: ForgeGit
    branch: BranchRef
    env: dict[str, str]
    credential: _ForgeCredential
    gate_notes: str = ""

    @property
    def repo(self) -> str:
        return self.forge.checkout

    @property
    def remote(self) -> str:
        return self.forge.remote

    def refused(self, verdict: _PushVerdict) -> PushOutcome:
        outcome = _refusal(verdict, branch=self.branch, remote=self.remote, credential=self.credential)
        if verdict.failure != _PushFailure.NON_FAST_FORWARD:
            return outcome
        return replace(outcome, retry_fetch=partial(self.forge.fetch_here, from_push=True, env=self.env))

    def landed(self, sha: str, said: str) -> PushOutcome:
        """Delivered at *sha*: what a gate that passed it noted, then what the push said."""
        return PushOutcome(
            ok=True,
            branch=self.branch.name,
            remote=self.remote,
            credential_source=self.credential.source,
            pushed_sha=sha,
            detail=scrub_token("\n".join(filter(None, (self.gate_notes, said))), self.credential.token),
        )


def scrub_token(text: str, token: str) -> str:
    """Replace every occurrence of *token* in *text* with :data:`REDACTION`."""
    return text.replace(token, REDACTION) if token else text


def resolve_forge_credential(
    repo: str | Path = ".", forge: str = "gitlab", *, address: ForgeAddress | None = None
) -> _ForgeCredential:
    """Resolve the owning overlay's routed token of *forge* (``gitlab_token``, ``github_token``) for *repo*."""
    key = FORGE_TOKEN_CREDENTIALS.get(forge, "gitlab_token")
    resolution = (
        resolve_repo_token(str(repo), credential=key)
        if address is None
        else resolve_slug_token(address.project, forge=forge, credential=key)
    )
    return _ForgeCredential(
        token=resolution.token,
        source=_CredentialSource.OVERLAY_ROUTE,
        state=resolution.state,
        detail=resolution.detail,
    )


def _refusal(verdict: _PushVerdict, *, branch: BranchRef, remote: str, credential: _ForgeCredential) -> PushOutcome:
    return PushOutcome(
        ok=False,
        branch=branch.name,
        remote=remote,
        credential_source=credential.source,
        detail=scrub_token(verdict.detail, credential.token),
        failure=verdict.failure,
    )


def _push_timeout_outcome(attempt: _PushAttempt) -> PushOutcome:
    observed = ObservedRemoteRef.observe(attempt.forge, branch=attempt.branch, env=attempt.env)
    if observed.reachable and observed.sha == attempt.branch.commit:
        return attempt.landed(
            observed.sha, f"push deadline hit after landing; remote read-back confirmed {observed.sha}"
        )
    return _refusal(
        _PushVerdict(_PushFailure.TRANSPORT, f"push timed out after {PUSH_TIMEOUT_SECONDS:.0f}s"),
        branch=attempt.branch,
        remote=attempt.remote,
        credential=attempt.credential,
    )


def _ref_verdict(*, repo: str, branch: BranchRef) -> _PushVerdict:
    """The local-ref reason this push must not even be attempted; ``NONE`` when there is none."""
    if not is_checkout(repo):
        return _PushVerdict(
            _PushFailure.CONFIG,
            f"'{repo}' is not a git checkout — run t3 push from inside one, or pass --repo <path>",
        )
    if branch.unsupported:
        return _PushVerdict(
            _PushFailure.CONFIG,
            f"refspec '{branch.unsupported}' is not supported — HEAD:<branch> is the only refspec form t3 push takes",
        )
    if not branch.name:
        return _PushVerdict(_PushFailure.CONFIG, detached_head_detail(repo))
    operation = operation_in_progress(repo) if branch.from_head else ""
    if operation:
        return _PushVerdict(
            _PushFailure.CONFIG, f"{operation} is in progress, so HEAD is mid-way — finish or abort it first"
        )
    if not local_tip(repo=repo, ref=branch.source):
        return _PushVerdict(
            _PushFailure.CONFIG,
            f"no branch '{branch.name}' in {repo} — check the spelling, or drop --branch to push the "
            "checked-out one. git resolves the refspec before it runs any hook, so this never "
            "reached the pre-push gate",
        )
    stranding = stranding_detail(repo, branch)
    return _PushVerdict(_PushFailure.CONFIG, stranding) if stranding else _PushVerdict(_PushFailure.NONE, "")


def _config_verdict(*, repo: str, remote: str, branch: BranchRef) -> _PushVerdict:
    """The repo-config reason this push must not even be attempted; ``NONE`` when there is none."""
    ref = _ref_verdict(repo=repo, branch=branch)
    if ref.failure:
        return ref
    urls = RemoteUrls.read(repo=repo, remote=remote)
    if not urls.fetch:
        return _PushVerdict(_PushFailure.CONFIG, f"no remote named '{remote}' in {repo} — add it, or pass --remote")
    if urls.embeds_credential:
        return _PushVerdict(
            _PushFailure.CONFIG,
            f"remote '{remote}' embeds a credential in its URL — that secret persists in .git/config "
            f"and outlives the session. Strip it (`git remote set-url {remote} <url-without-credentials>`, "
            "and `--push` too if a pushurl is set) and re-run `t3 push`, which supplies the credential "
            "to git as env only",
        )
    return _PushVerdict(_PushFailure.NONE, "")


def _ready(
    *, repo: str, remote: str, branch: BranchRef, expected_address: ForgeAddress | None
) -> ForgeGit | _PushVerdict:
    """The forge bound to the push address judged for *repo*, or the config reason this push must not be attempted."""
    if (config := _config_verdict(repo=repo, remote=remote, branch=branch)).failure:
        return config
    sending = checked_forge(ForgeGit(repo, remote))
    if isinstance(sending, PushRefusal):
        return _PushVerdict(_PushFailure.CONFIG, sending.detail)
    if expected_address is not None and sending.push_url() != expected_address.url:
        return _PushVerdict(_PushFailure.CONFIG, "the push address no longer matches the authorized destination")
    return sending if expected_address is None else replace(sending, push_to=expected_address)


def forge_write_env(repo: str) -> dict[str, str]:
    """The env that hands *repo*'s routed write credential to git for ``origin``, as ``t3 push`` does."""
    forge = RemoteUrls.read(repo=repo, remote="origin").credential_forge
    return forge_token_env(forge, resolve_forge_credential(repo, forge).token)


def _refuse_missing_forge_credential(
    forge: str, credential: _ForgeCredential, *, ladder_chose: bool, resolved_branch: BranchRef, remote: str
) -> PushOutcome | None:
    """The refusal when *forge* is a known forge with no routed token and no identity the ladder picked.

    The ladder's own reason is the refusal when the ladder chose; an unrecognised host is never refused here — it
    relies on the ambient git credential helper.
    """
    if forge not in FORGE_TOKEN_CREDENTIALS or credential.state is ForgeTokenState.TOKEN:
        return None
    reason = (
        credential.detail
        if ladder_chose
        else f"{FORGE_TOKEN_CREDENTIALS[forge]}_pass_key for the repository's owning overlay is "
        f"{credential.state.value}: {credential.detail}; refusing ambient git authentication"
    )
    return _refusal(
        _PushVerdict(_PushFailure.CREDENTIAL, reason), branch=resolved_branch, remote=remote, credential=credential
    )


@dataclass(frozen=True, slots=True)
class PushPublication:
    address: ForgeAddress
    credential: _ForgeCredential = field(repr=False)
    expect_commit: Callable[[str], None]


@dataclass(frozen=True, slots=True)
class _PushIdentity:
    credential: _ForgeCredential
    env: dict[str, str] = field(default_factory=dict)
    options: tuple[str, ...] = ()
    ladder_chose: bool = False
    push_only_hold: str | None = None
    merge_from: str = ""

    @property
    def alone_opens(self) -> bool:
        """This push opens the merge request, and nothing else may."""
        return self.push_only_hold is not None and not self.push_only_hold and bool(self.options)

    def held(self, why: str) -> "_PushIdentity":
        return replace(self, options=(), push_only_hold=why) if why else self


def push_branch(  # noqa: PLR0913  # gate-relax[complexity_suppression]: the one way to push: each keyword is one documented input of it.
    *,
    repo: str | Path = ".",
    remote: str = "origin",
    branch: str | BranchRef = "",
    force_with_lease: bool = False,
    replaces: str = "",
    ship_opens_pr: bool = False,
    gates_waived: bool = False,
    publication: PushPublication | None = None,
) -> PushOutcome:
    """Push *branch* of *repo* to *remote* over the supported credential path.

    Nothing is raised: a refusal is a :class:`PushOutcome` with the
    :class:`~teatree.core.forge_push_verdict.PushFailure` that says which fix it needs. The commit pushed is the one
    the gates judged, sent by its id
    (:mod:`~teatree.core.push.judged_push`), and it counts as pushed once ``git ls-remote`` reports the branch at it.
    *replaces* names the one remote commit the push may overwrite, whatever the tracking ref says. A pinned *branch*
    requires the checked and pushed commit to match the supplied SHA.
    """
    repo_path = str(repo)
    resolved_branch = replace(
        branch if isinstance(branch, BranchRef) else BranchRef.resolve(repo=repo_path, branch=branch),
        lease=replaces or force_with_lease,
    )
    sending = _ready(
        repo=repo_path,
        remote=remote,
        branch=resolved_branch,
        expected_address=publication.address if publication is not None else None,
    )
    if isinstance(sending, _PushVerdict):
        return _refusal(
            sending,
            branch=resolved_branch,
            remote=remote,
            credential=_ForgeCredential("", _CredentialSource.OVERLAY_ROUTE),
        )
    forge = credential_forge_of(sending.push_url())
    opens = resolved_branch.name if ship_opens_pr and not resolved_branch.from_head else ""
    identity = _push_identity(sending, forge, resolved_branch, publication, opens=opens)
    if isinstance(identity, PushOutcome):
        return identity
    credential = identity.credential
    missing = _refuse_missing_forge_credential(
        forge, credential, ladder_chose=identity.ladder_chose, resolved_branch=resolved_branch, remote=remote
    )
    if missing is not None:
        return missing
    env = with_forge_token(git_env_non_interactive(), forge, credential.token) | identity.env
    from teatree.core.push.opening_merge import OpeningMerge

    opening = OpeningMerge.made(repo_path, resolved_branch, identity.merge_from if identity.alone_opens else "")
    judged, hooks = (
        (resolved_branch, opening.refused)
        if opening.refused
        else _judged(sending, opening.branch, env=env, token=credential.token, waived=gates_waived)
    )
    attempt = _PushAttempt(forge=sending, branch=judged, env=env, credential=credential, gate_notes=hooks.detail)
    if hooks.failure:
        opening.take_back()
        return attempt.refused(hooks)
    if identity.alone_opens:
        held, judged, opening = opening.held_after_checks(judged)
        identity, attempt = identity.held(held), replace(attempt, branch=judged)
    if publication is not None:
        publication.expect_commit(judged.commit)
    outcome = _sent(attempt, hooks, identity.options, ship_opens_pr=ship_opens_pr)
    if not outcome.ok:
        opening.take_back()
    return replace(outcome, push_only_hold=identity.push_only_hold, opening_merge=opening.merged)


def _sent(attempt: _PushAttempt, hooks: _PushVerdict, words: tuple[str, ...], *, ship_opens_pr: bool) -> PushOutcome:
    attempt.env.pop(SHIP_PUSH_ENV, None)
    if ship_opens_pr:
        attempt.env[SHIP_PUSH_ENV] = "1"
    oom_kills_before = cgroup_v2_oom_kills()
    try:
        result = push_judged(
            attempt.forge,
            attempt.branch,
            options=(hooks.push_option, *(f"--push-option={word}" for word in words)),
            execution=PushExecution(
                hooks=Hooks.RAN_ELSEWHERE if hooks.hooks_judged_elsewhere else None,
                env=attempt.env,
                timeout=PUSH_TIMEOUT_SECONDS,
            ),
        )
    except TimeoutExpired:
        return _push_timeout_outcome(attempt)
    return _landed(attempt, result, oom_kills_before=oom_kills_before)


def _push_identity(
    sending: ForgeGit, forge: str, branch: BranchRef, publication: PushPublication | None, *, opens: str
) -> _PushIdentity | PushOutcome:
    if publication is not None:
        return _PushIdentity(publication.credential)
    repo_path, remote = sending.checkout, sending.remote
    credential = resolve_forge_credential(repo_path, forge)
    try:
        hooks = (registered.push_lane for registered in overlay_loader.get_all_overlays().values())
        push_lane = next(filter(None, hooks), None)
    except ImproperlyConfigured:
        unreadable = _PushVerdict(
            _PushFailure.CREDENTIAL, "refuse: the overlay registry is unreadable, so the push identity cannot be chosen"
        )
        return _refusal(unreadable, branch=branch, remote=remote, credential=credential)
    lane = None if push_lane is None else push_lane(repo_path, forge, remote, opens)
    if lane is None:
        return _PushIdentity(credential)
    state = ForgeTokenState.TOKEN if lane.token else ForgeTokenState.UNSET
    return _PushIdentity(
        replace(credential, token=lane.token, state=state, detail=lane.detail),
        lane.env,
        lane.push_options,
        ladder_chose=True,
        push_only_hold=lane.push_only_hold,
        merge_from=lane.merge_from,
    )


def _judged(
    sending: ForgeGit, branch: BranchRef, *, env: dict[str, str], token: str, waived: bool
) -> tuple[BranchRef, _PushVerdict]:
    """The factory's commits re-signed, then the tip read once: every check after it judges that one commit.

    Every check reaches the remote through *sending*, bound to the one address the push was judged on.
    """
    from teatree.core.push.onto_approved_head import onto_approved_head_refusal

    if branch.commit and (moved := branch.moved_refusal(sending.checkout)):
        return branch, _PushVerdict(_PushFailure.CONFIG, moved)
    if held := onto_approved_head_refusal(sending, branch, env=env):
        return branch, _PushVerdict(_PushFailure.GATE_REFUSED, held)
    commits = NewCommits.listed(sending, branch.tip_source, env=env)
    if (resigned := commits.resign()).failure:
        return branch, resigned
    judged = branch if branch.commit else branch.pinned(local_tip(repo=sending.checkout, ref=branch.tip_source))
    if (verdict := commits.verdict(judged.commit, token=token)).failure:
        return judged, verdict
    return judged, hooks_verdict(sending, resolved_branch=judged, gates_waived=waived)


def _landed(attempt: _PushAttempt, result: JudgedPush | PushRefusal, *, oom_kills_before: int | None) -> PushOutcome:
    if isinstance(result, PushRefusal):
        return attempt.refused(_PushVerdict(result.failure, result.detail))
    process = result.process
    if process.returncode:
        refused = _GitPushError.of(
            process, repo=attempt.repo, credential=attempt.credential, oom_kills_before=oom_kills_before
        )
        return attempt.refused(refused.verdict)
    if (overlay_sandbox := sandbox()) is not None:
        overlay_sandbox.push_seam().push_landed(attempt.repo, branch=attempt.branch, sha=result.verified_sha)
    return attempt.landed(result.verified_sha, (process.stderr or process.stdout).strip())


__all__ = [
    "PUSH_TIMEOUT_SECONDS",
    "REDACTION",
    "SHIP_PUSH_ENV",
    "VERIFY_TIMEOUT_SECONDS",
    "ObservedRemoteRef",
    "PushOutcome",
    "PushReport",
    "forge_write_env",
    "push_branch",
    "resolve_forge_credential",
    "scrub_token",
]
