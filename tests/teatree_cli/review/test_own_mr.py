"""The author-side carve-out: an owner-authored MR reply posts; nothing else widens.

The carve-out is narrow: replying to a reviewer
on an MR the OWNER AUTHORED posts autonomously — no draft-first, no per-reply
approval. Every other on-behalf post stays gated, including on that same MR.

The four directions this pins, because proving only the first would have
REMOVED a control rather than encoded a carve-out:

1.  author-side reply + owner-authored MR → publishes with NO approval;
2.  the same reply on a COLLEAGUE-authored MR → still refused;
3.  every other on-behalf action on the OWNER'S OWN MR → still refused;
4.  the receipt DM still fires on the carved-out post.

Plus the fail-CLOSED direction: an unreadable author, an unresolvable
posting identity, or a raising forge all keep the reply gated.
"""

from pathlib import Path

import pytest

from teatree.cli.review import ReviewService
from teatree.cli.review.own_mr import owner_authored_mr
from teatree.core.colleague_actions import preset_action_name
from teatree.core.models import BotPing, OnBehalfApproval
from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict, resolve_on_behalf_verdict
from tests._control_store import ControlStore
from tests._merge_request_detail import open_merge_request
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core._on_behalf_gate_helpers import seed_away_posture, seed_forbidding_posture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_OWNER = "repo-owner"
_COLLEAGUE = "someone.else"
_REPO = "org/product"
_MR = 42
_TARGET = f"{_REPO}!{_MR}"
_ACKNOWLEDGEMENT = "Thanks for the review."


class _AuthoredStubAPI:
    """GitLab API stand-in whose MR carries an explicit author, recording every call."""

    def __init__(
        self, *, author: str, identity: str = _OWNER, base_url: str = "https://gitlab.example.com/api/v4"
    ) -> None:
        self._author = author
        self._identity = identity
        self.base_url = base_url
        self.calls: list[tuple[str, str]] = []

    def current_username(self) -> str:
        return self._identity

    def get_json(self, endpoint: str) -> object:
        self.calls.append(("get_json", endpoint))
        if endpoint.endswith(f"/merge_requests/{_MR}"):
            if not self._author:
                return open_merge_request(id=_MR)
            return open_merge_request(id=_MR, iid=_MR, author={"username": self._author})
        if endpoint.endswith("/draft_notes"):
            return []
        if endpoint.rstrip("/").rsplit("/", 1)[-1].isdigit():
            return {"id": 1, "resolvable": True, "resolved": True}
        if endpoint.endswith("/approvals"):
            return {"approved_by": []}
        return []

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[object]:
        self.calls.append(("get_json_paginated", endpoint))
        return []

    def post_json(self, endpoint: str, payload: object) -> dict[str, object]:
        self.calls.append(("post_json", endpoint))
        del payload
        return {"id": 1, "web_url": f"https://gitlab.example.com/{_REPO}/-/merge_requests/{_MR}#note_1"}

    def post_status(self, endpoint: str) -> int:
        self.calls.append(("post_status", endpoint))
        return 200

    def put_status(self, endpoint: str, payload: object | None = None) -> int:
        self.calls.append(("put_status", endpoint))
        del payload
        return 200

    def delete(self, endpoint: str) -> int:
        self.calls.append(("delete", endpoint))
        return 204

    @property
    def published(self) -> list[str]:
        return [endpoint for kind, endpoint in self.calls if kind in {"post_json", "put_status", "delete"}]


def _service(api: object) -> ReviewService:
    service = ReviewService(token="t", repo=_REPO)
    service._get_api = lambda: api  # type: ignore[method-assign, return-value]  # ty: ignore[invalid-assignment]
    return service


def _declare_bot(control_store: ControlStore, host: str = "gitlab.example") -> None:
    control_store.set_setting("derived_forge_identities", {host: ["factory-bot"]})


class TestBotDeclaredForTheApiHostIsOwn:
    """Unit: the owner-authorship proof uses the API host's declared bots."""

    def test_an_mr_authored_by_a_bot_declared_for_the_api_host_is_own(self, control_store: ControlStore) -> None:
        _declare_bot(control_store)
        api = _AuthoredStubAPI(author="factory-bot", identity="owner-account", base_url="https://gitlab.example/api/v4")

        assert owner_authored_mr(api, _REPO, _MR) is True

    def test_a_bot_declared_only_for_another_host_is_not_own(self, control_store: ControlStore) -> None:
        _declare_bot(control_store, host="other.example")
        api = _AuthoredStubAPI(author="factory-bot", identity="owner-account", base_url="https://gitlab.example/api/v4")

        assert owner_authored_mr(api, _REPO, _MR) is False

    def test_an_api_without_a_readable_host_declares_no_bot(self, control_store: ControlStore) -> None:
        class _NoHostAPI(_AuthoredStubAPI):
            @property
            def base_url(self) -> str:
                msg = "API host unavailable"
                raise RuntimeError(msg)

            @base_url.setter
            def base_url(self, value: str) -> None:
                del value

        _declare_bot(control_store)

        assert owner_authored_mr(_NoHostAPI(author="factory-bot", identity="owner-account"), _REPO, _MR) is False

    def test_a_declared_bot_is_own_even_when_the_posting_identity_is_unresolvable(
        self, control_store: ControlStore
    ) -> None:
        class _NoIdentityAPI(_AuthoredStubAPI):
            def current_username(self) -> str:
                msg = "posting identity unavailable"
                raise RuntimeError(msg)

        _declare_bot(control_store)
        api = _NoIdentityAPI(author="factory-bot", base_url="https://gitlab.example/api/v4")

        assert owner_authored_mr(api, _REPO, _MR) is True

    @pytest.mark.parametrize("author", ["Factory-Bot", " factory-bot", "factory-bot "])
    def test_only_the_literal_login_is_own(self, control_store: ControlStore, author: str) -> None:
        _declare_bot(control_store)
        api = _AuthoredStubAPI(author=author, identity="owner-account", base_url="https://gitlab.example/api/v4")

        assert owner_authored_mr(api, _REPO, _MR) is False


