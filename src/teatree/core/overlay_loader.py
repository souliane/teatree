"""Load and cache the overlay instance: the built-in default, or the test suite's override."""

import logging
from functools import lru_cache
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

from teatree.config.discovery import BUILT_IN_OVERLAY, overlay_entry_points
from teatree.core import overlay_ownership as _ownership
from teatree.core.overlay_name_resolution import overlay_name_of, resolve_overlay_name
from teatree.core.overlay_url import get_overlay_for_url
from teatree.core.overlays.derived_fields_provider import build_and_register as _register_derived_fields
from teatree.core.overlays.forge_credential_provider import build_and_register as _register_forge_credentials
from teatree.core.overlays.overlay_code_defaults_provider import build_and_register as _register_overlay_code_defaults
from teatree.core.overlays.secret_store_provider import build_and_register as _register_secret_store_offer
from teatree.utils.overlay_pin import pinned_overlay_name
from teatree.utils.overlay_reader import register_overlay_reader
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.models import Ticket, Worktree
    from teatree.core.overlay import OverlayBase
    from teatree.utils.pr_ref import PrRef

_FieldT = TypeVar("_FieldT", str, list[str], dict[str, list[str]])

logger = logging.getLogger(__name__)

_full_slug_owns = _ownership.full_slug_owns
_bare_name_owns = _ownership.bare_name_owns

__all__ = [
    "OverlayConfigResolver",
    "frontend_repos_for_overlay",
    "get_all_overlays",
    "get_overlay",
    "get_overlay_for_repo",
    "get_overlay_for_ticket",
    "get_overlay_for_url",
    "get_overlay_for_worktree",
    "infer_overlay_for_url",
    "overlay_name_of",
    "repo_project_paths_for_ticket",
    "reset_overlay_cache",
    "resolve_overlay_name",
    "ticket_repo_is_overlay_own",
]


def get_overlay(name: str | None = None) -> "OverlayBase":
    overlays = _discover_overlays()

    if name is None:
        name = pinned_overlay_name() or None

    if name is not None:
        try:
            return overlays[name]
        except KeyError:
            msg = f"Overlay {name!r} not found. Available: {', '.join(sorted(overlays))}"
            raise ImproperlyConfigured(msg) from None

    if not overlays:
        msg = "No overlay is installed"
        raise ImproperlyConfigured(msg)
    return next(iter(overlays.values()))


def first_offer[Hook](of: "Callable[[OverlayBase], Hook | None]") -> Hook | None:
    """The hook *of* reads from the first installed overlay that has it; an unreadable registry raises."""
    return next((hook for overlay in get_all_overlays().values() if (hook := of(overlay)) is not None), None)


def get_overlay_for_ticket(ticket: "Ticket") -> "OverlayBase":
    """Resolve the overlay a ticket belongs to.

    The queued FSM workers run a ticket's runners in a process where every
    installed overlay is registered, so a bare :func:`get_overlay` raises
    ``Multiple overlays found``. The ticket records
    its own canonical overlay, so resolution is unambiguous regardless of how many
    overlays are installed.
    """
    if not ticket.overlay:
        msg = f"Ticket {ticket.pk} has no overlay"
        raise ImproperlyConfigured(msg)
    return get_overlay(ticket.overlay)


def repo_project_paths_for_ticket(ticket: "Ticket") -> dict[str, str]:
    try:
        overlay = get_overlay_for_ticket(ticket)
    except ImproperlyConfigured:
        return {}
    return overlay.repo_project_paths()


def get_overlay_for_worktree(worktree: "Worktree") -> "OverlayBase":
    """Resolve the overlay a worktree belongs to.

    Like :func:`get_overlay_for_ticket` but keyed on the worktree's own
    ``overlay`` field.
    """
    if not worktree.overlay:
        msg = f"Worktree {worktree.pk} has no overlay"
        raise ImproperlyConfigured(msg)
    return get_overlay(worktree.overlay)


