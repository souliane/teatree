"""Backend loader — selects code-host and messaging implementations per overlay.

The loader is the only place that branches on platform. Caller code consumes
:class:`teatree.core.backend_protocols.CodeHostBackend` and
:class:`teatree.core.backend_protocols.MessagingBackend` uniformly; the choice of
GitHub vs GitLab and Slack vs Noop is encoded on ``OverlayBase.config``.
"""

import logging
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.ci import GitLabCIService
from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.backend_protocols import (
    BackendResolutionError,
    CIService,
    CodeHostBackend,
    MessagingBackend,
    PrOpenState,
)
from teatree.core.backend_registry import (
    SlackScopePinConflictError,
    resolve_slack_owner_dm_only,
    slack_owner_dm_only_pinned,
)
from teatree.core.intake.queue_order import project_board
from teatree.core.messaging_tokens import diagnose_configured_ref, resolve_overlay_messaging_tokens
from teatree.utils import git
from teatree.utils.command_redaction import scrub
from teatree.utils.forge import GITLAB_API_URL, forge_from_remote, forges_read
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def _github_host(overlay: "OverlayBase") -> CodeHostBackend | None:
    from teatree.backends.github import GitHubCodeHost

    token = overlay.config.get_github_token()
    return GitHubCodeHost(token=token, board=project_board(overlay.config)) if token else None


def _gitlab_host(overlay: "OverlayBase") -> CodeHostBackend | None:
    token = overlay.config.get_gitlab_token()
    return GitLabCodeHost(token=token, base_url=overlay.config.gitlab_url) if token else None


def _github_app_reader(remote: str) -> CodeHostBackend | None:
    """With no bot token mounted, a reading host on the App's published read token for *remote*'s owner, if any."""
    from teatree.backends.github import GitHubCodeHost
    from teatree.backends.github.read_token import app_read_token

    token = app_read_token(slug_from_remote(remote)) if remote else ""
    return GitHubCodeHost(token=token) if token else None


_HOSTS = {"github": _github_host, "gitlab": _gitlab_host}


def _forges(overlay: "OverlayBase") -> tuple[str, ...]:
    return forges_read(overlay.config.code_host)


def get_code_host(overlay: "OverlayBase") -> CodeHostBackend | None:
    """The first host :func:`get_code_hosts` scans, so the one-host and the every-host callers agree."""
    return next((host for forge in _forges(overlay) if (host := _HOSTS[forge](overlay)) is not None), None)


def get_code_hosts(overlay: "OverlayBase") -> list[CodeHostBackend]:
    """Every host whose token resolves: the pinned forge alone, or GitLab then GitHub when none is pinned."""
    return [host for forge in _forges(overlay) if (host := _HOSTS[forge](overlay)) is not None]


def _host_backend(overlay: "OverlayBase", forge: str, remote: str) -> CodeHostBackend | None:
    """Build the backend for a resolved *forge*, or ``None`` when unauthenticated.

    *remote* scopes the credential to the repo being acted
    on rather than answering with one token everywhere — the AUTHORING credential
    specifically, which is the one the forge then bars from approving. The review-note
    surface deliberately reads the overlay-wide OWNER credential instead
    (:func:`teatree.cli.review.forge_target.read_token`); approvals read no stored
    token and act through the consenting operator's own grant.

    The scoping is resolved from the REPO across every registered overlay
    (:func:`teatree.core.authoring_credential.gitlab_token_for_remote`), not from
    *overlay* alone: read off the ambient overlay, a repo answered a different
    identity per ``t3 <overlay>`` prefix, so a fixed-prefix entrypoint opened MRs
    under the owner — who is then barred from approving them. A GitHub remote reads the overlay's one GitHub token,
    else the App's published read token for its owner (reading only; a write takes ``code_host_for_writing``).
    """
    from teatree.core.authoring_credential import gitlab_token_for_remote

    if forge == "github":
        return _github_host(overlay) or _github_app_reader(remote)
    token = gitlab_token_for_remote(overlay.config, remote)
    return GitLabCodeHost(token=token, base_url=overlay.config.gitlab_url) if token else None


