"""Open-PR probe shared by the orphan, teardown, and fast-push gates.

Three gates ask the forge the same question: "is there an OPEN PR/MR whose source is
this branch?" A probe that could not run (missing CLI, non-zero exit, unparsable JSON)
is not one that ran and found nothing. The two stay apart for a fail-closed caller,
which must BLOCK on "unknown" and CLEAR on "none": a reclaim gate, and the opening of a
new pull request.

:class:`PrProbe` answers the question ONCE with an explicit tri-state
(:attr:`PrProbeOutcome.FOUND` / :attr:`~PrProbeOutcome.NONE` /
:attr:`~PrProbeOutcome.UNKNOWN`). Each caller keeps its own posture by mapping the
tri-state through :meth:`PrProbe.url_or_empty` (collapse none+unknown) or
:meth:`PrProbe.url_or_none_on_unknown` (keep them apart, fail closed on unknown).
:func:`gitlab_cli_env` gives the read its login: a forge READ authenticates through the
same credential chain the writer path already resolves. A probe shelled without it comes
back UNKNOWN for every private repo, and a caller reading that as "no PR" refuses the
second push to a branch whose PR already exists. :func:`probe_open_pr` shells out to
nothing, because the deploy IMAGE declares no ``glab`` and a probe must not depend on a
binary only an operator's host bind mount happens to supply.
"""

import hashlib
import logging
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core.factory.report import ReportKind, clear, report
from teatree.core.overlay_loader import get_all_overlays
from teatree.forge_credentials import ForgeTokenState, resolve_repo_token
from teatree.utils import git_remote
from teatree.utils.env import environ
from teatree.utils.forge import FORGES, forge_from_remote
from teatree.utils.git_run import run_with_status

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)


def gitlab_cli_env(repo: str | Path = ".") -> dict[str, str] | None:
    """Return a GitLab-only environment with the owning overlay's routed token."""
    resolution = resolve_repo_token(str(repo), credential="gitlab_token")
    if resolution.state is not ForgeTokenState.TOKEN:
        return None
    env = dict(environ())
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env.pop("GLAB_CONFIG_DIR", None)
    env["GITLAB_TOKEN"] = resolution.token
    return env


class PrProbeOutcome(Enum):
    """The three distinguishable answers to "is an OPEN PR/MR backing this branch?"."""

    FOUND = auto()
    NONE = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class PrProbe:
    """The result of one open-PR probe: an outcome plus the URL when one was found."""

    outcome: PrProbeOutcome
    url: str = ""

    @classmethod
    def found(cls, url: str) -> "PrProbe":
        return cls(PrProbeOutcome.FOUND, url)

    @classmethod
    def none(cls) -> "PrProbe":
        return cls(PrProbeOutcome.NONE)

    @classmethod
    def unknown(cls) -> "PrProbe":
        return cls(PrProbeOutcome.UNKNOWN)

    @classmethod
    def of_url(cls, url: str) -> "PrProbe":
        return cls.found(url) if url else cls.none()

    @property
    def is_found(self) -> bool:
        return self.outcome is PrProbeOutcome.FOUND

    @property
    def is_unknown(self) -> bool:
        return self.outcome is PrProbeOutcome.UNKNOWN

    def url_or_empty(self) -> str:
        """FOUND → the URL; NONE and UNKNOWN both → ``""``.

        For callers that treat a failed probe the same as "no PR" because their
        reaction to both is identical — the orphan scan surfaces the branch either
        way — so the distinction would not change what they do.
        """
        return self.url if self.outcome is PrProbeOutcome.FOUND else ""

    def url_or_none_on_unknown(self) -> str | None:
        """FOUND → the URL; NONE → ``""``; UNKNOWN → ``None``.

        For fail-closed callers that must keep "found nothing" (safe to proceed)
        apart from "could not ask" (must refuse) — the open-PR teardown gate reads
        ``None`` as "refuse while it is unknown".
        """
        if self.outcome is PrProbeOutcome.UNKNOWN:
            return None
        return self.url


def find_open_pr_for_branch(repo_dir: str | Path, branch: str) -> PrProbe:
    """The OPEN PR/MR backing *branch* on the repo's forge, as an explicit tri-state.

    The forge is sniffed from ``origin`` via :func:`forge_from_remote`. A repo whose
    ``origin`` is not a recognised forge is :attr:`~PrProbeOutcome.NONE` (no forge,
    therefore no PR to find and nothing to protect), NOT unknown. A recognised forge
    without a transport would be :attr:`~PrProbeOutcome.UNKNOWN`: there is a PR to protect
    and no way to ask; both forges answer through their code host. An empty *branch* is also
    :attr:`~PrProbeOutcome.UNKNOWN` — there is nothing to probe, and a fail-closed
    caller must not read that as "no PR".

    The remote read itself must tell "unreadable repo" apart from "readable repo,
    unrecognised host": ``git remote get-url`` failing (not a git repo, no
    ``origin``, a corrupted ``.git``) is :attr:`~PrProbeOutcome.UNKNOWN` — there is
    a PR to protect and no way to ask — never :attr:`~PrProbeOutcome.NONE`, which
    would tell a fail-closed teardown gate "nothing to protect" on a repo it
    simply could not read.
    """
    if not branch:
        return PrProbe.unknown()
    origin = _origin_url(repo_dir)
    if origin is None:
        record_open_pr_read(repo_dir, complete=False, remote="")
        return PrProbe.unknown()
    kind = forge_from_remote(origin)
    if kind in FORGES:
        return probe_open_pr(repo_dir, branch)
    if kind:
        logger.warning("open-PR probe has no transport for the %s repo %s — unknown", kind, repo_dir)
        return PrProbe.unknown()
    record_open_pr_read(repo_dir, complete=True, remote=origin)
    return PrProbe.none()


