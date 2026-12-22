"""An existing published review qualifies for approval without adding another comment."""

from pathlib import Path
from typing import Any

import pytest

from teatree.cli.review import ReviewService
from teatree.cli.review.operator_approval import publish_operator_approval
from teatree.core.models import OnBehalfApproval
from tests._forge_heads import REVIEWED_HEAD, approvable
from tests._merge_request_detail import is_merge_request_detail, open_merge_request
from tests.teatree_core._on_behalf_gate_helpers import OWNED_REPO, seed_permitting_posture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


class _SilentApproveStubAPI:
    """``GitLabAPI`` stand-in with NO published note authored by the approver.

    ``discussions`` and ``draft_notes`` come back empty. Records every call
    so the test can assert nothing was posted to the MR.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    def current_username(self) -> str:
        self.calls.append(("current_username", "", None))
        return "souliane"

    def get_json(self, endpoint: str) -> object:
        self.calls.append(("get_json", endpoint, None))
        if endpoint.endswith("/approvals"):
            return {"approved_by": [{"user": {"username": "souliane"}}]}
        if endpoint.endswith("/draft_notes"):
            return []
        return open_merge_request(sha=REVIEWED_HEAD) if is_merge_request_detail(endpoint) else []

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list:
        self.calls.append(("get_json_paginated", endpoint, None))
        # No published discussion notes by anyone — no public footprint.
        return []

    def post_json(self, endpoint: str, payload: object) -> object:
        # A posting attempt is a contract violation under this test.
        self.calls.append(("post_json", endpoint, payload))
        return {"id": 1}

    def post_status(self, endpoint: str, payload: object = None) -> int:
        self.calls.append(("post_status", endpoint, payload))
        return 200


def _immediate_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the on-behalf gate (mode=immediate) to isolate the review-first precondition."""
    seed_permitting_posture()


def _service_with_stub() -> tuple[ReviewService, _SilentApproveStubAPI]:
    stub = _SilentApproveStubAPI()
    service = ReviewService(token="t", api=stub, oauth=True)
    return service, stub


def _posted_to_mr(stub: _SilentApproveStubAPI) -> list[tuple[str, str, Any]]:
    """Every call that would create a public MR note or discussion."""
    return [
        c
        for c in stub.calls
        if c[0] == "post_json" and ("/notes" in c[1] or "/discussions" in c[1] or "/draft_notes" in c[1])
    ]


class TestApproveOnBehalfNeedsNoPublicNote:
    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def test_recorded_approval_without_a_review_note_refuses(self) -> None:
        _immediate_gate(self.tmp_path, self.monkeypatch)
        OnBehalfApproval.record(target=f"{OWNED_REPO}!7", action="approve", approver_id="gitlab:souliane")
        service, stub = _service_with_stub()

        msg, code = publish_operator_approval(service, OWNED_REPO, 7, "approve", "gitlab:souliane")

        assert code == 1
        assert "review before approve" in msg
        assert not any(c[0] == "post_status" for c in stub.calls)
        assert _posted_to_mr(stub) == []

    def test_no_footprint_and_no_recorded_approval_still_refuses(self) -> None:
        """Without ANY footprint (no note, no draft, no recorded approval) approve refuses.

        Maker!=checker / anti-rubber-stamp is preserved: with neither a
        reviewing footprint nor the internal verdict record, approve must
        still refuse — and still post nothing.
        """
        _immediate_gate(self.tmp_path, self.monkeypatch)
        service, stub = _service_with_stub()

        msg, code = publish_operator_approval(service, OWNED_REPO, 7, "approve", "gitlab:souliane")

        assert code == 1
        assert "No consent" in msg
        assert not any(c[0] == "post_status" for c in stub.calls)
        assert _posted_to_mr(stub) == []


class _ReviewNoteStubAPI(_SilentApproveStubAPI):
    def __init__(self, *, published: bool) -> None:
        super().__init__()
        self.published = published

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list:
        note = {"author": {"username": "souliane"}, "body": "The suggested cases are covered."}
        if self.published and "/discussions" in endpoint:
            return [{"notes": [note]}]
        if not self.published and "/draft_notes" in endpoint:
            return [{"author": note["author"], "note": note["body"]}]
        return super().get_json_paginated(endpoint, require_list=require_list)


class TestApprovalReviewFootprint:
    @pytest.mark.parametrize(
        ("published", "expected_code", "message"),
        [(True, 0, "OK approved"), (False, 1, "publish or remove all draft notes")],
        ids=["published-review", "draft-review"],
    )
    def test_approval_requires_published_review_without_posting_another_note(
        self, expected_code: int, message: str, *, published: bool
    ) -> None:
        seed_permitting_posture()
        stub = _ReviewNoteStubAPI(published=published)
        service = ReviewService(token="t", api=stub, oauth=True)
        consent = OnBehalfApproval.record(target=f"{OWNED_REPO}!7", action="approve", approver_id="gitlab:souliane")

        with approvable(f"https://gitlab.com/{OWNED_REPO}/-/merge_requests/7"):
            msg, code = publish_operator_approval(service, OWNED_REPO, 7, "approve", "gitlab:souliane")

        assert code == expected_code, msg
        assert message in msg
        assert _posted_to_mr(stub) == []
        assert any(call[0] == "post_status" for call in stub.calls) is published
        consent.refresh_from_db()
        assert (consent.consumed_at is not None) is published