def get_code_host_for_url(overlay: "OverlayBase", issue_url: str) -> CodeHostBackend | None:
    """Return the code host matching *issue_url*'s domain, using *overlay*'s tokens.

    Unlike :func:`get_code_host` (which picks one platform per overlay),
    this resolves per-URL.
    """
    if ref := pr_ref_from_url(issue_url):
        return (
            _host_backend(overlay, ref.host_kind, issue_url)
            if ref.matches_configured_host(overlay.config.gitlab_url)
            else None
        )
    forge = forge_from_remote(issue_url)
    if not forge:
        return get_code_host(overlay)
    return _host_backend(overlay, forge, issue_url)


@dataclass(slots=True)
class CodeHostsByRepo:
    """One host per repository for a pass, so a host's response cache serves every URL of that repository."""

    overlay: "OverlayBase"
    _hosts: dict[str, CodeHostBackend | None] = field(default_factory=dict)

    def for_url(self, url: str) -> CodeHostBackend | None:
        parsed = urlparse(url)
        slug = slug_from_issue_or_pr_url(parsed.path)
        key = f"{parsed.netloc}/{slug}" if slug else url
        if key not in self._hosts:
            self._hosts[key] = get_code_host_for_url(self.overlay, url)
        return self._hosts[key]


def pr_open_state(pr_url: str) -> PrOpenState:
    """Live OPEN / MERGED / CLOSED state of the PR/MR at *pr_url*, per the forge.

    Resolves the per-URL code host with the owning overlay's credentials and reads
    :meth:`CodeHostBackend.get_pr_open_state`. Every indeterminate case — an empty
    URL, an unresolvable overlay or host, any transport error — collapses to
    :attr:`PrOpenState.UNKNOWN`, so a caller can never mistake a failed read for a
    definite verdict. Distinguishing MERGED from CLOSED is what lets the board
    reconcile advance a landed ticket while resolving an abandoned one.
    """
    if not pr_url:
        return PrOpenState.UNKNOWN
    from teatree.core.overlay_loader import get_overlay_for_url

    try:
        host = get_code_host_for_url(get_overlay_for_url(pr_url), pr_url)
        if host is None:
            return PrOpenState.UNKNOWN
        return host.get_pr_open_state(pr_url=pr_url)
    except Exception:
        logger.exception("Live-state check failed for %s", pr_url)
        return PrOpenState.UNKNOWN


def pr_is_merged_or_closed(pr_url: str) -> bool:
    """Whether the PR/MR at *pr_url* is provably MERGED or CLOSED.

    Fail-OPEN: only a *definite* MERGED/CLOSED returns ``True``; the UNKNOWN that
    :func:`pr_open_state` collapses every failure into returns ``False`` so a
    transient API hiccup never suppresses a downstream action.
    """
    return pr_open_state(pr_url) in {PrOpenState.MERGED, PrOpenState.CLOSED}


def get_code_host_for_repo(overlay: "OverlayBase", repo_path: str) -> CodeHostBackend | None:
    """Return the code host matching *repo_path*'s actual origin remote host.

    The forge is derived from where the repo physically lives — the
    ``origin`` remote URL — not from token-presence precedence.

    Raises :class:`BackendResolutionError` when the origin forge has no working
    credentials on the overlay — surfacing the mismatch BEFORE the PR-creation
    attempt instead of letting a raw forge error be the first signal.
    Falls back to :func:`get_code_host` (the overlay default) only when the
    repo has no origin remote / an unrecognised host.
    """
    remote = git.remote_url(repo=repo_path)
    forge = forge_from_remote(remote) if remote else ""
    if not forge:
        return get_code_host(overlay)
    backend = _host_backend(overlay, forge, remote)
    if backend is not None:
        return backend
    msg = (
        f"repo origin resolves to the {forge} forge ({scrub(remote)!r}) but the active "
        f"overlay has no {forge} credentials configured — cannot open a PR. "
        f"Configure a {forge} token for this overlay."
    )
    raise BackendResolutionError(msg)


