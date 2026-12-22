"""``ReviewService`` records an :class:`OutboundClaim` on every successful publish.

Each gated colleague-facing method (post comment, post draft note,
publish drafts, reply, resolve, update, approve, unapprove) appends one
row to the claim ledger so the drift verifier can later confirm the
artifact actually exists in GitLab.
"""

from pathlib import Path
from typing import Any

import pytest

from teatree.cli.review import ReviewService
from teatree.cli.review.post_impl import approve_impl, unapprove_impl
from teatree.core.models import OnBehalfApproval, OutboundClaim
from tests._merge_request_detail import is_merge_request_detail, open_merge_request
from tests.teatree_cli.review._bulk_publish_mr import BulkPublishMR
from tests.teatree_core._on_behalf_gate_helpers import OWNED_REPO, seed_forbidding_posture, seed_permitting_posture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _gate_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A permitting posture turns the gate off.
    seed_permitting_posture()


class _StubAPI:
    """In-memory stand-in for :class:`GitLabAPI` — every call returns a happy stub."""

    def __init__(self, *, approvers: list[str] | None = None) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.approvers = ["souliane"] if approvers is None else approvers
        self.mr = BulkPublishMR()

    def post_json(self, endpoint: str, payload: object) -> dict[str, object]:
        self.calls.append(("post_json", endpoint, payload))
        return {"id": 42, "notes": [{"type": "DiffNote", "id": 42}], "line_code": "abc123"}

    def post_status(self, endpoint: str) -> int:
        self.calls.append(("post_status", endpoint, None))
        self.mr.saw_post(endpoint)
        return 200

    def put_status(self, endpoint: str, payload: object | None = None) -> int:
        self.calls.append(("put_status", endpoint, payload))
        return 200

    def get_json(self, endpoint: str) -> object:
        self.calls.append(("get_json", endpoint, None))
        # Verify-after-post reads the artifact back: confirm it landed
        # so the happy path stays green. A bare note/draft-note by id → present;
        # /approvals → this identity approved; the bulk-publish lists →
        # draft_notes flushed and a new authored note landed (BulkPublishMR); a
        # discussion → its resolvable notes carry the requested flag.
        if is_merge_request_detail(endpoint):
            return open_merge_request()
        last = endpoint.rstrip("/").rsplit("/", 1)[-1]
        if last.isdigit():
            return {"id": int(last), "resolvable": True, "resolved": True}
        if endpoint.endswith("/approvals"):
            return {"approved_by": [{"user": {"username": u}} for u in self.approvers]}
        if (listed := self.mr.listing(endpoint)) is not None:
            return listed
        if "discussions/" in endpoint:
            return {"notes": [{"resolvable": True, "resolved": True}]}
        return []

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list:
        self.calls.append(("get_json_paginated", endpoint, None))
        if "discussions" in endpoint:
            return [{"notes": [{"author": {"username": "souliane"}}]}]
        return self.mr.listing(endpoint) or []

    def current_username(self) -> str:
        return "souliane"

    def delete(self, endpoint: str) -> int:
        self.calls.append(("delete", endpoint, None))
        return 204


def _service(*, approvers: list[str] | None = None) -> tuple[ReviewService, _StubAPI]:
    stub = _StubAPI(approvers=approvers)
    s = ReviewService(token="t", api=stub, base_url="https://gitlab.example.com/api/v4")
    return s, stub


