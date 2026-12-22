"""Cross-instance work-claim mutex over forge refs (fleet-safety Stage 2).

Each installation has a durable :func:`teatree.instance_id.instance_id` and a
pre-dispatch forge read-back. This module is the MUTEX: N teatree instances (a laptop, a
headless box) coordinating on the SAME forge repo can never double-claim one work item.

The primitive is a **git ref update as a server-side compare-and-swap**. A claim
lives at ``refs/teatree/claims/<slug>`` on the forge remote:

*   ``acquire`` creates the ref with a plain (non-force) push. The receive-pack
    ref transaction rejects the push when the ref already exists and the pushed
    commit is not a fast-forward — and every claim commit carries a random nonce,
    so two claimants never compute the same sha and an existing ref is never a
    fast-forward of a rival's fresh commit. Exactly one create wins.
*   ``heartbeat`` / ``steal_if_expired`` re-point the ref with
    ``git push --force-with-lease=<ref>:<observed-sha>`` — a CAS against the value
    the caller observed. The first CAS lands; every rival CAS carries a now-stale
    expected value and is rejected server-side. Exactly one steal wins.

The commit the ref points at is the CAS token: its sha changes on every heartbeat
and every steal, so a re-point lands only against the value its writer observed.
Every claim commit's only parent is the root of the default branch ``origin``
advertises, read from the tip ``origin`` holds with replace refs ignored, and its
tree is that root's tree, so it adds nothing ``origin`` lacks beyond its record
(the message).
Each claim tenure carries a random ``lineage`` that :func:`acquire` or
:func:`steal_if_expired` mints and every :func:`heartbeat` writes forward. WHO
holds the claim is the (``instance_id``, ``lineage``) pair in the tip's claim
record (:func:`read_tip`), so a stolen-from instance reads another tenure and
stands down, while a heartbeat whose new sha its writer never recorded still
reads as its own.

No new database: the forge that owns the work domain (issues, branches, PRs) is
the same server that arbitrates the claim, so the mutex is consistent with the
work it guards by construction. The module is deliberately Django-free — it uses
only :mod:`teatree.utils.run` (the sanctioned subprocess boundary) and the git
helpers built on it, :func:`teatree.instance_id.instance_id`, and the stdlib — so a claim race can be
exercised by real subprocesses without booting Django.

Zero footprint: every object git writes for a claim operation — the throwaway
claim commit, any of ``origin``'s default branch the clone lacks, and the rival
commit an expiry probe fetches to read its metadata — is routed into an
EPHEMERAL object directory (:func:`_ephemeral_odb`) that is
deleted when the operation ends. Where runs write the checkouts, every claim git runs in the repository's copy
(:class:`~teatree.utils.git_forge.ForgeGit`), never in the clone, which then only names the remote's address.
The remote ref is the claim's only durable home,
so nothing local is needed after the push, and the clone teatree pushes from stays
byte-identical. There is therefore nothing to prune, and no pruning pass that could
drop a live claim.
"""

import contextlib
import hashlib
import json
import re
import tempfile
import time
import uuid
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from teatree.core.fleet.claim_record import ClaimMeta, is_expired, new_meta, parse_meta
from teatree.instance_id import instance_id
from teatree.utils.default_tip import listed_default
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import REMOTE, ForgeGit
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.run import CompletedProcess, TimeoutExpired, redact_secrets

_REF_PREFIX = "refs/teatree/claims"
_READ_ATTEMPTS = 2
#: Above the privacy gate's own 120 s remote listing, so only a stuck hook or a stalled remote reaches it.
_GIT_TIMEOUT_SECONDS = 300.0
#: Every fetch lands in the throwaway object dir, so none may write a ref (FETCH_HEAD, a tracking ref or a tag).
_FETCH_INTO_SCOPE = ("-c", "gc.auto=0", "fetch", "--no-write-fetch-head", "--no-tags", "--refmap=")
#: ``wire.resolve_claim_repo`` only hands out a clone whose origin hosts the work item.
_ORIGIN = "origin"