def get_messaging(overlay: "OverlayBase") -> MessagingBackend:
    """Return the configured MessagingBackend for *overlay*.

    Default is :class:`NoopMessagingBackend` so callers always get a
    Protocol-conforming object — no per-call ``is None`` guards.

    The optional ``user_token_ref`` field on ``OverlayConfig`` points at a
    ``pass`` entry holding the human user's OAuth token (``xoxp-…``).  When
    set, ``SlackBotBackend`` authenticates reactions through that token so
    Slack-Connect externally-shared channels accept them — the bot token is
    rejected there by the workspace restriction policy.

    This is a loop construction path, so a malformed user token degrades to
    bot-only (``degrade_bad_user_token=True``) instead of raising: a
    Slack-only credential typo must never wedge merges, CI, or PR sweeps. An
    EMPTY bot token degrades the whole backend to noop for the same reason and
    one more: ``SlackBotBackend`` short-circuits every post to ``{}`` before any
    HTTP when it has no token, and the notify layer reads that empty body as a
    Slack refusal — reporting ``conversations.open ok:false`` and "no message ts"
    for a credential fault that never reached Slack. Noop is the truthful
    degradation, and it lets ``resolve_owner_dm_backend`` park the notification
    as recoverable instead of burning it on a fabricated API error.
    """
    choice = overlay.config.messaging_backend or "noop"
    if choice == "slack":
        tokens = resolve_overlay_messaging_tokens(overlay.config)
        if not tokens.bot:
            logger.warning(
                "messaging backend 'slack' resolved an EMPTY bot token (%s) — degrading to noop. %s",
                diagnose_configured_ref("slack_token_ref", overlay.config.slack_token_ref, suffix="-bot")
                or "no slack_token_ref configured; the overlay's get_slack_token() returned empty",
                "A DM cannot be delivered until the credential store resolves again.",
            )
            return NoopMessagingBackend()
        try:
            owner_dm_only = resolve_slack_owner_dm_only(
                overlay.config.slack_scope_profile,
                stored=lambda: overlay.config.registry_value("slack_scope_profile"),
            )
        except SlackScopePinConflictError:
            logger.exception("messaging backend 'slack' refused: the deployment pin and the registry disagree")
            return NoopMessagingBackend()
        return SlackBotBackend(
            bot_token=tokens.bot,
            app_token=tokens.app,
            user_token=tokens.user,
            user_id=overlay.config.slack_user_id,
            # Setup-time provisioned IM channel id — see
            # ``OverlayConfig.slack_dm_channel_id``.
            dm_channel_id=overlay.config.slack_dm_channel_id,
            degrade_bad_user_token=True,
            owner_dm_only=owner_dm_only,
            pinned_to_owner=slack_owner_dm_only_pinned(),
        )
    if choice == "noop":
        return NoopMessagingBackend()
    msg = f"Unknown messaging_backend: {choice!r}"
    raise ValueError(msg)


# Bounded so multiple overlays (each keyed on its own token/url) coexist —
# ``maxsize=1`` evicted the previous overlay's service on every alternating
# resolve, rebuilding the GitLabAPI client each time. Realistic setups run a
# handful of overlays, so a small ceiling avoids the thrash without unbounded
# growth on token rotation.
@lru_cache(maxsize=8)
def get_ci_service(
    *,
    gitlab_token: str = "",
    gitlab_url: str = "",
) -> CIService | None:
    """Return a configured CI-service backend, or ``None``.

    Callers should resolve tokens from the overlay and pass them explicitly.
    """
    if gitlab_token:
        return GitLabCIService(client=GitLabAPI(token=gitlab_token, base_url=gitlab_url or GITLAB_API_URL))
    return None


def reset_backend_caches() -> None:
    get_ci_service.cache_clear()
