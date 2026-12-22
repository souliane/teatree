"""Registry for the backend builder/loader seam — the last core → backends cut.

``core.backend_factory`` (the overlay-aware factory), ``core.sync``,
``core.overlay`` and ``core.review_request_guard`` all need to *build* concrete
backends or run a backend capability, but the builders live in
``teatree.backends`` (the loader + concrete clients). Rather than ``core``
importing ``backends``, ``backends`` registers one :class:`BackendProvider` here
at app-ready time and ``core`` resolves it.

Fail-SAFE: an unregistered provider returns ``None`` / empty for every build (the
same shape as "no credentials configured"), so a bare ``django.setup()`` without
the backends app never crashes — it simply builds no backends.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from teatree.deployment_mode import SLACK_OWNER_DM_ONLY_SETTING, floor_on

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from teatree.core.backend_protocols import CIService, CodeHostBackend, MessagingBackend
    from teatree.core.intake.queue_order import ProjectBoard
    from teatree.core.overlay import OverlayBase
    from teatree.types import RawAPIDict, ShareLinkVerification, SharePointEntry, SharePointRemoteSpec, SyncBackend


@dataclass(frozen=True, slots=True)
class ReviewSearchSpec:
    """Recency-bounded Slack channel-history read request (core-owned shape)."""

    token: str
    channel_id: str
    channel_name: str
    pr_urls: list[str]
    oldest_ts: str
    timeout: float


class ReviewHistoryReadLike(Protocol):
    @property
    def ok(self) -> bool: ...  # pragma: no branch

    @property
    def matches(self) -> "Sequence[ReviewMatchLike]": ...  # pragma: no branch


class ReviewMatchLike(Protocol):
    """The read surface of one review-history match.

    Read-only properties, not mutable attributes: consumers only read these, and a
    settable member excludes every FROZEN dataclass implementation (whose attributes
    are read-only) — which is what the real ``ReviewMatch`` is.
    """

    @property
    def pr_url(self) -> str: ...

    @property
    def ts(self) -> str: ...

    @property
    def author(self) -> str: ...

    @property
    def permalink(self) -> str: ...


type SlackScopeProfile = Literal["full", "dm_only"]

_SLACK_SCOPE_PROFILES: dict[str, SlackScopeProfile] = {"": "full", "full": "full", "dm_only": "dm_only"}


class UnknownSlackScopeProfileError(ValueError):
    pass


def parse_slack_scope_profile(value: object) -> SlackScopeProfile:
    """Only unset means ``full``: any other value raises, so a typo cannot silently drop a dm_only bot's owner guard."""
    if isinstance(value, str) and (profile := _SLACK_SCOPE_PROFILES.get(value)):
        return profile
    msg = f"unknown slack_scope_profile {value!r} (expected 'full' or 'dm_only')."
    raise UnknownSlackScopeProfileError(msg)


class SlackScopePinConflictError(ValueError):
    """The deployment pins the bot to its owner's DM while the overlays registry stores ``full`` outright."""


def slack_owner_dm_only_pinned() -> bool:
    """Whether this process pins every Slack bot to its owner's DM; a deployment mode it cannot read pins it."""
    try:
        return floor_on(SLACK_OWNER_DM_ONLY_SETTING)
    except ValueError:
        return True


def resolve_slack_owner_dm_only(configured: object, *, stored: "Callable[[], object]") -> bool:
    """Whether a Slack bot is owner-DM-only: its configured profile, or always under the deployment pin.

    A typo in the profile raises in either case. Under the pin an unset or dropped profile cannot become ``full``,
    and *stored*, the value the overlays registry itself holds, is asked: ``full`` there is a conflict, refused.
    """
    profile = parse_slack_scope_profile(configured)
    if not slack_owner_dm_only_pinned():
        return profile == "dm_only"
    if stored() == "full":
        msg = f"{SLACK_OWNER_DM_ONLY_SETTING} pins the bot to its owner's DM, but the overlays registry stores full."
        raise SlackScopePinConflictError(msg)
    return True