#: A claim not re-affirmed by a ``heartbeat`` within this window is considered
#: abandoned — a surviving instance may ``steal_if_expired`` it. Sized well ABOVE
#: the heartbeat cadence: the in-flight heartbeat sweep runs on the issue-implementer
#: tick (default 1h), so at 4h a live claim is re-affirmed about 4 times per TTL and
#: can never lapse mid-dispatch; a genuinely crashed holder is reclaimable ~4h after
#: its last heartbeat. (``teatree.core.fleet.wire.heartbeat_inflight_claims`` drives the beat.)
DEFAULT_TTL_SECONDS = 14400.0

# The commit that carries the claim metadata is authored under a fixed, repo-
# independent identity so ``commit-tree`` never depends on the local repo's
# ``user.*`` config being set.
# A GitHub noreply address, so the claim commit carries no personal author email.
_CLAIM_IDENTITY = (
    "-c",
    "user.name=teatree-fleet-claim",
    "-c",
    "user.email=teatree-fleet-claim@users.noreply.github.com",  # privacy-scan:allow GitHub noreply claim identity
)

_NO_ENV: Mapping[str, str] = MappingProxyType({})

_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


class FleetClaimUnavailableError(RuntimeError):
    """The claim ref infrastructure could not be reached.

    Raised when a git command that MUST reach the remote (``ls-remote``,
    ``fetch``) fails for a non-CAS reason — the forge is offline, the remote is
    misconfigured, or auth is missing. A caller wiring the mutex in must treat
    this as *fail-safe*: do NOT claim / do NOT push under an unverifiable claim,
    and log loudly. It is deliberately distinct from a clean contended loss
    (``acquire``/``steal_if_expired`` returning ``None``), which is a normal race
    outcome, not an outage. Named with the ``Error`` suffix per the repo bar.
    """


@dataclass(frozen=True, slots=True)
class Claim:
    """A won claim — the ref name plus the sha its next heartbeat CASes against."""

    work_key: str
    ref: str
    #: The commit sha the ref points at — the CAS token a heartbeat re-points against.
    sha: str
    instance_id: str
    lineage: str
    claimed_at: float
    ttl_seconds: float


@dataclass(frozen=True, slots=True)
class ClaimTip:
    """The commit a claim ref points at, with its claim record (``None`` when unreadable)."""

    sha: str
    meta: ClaimMeta | None

    @property
    def holder(self) -> str:
        return str(self.meta.get("instance_id") or "") if self.meta else ""

    @property
    def lineage(self) -> str:
        value = self.meta.get("lineage") if self.meta else None
        return value if isinstance(value, str) else ""

    def held_by(self, instance: str, lineage: str) -> bool:
        return bool(instance) and bool(lineage) and self.holder == instance and self.lineage == lineage


@dataclass(frozen=True, slots=True)
class ClaimLost:
    """A ``heartbeat`` outcome: the CAS failed because the claim was stolen.

    ``observed_sha`` is what the ref points at now (a rival's fencing token, or
    ``""`` if the ref was deleted), distinct from the ``expected_sha`` the caller
    still held.
    """

    work_key: str
    ref: str
    expected_sha: str
    observed_sha: str


def claim_ref(work_key: str) -> str:
    """The ref path for *work_key* — a readable slug plus a stable hash suffix.

    The hash makes the ref collision-free and always-valid even when two
    different work keys sanitize to the same slug (or a key sanitizes to empty).
    """
    if not work_key:
        msg = "work_key must be non-empty"
        raise ValueError(msg)
    digest = hashlib.sha256(work_key.encode("utf-8")).hexdigest()[:16]
    slug = _SLUG_RE.sub("-", work_key).strip("-")[:60].strip("-")
    return f"{_REF_PREFIX}/{slug}-{digest}" if slug else f"{_REF_PREFIX}/{digest}"