class TestAuthorSideReplyOnOwnMrPosts:
    """Integration: direction 1 of the carve-out the owner granted."""

    def test_reply_on_owner_authored_mr_publishes_without_any_approval(self) -> None:
        """RED before the carve-out: this BLOCKed on the posture."""
        seed_away_posture("own_mr_replies")
        api = _AuthoredStubAPI(author=_OWNER)

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 0, msg
        assert any("discussions/d1/notes" in endpoint for endpoint in api.published), api.published
        assert not OnBehalfApproval.objects.exists(), "the carve-out must consume no approval"

    @pytest.mark.parametrize("thread", ["../../projects/9", "d1/notes", "d1?x=1", "d 1", ""])
    def test_a_discussion_id_that_is_not_one_reaches_no_api_path(self, thread: str) -> None:
        seed_away_posture("own_mr_replies")
        api = _AuthoredStubAPI(author=_OWNER)

        replied, reply_code = _service(api).reply_to_discussion(_REPO, _MR, thread, _ACKNOWLEDGEMENT)
        resolved, resolve_code = _service(api).resolve_discussion(_REPO, _MR, thread)

        assert (reply_code, resolve_code) == (2, 2)
        assert "is not a discussion id" in replied
        assert "is not a discussion id" in resolved
        assert api.published == []

    def test_reply_recognises_an_mr_authored_under_a_configured_alias(self) -> None:
        """A secondary forge handle in ``user_identity_aliases`` is still the owner's own work."""
        seed_away_posture("own_mr_replies")
        register_owner_aliases(*["owner-secondary-handle"])
        api = _AuthoredStubAPI(author="owner-secondary-handle", identity="some-other-login")

        _, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 0

    def test_reply_recognises_an_mr_authored_by_a_bot_declared_for_the_host(self, control_store: ControlStore) -> None:
        seed_away_posture("own_mr_replies")
        _declare_bot(control_store)
        api = _AuthoredStubAPI(author="factory-bot", identity="owner-account", base_url="https://gitlab.example/api/v4")

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 0, msg
        assert any("discussions/d1/notes" in endpoint for endpoint in api.published)
        assert not OnBehalfApproval.objects.exists()


class _ResolvableStubAPI(_AuthoredStubAPI):
    """Answers the post-flip read of a discussion with one resolved note."""

    def get_json(self, endpoint: str) -> object:
        if "/discussions/" in endpoint:
            self.calls.append(("get_json", endpoint))
            return {"id": endpoint.rsplit("/", 1)[-1], "notes": [{"resolvable": True, "resolved": True}]}
        return super().get_json(endpoint)


class TestResolvingAThreadOnOwnMr:
    """A resolve flip on a proved own MR is decided as ``own_mr_replies``, a colleague's MR is not."""

    def test_resolving_on_an_owner_authored_mr_goes_through_under_afk(self) -> None:
        seed_away_posture("own_mr_replies")
        api = _ResolvableStubAPI(author=_OWNER)

        msg, code = _service(api).resolve_discussion(_REPO, _MR, "1")

        assert code == 0, msg
        assert ("put_status", f"projects/{_REPO.replace('/', '%2F')}/merge_requests/{_MR}/discussions/1") in api.calls

    def test_resolving_on_a_colleagues_mr_is_held_under_afk(self) -> None:
        seed_away_posture("own_mr_replies")
        api = _AuthoredStubAPI(author="a-colleague")

        msg, code = _service(api).resolve_discussion(_REPO, _MR, "1")

        assert code == 1
        assert "approve-on-behalf" in msg
        assert not any("resolved=" in endpoint for _, endpoint in api.calls), api.calls