@dataclass(frozen=True, slots=True)
class ThreadActivitySpec:
    """A single-thread ``conversations.replies`` read (core-owned shape).

    ``token`` is the routed post-token so a Slack-Connect review channel is
    read with the same token an outbound post would use (read-token ==
    post-token, mirroring :class:`ReviewSearchSpec`).
    """

    token: str
    channel_id: str
    thread_ts: str
    timeout: float


class ThreadActivityReadLike(Protocol):
    @property
    def ok(self) -> bool: ...  # pragma: no branch

    @property
    def exists(self) -> bool: ...  # pragma: no branch

    @property
    def parent_ts(self) -> str: ...  # pragma: no branch

    @property
    def latest_reply_ts(self) -> str: ...  # pragma: no branch

    @property
    def has_reaction(self) -> bool: ...  # pragma: no branch


class NotionPageClient(Protocol):
    """Core-owned view of the direct Notion API client the backends app builds.

    ``core.sync`` reads a page's status without importing the concrete ``teatree.backends.notion``
    client — the same core → backends inversion as the other provider builders.

    ``page_is_live`` is a BOOLEAN rather than a raised refusal precisely so core
    can honour the archived-page rule without importing the backend's exception
    across that inversion. ``False`` covers both "archived" and "could not be
    established", because a status read off either is not this ticket's status.
    """

    def get_page_status(self, page_id: str, *, property_name: str = "Status") -> str | None: ...  # pragma: no branch

    def page_is_live(self, page_id: str) -> bool: ...  # pragma: no branch


class SentryReadClient(Protocol):
    """Core-owned view of the read-only Sentry client the backends app builds.

    The MCP sentry tool group reads issues/events/projects without importing the
    concrete ``teatree.backends.sentry`` client — the same core → backends
    inversion as :class:`NotionPageClient` and the forge/messaging builders.
    """

    def get_top_issues(self, *, project: str, limit: int = 10) -> "list[RawAPIDict]": ...  # pragma: no branch

    def get_issue(self, issue_id: str) -> "RawAPIDict": ...  # pragma: no branch

    def get_issue_events(self, issue_id: str, *, limit: int = 10) -> "list[RawAPIDict]": ...  # pragma: no branch

    def list_projects(self) -> "list[RawAPIDict]": ...  # pragma: no branch


class SharePointReadClient(Protocol):
    """Core-owned view of the read-only SharePoint/OneDrive client.

    The MCP sharepoint tool group lists/cats/fetches a document library and
    verifies share links without importing the concrete
    ``teatree.backends.sharepoint`` client — the same core → backends inversion
    as :class:`SentryReadClient` and the forge/messaging builders.
    """

    def list_files(
        self, subpath: str = "", *, recursive: bool = True
    ) -> "list[SharePointEntry]": ...  # pragma: no branch

    def cat(self, file_path: str) -> str: ...  # pragma: no branch

    def fetch(self, file_path: str, dest: str) -> str: ...  # pragma: no branch

    def verify_link(self, folder_path: str = "") -> "ShareLinkVerification": ...  # pragma: no branch

    def verify_read_only(self) -> bool: ...  # pragma: no branch