def acquire(
    work_key: str,
    *,
    repo: str = ".",
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    now: float | None = None,
    extra_env: Mapping[str, str] = _NO_ENV,
) -> Claim | None:
    """Create the claim ref for *work_key*, or return ``None`` if already held.

    Returns a :class:`Claim` when this instance created the ref (won the mutex),
    ``None`` when the ref already exists (someone else holds it — a live holder,
    or an expired one to be reclaimed via :func:`steal_if_expired`). Raises
    :class:`FleetClaimUnavailableError` when the remote is unreachable or refuses
    the push, carrying git's output with every *extra_env* value redacted.
    """
    ref = claim_ref(work_key)
    ts = _resolve_now(now)
    inst = instance_id()
    lineage = uuid.uuid4().hex
    with _ephemeral_odb(repo, _ORIGIN, extra_env) as scope:
        sha = _write_claim_commit(scope, new_meta(work_key, inst, ts, ttl_seconds, lineage=lineage))
        push = _try_create(scope, sha, ref)
    if push.returncode == 0:
        return Claim(
            work_key=work_key,
            ref=ref,
            sha=sha,
            instance_id=inst,
            lineage=lineage,
            claimed_at=ts,
            ttl_seconds=ttl_seconds,
        )
    # The create failed. A present ref means a rival holds it (a normal loss);
    # an absent ref means the push failed for an infra/permission reason.
    if _ls_remote_sha(repo, ref, extra_env):
        return None
    msg = f"claim push for {ref} was refused and the ref is absent: {_redacted_output(push, extra_env)}"
    raise FleetClaimUnavailableError(msg)


def steal_if_expired(
    work_key: str,
    *,
    repo: str = ".",
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    now: float | None = None,
    extra_env: Mapping[str, str] = _NO_ENV,
) -> Claim | None:
    """Reclaim an EXPIRED claim via CAS against the expired sha; else ``None``.

    ``None`` when the ref is absent (nothing to steal — use :func:`acquire`), the
    holder is still live, or a concurrent stealer's CAS won the race (this
    instance's CAS carried a now-stale expected value and was rejected
    server-side). A refused push that leaves the ref unchanged raises
    :class:`FleetClaimUnavailableError`. Exactly one stealer wins under contention.
    """
    ref = claim_ref(work_key)
    ts = _resolve_now(now)
    tip = read_tip(work_key, repo=repo, extra_env=extra_env)
    if tip is None or not is_expired(tip.meta, ts):
        return None
    inst = instance_id()
    lineage = uuid.uuid4().hex
    with _ephemeral_odb(repo, _ORIGIN, extra_env) as scope:
        new_sha = _write_claim_commit(scope, new_meta(work_key, inst, ts, ttl_seconds, lineage=lineage))
        push = _cas(scope, ref, old_sha=tip.sha, new_sha=new_sha)
    if push.returncode == 0:
        return Claim(
            work_key=work_key,
            ref=ref,
            sha=new_sha,
            instance_id=inst,
            lineage=lineage,
            claimed_at=ts,
            ttl_seconds=ttl_seconds,
        )
    if _ls_remote_sha(repo, ref, extra_env) == tip.sha:
        msg = f"claim steal push for {ref} was refused and the ref is unchanged: {_redacted_output(push, extra_env)}"
        raise FleetClaimUnavailableError(msg)
    return None


def heartbeat(
    claim: Claim,
    *,
    repo: str = ".",
    now: float | None = None,
    extra_env: Mapping[str, str] = _NO_ENV,
) -> Claim | ClaimLost:
    """Re-point the ref to a fresh commit via CAS against the caller's OWN sha.

    Returns the refreshed :class:`Claim` when the CAS lands. A failed CAS reads the
    tip back, mirroring :func:`acquire`: a ref still on ``claim.sha`` (a hook or a
    permission blip refused the push) raises :class:`FleetClaimUnavailableError` so
    the caller retries next tick; a tip carrying ``claim.instance_id`` and
    ``claim.lineage`` is this tenure's own unrecorded write and is adopted (a
    pre-lineage claim adopts nothing); any other tip, or a deleted ref, is
    :class:`ClaimLost`. The CAS is against ``claim.sha``, so a heartbeat can never
    clobber a rival's steal.
    """
    ts = _resolve_now(now)
    with _ephemeral_odb(repo, _ORIGIN, extra_env) as scope:
        meta = new_meta(claim.work_key, claim.instance_id, ts, claim.ttl_seconds, lineage=claim.lineage)
        new_sha = _write_claim_commit(scope, meta)
        push = _cas(scope, claim.ref, old_sha=claim.sha, new_sha=new_sha)
    if push.returncode == 0:
        return replace(claim, sha=new_sha, claimed_at=ts)
    tip = read_tip(claim.work_key, repo=repo, extra_env=extra_env)
    observed = tip.sha if tip else ""
    if observed == claim.sha:
        refusal = _redacted_output(push, extra_env)
        msg = f"heartbeat push for {claim.ref} was refused and the ref still holds our sha: {refusal}"
        raise FleetClaimUnavailableError(msg)
    if tip and tip.held_by(claim.instance_id, claim.lineage):
        return replace(claim, sha=tip.sha)
    return ClaimLost(
        work_key=claim.work_key,
        ref=claim.ref,
        expected_sha=claim.sha,
        observed_sha=observed,
    )