class TestColleagueAuthoredMrStillRefused:
    """Integration: direction 2 keeps a colleague's MR gated."""

    def test_reply_on_colleague_authored_mr_is_still_blocked(self) -> None:
        seed_forbidding_posture()
        api = _AuthoredStubAPI(author=_COLLEAGUE)

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert api.published == [], "no GitLab write may be attempted on a colleague's MR"

    def test_reply_on_colleague_mr_stays_blocked_when_a_bot_is_declared(self, control_store: ControlStore) -> None:
        seed_forbidding_posture()
        _declare_bot(control_store)
        api = _AuthoredStubAPI(author=_COLLEAGUE, base_url="https://gitlab.example/api/v4")

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert api.published == []

    def test_colleague_mr_reply_still_publishes_with_a_recorded_approval(self) -> None:
        """The pre-existing satisfier is untouched — the carve-out adds a path, it replaces none."""
        seed_forbidding_posture()
        OnBehalfApproval.record(target=_TARGET, action="reply_to_discussion", approver_id="souliane")
        api = _AuthoredStubAPI(author=_COLLEAGUE)

        _, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 0


class TestOtherOnBehalfSurfacesStillRefusedOnOwnMr:
    """Direction 3 — owner authorship exempts the REPLY, and nothing else."""

    @pytest.fixture(autouse=True)
    def _own_mr(self) -> None:
        seed_forbidding_posture()
        self.api = _AuthoredStubAPI(author=_OWNER)
        self.service = _service(self.api)

    def test_publish_draft_notes_on_own_mr_is_still_blocked(self) -> None:
        msg, code = self.service.publish_draft_notes(_REPO, _MR)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert self.api.published == []

    def test_resolve_discussion_on_own_mr_is_still_blocked(self) -> None:
        msg, code = self.service.resolve_discussion(_REPO, _MR, "d1")

        assert code == 1
        assert "approve-on-behalf" in msg
        assert self.api.published == []

    def test_update_note_on_own_mr_is_still_blocked(self) -> None:
        msg, code = self.service.update_note(_REPO, _MR, 99, "edited")

        assert code == 1
        assert "approve-on-behalf" in msg
        assert self.api.published == []

    def test_delete_discussion_on_own_mr_is_still_blocked(self) -> None:
        msg, code = self.service.delete_discussion(_REPO, _MR, 99)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert self.api.published == []

    def test_live_comment_on_own_mr_is_still_blocked(self) -> None:
        _, code = self.service.post_comment(_REPO, _MR, "note", live=True)

        assert code == 1
        assert self.api.published == []


class TestReceiptDmStillFires:
    """Direction 4 — autonomy removes the pre-ask, never the owner's visibility."""

    def test_carved_out_reply_still_dms_the_owner(self) -> None:
        seed_away_posture("own_mr_replies")
        api = _AuthoredStubAPI(author=_OWNER)

        _, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 0
        assert BotPing.objects.filter(idempotency_key__startswith=f"on_behalf_post:{_TARGET}:reply_to_discussion")


class TestAuthorshipProofFailsClosed:
    """An unproven owner is not an owner — every unreadable input keeps the reply gated."""

    @pytest.mark.parametrize(
        ("author", "identity"),
        [
            pytest.param("", _OWNER, id="mr-payload-carries-no-author"),
            pytest.param(_OWNER, "", id="posting-identity-unresolvable"),
        ],
    )
    def test_unresolvable_authorship_blocks_the_reply(self, author: str, identity: str) -> None:
        seed_forbidding_posture()
        api = _AuthoredStubAPI(author=author, identity=identity)

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert api.published == []

    def test_a_raising_forge_read_blocks_the_reply(self, tmp_path: Path) -> None:
        del tmp_path

        class _RaisingAPI(_AuthoredStubAPI):
            def get_json(self, endpoint: str) -> object:
                if endpoint.endswith(f"/merge_requests/{_MR}"):
                    msg = "gitlab is down"
                    raise RuntimeError(msg)
                return super().get_json(endpoint)

        seed_forbidding_posture()
        api = _RaisingAPI(author=_OWNER)

        msg, code = _service(api).reply_to_discussion(_REPO, _MR, "d1", _ACKNOWLEDGEMENT)

        assert code == 1
        assert "approve-on-behalf" in msg
        assert api.published == []

    def test_owner_authored_mr_is_false_when_the_identity_lookup_raises(self) -> None:
        class _NoIdentityAPI(_AuthoredStubAPI):
            def current_username(self) -> str:
                msg = "401"
                raise RuntimeError(msg)

        assert owner_authored_mr(_NoIdentityAPI(author=_OWNER), _REPO, _MR) is False


class TestTheOwnMrNameIsActionScoped:
    """``own_mr=True`` renames only the author-side actions to ``own_mr_replies``; the preset decides that name."""

    @pytest.mark.parametrize("action", ["approve", "unapprove", "publish_draft_notes", "update_note"])
    def test_own_mr_does_not_rename_any_other_action(self, action: str) -> None:
        assert preset_action_name(action, own_mr=True) == action
        assert (
            resolve_on_behalf_verdict(action, OnBehalfContext(own_mr=True), action_held=True) is OnBehalfVerdict.BLOCK
        )

    def test_reply_without_proved_authorship_is_colleague_review(self) -> None:
        assert preset_action_name("reply_to_discussion", own_mr=False) == "colleague_pr_review"
        assert preset_action_name("reply_to_discussion", own_mr=True) == "own_mr_replies"
