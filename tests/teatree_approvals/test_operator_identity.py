"""The owner's account as the scanner meets it: asked of the real forge writer, which alone holds the person credential."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.approvals.operator_identity import OperatorIdentity
from teatree.approvals.operator_merge_scope import OperatorRefusedError
from teatree.approvals.owner_approval import factory_policy_applies
from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS
from teatree.cli.review.on_behalf import check_on_behalf
from teatree.core.backend_protocols import ForgeMergeResult, PrMessage
from teatree.core.gates.privacy_gate import PrivacyGateResult, PrivacyMatch
from teatree.core.merge.bound_token import BoundTokenScopeError, bound_merge, bound_token_active
from teatree.core.merge.execution import verified_merge_forge_account
from teatree.core.models import ConfigSetting, Mode, ModeOverride, OnBehalfApproval, OnBehalfAudit
from teatree.core.models.operator_identity import OperatorIdentity as CoreOperatorIdentity
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.forge_writer.owner_request import Verb
from teatree.forge_writer.receipt_seal import VERSION
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.loop.scanners.unaudited_merge import factory_merged
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.pr_ref import PrRef
from tests._admin_merge_kit import answer_merge_card, merge_cards, recorded_merge_card
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, approval
from tests._owner_verb_kit import (
    APPROVED_AT,
    BOT,
    FACTORY,
    OWNER,
    POOL_TOKEN,
    CountingForge,
    cold_review,
    issued_clear,
    receipt_keys,
    thread,
    writer_with_owner_pool,
)
from tests._second_opinion_kit import ALLOW, BLOCK, second_opinion_allows
from tests._source_activity_kit import declare_factory_logins

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

_IID = 593
_MR_URL = f"https://gitlab.com/{FACTORY}/-/merge_requests/{_IID}"
_REF = PrRef(FACTORY, _IID, "gitlab")
_BILLINGAPI = "example-group/tooling/billingapi"
_NO_WRITER = "/nonexistent/forge-writer.sock"
_APPROVED_BY_OWNER = [(OWNER, APPROVED_AT)]


class _DefaultBackend:
    """What the keystone would merge with outside the owner's scope: the factory bot's own bound merge."""

    def __init__(self) -> None:
        self.merges: list[str] = []

    def merge_pr_squash_bound(self, *, slug: str, **_: object) -> ForgeMergeResult:
        self.merges.append(slug)
        return ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha="")


def _list(*slugs: str) -> None:
    ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: list(slugs)}})


def _resolve(*, author: str = BOT, owner: str = OWNER, **fields: object) -> OperatorIdentity:
    merge_request = cast("GitLabMergeRequest", FakeMergeRequest(_MR_URL, author=author, **fields))
    return OperatorIdentity.resolve(merge_request, author=author, owner=owner)


def _approve(**fields: object) -> str:
    issued_clear(_IID)
    return _resolve(**fields).approve(_REF, cold_review(_IID), HEAD)


def _merge(backend: _DefaultBackend, *, slug: str = FACTORY, squash: bool = True) -> ForgeMergeResult:
    query = SimpleNamespace(ref=PrRef(slug, _IID, "gitlab"), backend=backend)
    return bound_merge(
        cast("CodeHostQuery", query),
        expected_head_oid=HEAD,
        message=PrMessage(title="feat: a change", body=""),
        squash=squash,
    )


def _admin_decided() -> None:
    answer_merge_card(
        recorded_merge_card(_MR_URL, slug=FACTORY, pr_id=_IID, head=HEAD, title="Wire the widget rollout")
    )


@contextmanager
def _writer(forge: CountingForge) -> Generator[None]:
    with writer_with_owner_pool(forge) as (socket, _seen), patch.dict(os.environ, {SOCKET_SETTING: socket}):
        yield


@contextmanager
def _writer_socket_at(path: str) -> Generator[None]:
    with patch.dict(os.environ, {SOCKET_SETTING: path}):
        yield


@contextmanager
def _the_writers_answer(verb: Verb, failure: type[httpx.TransportError], *, after_sending: bool) -> Generator[None]:
    handle = httpx.HTTPTransport.handle_request

    def answering(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.path != f"/v1/{verb.value}":
            return handle(transport, request)
        if after_sending:
            handle(transport, request).close()
        raise failure(request.url.path, request=request)

    with patch.object(httpx.HTTPTransport, "handle_request", answering):
        yield


@dataclass
class _MergeAnswerLost(CountingForge):
    def request(
        self, method: str, url: str, *, headers: dict[str, str], json: object = None, **extra: object
    ) -> httpx.Response:
        answer = super().request(method, url, headers=headers, json=json, **extra)
        if url.endswith("/merge"):
            raise httpx.ReadTimeout(url)
        return answer


class _OwnerCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        declare_factory_logins(self, {"gitlab.com": [BOT]})


class TestTheApprovingAccountIsProvedBeforeAnythingIsAsked(_OwnerCase):
    def test_a_missing_owner_is_refused_naming_the_identity_and_never_promoted_to_another_account(self) -> None:
        with (
            _writer_socket_at(_NO_WRITER),
            patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=""),
            pytest.raises(OperatorRefusedError, match="could not establish an approving identity"),
        ):
            _resolve()

    def test_an_account_that_is_the_merge_request_author_is_refused(self) -> None:
        with (
            _writer_socket_at(_NO_WRITER),
            pytest.raises(OperatorRefusedError, match="is the author of this merge request"),
        ):
            _resolve(author=OWNER)

    def test_an_account_that_is_not_the_owner_the_scanner_acts_for_is_refused(self) -> None:
        with _writer_socket_at(_NO_WRITER), pytest.raises(OperatorRefusedError, match="is not the owner"):
            _resolve(owner="someone-else")

    def test_a_venue_without_a_writer_socket_is_refused(self) -> None:
        with patch.dict(os.environ):
            os.environ.pop(SOCKET_SETTING, None)
            with pytest.raises(OperatorRefusedError, match="writer socket is not configured"):
                _resolve()

    def test_the_resolved_identity_is_the_owner_account(self) -> None:
        with _writer_socket_at(_NO_WRITER):
            assert _resolve().username == OWNER


class TestTheFactoryPolicyFollowsTheAuthorAlone(_OwnerCase):
    def _applies(self, author: str, *listed: str) -> bool:
        _list(*listed)
        return factory_policy_applies(cast("GitLabMergeRequest", FakeMergeRequest(_MR_URL, author=author)))

    def test_the_factorys_own_merge_request_follows_it_whatever_the_list_holds(self) -> None:
        for listed in ((), (FACTORY,), (_BILLINGAPI,)):
            with self.subTest(listed=listed):
                assert self._applies(BOT, *listed)

    def test_a_merge_request_a_person_wrote_never_follows_it_with_its_repository_listed(self) -> None:
        for author in ("a-colleague", OWNER):
            with self.subTest(author=author):
                assert not self._applies(author, FACTORY)

    def test_a_merge_request_on_another_repository_never_follows_it(self) -> None:
        other = FakeMergeRequest(f"https://gitlab.com/group/elsewhere/-/merge_requests/{_IID}", author=BOT)
        _list("group/elsewhere")

        assert not factory_policy_applies(cast("GitLabMergeRequest", other))


class TestTheOperatorApprovesThroughTheWriterUnderTheRealPostureChain(_OwnerCase):
    def setUp(self) -> None:
        super().setUp()
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture this test exercises")
        _list(FACTORY)
        declare_factory_logins(self, {"gitlab.com": [BOT]})
        self.enterContext(second_opinion_allows())
        self.enterContext(
            patch(
                "teatree.approvals.operator_identity.scan_outbound_text",
                lambda **kw: PrivacyGateResult(target_repo=kw["target_repo"], is_public=False),
            )
        )

    def test_one_review_note_and_then_the_approval_are_made_with_the_owner_pool_credential_in_afk(self) -> None:
        forge = CountingForge()
        with _writer(forge):
            assert _approve() == ""

        assert forge.landed == [("POST", "notes"), ("POST", "approve")]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        assert HEAD[:8] in str(forge.writes[0][3])
        assert not OnBehalfApproval.objects.exists()
        assert not OnBehalfAudit.objects.exists()

    def test_an_approval_whose_answer_never_came_back_is_not_reported_as_unwritten(self) -> None:
        forge = CountingForge()
        with _writer(forge), _the_writers_answer(Verb.APPROVE, httpx.ReadTimeout, after_sending=True):
            refusal = _approve()

        assert forge.landed == [("POST", "notes"), ("POST", "approve")]
        assert "may have been made" in refusal
        assert "nothing was written" not in refusal

    def test_the_lift_does_not_outlive_the_operators_step(self) -> None:
        with _writer(CountingForge()):
            assert _approve() == ""

        assert "blocked by the active posture" in check_on_behalf(FACTORY, _IID, "approve")

    def test_a_colleague_approval_goes_through_the_writer_under_the_owners_one_shot_consent(self) -> None:
        user = get_user_model().objects.create_superuser(username=OWNER, email=None, password=None)
        identity = CoreOperatorIdentity.objects.create(user=user, platform="gitlab", handle=OWNER)
        OnBehalfApproval.record(f"{FACTORY}!{_IID}", "approve", identity.key)
        forge = CountingForge(author="a-colleague")
        with _writer(forge):
            refusal = _approve(author="a-colleague")

        assert refusal == ""
        assert ("POST", "approve") in forge.landed
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        assert not OnBehalfApproval.has_unconsumed(f"{FACTORY}!{_IID}", "approve")

    def test_a_colleague_approval_with_no_recorded_consent_goes_through_under_the_standing_design(self) -> None:
        forge = CountingForge(author="a-colleague")
        with _writer(forge):
            refusal = _approve(author="a-colleague")

        assert refusal == ""
        assert forge.landed == [("POST", "approve")]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}

    def test_an_operator_who_already_has_a_note_posts_no_second_one(self) -> None:
        earlier = {"notes": [{"id": 1, "body": "Reviewed earlier", "author": {"username": OWNER}}]}
        forge = CountingForge(discussions=[earlier])
        with _writer(forge):
            assert _approve(threads=[earlier]) == ""

        assert forge.landed == [("POST", "approve")]

    def test_a_block_answer_refuses_before_any_note_or_approval_is_written(self) -> None:
        forge = CountingForge()
        with patch("teatree.agents.one_shot.run_one_shot_strict", return_value=BLOCK), _writer(forge):
            refusal = _approve()

        assert "the second opinion holds approve" in refusal
        assert forge.writes == []

    def test_a_review_note_the_outbound_scan_refuses_is_not_posted_and_nothing_is_approved(self) -> None:
        refused = PrivacyGateResult(FACTORY, is_public=True, matches=(PrivacyMatch("synthetic_pattern", "x", 0),))
        forge = CountingForge()
        with patch("teatree.approvals.operator_identity.scan_outbound_text", return_value=refused), _writer(forge):
            refusal = _approve()

        assert "privacy gate refused" in refusal
        assert forge.writes == []

    def test_a_factory_authored_merge_request_is_approved_with_no_repository_listed(self) -> None:
        _list()
        forge = CountingForge()
        with _writer(forge):
            refusal = _approve()

        assert refusal == ""
        assert forge.landed == [("POST", "notes"), ("POST", "approve")]

    def test_a_factory_authored_merge_request_is_approved_with_only_another_repository_listed(self) -> None:
        _list(_BILLINGAPI)
        forge = CountingForge()
        with _writer(forge):
            refusal = _approve()

        assert refusal == ""
        assert forge.landed == [("POST", "notes"), ("POST", "approve")]

    def test_a_policy_that_changes_during_the_second_opinion_withholds_the_approval(self) -> None:
        consent = OnBehalfApproval.record(f"{FACTORY}!{_IID}", "approve", "gitlab:another-owner")
        policy = iter([True, False])

        forge = CountingForge()
        with (
            patch("teatree.approvals.operator_identity.factory_policy_applies", side_effect=lambda _mr: next(policy)),
            patch("teatree.agents.one_shot.run_one_shot_strict", return_value=ALLOW),
            _writer(forge),
        ):
            refusal = _approve()

        consent.refresh_from_db()
        assert refusal
        assert forge.writes == []
        assert consent.consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_a_refusal_of_the_writer_is_returned_with_its_reason_and_writes_nothing(self) -> None:
        forge = CountingForge(discussions=[thread(resolved=False)])
        with _writer(forge):
            refusal = _approve()

        assert "1 thread(s) are unresolved" in refusal
        assert forge.writes == []

    def test_an_unreachable_writer_is_a_refusal_not_an_exception(self) -> None:
        with _writer_socket_at(_NO_WRITER):
            refusal = _approve()

        assert "the forge writer could not be reached" in refusal


@pytest.mark.usefixtures("cold_config_store")
class TestTheMergeGoesThroughTheWriterInsideItsScope(_OwnerCase):
    @staticmethod
    def _scope(identity: OperatorIdentity, slug: str = FACTORY):
        cold_review(_IID)
        issued_clear(_IID)
        _admin_decided()
        return identity.merging(slug)

    def test_the_owners_gitlab_approval_at_the_head_is_the_admin_decision_and_no_card_is_raised(self) -> None:
        Operator.objects.update(holds_merge_pool=False)
        Operator.objects.update_or_create(
            gitlab_handle=OWNER, defaults={"role": OperatorRole.ADMIN, "holds_merge_pool": True, "slack_id": "U-OWNER"}
        )
        approved = FakeMergeRequest(_MR_URL, approvers=[approval(OWNER, AFTER_PUSH)])
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        cold_review(_IID)
        issued_clear(_IID)

        with (
            _writer(forge),
            patch.object(GitLabMergeRequest, "for_url", return_value=approved),
            _resolve().merging(FACTORY),
        ):
            result = _merge(backend)

        assert result.returncode == 0
        assert [method for method, _url, _token, _body in forge.writes] == ["PUT"]
        assert merge_cards() == []

    def test_inside_the_scope_the_merge_is_the_writers_and_outside_it_is_the_default_one(self) -> None:
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with _writer(forge):
            with self._scope(_resolve()):
                inside = _merge(backend)
            outside = _merge(backend)

        assert (inside.returncode, outside.returncode) == (0, 0)
        assert [(method, token) for method, _url, token, _body in forge.writes] == [("PUT", POOL_TOKEN)]
        assert backend.merges == [FACTORY]

    def test_inside_the_scope_the_merging_account_is_the_operator_and_outside_it_the_worker_account(self) -> None:
        worker = SimpleNamespace(current_user=lambda: BOT)
        query = cast("CodeHostQuery", SimpleNamespace(ref=_REF, backend=worker))
        with _writer_socket_at(_NO_WRITER):
            with self._scope(_resolve()):
                inside = verified_merge_forge_account(query)
            outside = verified_merge_forge_account(query)

        assert (inside, outside) == (OWNER, BOT)

    def test_a_merge_the_writer_refuses_fails_with_its_reason_and_nothing_reaches_the_forge(self) -> None:
        forge, backend = CountingForge(), _DefaultBackend()
        with _writer(forge), self._scope(_resolve()):
            result = _merge(backend)

        assert result.returncode == 1
        assert "HTTP 422: refused by the forge writer" in result.stderr
        assert "not approved by an account other than its author" in result.stderr
        assert (forge.writes, backend.merges) == ([], [])

    def test_an_unreachable_writer_fails_the_merge_naming_it(self) -> None:
        backend = _DefaultBackend()
        with _writer_socket_at(_NO_WRITER), self._scope(_resolve()):
            result = _merge(backend)

        assert result.returncode == 1
        assert "the forge writer could not be reached" in result.stderr
        assert backend.merges == []

    def test_a_merge_the_writer_made_but_whose_answer_never_came_back_may_be_the_factorys_merge(self) -> None:
        """Mutant: record any lost answer as a failed merge and a factory merge with no audit raises no alert."""
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with (
            _writer(forge),
            self._scope(_resolve()),
            _the_writers_answer(Verb.MERGE, httpx.ReadTimeout, after_sending=True),
        ):
            result = _merge(backend)

        assert result.returncode == 1
        assert forge.landed == [("PUT", "merge")]
        assert factory_merged(FACTORY, _IID)

    def test_a_merge_gitlab_made_but_never_answered_may_be_the_factorys_merge(self) -> None:
        forge, backend = _MergeAnswerLost(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with _writer(forge), self._scope(_resolve()):
            result = _merge(backend)

        assert result.returncode == 1
        assert forge.landed == [("PUT", "merge")]
        assert factory_merged(FACTORY, _IID)

    def test_a_merge_the_writer_never_received_is_not_the_factorys_merge(self) -> None:
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with (
            _writer(forge),
            self._scope(_resolve()),
            _the_writers_answer(Verb.MERGE, httpx.ConnectError, after_sending=False),
        ):
            result = _merge(backend)

        assert result.returncode == 1
        assert forge.writes == []
        assert not factory_merged(FACTORY, _IID)

    def test_a_no_squash_merge_asks_the_writer_for_a_merge_commit(self) -> None:
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with _writer(forge), self._scope(_resolve()):
            result = _merge(backend, squash=False)

        assert result.returncode == 0
        [(_method, _url, token, body)] = forge.writes
        assert (token, body) == (POOL_TOKEN, {"sha": HEAD, "squash": False, "merge_commit_message": "feat: a change"})
        assert backend.merges == []

    def test_a_merge_commit_gitlab_squashed_anyway_is_kept_as_a_success_and_named_on_stderr(self) -> None:
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER, squashes_anyway=True), _DefaultBackend()
        with _writer(forge), self._scope(_resolve()):
            result = _merge(backend, squash=False)

        assert result.returncode == 0
        assert "squashed it anyway" in result.stderr

    def test_another_repository_inside_the_scope_is_refused_not_merged_as_the_default_account(self) -> None:
        forge, backend = CountingForge(approvers=_APPROVED_BY_OWNER), _DefaultBackend()
        with _writer(forge), self._scope(_resolve()), pytest.raises(BoundTokenScopeError):
            _merge(backend, slug=_BILLINGAPI)

        assert (forge.writes, backend.merges) == ([], [])
        assert not bound_token_active(FACTORY)

    def test_the_spelling_of_the_slug_does_not_open_a_second_scope(self) -> None:
        with _writer_socket_at(_NO_WRITER), self._scope(_resolve(), FACTORY.upper()):
            assert bound_token_active(FACTORY)


@pytest.mark.usefixtures("cold_config_store")
class TestTheMergerIsReadBackFromTheForge(_OwnerCase):
    @staticmethod
    def _problem_of_a_merge_by(merger: str) -> str:
        with _writer_socket_at(_NO_WRITER):
            operator = _resolve()
        merged = cast("GitLabMergeRequest", FakeMergeRequest(_MR_URL, state="merged", merged_by=merger))
        return operator.merger_problem(merged)

    def test_a_merge_the_operator_made_has_no_problem(self) -> None:
        assert self._problem_of_a_merge_by(OWNER) == ""

    def test_a_merge_another_account_made_names_that_account(self) -> None:
        problem = self._problem_of_a_merge_by(BOT)

        assert BOT in problem
        assert OWNER in problem


@pytest.mark.usefixtures("cold_config_store")
class TestAWriterThatPredatesTheAuthorFactsOpensNoFactoryReceipt(_OwnerCase):
    """An old writer reads only the first receipt version, so a person's merge request is not acted on through it."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.forge_writer.receipt_seal.READABLE_VERSIONS", frozenset({VERSION})))

    def test_a_persons_factory_merge_request_is_not_approved(self) -> None:
        forge = CountingForge(author="a-colleague")
        with _writer(forge):
            refusal = _approve(author="a-colleague")

        assert "it is not a version 1 receipt" in refusal
        assert forge.writes == []

    def test_a_persons_factory_merge_request_is_not_merged(self) -> None:
        cold_review(_IID)
        issued_clear(_IID)
        forge = CountingForge(author="a-colleague", approvers=[("another-colleague", APPROVED_AT)])
        backend = _DefaultBackend()
        with _writer(forge), _resolve(author="a-colleague").merging(FACTORY):
            result = _merge(backend)

        assert result.returncode == 1
        assert "it is not a version 1 receipt" in result.stderr
        assert (forge.writes, backend.merges) == ([], [])
