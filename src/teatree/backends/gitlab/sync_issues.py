"""Issue sync functions extracted from ``gitlab_sync.py``.

Handles fetching assigned issues, resolving issues from URLs,
fetching issue labels, and extracting variant/process labels.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.assignment_board import (
    AssignmentBoard,
    GitLabIssueScope,
    SupersededAssignmentSnapshotError,
)
from teatree.backends.gitlab.issue_assignments import reconcile_positions, refresh_issue
from teatree.config import get_effective_settings
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.intake.board_revision import ISSUE_DETAIL_REVISION, BoardPublication, reserve_intake_revision
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.intake.label_admission import LabelPolicy
from teatree.core.intake.queue_order import DUE_DATE, DUE_DATE_UNREAD, issue_due_date_fields
from teatree.core.modelkit.due_date import DUE_DATE_REVISION
from teatree.core.models import Ticket
from teatree.core.overlay_name_resolution import overlay_name_of
from teatree.core.overlay_repos import intake_assignee_scope, issue_project_slugs
from teatree.types import RawAPIDict, SyncResult
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.run import redact_secrets

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.core.models.types import TicketExtra
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def fetch_assigned_issues(
    host: GitLabCodeHost,
    result: SyncResult,
    *,
    overlay: "OverlayBase | None",
    label_policy: LabelPolicy | None = None,
) -> None:
    """Reconcile the overlay's complete, exclusively factory-assigned issue listing."""
    try:
        scope = GitLabIssueScope.from_client(host.client, overlay_name_of(overlay))
        identities, projects = intake_assignee_scope(overlay, forge_url=scope.root)
        board = AssignmentBoard.for_projects(scope, issue_project_slugs(overlay) if projects is None else projects)
        with board.read(host, identities) as snapshot:
            reconcile_positions(board, snapshot, label_policy or LabelPolicy(), result)
    except SupersededAssignmentSnapshotError:
        return
    except (BackendResolutionError, httpx.HTTPError, TypeError, ValueError, ImproperlyConfigured) as exc:
        result.errors.append(f"Assigned issues fetch failed: {redact_secrets(str(exc))}")


def _resolve_issue(
    client: "GitLabAPI",
    scope: GitLabIssueScope,
    ref: tuple[str, int],
    *,
    ticket: Ticket,
    revision: int,
) -> tuple[RawAPIDict, str, int] | None:
    project_path, iid = ref
    project = client.resolve_project(project_path)
    if project is None:
        return None
    if canonical_project_path(project.path_with_namespace) != project_path:
        msg = "Resolved project does not match the ticket"
        raise ValueError(msg)
    try:
        issue = client.get_issue(project.project_id, iid)
    except httpx.HTTPStatusError as exc:
        if getattr(exc.response, "status_code", None) == HTTPStatus.NOT_FOUND:
            _record_detail(ticket, revision=revision, set_keys={"tracker_404": True})
        else:
            logger.warning("Failed to fetch issue %s#%d: %s", project_path, iid, exc)
            _record_detail(ticket, revision=revision, set_keys={DUE_DATE_UNREAD: True})
        return None
    if not issue:
        return None
    issue_ref = scope.payload_ref(issue, url=web_url_of(issue))
    if issue_ref != ref or issue.get("project_id", project.project_id) != project.project_id:
        msg = "Issue detail does not match the ticket"
        raise ValueError(msg)
    return issue, project_path, iid


@contextmanager
def _current_issue_detail(ticket: Ticket, revision: int) -> Generator[Ticket | None]:
    with transaction.atomic():
        publication = BoardPublication.lock(ticket.overlay)
        current = (
            Ticket.objects.select_for_update().filter(pk=ticket.pk, overlay=ticket.overlay, issue_url=ticket.issue_url)
        ).first()
        yield current if current is not None and publication.accepts_detail(current, revision) else None


def _record_detail(
    ticket: Ticket, *, revision: int, set_keys: "TicketExtra", pop_keys: list[str] | None = None
) -> None:
    with _current_issue_detail(ticket, revision) as current:
        if current is not None:
            current.merge_extra(set_keys={**set_keys, ISSUE_DETAIL_REVISION: revision}, pop_keys=pop_keys)


def _apply_issue_data(
    client: "GitLabAPI", ticket: Ticket, resolved: tuple[RawAPIDict, str, int], *, revision: int, status_scope: str
) -> bool:
    issue, project_path, iid = resolved
    labels = issue.get("labels", [])
    tracker_status = status_label(labels, status_scope) if isinstance(labels, list) else None

    if not tracker_status and "/work_items/" in ticket.issue_url:
        tracker_status = client.get_work_item_status(project_path, iid) or tracker_status

    variant = extract_variant(labels) if isinstance(labels, list) else ""
    fields = issue_due_date_fields(issue)
    fields[ISSUE_DETAIL_REVISION] = revision
    if DUE_DATE in fields:
        fields[DUE_DATE_REVISION] = revision
    if tracker_status:
        fields["tracker_status"] = tracker_status
    with _current_issue_detail(ticket, revision) as current:
        return current is not None and refresh_issue(current, issue, fields, confirms_presence=True, variant=variant)


def fetch_issue_labels(client: "GitLabAPI", result: SyncResult, *, overlay_name: str = "") -> None:
    status_scope = get_effective_settings().tracker_status_label_scope
    scope = GitLabIssueScope.from_client(client, overlay_name)
    for ticket in scope.tickets().iterator():
        extra = ticket.extra if isinstance(ticket.extra, dict) else {}
        if extra.get("tracker_404"):
            continue
        revision = 0
        try:
            if (ref := scope.ref(ticket.issue_url)) is None:
                continue
            revision = reserve_intake_revision(scope.overlay)
            resolved = _resolve_issue(client, scope, ref, ticket=ticket, revision=revision)
            if resolved and _apply_issue_data(client, ticket, resolved, revision=revision, status_scope=status_scope):
                result.labels_fetched += 1
        except (BackendResolutionError, httpx.HTTPError, TypeError, ValueError) as exc:
            result.errors.append(f"Issue {ticket.repo_namespaced_key} refresh failed: {redact_secrets(str(exc))}")
            _record_detail(ticket, revision=revision, set_keys={DUE_DATE_UNREAD: True})


def extract_variant(labels: list[object]) -> str:
    from teatree.core.overlay_loader import get_overlay

    known = get_overlay().config.known_variants
    known_lower = {v.lower(): v for v in known}
    for label in labels:
        text = str(label)
        match = known_lower.get(text.lower())
        if match:
            return match
    return ""


def status_label(labels: list[object], scope: str) -> str | None:
    """The first label under the instance's ``tracker_status_label_scope``; ``None`` when it declares no scope."""
    if not scope:
        return None
    return next((str(label) for label in labels if str(label).startswith(scope)), None)
