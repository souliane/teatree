"""Stay-inline-once-inline review-shape gate wired into the pre-publish chain.

The gate refuses an MR-level (general) draft note when the MR already carries
inline draft notes, so a review that began inline stays inline. These tests
drive the gate through ``ReviewService.post_draft_note`` — the real chain — with
a stub API whose ``draft_notes`` endpoint returns a canned list, so the wiring
(not just the pure function) is exercised. The on-behalf gate is pinned to
IMMEDIATE and the MR author to the current identity so any block is attributable
to this gate.
"""

from pathlib import Path
from typing import Any

import pytest

from teatree.cli.review import ReviewService
from tests._merge_request_detail import is_merge_request_detail, open_merge_request
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_AUTHOR_ALICE = "alice"
_INLINE_DRAFT = {"id": 1, "note": "fix this", "position": {"new_path": "a.py", "new_line": 10}}


def _gate_immediate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_permitting_posture()


class _StubAPI:
    """In-memory ``GitLabAPI`` stand-in; ``draft_notes`` returns *draft_notes*."""

    def __init__(self, draft_notes: list[dict[str, object] | None]) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self._draft_notes = draft_notes
        self.discussions: list[dict[str, object] | None] = []

    def post_json(self, endpoint: str, payload: object) -> dict[str, object]:
        self.calls.append(("post_json", endpoint, payload))
        return {"id": 9, "notes": [{"type": "DiffNote"}], "line_code": "abc123_10_10"}

    def get_json(self, endpoint: str) -> object:
        self.calls.append(("get_json", endpoint, None))
        if endpoint.endswith("/draft_notes"):
            return self._draft_notes
        return open_merge_request() if is_merge_request_detail(endpoint) else {}

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object] | None]:
        return self.discussions if "/discussions" in endpoint else self._draft_notes

    def delete(self, endpoint: str) -> int:
        self.calls.append(("delete", endpoint, None))
        return 204

    def current_username(self) -> str:
        return _AUTHOR_ALICE


def _service_with_stub(draft_notes: list[dict[str, object] | None]) -> tuple[ReviewService, _StubAPI]:
    stub = _StubAPI(draft_notes)
    service = ReviewService(token="t", api=stub)
    return service, stub


class TestInlineShapeGate:
    @pytest.fixture(autouse=True)
    def _ctx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _gate_immediate(tmp_path, monkeypatch)
        self.monkeypatch = monkeypatch
        # Own MR → the prose shape gate is a no-op; isolates this gate.
        from teatree.cli.review import shape_gate as shape_mod

        monkeypatch.setattr(shape_mod, "fetch_mr_author", lambda api, encoded_repo, mr: _AUTHOR_ALICE)

    def test_mr_level_draft_refused_when_inline_drafts_exist(self) -> None:
        """RED → GREEN: a general draft note with a pending inline draft is refused."""
        service, stub = _service_with_stub([_INLINE_DRAFT])
        body = "Overall this looks fine, approving."

        msg, code = service.post_draft_note("org/repo", 7, body)

        assert code == 1, f"expected refuse, got code={code} msg={msg!r}"
        assert "already has 1 inline draft" in msg
        assert "--force-general" in msg
        assert not any(c[0] == "post_json" for c in stub.calls), "gate must block BEFORE any GitLab POST"

    def test_mr_level_draft_allowed_when_no_inline_drafts(self) -> None:
        """The normal flow: a general note with no pending inline drafts posts."""
        service, stub = _service_with_stub([])
        body = "Overall this looks fine, approving."

        msg, code = service.post_draft_note("org/repo", 7, body)

        assert code == 0, f"general note must pass with no inline drafts: {msg!r}"
        assert any(c[0] == "post_json" for c in stub.calls)

    def test_mr_level_draft_refused_after_publishing_an_inline_finding(self) -> None:
        service, stub = _service_with_stub([])
        stub.discussions = [{"notes": [{**_INLINE_DRAFT, "type": "DiffNote", "author": {"username": _AUTHOR_ALICE}}]}]

        msg, code = service.post_draft_note("org/repo", 7, "Overall this looks fine, approving.")

        assert code == 1, msg
        assert "stay inline" in msg
        assert not any(c[0] == "post_json" for c in stub.calls)

    def test_mr_level_draft_refused_when_draft_history_contains_a_malformed_entry(self) -> None:
        service, stub = _service_with_stub([_INLINE_DRAFT, None])

        msg, code = service.post_draft_note("org/repo", 7, "Overall this looks fine, approving.")

        assert code == 1, msg
        assert "draft notes" in msg
        assert not any(c[0] == "post_json" for c in stub.calls)

    @pytest.mark.parametrize("position", ["unknown", {}, {"position_type": "text"}])
    def test_mr_level_draft_refused_when_the_draft_position_is_unreadable(self, position: object) -> None:
        service, stub = _service_with_stub([{"id": 9, "note": "Check the fallback.", "position": position}])

        msg, code = service.post_draft_note("org/repo", 7, "Overall this looks fine, approving.")

        assert code == 1, msg
        assert "could not read draft notes" in msg
        assert not any(c[0] == "post_json" for c in stub.calls)

    def test_inline_draft_never_blocked(self) -> None:
        """Posting an inline draft is never blocked, even with prior inline drafts."""
        service, stub = _service_with_stub([_INLINE_DRAFT])
        self.monkeypatch.setattr(
            "teatree.cli.review.service.resolve_inline_position",
            lambda api, encoded, mr, file, line: ({"new_path": file, "new_line": line}, ""),
        )
        msg, code = service.post_draft_note("org/repo", 7, "consider extracting a helper here", file="b.py", line=3)

        assert code == 0, f"inline draft must pass: {msg!r}"
        assert any(c[0] == "post_json" for c in stub.calls)

    def test_force_general_overrides(self) -> None:
        """``force_general`` lets a genuinely MR-wide note through despite inline drafts."""
        service, stub = _service_with_stub([_INLINE_DRAFT])
        body = "Overall this looks fine, approving."

        msg, code = service.post_draft_note("org/repo", 7, body, force_general=True)

        assert code == 0, f"override must let the post proceed: {msg!r}"
        assert any(c[0] == "post_json" for c in stub.calls)
