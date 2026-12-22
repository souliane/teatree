"""Overlay-aware backend factory — resolves config and builds backends.

This module bridges ``teatree.core`` (overlay registry) and
``teatree.backends`` (loader) so that callers in ``core`` and ``cli`` don't
need to extract tokens or branch on platform themselves.
"""

import logging
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core.account_fingerprint import current_account_fingerprint
from teatree.core.authoring_credential import reset_authoring_credential_cache
from teatree.core.backend_protocols import CIService, CodeHostBackend, MessagingBackend
from teatree.core.backend_registry import get_backend_provider
from teatree.core.messaging_tokens import messaging_credentials_fingerprint
from teatree.core.notify_targets import configure_operator_dm_policy
from teatree.utils.overlay_pin import pinned_overlay_name

if TYPE_CHECKING:
    from teatree.core.backend_registry import NotionPageClient, SentryReadClient, SharePointReadClient
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import OverlayConfigResolver, get_all_overlays, get_overlay
from teatree.types import SharePointRemoteSpec
from teatree.utils.secrets import SecretStoreError
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OverlayBackends:
    """Backends and config slice for one registered overlay.

    The loop tick builds one set of scanners per ``OverlayBackends`` so a
    user with multiple overlays (e.g. one per GitLab identity) sees PRs,
    issues, and Slack mentions from all of them in one statusline.

    ``hosts`` carries the code-host backends whose token resolved. The legacy
    ``host`` field is exposed as a property pointing at ``hosts[0]`` so callers
    that only consume one host keep working unchanged. ``identities`` carries
    the user's known aliases on the active host (see
    ``UserSettings.user_identity_aliases``); scanners union-query across them.
    """

    name: str
    hosts: tuple[CodeHostBackend, ...] = field(default_factory=tuple)
    messaging: MessagingBackend | None = None
    ready_labels: tuple[str, ...] = field(default_factory=tuple)
    exclude_labels: tuple[str, ...] = ()
    overlay: OverlayBase | None = None
    stale_threshold_days: int = 3
    identities: tuple[str, ...] = field(default_factory=tuple)

    @property
    def host(self) -> CodeHostBackend | None:
        # Back-compat: callers that pre-date the multi-host migration still consume one host.
        return self.hosts[0] if self.hosts else None


_code_host_cache: dict[str, CodeHostBackend] = {}


#: How long a messaging client is served without asking whether its registry ref or its token changed.
_CREDENTIAL_RECHECK_SECONDS = 30.0


@dataclass(slots=True)
class _CachedMessaging:
    credentials: str
    backend: MessagingBackend
    checked_at: float


_messaging_cache: dict[str, _CachedMessaging] = {}


@dataclass(slots=True)
class _CacheAccountState:
    """The Claude account fingerprint the process-wide backend caches hold.

    A ``/login`` switch invalidates every resolved backend — the old account's Slack
    workspace is no longer reachable — but long-lived processes (the ``t3 mcp serve``
    server, the loop worker) never re-run the SessionStart switch detector, so without
    this they would keep serving the stale backend and ``notify_user`` would drop every
    owner DM until restart. The cache-read path compares this against the live
    fingerprint and self-resets on a change, so each process re-resolves on its next
    call — no restart needed. ``None`` means "no cache populated yet" (also the state
    right after a reset). Held on a mutable object so the cache-read path mutates an
    attribute rather than rebinding a global.
    """

    fingerprint: str | None = None


_cache_account_state = _CacheAccountState()

# A resolved backend is cached for the process lifetime; a ``None`` result is cached
# only for this brief monotonic window. A ``None`` from credentials that momentarily
# fail to resolve must not disable the code host / messaging for the process's life.
# Re-resolving after a short TTL lets the next tick recover on its own; a
# genuinely-unconfigured overlay just pays a cheap re-read.
_ERROR_NONE_TTL_SECONDS = 30.0
_code_host_none_until: dict[str, float] = {}
_messaging_none_until: dict[str, float] = {}