def get_overlay_for_repo(repo: str = ".") -> "OverlayBase | None":
    """Return the overlay whose workspace repos own the git repo at ``repo``.

    Resolves the ``origin`` remote slug (``owner/name``) of the repo at
    ``repo`` and matches it against each registered overlay's
    ``get_workspace_repos()`` through the boundary-safe ownership relation
    :func:`infer_overlay_for_url` uses for a URL. A raw substring test let
    ``acme/widget`` own ``acme/widget-extra``.

    Returns ``None`` when the slug is empty (no ``origin``) or no overlay owns it.
    An overlay whose ``get_workspace_repos()`` raises is skipped.
    """
    from teatree.utils.git import remote_slug

    slug = remote_slug(repo=repo)
    if not slug:
        return None

    for name, overlay in get_all_overlays().items():
        try:
            repo_slugs = overlay.get_workspace_repos()
        except Exception:
            logger.warning("Overlay %r get_workspace_repos() failed during repo resolution", name, exc_info=True)
            continue
        tokens = [token for token in repo_slugs or [] if isinstance(token, str) and token]
        if any(_full_slug_owns(token, slug) or _bare_name_owns(token, slug) for token in tokens):
            return overlay
    return None


def get_all_overlays() -> "dict[str, OverlayBase]":
    return dict(_discover_overlays())


class OverlayConfigResolver:
    """Resolve a per-overlay config field of a registered overlay."""

    @classmethod
    def all_names(cls) -> list[str]:
        return sorted(_discover_overlays())

    @classmethod
    def _resolve(cls, name: str | None, attr: str, empty: _FieldT) -> _FieldT:
        """Return *attr* for overlay *name*; a blank *name* is the ambient single-overlay default.

        A name that resolves to no registered overlay (a removed overlay, a typo, a
        synthetic tag) raises ``ImproperlyConfigured`` so a safety-gate caller keeps its
        fail-closed posture for a genuinely unknown overlay.
        """
        config = get_overlay(name or None).config
        if not hasattr(config, attr):
            msg = f"overlay {name!r} config has no {attr}"
            raise ImproperlyConfigured(msg)
        return getattr(config, attr) or empty

    @classmethod
    def frontend_repos(cls, name: str | None) -> list[str]:
        return [str(r) for r in cls._resolve(name, "frontend_repos", [])]

    @classmethod
    def owned_repos(cls, name: str | None) -> dict[str, list[str]]:
        """The overlay's forge-host-keyed ``owned_repos`` (SCOPE axis), ``{}`` when undeclared."""
        return dict(cls._resolve(name, "owned_repos", {}))

    @classmethod
    def factory_phase_harness_candidates(cls, name: str | None) -> dict[str, list[str]]:
        declared = cls._resolve(name, "factory_phase_harness_candidates", {})
        return dict(declared) if isinstance(declared, dict) else {}

    @classmethod
    def dogfood_smoke_fixture_url(cls, name: str | None) -> str:
        return cls._resolve(name, "dogfood_smoke_fixture_url", "")


def frontend_repos_for_overlay(name: str | None) -> list[str]:
    """Thin wrapper over :meth:`OverlayConfigResolver.frontend_repos` for ``core.gates.dod_gate``."""
    return OverlayConfigResolver.frontend_repos(name)


def _url_to_slug(url: str) -> str:
    """Normalize ``url`` to an ``owner/name`` slug for ownership matching.

    ``infer_overlay_for_url`` is called with two input shapes. A full
    issue/PR web URL (the ``workspace ticket`` / ``Ticket._infer_overlay``
    path) is parsed via :func:`slug_from_issue_or_pr_url`, which strips the
    ``/issues|pull|merge_requests/<n>`` suffix and handles GitLab subgroups.
    A bare ``owner/repo`` slug (the merge-authorization path, where
    ``MergeClear.slug`` is already ``owner/repo``) is returned as-is.

    Returns the parsed slug, or ``""`` when neither shape yields a
    multi-segment ``owner/name`` path.
    """
    issue_slug = slug_from_issue_or_pr_url(urlparse(url).path)
    if issue_slug:
        return issue_slug
    # Bare-slug fallback: a path with no recognised forge issue/PR suffix.
    path = urlparse(url).path if "://" in url else url
    candidate = path.strip("/")
    return candidate if candidate.count("/") >= 1 else ""