def release(claim: Claim, *, repo: str = ".", extra_env: Mapping[str, str] = _NO_ENV) -> None:
    """Best-effort delete of the claim ref, CAS-guarded against ``claim.sha``.

    The delete is a ``--force-with-lease`` against this instance's own sha, so a
    stale release (the claim was already stolen) is a no-op that never removes a
    rival's live claim. Every failure is swallowed — releasing is advisory
    cleanup; the TTL is the real backstop.
    """
    with contextlib.suppress(Exception):
        _cas_delete(repo, claim.ref, old_sha=claim.sha, extra_env=extra_env)


def read_tip(work_key: str, *, repo: str = ".", extra_env: Mapping[str, str] = _NO_ENV) -> ClaimTip | None:
    """The commit *work_key*'s claim ref points at and its claim record, or ``None`` when the ref is absent.

    The fetched tip must match the listing before its record can establish ownership. A failed
    read lists the ref again to check for deletion or movement. :class:`FleetClaimUnavailableError`
    identifies a failed step, and an unparseable commit message gives ``meta=None``.
    """
    ref = claim_ref(work_key)
    sha = _ls_remote_sha(repo, ref, extra_env)
    if not sha:
        return None
    for _attempt in range(_READ_ATTEMPTS):
        try:
            record = _fetch_record(repo, ref, sha, extra_env)
        except FleetClaimUnavailableError:
            observed = _ls_remote_sha(repo, ref, extra_env)
            if not observed:
                return None
            if observed == sha:
                raise
            sha = observed
        else:
            return ClaimTip(sha=sha, meta=parse_meta(record))
    msg = f"could not read the fleet claim record at {ref}: the ref kept moving"
    raise FleetClaimUnavailableError(msg)


def _fetch_record(repo: str, ref: str, sha: str, extra_env: Mapping[str, str]) -> str:
    with _ephemeral_odb(repo, _ORIGIN, extra_env) as scope:
        fetch = _git(
            repo,
            [*_FETCH_INTO_SCOPE, "--dry-run", "--porcelain", "--no-recurse-submodules", REMOTE, ref],
            env=scope.env,
        )
        if fetch.returncode != 0:
            msg = f"could not fetch the fleet claim record at {ref}: {_redacted_output(fetch, extra_env)}"
            raise FleetClaimUnavailableError(msg)
        # A dry-run fetch reports the tip without updating FETCH_HEAD.
        if fetch.stdout.split()[2:] != [sha, "FETCH_HEAD"]:
            msg = f"could not confirm the fetched tip of the fleet claim ref {ref} at {sha}"
            raise FleetClaimUnavailableError(msg)
        read = _git(repo, ["log", "-1", "--format=%B", sha], env=scope.env)
        if read.returncode != 0:
            msg = f"could not read the fleet claim record at {ref}: {_redacted_output(read, extra_env)}"
            raise FleetClaimUnavailableError(msg)
    return read.stdout


def _resolve_now(now: float | None) -> float:
    # Injectable wall clock: production passes nothing (real time); tests pass a
    # fixed epoch so TTL expiry is deterministic without sleeping. A cross-machine
    # claim needs an absolute wall clock, not a monotonic one.
    return time.time() if now is None else now