def _active_overlay_name(overlay_name: str | None) -> str:
    """Resolve the overlay name to use for cache and TOML lookup.

    Explicit *overlay_name* wins over the ``T3_OVERLAY_NAME`` env var; an
    empty string is the canonical "default overlay" cache key for callers
    that rely on single-overlay environments.
    """
    if overlay_name:
        return overlay_name
    return pinned_overlay_name()


def _reset_caches_if_account_switched() -> None:
    """Self-heal the backend caches after a Claude ``/login`` account switch.

    Long-lived processes never re-run the SessionStart switch detector; without this
    guard they would keep serving the backend resolved under the old account and drop
    every owner DM. Comparing the live account fingerprint to the one the caches were
    populated under, and resetting on a change, re-resolves on the next call. An empty
    fingerprint ("cannot tell" — an unreadable ``~/.claude.json``) never claims a
    switch, matching ``fingerprint_switched``.
    """
    current = current_account_fingerprint()
    if not current:
        return
    if _cache_account_state.fingerprint and _cache_account_state.fingerprint != current:
        reset_backend_caches()
    _cache_account_state.fingerprint = current


def code_host_from_overlay(overlay_name: str | None = None) -> CodeHostBackend | None:
    """Build a code-host backend using the active overlay's credentials.

    Cached per overlay name for the loop tick — every scanner that needs
    the host shares one instance per process. Tests and wrapper scripts
    that swap overlays must call :func:`reset_backend_caches`.

    *overlay_name* lets a wrapper script select an overlay explicitly
    without mutating ``T3_OVERLAY_NAME``. When omitted, falls back to the
    env var (the same source ``get_overlay()`` reads).
    """
    _reset_caches_if_account_switched()
    key = _active_overlay_name(overlay_name)
    if key in _code_host_cache:
        return _code_host_cache[key]
    if _none_still_fresh(_code_host_none_until, key):
        return None
    backend = _build_code_host(key)
    if backend is None:
        _code_host_none_until[key] = time.monotonic() + _ERROR_NONE_TTL_SECONDS
        warn_throttled(
            logger,
            f"code-host-none:{key}",
            "code host for overlay %r resolved to None — re-resolving after %.0fs (not cached for the process life)",
            key or "<default>",
            _ERROR_NONE_TTL_SECONDS,
        )
        return None
    _code_host_cache[key] = backend
    _code_host_none_until.pop(key, None)
    return backend


def _none_still_fresh(deadlines: dict[str, float], key: str) -> bool:
    """Whether a cached ``None`` for *key* is still inside its short TTL window."""
    deadline = deadlines.get(key)
    return deadline is not None and time.monotonic() < deadline


def _build_code_host(overlay_name: str) -> CodeHostBackend | None:
    try:
        overlay = get_overlay(overlay_name or None)
    except ImproperlyConfigured:
        return None
    return get_backend_provider().get_code_host(overlay)


def code_host_for_repo_from_overlay(repo_path: str, overlay_name: str | None = None) -> CodeHostBackend | None:
    """Build the code-host backend for *repo_path*'s actual origin forge.

    Unlike :func:`code_host_from_overlay` (which selects by token-presence
    precedence), this derives the forge from where the repo physically
    lives — its ``origin`` remote host. Not cached: the result depends on
    *repo_path*, so two repos under one overlay can resolve to different
    hosts. Raises
    :class:`teatree.core.backend_protocols.BackendResolutionError` when the
    repo's forge has no configured credentials.
    """
    key = _active_overlay_name(overlay_name)
    try:
        overlay = get_overlay(key or None)
    except ImproperlyConfigured:
        return None
    return get_backend_provider().get_code_host_for_repo(overlay, repo_path)


