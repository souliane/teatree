"""Which credential a remote's MRs are authored under — keyed on the REPO, not on the caller.

A repo may be set up with two identities: a bot account writes its merge requests and a person
reviews them (:meth:`OverlayConfig.get_gitlab_token_for_remote`). Read off the AMBIENT overlay
alone, one repo would answer a different author per ``t3 <overlay>`` prefix.

Reading the declaration off EVERY registered overlay makes the authoring identity a property of
the remote, so every entrypoint resolves the same one and the identity stops depending on which
command someone happened to type. Two overlays declaring DIFFERENT credentials for one remote is
a configuration conflict, raised rather than guessed through.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.identity_wiring import (
    AuthoringIdentity,
    IdentityFault,
    authoring_identity_fault,
    classify_authoring_identity,
    unapprovable_author_fault,
)
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_all_overlays, get_overlay
from teatree.utils import git

logger = logging.getLogger(__name__)


class AuthenticatedHost(Protocol):
    """The one thing the pre-create gate needs of a code host: who it authenticates as."""

    def current_user(self) -> str: ...  # pragma: no branch


@dataclass(frozen=True, slots=True)
class DeclaredAuthor:
    """The overlay that declares a non-owner author for a remote, and the credential it names."""

    overlay: str
    token: str


class UnapprovableAuthorError(RuntimeError):
    """An MR opened under the credential in hand would be one its own author can never approve."""


class AmbiguousAuthoringCredentialError(UnapprovableAuthorError):
    """Two registered overlays declare DIFFERENT non-owner credentials for one remote."""


@dataclass(frozen=True, slots=True)
class RemoteAuthoring:
    """What the registered overlays collectively say about one remote's author.

    ``unreachable_in`` is the half an ambient-only read cannot see: an overlay OTHER than the
    caller's declares a non-owner author for this remote and its credential does not resolve
    here, so the MR is refused and none is opened: a forge bars an author from approving their
    own MR, and the owner must not be that author.
    """

    declared: DeclaredAuthor | None
    unreachable_in: tuple[str, ...]


_declared_cache: dict[str, RemoteAuthoring] = {}

_NOTHING_DECLARED = RemoteAuthoring(declared=None, unreachable_in=())


def reset_authoring_credential_cache() -> None:
    """Drop the per-remote declaration memo — call when the overlay set or its secrets change."""
    _declared_cache.clear()


def overlay_authoring_for(remote: str) -> RemoteAuthoring:
    """What every REGISTERED overlay declares about *remote*'s author, memoized per remote."""
    if not remote:
        return _NOTHING_DECLARED
    if remote not in _declared_cache:
        _declared_cache[remote] = _scan_registered_overlays(remote)
    return _declared_cache[remote]


def _scan_registered_overlays(remote: str) -> RemoteAuthoring:
    by_token: dict[str, list[str]] = {}
    unreachable: list[str] = []
    for name, overlay in get_all_overlays().items():
        config = overlay.config
        identity = config.authoring_identity_on(remote)
        if identity is AuthoringIdentity.UNRESOLVABLE:
            unreachable.append(name)
        elif identity is AuthoringIdentity.DISTINCT:
            by_token.setdefault(config.get_gitlab_token_for_remote(remote), []).append(name)
    if len(by_token) > 1:
        conflicting = ", ".join(sorted(name for names in by_token.values() for name in names))
        msg = (
            f"overlays {conflicting} declare DIFFERENT non-owner credentials for {remote} — "
            f"refusing to guess which identity its MRs are authored under; scope the remote to "
            f"one credential in the overlays' configs"
        )
        raise AmbiguousAuthoringCredentialError(msg)
    declared = None
    if by_token:
        token, names = next(iter(by_token.items()))
        declared = DeclaredAuthor(overlay=min(names), token=token)
    return RemoteAuthoring(declared=declared, unreachable_in=tuple(sorted(unreachable)))


def _fault_text(fault: IdentityFault | None) -> str:
    return f"{fault.summary} Fix: {fault.remedy}" if fault is not None else ""


def _authoring_or_unread(remote: str, *, context: str) -> RemoteAuthoring:
    """*remote*'s authoring, degrading an unreadable overlay registry to "nothing declared".

    A venue with no Django app registry cannot enumerate overlays; that is a known state, not a
    conflict, so it falls back to the ambient answer. A genuine conflict still raises.
    """
    try:
        return overlay_authoring_for(remote)
    except AmbiguousAuthoringCredentialError:
        raise
    except Exception:  # noqa: BLE001 — an unreadable overlay registry degrades; it never blocks a push.
        logger.warning("could not enumerate overlays to resolve the author of %s — %s", remote, context)
        return _NOTHING_DECLARED


def _declared_or_none(remote: str, *, context: str) -> DeclaredAuthor | None:
    return _authoring_or_unread(remote, context=context).declared


@dataclass(frozen=True, slots=True)
class AuthoringCredential:
    """The token *remote*'s MRs are written under, or the named reason no safe one exists."""

    token: str
    refusal: str = ""


def authoring_credential_for_remote(remote: str, *, fallback: Callable[[], str]) -> AuthoringCredential:
    """The declared bot's credential for *remote*, else *fallback*'s answer; a refusal when the bot is unreachable.

    *fallback* is the owner's credential, and an MR it authors is one the forge bars the owner from
    approving, so a declared bot that does not resolve here is never answered with it.
    """
    authoring = _authoring_or_unread(remote, context="using the fallback credential")
    if authoring.declared is not None:
        return AuthoringCredential(authoring.declared.token)
    if authoring.unreachable_in:
        fault = authoring_identity_fault(remote=remote, identity=AuthoringIdentity.UNRESOLVABLE)
        return AuthoringCredential("", _fault_text(fault))
    return AuthoringCredential(fallback())