def infer_overlay_for_url(url: str) -> str:
    """Return the overlay whose workspace repos own ``url``, or ``""``.

    The single source of truth for URL→overlay inference, consumed by
    ``Ticket._infer_overlay``, ``resolve_overlay_name_for_url`` (workspace
    ticket), merge authorization, review-request routing, the eval corpus,
    and loop persistence. ``url`` may be a full issue/PR web URL or a bare
    ``owner/repo`` slug — both normalize to an ``owner/name`` via
    :func:`_url_to_slug`. A merge request whose slug matches several overlays
    is routed on its configured forge host.

    Routes through ``overlay.get_workspace_repos()`` rather than the raw
    ``config.workspace_repos`` attribute: overlays that compute their repo
    list dynamically leave the attribute empty. A registered entry that is
    not a full overlay, or whose hook raises, is skipped so one broken
    overlay can't poison inference for the others.

    Both the full ``owner/name`` slug and a bare repo name match an ENUMERATION of repos. The
    overlay's declared forge NAMESPACE is deliberately NOT matched here: ``owned_repos`` "gates ONLY
    the unknown-repo approval decision, never merge-without-review"
    (:class:`~teatree.core.overlay.OverlayConfig`), and this resolver feeds
    merge authorization. The review surface applies it as its own explicit
    fallback (:func:`teatree.cli.review.forge_target.owning_overlay_name`).
    """
    if not url:
        return ""
    url_slug = _url_to_slug(url)
    if not url_slug:
        return ""

    candidates = [
        name
        for name, slugs in _overlay_repo_slugs_for_inference()
        if any(_full_slug_owns(slug, url_slug) or _bare_name_owns(slug, url_slug) for slug in slugs)
    ]
    if len(candidates) > 1 and (ref := pr_ref_from_url(url)) is not None:
        return _overlay_for_pr_host(ref, candidates)
    return next(iter(candidates), "")


def _overlay_for_pr_host(ref: "PrRef", candidates: list[str]) -> str:
    configured = [(name, get_overlay(name).config) for name in candidates]
    matching = [
        (name, config.code_host) for name, config in configured if ref.matches_configured_host(config.gitlab_url)
    ]
    return next((name for name, forge in matching if forge == ref.host_kind), next((name for name, _ in matching), ""))


def ticket_repo_is_overlay_own(ticket: "Ticket") -> bool:
    """True iff *ticket*'s issue lives in its overlay's OWN primary repo(s).

    Distinguishes an overlay's canonical repos (``get_repos()``) from its
    broader ``get_workspace_repos()`` routing set. An overlay may declare a
    sibling project's repo(s) in its own ``workspace_repos`` purely so
    ``infer_overlay_for_url`` / the lifecycle machinery has *some* overlay to
    dispatch tickets through, when that sibling project's own repo-ownership
    config does not enumerate its own meta/tooling repo. A ticket reached
    only through that routing convenience is not "this overlay's own
    codebase" when selecting per-PR review skills.

    Uses the same two-tier slug matching :func:`infer_overlay_for_url`
    already uses (:func:`_full_slug_owns` / :func:`_bare_name_owns`), just
    scoped to ``get_repos()`` instead of ``get_workspace_repos()``.

    Fails OPEN (returns ``True``, i.e. "treat as the overlay's own repo") on
    every undeterminable case — no ``issue_url``, an unparsable URL, an
    unresolvable overlay, or a ``get_repos()`` that raises or returns nothing
    — so a caller that narrows behaviour based on this function never widens
    the narrowing beyond the specific routed-through case it targets.
    """
    if not ticket.issue_url:
        return True
    url_slug = _url_to_slug(ticket.issue_url)
    if not url_slug:
        return True

    try:
        overlay = get_overlay_for_ticket(ticket)
    except ImproperlyConfigured:
        return True

    try:
        repos = [r for r in overlay.get_repos() or [] if isinstance(r, str)]
    except Exception:
        logger.warning(
            "Overlay %r get_repos() failed during ticket repo-ownership check",
            ticket.overlay,
            exc_info=True,
        )
        return True

    return (
        not repos
        or any(_full_slug_owns(repo, url_slug) for repo in repos)
        or any(_bare_name_owns(repo, url_slug) for repo in repos)
    )