def messaging_from_overlay(overlay_name: str | None = None) -> MessagingBackend | None:
    """Build a messaging backend using the active overlay's config (cached).

    *overlay_name* lets a wrapper script select an overlay explicitly
    without mutating ``T3_OVERLAY_NAME``. When omitted, falls back to the
    env var.
    """
    _reset_caches_if_account_switched()
    key = _active_overlay_name(overlay_name)
    cached = _messaging_cache.get(key)
    if cached is not None and time.monotonic() - cached.checked_at < _CREDENTIAL_RECHECK_SECONDS:
        return cached.backend
    credentials = _messaging_credentials(key)
    if cached is not None and credentials in {None, cached.credentials}:
        cached.checked_at = time.monotonic()
        return cached.backend
    if _none_still_fresh(_messaging_none_until, key):
        return None
    backend = configure_operator_dm_policy(_build_messaging(key))
    if backend is None:
        _messaging_none_until[key] = time.monotonic() + _ERROR_NONE_TTL_SECONDS
        warn_throttled(
            logger,
            f"messaging-none:{key}",
            "messaging for overlay %r resolved to None — re-resolving after %.0fs (not cached for the process life)",
            key or "<default>",
            _ERROR_NONE_TTL_SECONDS,
        )
        return None
    _messaging_cache[key] = _CachedMessaging(credentials or "", backend, time.monotonic())
    _messaging_none_until.pop(key, None)
    return backend


def _messaging_credentials(key: str) -> str | None:
    """The credentials the overlay's messaging backend would be built from now; ``None`` when they cannot be read."""
    try:
        config = get_overlay(key or None).config
        config.reread_registry()
        return messaging_credentials_fingerprint(config)
    except ImproperlyConfigured:
        return ""
    except SecretStoreError:
        return None


def _build_messaging(overlay_name: str) -> MessagingBackend | None:
    try:
        overlay = get_overlay(overlay_name or None)
    except ImproperlyConfigured:
        return None if overlay_name else OwnerMessagingTransport.sole()
    return get_backend_provider().get_messaging(overlay)


class OwnerMessagingTransport:
    """Owner-DM transport resolution across every registered overlay (credentials, not count)."""

    @staticmethod
    def credentialed_backends() -> list[MessagingBackend]:
        """One messaging backend per registered overlay that carries a real transport.

        Credentials, not count: overlays whose ``messaging_backend`` is noop/empty
        carry no transport and are excluded (via
        :func:`configured_messaging_from_overlay`), so the list length IS the
        disambiguation signal — one entry is an unambiguous owner transport, several
        are a real ambiguity the caller must name rather than guess through. The
        owner-DM egress (:func:`teatree.core.notify.resolve_owner_dm_backend`) reads
        this to split "no transport anywhere" from "several transports, pick one".

        """
        return [
            backend
            for name in OverlayConfigResolver.all_names()
            if (backend := configured_messaging_from_overlay(name)) is not None
        ]

    @staticmethod
    def sole() -> MessagingBackend | None:
        """The one registered overlay carrying a real messaging transport, or ``None``.

        The env-independent AMBIENT tier, symmetric with ``notify_targets._sole_overlay_field``:
        the headless worker and the MCP server export no ``T3_OVERLAY_NAME``, so
        ``get_overlay(None)`` raises ``Multiple overlays found`` the moment a second
        overlay is registered. Without this tier that ambiguity collapsed to "no backend"
        and :func:`teatree.core.notify.notify_user` silently no-op'd every owner DM.

        Ambiguity is resolved by CREDENTIALS, not by count (see
        :meth:`credentialed_backends`): two credentialed overlays still return
        ``None`` — a multi-transport box must never guess which workspace the owner reads.
        """
        credentialed = OwnerMessagingTransport.credentialed_backends()
        if len(credentialed) != 1:
            return None
        return credentialed[0]

    @staticmethod
    def chat_is_set_up() -> bool:
        """Whether any registered overlay names a chat; with none, the dashboard alone carries every message."""
        return any(_declared_messenger(name) for name in OverlayConfigResolver.all_names())