class TestReviewServiceRecordsOutboundClaims:
    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _gate_off(tmp_path, monkeypatch)

    def test_post_comment_general_records_gitlab_note_claim(self) -> None:
        service, _ = _service()
        msg, code = service.post_comment(OWNED_REPO, 7, "lgtm")
        assert code == 0, msg
        claim = OutboundClaim.objects.get(idempotency_key=f"gitlab_note:{OWNED_REPO}!7:42")
        assert claim.kind == OutboundClaim.Kind.GITLAB_NOTE
        assert claim.target_url == f"https://gitlab.example.com/{OWNED_REPO}/-/merge_requests/7"
        assert claim.extra["repo"] == OWNED_REPO
        assert claim.extra["mr"] == 7

    def test_post_draft_note_general_records_claim(self) -> None:
        service, _ = _service()
        msg, code = service.post_draft_note(OWNED_REPO, 9, "stage")
        assert code == 0, msg
        assert OutboundClaim.objects.filter(
            idempotency_key=f"gitlab_note:{OWNED_REPO}!9:42",
        ).exists()

    def test_publish_draft_notes_records_bulk_publish_claim(self) -> None:
        service, _ = _service()
        msg, code = service.publish_draft_notes(OWNED_REPO, 11)
        assert code == 0, msg
        assert OutboundClaim.objects.filter(
            kind=OutboundClaim.Kind.GITLAB_NOTE,
            idempotency_key=f"gitlab_note:{OWNED_REPO}!11:bulk_publish",
        ).exists()

    def test_reply_to_discussion_records_claim(self) -> None:
        service, api = _service()
        msg, code = service.reply_to_discussion(OWNED_REPO, 12, "disc-1", "Blocking: the timeout is unbounded")
        assert code == 0, msg
        endpoint = f"projects/{OWNED_REPO.replace('/', '%2F')}/merge_requests/12/discussions/disc-1/notes"
        assert ("post_json", endpoint, {"body": "the timeout is unbounded"}) in api.calls
        assert OutboundClaim.objects.filter(
            idempotency_key=f"gitlab_note:{OWNED_REPO}!12:42",
        ).exists()

    def test_a_reply_keeps_emphasis_that_opens_the_finding(self) -> None:
        service, api = _service()
        msg, code = service.reply_to_discussion(OWNED_REPO, 12, "disc-1", "HIGH: **kwargs is dropped")
        assert code == 0, msg
        endpoint = f"projects/{OWNED_REPO.replace('/', '%2F')}/merge_requests/12/discussions/disc-1/notes"
        assert ("post_json", endpoint, {"body": "**kwargs is dropped"}) in api.calls

    def test_resolve_discussion_records_claim(self) -> None:
        service, _ = _service()
        msg, code = service.resolve_discussion(OWNED_REPO, 13, "disc-2", resolved=True)
        assert code == 0, msg
        assert OutboundClaim.objects.filter(
            idempotency_key=f"gitlab_note:{OWNED_REPO}!13:disc-2#resolved=true",
        ).exists()

    def test_update_note_draft_records_claim(self) -> None:
        service, api = _service()
        msg, code = service.update_note(OWNED_REPO, 14, 500, "**Suggestion**: show the current count")
        assert code == 0, msg
        endpoint = f"projects/{OWNED_REPO.replace('/', '%2F')}/merge_requests/14/draft_notes/500"
        assert ("put_status", endpoint, {"note": "show the current count"}) in api.calls
        assert OutboundClaim.objects.filter(
            idempotency_key=f"gitlab_note:{OWNED_REPO}!14:update:draft:500",
        ).exists()

    def test_approve_records_gitlab_approve_claim(self) -> None:
        service, _ = _service()
        msg, code = approve_impl(service, OWNED_REPO, 15, encoded=OWNED_REPO.replace("/", "%2F"))
        assert code == 0, msg
        claim = OutboundClaim.objects.get(idempotency_key=f"gitlab_approve:{OWNED_REPO}!15:approve")
        assert claim.kind == OutboundClaim.Kind.GITLAB_APPROVE
        assert claim.extra["endpoint"] == "approve"

    def test_unapprove_records_gitlab_approve_claim_with_unapprove_endpoint(self) -> None:
        # After unapprove the read-back must show this identity ABSENT from
        # approved_by (verify_unapproval_landed).
        service, _ = _service(approvers=[])
        msg, code = unapprove_impl(service, OWNED_REPO, 16, encoded=OWNED_REPO.replace("/", "%2F"))
        assert code == 0, msg
        claim = OutboundClaim.objects.get(idempotency_key=f"gitlab_approve:{OWNED_REPO}!16:unapprove")
        assert claim.kind == OutboundClaim.Kind.GITLAB_APPROVE
        assert claim.extra["endpoint"] == "unapprove"


class TestFailurePathsDoNotRecordClaims:
    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _gate_off(tmp_path, monkeypatch)

    def test_approve_failure_does_not_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A genuine 500 with the identity NOT in approved_by — the idempotent
        # "already approved" probe must not mask the real failure.
        service, stub = _service(approvers=[])
        monkeypatch.setattr(stub, "post_status", lambda _endpoint: 500)
        _msg, code = approve_impl(service, OWNED_REPO, 7, encoded=OWNED_REPO.replace("/", "%2F"))
        assert code == 1
        assert not OutboundClaim.objects.filter(kind=OutboundClaim.Kind.GITLAB_APPROVE).exists()


class TestApprovedRecordedReviewRecordsAClaim:
    """The publish-success path writes the claim even with the gate ON.

    Recording an :class:`OnBehalfApproval` lets the post proceed; the
    successful publish must still surface in the claim ledger so the
    drift verifier can audit it.
    """

    def test_post_comment_with_recorded_approval_records_claim(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Gate ON (approval-required): DRAFT_OR_ASK routes the post through the draft path.
        seed_forbidding_posture()
        # The default-draft path is gated on ``post_draft_note``
        # (not ``post_comment``) — that's the action the recorded approval
        # must name to satisfy the gate on the live, default-draft branch.
        OnBehalfApproval.record(target=f"{OWNED_REPO}!19", action="post_draft_note", approver_id="souliane")

        service, _ = _service()
        msg, code = service.post_comment(OWNED_REPO, 19, "thanks")
        assert code == 0, msg
        assert OutboundClaim.objects.filter(
            idempotency_key=f"gitlab_note:{OWNED_REPO}!19:42",
        ).exists()
