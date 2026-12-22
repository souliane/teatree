"""Read-backs that confirm a published review action landed on GitLab, raising when it did not."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx

from teatree.cli.review.approval import identity_in_approved_by
from teatree.utils.discussion_id import discussion_path_segment

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI


class ReviewArtifactNotVerifiedError(RuntimeError):
    """The post dispatched but a read-back could not confirm the artifact landed.

    Raised by :func:`verify_review_artifact` ONLY on a *definite* "artifact is
    not there" signal (a 404 on the read-back GET, or an approval whose
    ``approved_by`` does not contain the posting identity). A non-404 transport
    error (5xx, timeout, connection failure) is NOT this — it re-raises the raw
    ``httpx`` error so a flaky GET never turns a genuinely successful post into
    a phantom failure.

    Raised *inside* the ``publish`` body so it propagates through
    :func:`teatree.cli.review.on_behalf.publish_on_behalf` and rolls back the
    on-behalf approval consume + audit — exactly like a post failure.
    """


def verify_note_landed(api: "GitLabAPI", encoded: str, mr: int, artifact_id: object, *, endpoint: str) -> None:
    """Read back one posted note/draft note by id; raise if GitLab says it is gone.

    The inline twin of ``gitlab_note_verifier_for_overlay``: GET
    ``projects/{enc}/merge_requests/{mr}/{notes|draft_notes}/{id}`` and treat a
    404 as a confirmed-missing artifact (raise
    :class:`ReviewArtifactNotVerifiedError`). Any other transport error
    re-raises unchanged so a flaky GET never becomes a phantom failure. A
    non-integer ``artifact_id`` (no id to read back) is accepted as verified —
    there is nothing to confirm, matching the delayed verifier's contract.
    """
    aid = str(artifact_id)
    if not aid.isdigit():
        return
    sub = "draft_notes" if "draft_notes" in endpoint else "notes"
    try:
        result = api.get_json(f"projects/{encoded}/merge_requests/{mr}/{sub}/{aid}")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == HTTPStatus.NOT_FOUND:
            msg = f"GitLab {sub[:-1].replace('_', ' ')} {aid} not found on !{mr} after post — not reporting as posted"
            raise ReviewArtifactNotVerifiedError(msg) from exc
        raise
    if result is None:
        msg = f"GitLab {sub[:-1].replace('_', ' ')} {aid} read-back returned no payload on !{mr}"
        raise ReviewArtifactNotVerifiedError(msg)


def verify_note_deleted(api: "GitLabAPI", encoded: str, mr: int, note_id: object) -> None:
    """Confirm a deleted note is actually gone — the inverse of :func:`verify_note_landed`.

    GET the note: a 404 confirms the delete took. A 200 (note still present)
    → :class:`ReviewArtifactNotVerifiedError`. Any other transport error
    re-raises unchanged (transient, not a failed delete).
    """
    aid = str(note_id)
    if not aid.isdigit():
        return
    try:
        api.get_json(f"projects/{encoded}/merge_requests/{mr}/notes/{aid}")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == HTTPStatus.NOT_FOUND:
            return
        raise
    msg = f"note {aid} still present on !{mr} after delete — not reporting as deleted"
    raise ReviewArtifactNotVerifiedError(msg)


def verify_issue_note_deleted(api: "GitLabAPI", encoded: str, issue_iid: int, note_id: object) -> None:
    """Confirm a deleted ISSUE/work-item note is actually gone — the issue twin of :func:`verify_note_deleted`.

    GET the note: a 404 confirms the delete took. A 200 (note still present)
    → :class:`ReviewArtifactNotVerifiedError`. Any other transport error
    re-raises unchanged (transient, not a failed delete).
    """
    aid = str(note_id)
    if not aid.isdigit():
        return
    try:
        api.get_json(f"projects/{encoded}/issues/{issue_iid}/notes/{aid}")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == HTTPStatus.NOT_FOUND:
            return
        raise
    msg = f"note {aid} still present on issue #{issue_iid} after delete — not reporting as deleted"
    raise ReviewArtifactNotVerifiedError(msg)


def discussion_endpoint(encoded: str, mr: int, discussion_id: str) -> str:
    return f"projects/{encoded}/merge_requests/{mr}/discussions/{discussion_path_segment(discussion_id)}"


def verify_discussion_resolved(api: "GitLabAPI", encoded: str, mr: int, discussion_id: str, *, resolved: bool) -> None:
    """Read back a discussion after a resolve flip; raise if the state did not take.

    GET ``projects/{enc}/merge_requests/{mr}/discussions/{id}`` and confirm its
    resolvable notes carry the requested ``resolved`` flag. A 404 (discussion
    gone) or a mismatched flag → :class:`ReviewArtifactNotVerifiedError`. Any
    other transport error re-raises unchanged (transient, not a failed flip).
    """
    try:
        discussion = api.get_json(discussion_endpoint(encoded, mr, discussion_id))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == HTTPStatus.NOT_FOUND:
            msg = f"discussion {discussion_id} not found on !{mr} after resolve flip — not reporting as resolved"
            raise ReviewArtifactNotVerifiedError(msg) from exc
        raise
    notes = discussion.get("notes") if isinstance(discussion, dict) else None
    resolvable = [n for n in notes if isinstance(n, dict) and n.get("resolvable")] if isinstance(notes, list) else []
    if resolvable and all(bool(n.get("resolved")) == resolved for n in resolvable):
        return
    msg = f"discussion {discussion_id} resolved!={resolved} on !{mr} after flip — not reporting as resolved"
    raise ReviewArtifactNotVerifiedError(msg)


def verify_approval_landed(api: "GitLabAPI", encoded: str, mr: int) -> None:
    """Confirm the posting identity is in the MR's ``approved_by`` after an approve.

    Reuses :func:`identity_in_approved_by` (same GET shape as
    ``gitlab_approve_verifier_for_overlay``). Identity absent → raise
    :class:`ReviewArtifactNotVerifiedError`. A transport error inside
    ``identity_in_approved_by`` propagates unchanged (transient, not a failed
    approve).
    """
    if not identity_in_approved_by(api, encoded, mr):  # type: ignore[arg-type]
        msg = f"approval not present in approved_by on !{mr} after approve — not reporting as approved"
        raise ReviewArtifactNotVerifiedError(msg)


def verify_unapproval_landed(api: "GitLabAPI", encoded: str, mr: int) -> None:
    """Confirm the posting identity is NOT in ``approved_by`` after an unapprove.

    The inverse of :func:`verify_approval_landed` — mirrors the
    ``endpoint == "unapprove"`` branch of ``gitlab_approve_verifier_for_overlay``.
    Identity still present → raise :class:`ReviewArtifactNotVerifiedError`.
    A transport error propagates unchanged (transient, not a failed unapprove).
    """
    if identity_in_approved_by(api, encoded, mr):  # type: ignore[arg-type]
        msg = f"approval still present in approved_by on !{mr} after unapprove — not reporting as unapproved"
        raise ReviewArtifactNotVerifiedError(msg)