def _git(repo: str, args: Sequence[str], *, env: dict[str, str] | None = None) -> CompletedProcess[str]:
    # Every claim git call runs here and tolerates a non-zero exit (the caller inspects the returncode).
    # A replace ref would let a local rewrite stand in for the history origin holds, push hooks included.
    env = (env or git_env_non_interactive()) | {"GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        return ForgeGit(repo, _ORIGIN).run(args, env=env, timeout=_GIT_TIMEOUT_SECONDS)
    except TimeoutExpired as exc:
        shown = " ".join(args[: args.index("-m")] if "-m" in args else args)
        msg = f"`git {shown}` in {repo} did not finish within {_GIT_TIMEOUT_SECONDS:.0f}s"
        raise FleetClaimUnavailableError(msg) from exc


def _remote_env(extra_env: Mapping[str, str]) -> dict[str, str]:
    return git_env_non_interactive() | dict(extra_env)


def _redacted_output(result: CompletedProcess[str], extra_env: Mapping[str, str]) -> str:
    # A refusing pre-push hook reports on stdout; git's own refusal is on stderr.
    text = " ".join(f"{result.stdout} {result.stderr}".split())
    for secret in filter(None, extra_env.values()):
        text = text.replace(secret, "<redacted>")
    return redact_secrets(text) or f"git exited {result.returncode} with no output"


def _objects_dir(repo: str) -> str:
    result = _git(repo, ["rev-parse", "--git-path", "objects"])
    if result.returncode != 0:
        msg = f"cannot resolve the object directory of {repo} (not a git repo?)"
        raise FleetClaimUnavailableError(msg)
    # ``-C repo`` makes git's relative answer relative to *repo*; an absolute
    # answer (worktree, GIT_DIR-style layout) wins the join on its own.
    return str(Path(repo) / result.stdout.strip())


@dataclass(frozen=True, slots=True)
class _Scope:
    """One claim operation's clone, remote, and ephemeral-object-dir git env."""

    repo: str
    remote: str
    env: dict[str, str]
    extra_env: Mapping[str, str]


@contextlib.contextmanager
def _ephemeral_odb(repo: str, remote: str, extra_env: Mapping[str, str]) -> Generator[_Scope]:
    """A scope routing every object git WRITES during one claim op into a throwaway dir.

    The real object DB the claim's git reads — the clone's, or where runs write the checkouts its repository
    copy's, held for the whole operation — is attached as a read-only alternate: push and fetch negotiation walk
    local refs, which resolve only through it, so the scope reads everything it has and contributes nothing back.
    """
    env = _remote_env(extra_env)
    try:
        with ForgeGit(repo, _ORIGIN).held(), tempfile.TemporaryDirectory(prefix="t3-claim-odb-") as scratch:
            overrides = {
                "GIT_OBJECT_DIRECTORY": scratch,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": _objects_dir(repo),
            }
            yield _Scope(repo=repo, remote=remote, env=env | overrides, extra_env=extra_env)
    except MirrorRefusalError as exc:
        msg = f"the repository copy of {repo} could not be used for a claim: {exc}"
        raise FleetClaimUnavailableError(msg) from exc


def _remote_default_head(scope: _Scope) -> tuple[str, str]:
    listing = _git(scope.repo, ["ls-remote", "--symref", REMOTE, "HEAD"], env=scope.env)
    if listing.returncode != 0:
        refusal = _redacted_output(listing, scope.extra_env)
        msg = f"ls-remote --symref {scope.remote} HEAD failed (remote unreachable): {refusal}"
        raise FleetClaimUnavailableError(msg)
    branch, tip = listed_default(listing.stdout)
    if not (branch and tip):
        msg = f"{scope.remote} advertises no default branch, so a claim commit has no root to descend from"
        raise FleetClaimUnavailableError(msg)
    return branch, tip


def _roots(scope: _Scope, tip: str) -> list[str]:
    result = _git(scope.repo, ["rev-list", "--max-parents=0", tip], env=scope.env)
    return result.stdout.split() if result.returncode == 0 else []


def _remote_default_root(scope: _Scope) -> str:
    # Read from the tip origin advertises, never a local tracking ref, which can name a history origin no longer holds.
    branch, tip = _remote_default_head(scope)
    roots = _roots(scope, tip)
    if not roots:
        _git(scope.repo, [*_FETCH_INTO_SCOPE, "--quiet", REMOTE, branch], env=scope.env)
        roots = _roots(scope, tip)
    if not roots:
        msg = f"cannot read the root of {scope.remote}'s {branch} at {tip}: the clone lacks it and fetching it failed"
        raise FleetClaimUnavailableError(msg)
    return roots[-1]


def _write_claim_commit(scope: _Scope, meta: ClaimMeta) -> str:
    # Any failure is a FleetClaimUnavailableError, the only error the wire's fail-safe catch handles.
    root = _remote_default_root(scope)
    message = json.dumps(meta, sort_keys=True)
    # The root's own tree makes the commit's patch empty: it carries nothing but its record.
    args = [*_CLAIM_IDENTITY, "commit-tree", f"{root}^{{tree}}", "-p", root, "-m", message]
    written = _git(scope.repo, args, env=scope.env)
    if written.returncode != 0:
        msg = f"cannot write the claim commit in {scope.repo} (local git failure)"
        raise FleetClaimUnavailableError(msg)
    return written.stdout.strip()


def _record(argv: list[str], ref: str, *, carries_no_file: bool) -> Sequence[str]:
    """A claim push says it records no file change, checked, only to a claim ref; anything else keeps its hooks."""
    return Hooks.RECORD_ONLY.on(argv) if ref.startswith(f"{_REF_PREFIX}/") and carries_no_file else argv


def _on_the_root_tree(scope: _Scope, sha: str) -> bool:
    """Whether *sha*'s one parent is a root commit and *sha* carries that root's own tree, so its patch is empty."""
    shown = _git(scope.repo, ["log", "-1", "--format=%T %P", sha], env=scope.env)
    match shown.stdout.split() if shown.returncode == 0 else []:
        case [tree, parent]:
            root = _git(scope.repo, ["log", "-1", "--format=%T %P", parent], env=scope.env)
            return root.returncode == 0 and root.stdout.split() == [tree]
        case _:
            return False


def _try_create(scope: _Scope, sha: str, ref: str) -> CompletedProcess[str]:
    # Assumes each claim commit is unique (the nonce in new_meta) and that its only
    # ancestor is the default branch's root, which no claim ref holds: so an existing
    # ref is never a fast-forward of this fresh commit, and a plain push succeeds ONLY
    # as a create — an idempotent "already there" success (two claimants, one sha)
    # cannot occur.
    argv = ["push", REMOTE, f"{sha}:{ref}"]
    return _git(scope.repo, _record(argv, ref, carries_no_file=_on_the_root_tree(scope, sha)), env=scope.env)


def _cas(scope: _Scope, ref: str, *, old_sha: str, new_sha: str) -> CompletedProcess[str]:
    argv = ["push", f"--force-with-lease={ref}:{old_sha}", REMOTE, f"{new_sha}:{ref}"]
    return _git(scope.repo, _record(argv, ref, carries_no_file=_on_the_root_tree(scope, new_sha)), env=scope.env)


def _cas_delete(repo: str, ref: str, *, old_sha: str, extra_env: Mapping[str, str]) -> bool:
    argv = ["push", f"--force-with-lease={ref}:{old_sha}", REMOTE, f":{ref}"]
    return _git(repo, _record(argv, ref, carries_no_file=True), env=_remote_env(extra_env)).returncode == 0


def _ls_remote_sha(repo: str, ref: str, extra_env: Mapping[str, str]) -> str:
    result = _git(repo, ["ls-remote", REMOTE, ref], env=_remote_env(extra_env))
    if result.returncode != 0:
        msg = f"could not list the fleet claim ref {ref}: {_redacted_output(result, extra_env)}"
        raise FleetClaimUnavailableError(msg)
    line = result.stdout.strip()
    return line.split()[0] if line else ""
