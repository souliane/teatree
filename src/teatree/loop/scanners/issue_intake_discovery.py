import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from django.core.exceptions import ImproperlyConfigured

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.assignment_board import AssignmentBoard, GitLabIssueScope
from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.intake.queue_order import BOARD_REVISION_KEY, in_board_order
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, classify_failure_text, classify_http_error
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError, redact_secrets

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


def _issue_is_open(issue: RawAPIDict) -> bool:
    """Treat an issue as open unless the backend explicitly reports otherwise."""
    state = issue.get("state")
    return not (isinstance(state, str) and state.lower() == "closed")


@dataclass(frozen=True, slots=True)
class IntakeDiscovery:
    """The open issues assigned to the factory's identities, in board order.

    Nothing else is asked of the forge, so an issue its author filed, or a label marked, never reaches intake. With no
    repository scope (``None``) the one listing is every issue assigned to the account the host's token signs in as.

    Each identity's query is fault-isolated: one identity's rate limit, deleted account, or transient forge error is
    logged and skipped, so a sibling identity's issues still surface this tick. When EVERY query failed the union is
    UNKNOWN, not empty, and returning ``[]`` would report the queue as idle, so that case raises instead.
    """

    host: CodeHostBackend
    assignees: tuple[str, ...]
    repo_slugs: tuple[str, ...] | None
    scanner_name: str
    overlay: str = ""

    def candidates(self) -> list[RawAPIDict]:
        issues, _ = self.read()
        return issues

    def read(self) -> tuple[list[RawAPIDict], bool]:
        """Return the visible issues and whether every identity answered."""
        if isinstance(self.host, GitLabCodeHost) and self.repo_slugs is not None:
            return self._read_gitlab(self.host, self.repo_slugs), True
        seen_urls: set[str] = set()
        issues: list[RawAPIDict] = []
        failures: list[tuple[str, str]] = []
        queries = self._queries()
        for label, fetch in queries:
            self._collect(fetch, label, seen_urls, issues, failures)
        if self.assignees and len(failures) == len(queries):
            raise self._every_query_failed(failures)
        return in_board_order(issues, overlay=self.overlay), not failures

    def _queries(self) -> "list[tuple[str, Callable[[], list[RawAPIDict]]]]":
        if self.repo_slugs is None:
            return [("list_my_assigned_issues()", self.host.list_my_assigned_issues)]
        slugs = self.repo_slugs
        return [
            (
                f"list_assigned_issues({assignee})",
                lambda assignee=assignee: self.host.list_assigned_issues(assignee=assignee, repo_slugs=slugs),
            )
            for assignee in self.assignees
        ]

    def _read_gitlab(self, host: GitLabCodeHost, slugs: tuple[str, ...]) -> list[RawAPIDict]:
        try:
            scope = GitLabIssueScope.from_client(host.client, self.overlay)
            board = AssignmentBoard.for_projects(scope, slugs)
            with board.read(host, self.assignees) as snapshot:
                issues = [
                    {**assignment.issue, BOARD_REVISION_KEY: snapshot.revision}
                    for assignment in snapshot.assignments.values()
                ]
            return in_board_order(issues, overlay=self.overlay)
        except (BackendResolutionError, httpx.HTTPError, ImproperlyConfigured, TypeError, ValueError) as exc:
            raise ScannerError(
                scanner=self.scanner_name,
                error_class=classify_http_error(exc),
                detail=f"GitLab assignment snapshot unavailable: {redact_secrets(str(exc))}",
            ) from exc

    def _every_query_failed(self, failures: list[tuple[str, str]]) -> ScannerError:
        classifications = {classify_failure_text(reason) for _, reason in failures}
        common_class = next(iter(classifications)) if len(classifications) == 1 else ScannerErrorClass.UNKNOWN
        error_class = (
            common_class
            if common_class in {ScannerErrorClass.RATE_LIMIT, ScannerErrorClass.NETWORK}
            or classifications == {ScannerErrorClass.RATE_LIMIT, ScannerErrorClass.NETWORK}
            else ScannerErrorClass.AUTH
        )
        causes = "; ".join(dict.fromkeys(reason for _, reason in failures))
        labeled_failures = "; ".join(f"{label}: {reason}" for label, reason in failures)
        needs_credentials = error_class is ScannerErrorClass.AUTH
        credential_hint = " (check the credential store and $GNUPGHOME)" if needs_credentials else ""
        return ScannerError(
            scanner=self.scanner_name,
            error_class=error_class,
            detail=(
                f"every issue-discovery query failed, so the intake queue is UNKNOWN, not empty: "
                f"{causes}{credential_hint}; {labeled_failures}"
            ),
        )

    @staticmethod
    def _collect(
        fetch: "Callable[[], list[RawAPIDict]]",
        label: str,
        seen_urls: set[str],
        issues: list[RawAPIDict],
        failures: list[tuple[str, str]],
    ) -> None:
        try:
            found = fetch()
        except Exception as exc:
            logger.warning("%s failed — skipping", label, exc_info=True)
            # This string reaches the owner's DM through ScannerError.detail, and a forge
            # exception routinely echoes the request that carried the credential.
            reason = exc.stderr if isinstance(exc, CommandFailedError) and exc.stderr else str(exc)
            failures.append((label, redact_secrets(reason)))
            return
        for issue in found:
            url = web_url_of(issue)
            if not url or url in seen_urls or not _issue_is_open(issue):
                continue
            seen_urls.add(url)
            issues.append(issue)
