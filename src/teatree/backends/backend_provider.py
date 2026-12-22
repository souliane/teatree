"""Concrete backend provider registered into ``core.backend_registry``.

Owns every concrete-class construction ``core`` used to import directly: the
loader functions, the GitHub/GitLab/Slack clients, the sync backends, and the
Slack review-history read. ``BackendsConfig.ready()`` registers one instance so
``core`` reaches these capabilities through the registry, never an import.
"""

from typing import TYPE_CHECKING

from teatree.backends import loader
from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.slack import (
    SlackReviewSearchRequest,
    SlackThreadActivityRequest,
    read_recent_review_matches,
    read_thread_activity,
)
from teatree.core.backend_registry import register_backend_provider

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CIService, CodeHostBackend, MessagingBackend
    from teatree.core.backend_registry import (
        NotionPageClient,
        ReviewHistoryReadLike,
        ReviewSearchSpec,
        SentryReadClient,
        SharePointReadClient,
        ThreadActivityReadLike,
        ThreadActivitySpec,
    )
    from teatree.core.intake.queue_order import ProjectBoard
    from teatree.core.overlay import OverlayBase
    from teatree.types import SharePointRemoteSpec, SyncBackend


class ConcreteBackendProvider:
    def get_code_host(self, overlay: "OverlayBase") -> "CodeHostBackend | None":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_code_host(overlay)

    def get_code_host_for_repo(self, overlay: "OverlayBase", repo_path: str) -> "CodeHostBackend | None":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_code_host_for_repo(overlay, repo_path)

    def get_code_host_for_url(self, overlay: "OverlayBase", issue_url: str) -> "CodeHostBackend | None":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_code_host_for_url(overlay, issue_url)

    def get_code_hosts(self, overlay: "OverlayBase") -> "list[CodeHostBackend]":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_code_hosts(overlay)

    def get_messaging(self, overlay: "OverlayBase") -> "MessagingBackend | None":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_messaging(overlay)

    def get_ci_service(self, *, gitlab_token: str, gitlab_url: str) -> "CIService | None":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return loader.get_ci_service(gitlab_token=gitlab_token, gitlab_url=gitlab_url)

    def reset_caches(self) -> None:  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        loader.reset_backend_caches()

    def build_github_host(self, *, token: str, board: "ProjectBoard | None" = None) -> "CodeHostBackend":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        from teatree.backends.github import GitHubCodeHost

        return GitHubCodeHost(token=token, board=board)

    def build_gitlab_host(self, *, token: str, base_url: str) -> "CodeHostBackend":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return GitLabCodeHost(token=token, base_url=base_url)

    def build_sync_backends(self) -> "list[SyncBackend]":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        from teatree.backends.gitlab import sync as gitlab_sync

        return [gitlab_sync.GitLabSyncBackend()]

    def build_notion_client(self, *, token: str, overlay: str | None = None) -> "NotionPageClient | None":  # noqa: PLR6301 — BackendProvider protocol method
        from teatree.backends.notion import NotionClient

        return NotionClient(token=token, overlay=overlay)

    def build_sentry_client(self, *, token: str, org: str, base_url: str) -> "SentryReadClient | None":  # noqa: PLR6301 — BackendProvider protocol method
        from teatree.backends.sentry import SentryClient

        return SentryClient(token=token, org=org, base_url=base_url)

    def build_sharepoint_client(self, spec: "SharePointRemoteSpec") -> "SharePointReadClient | None":  # noqa: PLR6301 — BackendProvider protocol method
        from teatree.backends.sharepoint import SharePointClient

        return SharePointClient(spec)

    def read_recent_review_matches(self, spec: "ReviewSearchSpec") -> "ReviewHistoryReadLike":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return read_recent_review_matches(
            SlackReviewSearchRequest(
                token=spec.token,
                channel_id=spec.channel_id,
                channel_name=spec.channel_name,
                pr_urls=spec.pr_urls,
                oldest_ts=spec.oldest_ts,
                timeout=spec.timeout,
            ),
        )

    def read_thread_activity(self, spec: "ThreadActivitySpec") -> "ThreadActivityReadLike":  # noqa: PLR6301 — fail-safe provider seam: instance method by Protocol contract
        return read_thread_activity(
            SlackThreadActivityRequest(
                token=spec.token,
                channel_id=spec.channel_id,
                thread_ts=spec.thread_ts,
                timeout=spec.timeout,
            ),
        )


def install_backend_provider() -> None:
    register_backend_provider(ConcreteBackendProvider())