def gitlab_token_for_remote(config: OverlayConfig, remote: str) -> str:
    """The GitLab credential *remote* must be written under, whichever overlay is asking."""
    return authoring_credential_for_remote(remote, fallback=lambda: config.get_gitlab_token_for_remote(remote)).token


def authoring_identity_for_remote(remote: str, *, fallback: OverlayConfig) -> AuthoringIdentity:
    """Whose credential *remote*'s MRs are written under, asked of the repo rather than one overlay.

    The repo-keyed sibling of :meth:`OverlayConfig.authoring_identity_on`, which answers only for
    the overlay it is called on and so reports OWNER for a repo a DIFFERENT overlay declares —
    including when that overlay's declared credential is unreachable from this venue, the one
    state that silently turns every MR on the repo into one nobody can approve.
    """
    authoring = overlay_authoring_for(remote)
    if authoring.declared is not None:
        return AuthoringIdentity.DISTINCT
    if authoring.unreachable_in:
        return AuthoringIdentity.UNRESOLVABLE
    return classify_authoring_identity(
        owner_token=fallback.get_gitlab_token(), scoped_token=fallback.get_gitlab_token_for_remote(remote)
    )


def approver_identities() -> frozenset[str]:
    """The identities this deployment admits as approvers of its own MRs."""
    from teatree.config import effective_independent_reviewer_identities, get_effective_settings

    return effective_independent_reviewer_identities(get_effective_settings())


def unapprovable_author_refusal(host: AuthenticatedHost, remote: str) -> str:
    """The named reason an MR on *remote* must NOT be opened under the credential in hand, or ``""``.

    Scoped to remotes that DECLARE a non-owner author: an ordinary repo the owner authors themselves
    is never gated and its identity is never even read. On a declared one the authenticated user
    is read back and compared to the approver allowlist, because an MR its own author cannot
    approve is worth refusing before it exists rather than discovering at approval time.
    """
    if _declared_or_none(remote, context="leaving the create ungated") is None:
        return ""
    fault = unapprovable_author_fault(
        remote=remote, authenticated=_read_back_identity(host), approvers=approver_identities()
    )
    return _fault_text(fault)


def unresolvable_author_refusal(repo_path: str, *, overlay_config: OverlayConfig) -> str:
    """Why no code host could be built, when the cause is a DECLARED author that will not resolve.

    ``""`` when that is not the cause, so the caller keeps its generic message.

    A backend correctly declines to build a host on an empty scoped token rather than falling
    back to the overlay-wide one — but "no code host configured" names neither the cause nor the
    fix, so it reads as "no forge here" and the next move is a raw ``glab`` holding the OWNER's
    token. That MR is then unapprovable by its own author and has to be re-created, so the wrong
    path has to be loud.

    Never raises: one caller is the git pre-push hook, where an exception aborts the push itself,
    and a probe that cannot answer must leave the generic message in place.
    """
    try:
        remote = git.remote_url(repo=repo_path)
    except Exception:  # noqa: BLE001 — a pre-push hook must never raise; degrade to the generic message.
        logger.warning("could not read the remote of %s to resolve its declared author", repo_path)
        return ""
    return unresolvable_author_refusal_for_remote(remote, overlay_config=overlay_config)


def unresolvable_author_refusal_for_remote(remote: str, *, overlay_config: OverlayConfig) -> str:
    """The remote-keyed half of :func:`unresolvable_author_refusal`, for a repo with no local checkout."""
    if not remote:
        return ""
    try:
        fault = authoring_identity_fault(
            remote=remote, identity=authoring_identity_for_remote(remote, fallback=overlay_config)
        )
    except Exception:  # noqa: BLE001 — a pre-push hook must never raise; degrade to the generic message.
        logger.warning("could not resolve the declared authoring identity for %s", remote)
        return ""
    return _fault_text(fault)


def authorized_pr_host(
    host: CodeHostBackend | None,
    repo_path: str,
    *,
    generic: str = "no code host configured",
    overlay_name: str | None = None,
) -> CodeHostBackend | str:
    """*host*, or the named reason a PR on *repo_path* may not be opened with it.

    A ``str`` return is a refusal, surfaced BEFORE the create: a declared author this venue
    cannot act as, no configured credentials at all, or an author the forge would then bar from
    approving its own MR — after the create the only remedy for the latter is to close the MR
    and open another. *overlay_name* names the overlay whose author config explains a missing
    host; ``None`` reads the ambient one.
    """
    if host is None:
        return _no_host_refusal(repo_path, generic=generic, overlay_name=overlay_name)
    return unapprovable_author_refusal(host, git.remote_url(repo=repo_path)) or host


def _no_host_refusal(repo_path: str, *, generic: str, overlay_name: str | None) -> str:
    """The named unresolvable-author cause behind a missing host, or *generic*."""
    try:
        overlay_config = get_overlay(overlay_name).config
    except Exception:  # noqa: BLE001 — an unresolvable overlay leaves the generic message in place.
        return generic
    return unresolvable_author_refusal(repo_path, overlay_config=overlay_config) or generic


def _read_back_identity(host: AuthenticatedHost) -> str:
    """The forge username the credential in hand authenticates as, ``""`` when unreadable."""
    try:
        return str(host.current_user())
    except Exception:  # noqa: BLE001 — an unreadable identity is reported as a fault, never raised at the caller.
        logger.warning("could not read back the authenticated forge identity")
        return ""