def configured_messaging_from_overlay(overlay_name: str | None = None) -> MessagingBackend | None:
    """Like :func:`messaging_from_overlay`, but honours the MCP resolver contract.

    Returns ``None`` when the overlay's ``messaging_backend`` resolves to
    ``"noop"``/empty — i.e. the overlay declares ``Service.SLACK`` but has no
    real messaging transport. ``messaging_from_overlay`` returns a *truthy*
    :class:`~teatree.backends.messaging_noop.NoopMessagingBackend` there, which
    :func:`~teatree.mcp.service_resolver.resolve_declaring_overlay_client` would
    wrongly accept — stopping the search before it reaches the overlay that
    actually carries the Slack credentials. The MCP Slack group passes THIS seam
    to the resolver so the noop declarer is skipped, restoring the resolver's
    documented "``None`` when unconfigured" contract at the source. Every other
    caller keeps the no-``None``-guard :func:`messaging_from_overlay`.

    The verdict is taken from the BUILT backend, not from the declared
    ``messaging_backend`` string alone. An overlay declaring ``"slack"`` whose
    credential read comes back empty is degraded to a noop by
    :func:`teatree.backends.loader.get_messaging` (deliberately — a Slack credential
    fault must never wedge merges or CI), and a string-only verdict would call that noop
    "configured": every owner DM would then be recorded FAILED for a call that never
    reached Slack, and the MCP resolver would stop its search on it. Reading the marker
    off the built object keeps one rule for "carries a real transport" and lets the DM
    park as a recoverable no-transport row instead.
    """
    if not _declared_messenger(overlay_name):
        return None
    backend = messaging_from_overlay(overlay_name)
    # The marker is read off the TYPE (a ClassVar on the noop backend) for the
    # same reason ``resolve_owner_dm_backend`` does: an instance-level getattr
    # misreads a MagicMock stub's truthy auto-attribute as "noop".
    if backend is None or getattr(type(backend), "is_noop", False):
        return None
    return backend


def _declared_messenger(overlay_name: str | None) -> bool:
    """Whether the overlay names a messaging backend (``False`` when unresolvable)."""
    key = _active_overlay_name(overlay_name)
    try:
        overlay = get_overlay(key or None)
    except ImproperlyConfigured:
        return False
    return overlay.config.declares_messenger


def ci_service_from_overlay(overlay_name: str | None = None) -> CIService | None:
    """Build a CI-service backend using the active overlay's credentials."""
    key = _active_overlay_name(overlay_name)
    try:
        overlay = get_overlay(key or None)
    except ImproperlyConfigured:
        return None

    return get_backend_provider().get_ci_service(
        gitlab_token=overlay.config.get_gitlab_token(),
        gitlab_url=overlay.config.gitlab_url,
    )


def notion_client_from_overlay(overlay_name: str | None = None) -> "NotionPageClient | None":
    """Build a direct-Notion API client from the active overlay's token.

    Returns ``None`` when no ``notion_token`` resolves (the default-safe posture
    — the runtime status-sync then no-ops). Mirrors :func:`messaging_from_overlay`
    but stays uncached: the client holds no live connection, and skipping the
    cache avoids cross-overlay token bleed in tests.
    """
    key = _active_overlay_name(overlay_name)
    try:
        overlay = get_overlay(key or None)
    except ImproperlyConfigured:
        return None
    token = overlay.config.get_notion_token()
    if not token:
        return None
    return get_backend_provider().build_notion_client(token=token, overlay=key or None)


def sentry_client_from_overlay(overlay_name: str | None = None) -> "SentryReadClient | None":
    """Build a read-only Sentry client from the active overlay's config.

    Returns ``None`` when the overlay declares no ``sentry_org`` (the
    default-safe posture — the sentry MCP group's resolver then moves to the next
    declaring overlay or fails loud). Mirrors :func:`notion_client_from_overlay`:
    resolved through the registered provider so ``core`` never imports the
    concrete ``teatree.backends.sentry`` client. Uncached — the client holds no
    live connection.
    """
    key = _active_overlay_name(overlay_name)
    try:
        overlay = get_overlay(key or None)
    except ImproperlyConfigured:
        return None
    config = overlay.config
    if not config.sentry_org:
        return None
    return get_backend_provider().build_sentry_client(
        token=config.get_sentry_token(),
        org=config.sentry_org,
        base_url=config.sentry_url,
    )