class BackendProvider(Protocol):
    def get_code_host(self, overlay: "OverlayBase") -> "CodeHostBackend | None": ...  # pragma: no branch

    def get_code_host_for_repo(
        self, overlay: "OverlayBase", repo_path: str
    ) -> "CodeHostBackend | None": ...  # pragma: no branch

    def get_code_host_for_url(
        self, overlay: "OverlayBase", issue_url: str
    ) -> "CodeHostBackend | None": ...  # pragma: no branch

    def get_code_hosts(self, overlay: "OverlayBase") -> "list[CodeHostBackend]": ...  # pragma: no branch

    def get_messaging(self, overlay: "OverlayBase") -> "MessagingBackend | None": ...  # pragma: no branch

    def get_ci_service(self, *, gitlab_token: str, gitlab_url: str) -> "CIService | None": ...  # pragma: no branch

    def reset_caches(self) -> None: ...  # pragma: no branch

    def build_github_host(
        self, *, token: str, board: "ProjectBoard | None" = None
    ) -> "CodeHostBackend": ...  # pragma: no branch

    def build_gitlab_host(self, *, token: str, base_url: str) -> "CodeHostBackend": ...  # pragma: no branch

    def build_sync_backends(self) -> "list[SyncBackend]": ...  # pragma: no branch

    def build_notion_client(
        self, *, token: str, overlay: str | None = None
    ) -> "NotionPageClient | None": ...  # pragma: no branch

    def build_sentry_client(
        self, *, token: str, org: str, base_url: str
    ) -> "SentryReadClient | None": ...  # pragma: no branch

    def build_sharepoint_client(
        self, spec: "SharePointRemoteSpec"
    ) -> "SharePointReadClient | None": ...  # pragma: no branch

    def read_recent_review_matches(self, spec: ReviewSearchSpec) -> ReviewHistoryReadLike: ...  # pragma: no branch

    def read_thread_activity(self, spec: ThreadActivitySpec) -> ThreadActivityReadLike: ...  # pragma: no branch


class _UnconfiguredProvider:
    """Fail-safe provider used before the backends app registers the real one."""

    def get_code_host(self, overlay: "OverlayBase") -> "CodeHostBackend | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def get_code_host_for_repo(self, overlay: "OverlayBase", repo_path: str) -> "CodeHostBackend | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def get_code_host_for_url(self, overlay: "OverlayBase", issue_url: str) -> "CodeHostBackend | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def get_code_hosts(self, overlay: "OverlayBase") -> "list[CodeHostBackend]":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return []

    def get_messaging(self, overlay: "OverlayBase") -> "MessagingBackend | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def get_ci_service(self, *, gitlab_token: str, gitlab_url: str) -> "CIService | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def reset_caches(self) -> None:  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return

    def build_github_host(self, *, token: str, board: "ProjectBoard | None" = None) -> "CodeHostBackend":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        msg = "no backend provider registered — teatree.backends app is not installed"
        raise RuntimeError(msg)

    def build_gitlab_host(self, *, token: str, base_url: str) -> "CodeHostBackend":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        msg = "no backend provider registered — teatree.backends app is not installed"
        raise RuntimeError(msg)

    def build_sync_backends(self) -> "list[SyncBackend]":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return []

    def build_notion_client(self, *, token: str, overlay: str | None = None) -> "NotionPageClient | None":  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return None

    def build_sentry_client(self, *, token: str, org: str, base_url: str) -> "SentryReadClient | None":  # noqa: ARG002, PLR6301 — fail-safe protocol stub; args unused, returns None with no backends app
        return None

    def build_sharepoint_client(self, spec: "SharePointRemoteSpec") -> "SharePointReadClient | None":  # noqa: ARG002, PLR6301 — fail-safe protocol stub; spec unused, returns None with no backends app
        return None

    def read_recent_review_matches(self, spec: ReviewSearchSpec) -> ReviewHistoryReadLike:  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return _EmptyReviewHistoryRead()

    def read_thread_activity(self, spec: ThreadActivitySpec) -> ThreadActivityReadLike:  # noqa: ARG002, PLR6301 — fail-safe provider seam: instance method by Protocol contract; args used by real overrides
        return _EmptyThreadActivityRead()


class _EmptyReviewHistoryRead:
    ok = False
    matches: list[ReviewMatchLike] = []  # noqa: RUF012 — fail-safe empty default, never a shared mutable class attribute


class _EmptyThreadActivityRead:
    ok = False
    exists = False
    parent_ts = ""
    latest_reply_ts = ""
    has_reaction = False


_UNCONFIGURED: BackendProvider = _UnconfiguredProvider()
_provider: BackendProvider | None = None


def register_backend_provider(provider: BackendProvider) -> None:
    global _provider  # noqa: PLW0603 — single process-wide provider registered at app-ready
    _provider = provider


def get_backend_provider() -> BackendProvider:
    return _provider if _provider is not None else _UNCONFIGURED