def _overlay_repo_slugs_for_inference() -> "list[tuple[str, list[str]]]":
    """``(name, repo_slugs)`` for every overlay that can own a URL; a broken overlay is skipped (warned)."""
    result: list[tuple[str, list[str]]] = []
    for name, overlay in get_all_overlays().items():
        try:
            repo_slugs = overlay.get_workspace_repos()
        except Exception:
            logger.warning("Overlay %r get_workspace_repos() failed during inference", name, exc_info=True)
            continue
        result.append((name, [s for s in repo_slugs or [] if isinstance(s, str)]))
    return result


@lru_cache(maxsize=1)
def _discover_overlays() -> "dict[str, OverlayBase]":
    from teatree.core.overlay import OverlayBase
    from teatree.utils.django_bootstrap import ensure_django

    # ``ep.load()`` eagerly imports overlay modules that define Django models at
    # module scope; a caller with ``DJANGO_SETTINGS_MODULE`` pre-set but ``setup()``
    # unrun would otherwise hit ``AppRegistryNotReady`` here. Idempotent.
    ensure_django()

    result: dict[str, OverlayBase] = {}
    for ep in overlay_entry_points():
        cls = ep.load()
        if not issubclass(cls, OverlayBase):
            msg = f"Entry point {ep.name!r} ({ep.value}) does not subclass OverlayBase"
            raise ImproperlyConfigured(msg)
        overlay = cls()
        overlay.config.apply_toml_overrides(ep.name)
        result[ep.name] = overlay
    return result


def reset_overlay_cache() -> None:
    """Fully reset overlay discovery state so the next call rebuilds from scratch.

    Two layers must reset together. First, ``_discover_overlays.cache_clear()``
    drops the cached ``dict`` of overlay instances so the next ``get_overlay()``
    rediscovers and re-instantiates the overlay. Second, the module of an overlay
    the test suite answers in place of the built-in default is dropped from
    ``sys.modules`` so its class body re-evaluates on the next import. Its
    ``config`` is a *class-level* :class:`OverlayConfig` singleton built at
    class-definition time against the live ``teatree.config.load_config()``. If
    the module stays cached in ``sys.modules`` the class attribute survives test
    teardown — and any test that ``patch("teatree.config.load_config")`` then
    instantiates the overlay silently sees the stale pre-patch config. Popping the
    module forces the class body to re-evaluate under the patched ``load_config``.

    Production code never calls this function — it's a test-isolation
    helper. The ``sys.modules`` pop is therefore safe: at runtime the
    module imports once and stays; under pytest it gets a clean rebuild
    between tests, which is exactly what test isolation requires.

    Keeping the full reset behind this single entry point means
    conftests don't need to know about class-cache vs lru_cache vs
    module-level evaluation — they just call ``reset_overlay_cache()``
    and get a clean slate, so no test pollutes the next.
    """
    import sys

    _discover_overlays.cache_clear()
    for entry_point in overlay_entry_points():
        if entry_point.name == BUILT_IN_OVERLAY.name and entry_point.value != BUILT_IN_OVERLAY.value:
            sys.modules.pop(entry_point.module, None)


# Register the overlay-code-default provider at import time, injecting this
# module's ``get_overlay`` — mirrors ``teatree.cli`` registering the command-catalogue
# provider. The seam needs ``get_overlay`` to do anything, so registering here makes
# the provider live exactly when it can be useful; before this module is imported the
# seam fails safe to the dataclass default.
_register_overlay_code_defaults(get_overlay)
_register_derived_fields(get_overlay)
_register_forge_credentials(
    get_overlay=get_overlay,
    get_overlay_for_repo=get_overlay_for_repo,
    infer_overlay_for_url=infer_overlay_for_url,
    all_overlay_names=OverlayConfigResolver.all_names,
    owned_repos=OverlayConfigResolver.owned_repos,
)


def _all_overlays_at_call_time() -> "dict[str, OverlayBase]":
    return get_all_overlays()


register_overlay_reader(_all_overlays_at_call_time)
_register_secret_store_offer(_all_overlays_at_call_time, discovery=_discover_overlays.__wrapped__.__code__)