def sharepoint_client_from_overlay(overlay_name: str | None = None) -> "SharePointReadClient | None":
    """Build a read-only SharePoint/OneDrive client from the environment.

    The remote's tenant/site/root values are deployment-specific and must stay out of
    this public repo, so they are read from the ``FACTORY_SHAREPOINT_*`` wrapper
    environment (set by the private skill/overlay), NOT from committed config —
    mirroring the issue's env-var fetch helper. Returns ``None`` when
    ``FACTORY_SHAREPOINT_REMOTE`` is unset (the default-safe posture — the
    sharepoint MCP group's resolver then moves to the next declaring overlay or
    fails loud). Resolved through the registered provider so ``core`` never
    imports the concrete ``teatree.backends.sharepoint`` client. The
    ``overlay_name`` argument keeps the resolver's ``build(name)`` contract; the
    gate that a registered overlay must DECLARE the service still holds upstream.
    """
    del overlay_name  # config is env-scoped, not per-overlay; gating is upstream.
    remote = os.environ.get("FACTORY_SHAREPOINT_REMOTE", "")
    if not remote:
        return None
    return get_backend_provider().build_sharepoint_client(
        SharePointRemoteSpec(
            remote=remote,
            root=os.environ.get("FACTORY_SHAREPOINT_ROOT", ""),
            config_path=os.environ.get("FACTORY_SHAREPOINT_CONFIG", ""),
            password_command=os.environ.get("FACTORY_SHAREPOINT_PASSWORD_COMMAND", ""),
            site_url=os.environ.get("FACTORY_SHAREPOINT_SITE_URL", ""),
            library_path=os.environ.get("FACTORY_SHAREPOINT_LIBRARY_PATH", ""),
        ),
    )


def iter_overlay_backends() -> list[OverlayBackends]:
    """Build :class:`OverlayBackends` for every registered overlay.

    Overlays whose credentials don't resolve get ``host=None`` /
    ``messaging=None`` — the caller decides whether to skip them.
    """
    out: list[OverlayBackends] = []
    provider = get_backend_provider()

    for name, overlay in get_all_overlays().items():
        try:
            hosts = tuple(provider.get_code_hosts(overlay))
        except (ImproperlyConfigured, ValueError):
            hosts = ()
        try:
            messaging = configure_operator_dm_policy(provider.get_messaging(overlay))
        except (ImproperlyConfigured, ValueError):
            messaging = None
        out.append(
            OverlayBackends(
                name=name,
                hosts=hosts,
                messaging=messaging,
                ready_labels=tuple(overlay.config.ready_labels),
                exclude_labels=tuple(overlay.config.exclude_labels),
                overlay=overlay,
                stale_threshold_days=int(overlay.config.stale_threshold_days),
                identities=_resolved_identities(name),
            ),
        )

    return out


def _resolved_identities(overlay: str) -> tuple[str, ...]:
    """The owner handles configured for the overlay whose credentials the scanner uses."""
    from teatree.config import get_effective_settings

    return tuple(get_effective_settings(overlay).user_identity_aliases)


def reset_backend_caches() -> None:
    """Clear all per-overlay backend caches.

    Call when the active overlay changes (overlay reload, multi-overlay
    test fixtures) so the next factory call rebuilds with fresh credentials.
    """
    _code_host_cache.clear()
    _messaging_cache.clear()
    _code_host_none_until.clear()
    _messaging_none_until.clear()
    _cache_account_state.fingerprint = None
    reset_authoring_credential_cache()
    get_backend_provider().reset_caches()


__all__ = [
    "OverlayBackends",
    "OwnerMessagingTransport",
    "ci_service_from_overlay",
    "code_host_for_repo_from_overlay",
    "code_host_from_overlay",
    "configured_messaging_from_overlay",
    "iter_overlay_backends",
    "messaging_from_overlay",
    "notion_client_from_overlay",
    "reset_backend_caches",
    "sentry_client_from_overlay",
    "sharepoint_client_from_overlay",
]