def forge_for_repo(repo_dir: str | Path) -> str | None:
    """Return the forge owning ``origin``; ``None`` means the remote was unreadable."""
    remote = _origin_url(repo_dir)
    return None if remote is None else forge_from_remote(remote)


def _origin_url(repo_dir: str | Path) -> str | None:
    try:
        remote = run_with_status(repo=str(repo_dir), args=["remote", "get-url", "origin"])
    except OSError:
        return None
    return None if remote.returncode else remote.stdout.strip() or None


def probe_open_pr(repo_dir: str | Path, branch: str) -> PrProbe:
    """The tri-state open-PR probe for a repo on either forge, over its code host's HTTP API.

    Shells out to nothing, because the deploy IMAGE declares no ``glab`` (the image's
    Dockerfile): a role may only shell out to a tool the image carries. A ``glab`` that
    one operator's host happens to bind-mount would make the answer depend on that host.
    Over HTTP this arm answers the same everywhere, on the token the overlay picks for
    that remote.

    Any failure below is UNKNOWN, including one raised while BUILDING the backend: this
    runs inside the git pre-push hook, where an exception would abort the push itself.
    """
    if not branch:
        return PrProbe.unknown()
    try:
        try:
            hooks = (registered.branch_index for registered in get_all_overlays().values())
            branch_index = next(filter(None, hooks), None)
        except ImproperlyConfigured:
            branch_index = None
        if branch_index is not None and (probe := branch_index.open_pr(repo_dir, branch)) is not None:
            return probe
        url = _open_pr_url(repo_dir, branch)
    except Exception:  # noqa: BLE001 — the probe runs in a pre-push hook and must never raise into it.
        logger.warning("open-PR probe could not build a code host for %s — unknown", repo_dir)
        record_open_pr_read(repo_dir, complete=False)
        return PrProbe.unknown()
    return PrProbe.unknown() if url is None else PrProbe.of_url(url)


def _open_pr_url(repo_dir: str | Path, branch: str) -> str | None:
    """The repo's own code host answering ``fetch_open_pr_url_for_branch``, or ``None``.

    Reached through :func:`~teatree.core.backend_factory.code_host_for_repo_from_overlay`
    — the sanctioned core↔backends bridge — so ``teatree.core`` never names a concrete
    forge backend (``tach`` enforces that boundary) AND the read authenticates with the
    token the overlay picks FOR THIS REMOTE. That second property matters: a repo whose
    MRs are authored under a scoped bot credential is then probed with the same
    credential that would create the MR, rather than whatever ambient token happened to
    be in the environment.

    ``None`` (no host configured) is UNKNOWN, never "no PR" — a fail-closed caller must
    not read an unresolvable credential as verified absence. The import is deferred
    because ``backend_factory`` pulls Django in at import time and this probe runs
    inside the git pre-push hook.
    """
    from teatree.core.backend_factory import code_host_for_repo_from_overlay

    host = code_host_for_repo_from_overlay(str(repo_dir))
    return read_open_pr_url(host, repo=str(repo_dir), branch=branch)


def read_open_pr_url(
    host: "CodeHostBackend | None", *, repo: str, branch: str, remote: str | None = None
) -> str | None:
    checkout = repo if remote is None else None
    origin = (_origin_url(repo) or "") if remote is None else remote
    url = None if host is None or not origin else host.fetch_open_pr_url_for_branch(repo=repo, branch=branch)
    if url and not url.strip():
        url = None
    record_open_pr_read(checkout, remote=origin, complete=url is not None)
    return url


def record_open_pr_read(checkout: str | Path | None, *, complete: bool, remote: str | None = None) -> None:
    if remote is None and checkout is not None:
        remote = _origin_url(checkout)
    origin = remote or ""
    kind = ReportKind.FORGE_PR_UNREADABLE
    if checkout is not None:
        path = str(Path(checkout).resolve())
        subject = f"checkout:{hashlib.sha256(path.encode()).hexdigest()[:20]}"
        if origin:
            clear(kind, subject=subject)
        else:
            report(kind, subject=subject, display_subject=path)
    _record_repository_notice(kind, origin, recovered=complete)


def record_pr_authoring_check(remote: str, *, ready: bool) -> None:
    _record_repository_notice(ReportKind.FORGE_PR_AUTHORING_UNAVAILABLE, remote, recovered=ready)


def _record_repository_notice(kind: ReportKind, remote: str, *, recovered: bool) -> None:
    if (hostname := git_remote.host_from_remote(remote)) and (slug := git_remote.slug_from_remote(remote)):
        settle = clear if recovered else report
        settle(kind, subject=f"{hostname}/{slug}")
