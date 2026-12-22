import os
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import httpx
from click.testing import Result
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.review.operator_approval import (
    OperatorApprover,
    claim_publish_audit,
    identity_refusal,
    publish_operator_approval,
)
from teatree.cli.review.review_readback import ReviewArtifactNotVerifiedError
from teatree.cli.review.service import ReviewService
from teatree.core.mode_resolution import owner_voice_forbidden
from teatree.core.modelkit.gate_verdict import ReadOutcome
from teatree.core.models import (
    ConfigSetting,
    OnBehalfApproval,
    OnBehalfAudit,
    OperatorGrant,
    OperatorIdentity,
    PullRequest,
    ReviewVerdict,
    Ticket,
)
from teatree.core.models.operator_grant import OperatorGrantTokens
from teatree.core.publishing.forge_head import ForgeHead
from tests._consented_approve import no_consented_approve
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

_HEAD = "a" * 40


class ApprovalAPI:
    def __init__(
        self,
        username: str = "alice",
        *,
        reviewed: bool = True,
        state: str = "opened",
        read_back_fails: bool = False,
        draft_notes: list[dict[str, object]] | httpx.HTTPError | None = None,
    ) -> None:
        self.username = username
        self.reviewed = reviewed
        self.approved = True
        self.posts = 0
        self.state = state
        self.read_back_fails = read_back_fails
        self.draft_notes = draft_notes

    def current_username(self) -> str:
        return self.username

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        if "/draft_notes" in endpoint:
            if isinstance(self.draft_notes, httpx.HTTPError):
                raise self.draft_notes
            return self.draft_notes or []
        return [{"notes": [{"author": {"username": self.username}}]}] if self.reviewed else []

    def post_status(self, endpoint: str, payload: dict[str, object] | None = None) -> int:
        assert payload is None or payload == {"sha": _HEAD}
        self.posts += 1
        self.approved = not endpoint.endswith("/unapprove")
        return 200

    def get_json(self, endpoint: str) -> dict[str, object]:
        if not endpoint.endswith("/approvals"):
            return {"state": self.state, "draft": False, "sha": _HEAD}
        if self.read_back_fails and self.posts:
            message = "read-back down"
            raise httpx.ConnectError(message)
        return {"approved_by": [{"user": {"username": self.username}}] if self.approved else []}


class TestOperatorApproval(TestCase):
    def setUp(self) -> None:
        self.enterContext(no_consented_approve())
        seed_permitting_posture()
        ConfigSetting.objects.create(
            scope="",
            key="operator_oauth_apps",
            value={
                "gitlab": {
                    "client_id": "client",
                    "client_secret_pass_key": "gitlab/oauth-app",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        self.alice = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        self.bob = get_user_model().objects.create_superuser(username="bob", email="", password=None)
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        OperatorIdentity.objects.create(user=self.bob, platform="gitlab", handle="bob", external_id="2")
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/org/repo/-/merge_requests/7", requested_by="gitlab:alice"
        )
        ReviewVerdict.objects.create(
            ticket=ticket,
            slug="org/repo",
            pr_id=7,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            gh_verify_result="green",
        )
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                return_value=ForgeHead(_HEAD, approved_at_head=False),
            )
        )
        self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green")
        )

    def _grant(self, user: AbstractBaseUser, access: str, *, scope: str = "api") -> None:
        OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=OperatorGrantTokens(
                access_token=access,
                refresh_token=f"{access}-refresh",
                expires_at=timezone.now() + timedelta(hours=1),
                scope=scope,
            ),
        )

    def _invoke(self, action: str, *, username: str = "alice", **merge_request: Any) -> tuple[Result, list[str]]:
        observed: list[str] = []
        api = self.api = ApprovalAPI(username, **merge_request)

        def api_for(service: ReviewService) -> ApprovalAPI:
            assert service.oauth
            observed.append(service.token)
            return api

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "owner-personal-token"}),
            patch.object(ReviewService, "_get_api", api_for),
        ):
            result = CliRunner().invoke(app, ["review", action, "org/repo", "7"])
        return result, observed

    def test_approval_uses_requesters_grant_and_consumes_that_persons_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        self._grant(self.bob, "bob-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 0, result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None
        assert OnBehalfAudit.objects.get(approval=approval).approver_id == "gitlab:alice"

    def test_a_merge_request_merged_before_the_write_is_not_approved_and_keeps_the_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, _tokens = self._invoke("approve", state="merged")

        assert result.exit_code != 0
        assert "not open" in result.output
        assert self.api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_published_note_does_not_allow_approval_with_an_unpublished_inline_finding(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        draft = {"id": 12, "author": {"username": "alice"}, "position": {"new_line": 8}}
        result, _tokens = self._invoke("approve", draft_notes=[draft])

        assert result.exit_code == 1, result.output
        assert "draft" in result.output
        assert self.api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_unavailable_drafts_hold_approval_and_keep_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, _tokens = self._invoke("approve", draft_notes=httpx.ConnectError("draft notes unavailable"))

        assert result.exit_code == 1, result.output
        assert "could not read draft notes" in result.output
        assert self.api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_published_note_does_not_allow_approval_with_a_general_draft(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        draft = {"id": 12, "author": {"username": "alice"}, "note": "The command needs to handle empty input."}

        result, _tokens = self._invoke("approve", draft_notes=[draft])

        assert result.exit_code == 1, result.output
        assert "draft" in result.output
        assert self.api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_an_approval_whose_read_back_fails_lands_and_spends_the_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, _tokens = self._invoke("approve", read_back_fails=True)

        assert result.exit_code == 0, result.output
        approval.refresh_from_db()
        assert approval.consumed_at is not None

    def test_other_persons_consent_cannot_use_requesters_grant(self) -> None:
        self._grant(self.alice, "alice-access")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:bob")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert tokens == []
        assert not OnBehalfAudit.objects.exists()

    def test_missing_requester_grant_never_falls_back_to_owner_token(self) -> None:
        self._grant(self.bob, "bob-access")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "gitlab:alice" in result.output
        assert "t3 login gitlab" in result.output
        assert tokens == []

    def test_requester_without_an_active_operator_login_cannot_approve(self) -> None:
        Ticket.objects.update(requested_by="gitlab:unknown")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:unknown")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "no active operator login" in result.output
        assert tokens == []

    def test_slack_requester_without_a_gitlab_login_cannot_approve(self) -> None:
        Ticket.objects.update(requested_by="slack:U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        self._grant(self.alice, "alice-access")
        OperatorIdentity.objects.filter(user=self.alice, platform="gitlab").delete()
        OnBehalfApproval.record("org/repo!7", "approve", "slack:U-ALICE")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "no GitLab operator login" in result.output
        assert tokens == []

    def test_personal_token_never_approves_without_a_grant(self) -> None:
        Ticket.objects.update(requested_by="")
        api = ApprovalAPI()
        for action in ("approve", "unapprove"):
            OnBehalfApproval.record("org/repo!7", action, "gitlab:alice")
            with (
                patch.dict(os.environ, {"GITLAB_TOKEN": "owner-personal-token"}),
                patch.object(
                    ReviewService, "read_gitlab_token", return_value=ReadOutcome(value="owner-token", failed=False)
                ) as read_token,
                patch.object(ReviewService, "_get_api", return_value=api),
            ):
                result = CliRunner().invoke(app, ["review", action, "org/repo", "7"])
            assert result.exit_code == 1, result.output
            assert "t3 login gitlab --approvals" in result.output
            read_token.assert_not_called()
        assert api.posts == 0
        assert not OnBehalfApproval.objects.filter(consumed_at__isnull=False).exists()

    def test_grant_without_the_api_scope_refuses_and_keeps_the_consent(self) -> None:
        self._grant(self.alice, "alice-access", scope="read_user")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "approval scope" in result.output
        assert tokens == []
        approval.refresh_from_db()
        assert approval.consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_a_forbidding_posture_does_not_stop_a_recorded_consent(self) -> None:
        seed_forbidding_posture()
        assert owner_voice_forbidden()
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 0, result.output
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None

    def test_a_permitting_posture_does_not_stand_in_for_the_consent(self) -> None:
        self._grant(self.alice, "alice-access")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "No consent" in result.output
        assert tokens == []

    def test_blank_requester_resolves_to_the_sole_consenting_operators_grant(self) -> None:
        Ticket.objects.update(requested_by="")
        self._grant(self.alice, "alice-access")
        self._grant(self.bob, "bob-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 0, result.output
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None
        assert OnBehalfAudit.objects.get(approval=approval).approver_id == "gitlab:alice"

    def test_blank_requester_with_two_consenting_operators_posts_nothing(self) -> None:
        Ticket.objects.update(requested_by="")
        self._grant(self.alice, "alice-access")
        self._grant(self.bob, "bob-access")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:bob")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "gitlab:alice" in result.output
        assert "gitlab:bob" in result.output
        assert tokens == []
        assert not OnBehalfAudit.objects.exists()

    def test_blank_requester_without_a_consent_names_the_approve_on_behalf_remedy(self) -> None:
        Ticket.objects.update(requested_by="")
        self._grant(self.alice, "alice-access")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "approve-on-behalf org/repo!7 approve --approver" in result.output
        assert tokens == []

    def test_blank_requester_with_a_bare_consent_identity_names_the_platform_handle_remedy(self) -> None:
        Ticket.objects.update(requested_by="")
        self._grant(self.alice, "alice-access")
        OnBehalfApproval.record("org/repo!7", "approve", "alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "platform:handle" in result.output
        assert tokens == []

    def test_unknown_forge_is_refused_without_posting(self) -> None:
        self._grant(self.alice, "alice-access")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result = CliRunner().invoke(app, ["review", "approve", "org/repo", "7", "--forge", "bitbucket"])

        assert result.exit_code == 1
        assert "unknown forge 'bitbucket'" in result.output

    def test_target_with_two_owning_tickets_refuses_without_guessing_the_operator(self) -> None:
        mirror = Ticket.objects.create(issue_url="https://gitlab.com/org/repo/-/issues/9")
        url = "https://gitlab.com/org/repo/-/merge_requests/7"
        for ticket, alias in (
            (Ticket.objects.get(requested_by="gitlab:alice"), url),
            (mirror, f"{url}/"),
        ):
            PullRequest.objects.create(ticket=ticket, url=alias, repo="org/repo", iid="7")
        self._grant(self.alice, "alice-access")
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert "multiple owning tickets" in result.output
        assert tokens == []

    def test_claim_lost_to_a_concurrent_publisher_writes_nothing(self) -> None:
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        OnBehalfApproval.objects.filter(pk=approval.pk).update(consumed_at=timezone.now())
        writes: list[str] = []

        def post() -> tuple[str, int]:
            writes.append("posted")
            return "OK", 0

        message, code = claim_publish_audit(approval, post)

        assert code == 1
        assert "No consent from gitlab:alice" in message
        assert writes == []
        assert not OnBehalfAudit.objects.exists()

    def test_unverified_artifact_releases_the_consent_and_returns_the_reason(self) -> None:
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        def unverified() -> tuple[str, int]:
            message = "approval not on the MR"
            raise ReviewArtifactNotVerifiedError(message)

        message, code = claim_publish_audit(approval, unverified)

        assert (message, code) == ("approval not on the MR", 1)
        approval.refresh_from_db()
        assert approval.consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_write_crash_releases_the_consent_and_propagates(self) -> None:
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        def crash() -> tuple[str, int]:
            message = "forge unreachable"
            raise ConnectionError(message)

        with self.assertRaisesMessage(ConnectionError, "forge unreachable"):
            claim_publish_audit(approval, crash)

        approval.refresh_from_db()
        assert approval.consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_unapproval_uses_requester_grant_and_consumes_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "unapprove", "gitlab:alice")

        result, tokens = self._invoke("unapprove")

        assert result.exit_code == 0, result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None
        assert OnBehalfAudit.objects.get(approval=approval).action == "unapprove"

    def test_slack_requester_approval_uses_linked_gitlab_grant_and_slack_consent(self) -> None:
        Ticket.objects.update(requested_by="slack:U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "slack:U-ALICE")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 0, result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None
        assert OnBehalfAudit.objects.get(approval=approval).approver_id == "slack:U-ALICE"

    def test_slack_requester_approval_accepts_the_grants_other_linked_gitlab_identity(self) -> None:
        Ticket.objects.update(requested_by="slack:U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice-alt", external_id="3")
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "slack:U-ALICE")

        result, tokens = self._invoke("approve", username="alice-alt")

        assert result.exit_code == 0, result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None

    def test_slack_requester_unapproval_uses_linked_gitlab_grant(self) -> None:
        Ticket.objects.update(requested_by="slack:U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "unapprove", "slack:U-ALICE")

        result, tokens = self._invoke("unapprove")

        assert result.exit_code == 0, result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is not None

    def test_other_slack_users_consent_cannot_use_requesters_grant(self) -> None:
        Ticket.objects.update(requested_by="slack:U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        OperatorIdentity.objects.create(user=self.bob, platform="slack", handle="U-BOB")
        self._grant(self.alice, "alice-access")
        OnBehalfApproval.record("org/repo!7", "approve", "slack:U-BOB")

        result, tokens = self._invoke("approve")

        assert result.exit_code == 1
        assert tokens == []
        assert not OnBehalfAudit.objects.exists()

    def test_publisher_refuses_a_slack_consent_bound_to_another_forge_user(self) -> None:
        OperatorIdentity.objects.create(user=self.bob, platform="slack", handle="U-BOB")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "slack:U-BOB")
        api = ApprovalAPI(username="alice")
        service = ReviewService("alice-oauth", repo="org/repo", api=api, oauth=True)

        message, code = publish_operator_approval(
            service, "org/repo", 7, "approve", OperatorApprover("slack:U-BOB", "gitlab:alice")
        )

        assert code == 1
        assert "different users" in message
        assert api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_identity_refusal_only_equates_forge_identities_of_one_operator(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE-2")
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice-alt", external_id="3")
        slack_pair = OperatorApprover("slack:U-ALICE", "slack:U-ALICE")
        forge_pair = OperatorApprover("slack:U-ALICE", "gitlab:alice")

        assert identity_refusal(slack_pair, "slack:U-ALICE-2")
        assert identity_refusal(forge_pair, "gitlab:alice-alt") == ""

    def test_grant_with_another_forge_identity_refuses_and_preserves_consent(self) -> None:
        self._grant(self.alice, "alice-access")
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        result, tokens = self._invoke("approve", username="bob")

        assert result.exit_code == 1
        assert "identity does not match" in result.output
        assert tokens
        assert set(tokens) == {"alice-access"}
        approval.refresh_from_db()
        assert approval.consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_publisher_refuses_personal_token_even_with_consent(self) -> None:
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        api = ApprovalAPI()
        service = ReviewService("personal-token", repo="org/repo", api=api)

        with patch.object(api, "post_status", wraps=api.post_status) as post:
            message, code = publish_operator_approval(service, "org/repo", 7, "approve", "gitlab:alice")

        assert code == 1
        assert "OAuth grant required" in message
        post.assert_not_called()
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_approval_consent_without_same_identity_review_note_cannot_publish(self) -> None:
        approval = OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        api = ApprovalAPI(reviewed=False)
        service = ReviewService("alice-oauth", repo="org/repo", api=api, oauth=True)

        message, code = publish_operator_approval(service, "org/repo", 7, "approve", "gitlab:alice")

        assert code == 1
        assert "review before approve" in message
        assert api.posts == 0
        approval.refresh_from_db()
        assert approval.consumed_at is None

    def test_forge_approval_runs_without_a_database_write_lock(self) -> None:
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")
        api = ApprovalAPI()
        service = ReviewService("alice-oauth", repo="org/repo", api=api, oauth=True)
        baseline_savepoints = len(connection.savepoint_ids)
        post_status = api.post_status

        def unlocked_username() -> str:
            assert len(connection.savepoint_ids) == baseline_savepoints
            return "alice"

        def unlocked_post(endpoint: str, payload: dict[str, object] | None = None) -> int:
            assert len(connection.savepoint_ids) == baseline_savepoints
            return post_status(endpoint, payload)

        with (
            patch.object(api, "current_username", side_effect=unlocked_username),
            patch.object(api, "post_status", side_effect=unlocked_post),
        ):
            message, code = publish_operator_approval(service, "org/repo", 7, "approve", "gitlab:alice")
        assert code == 0, message
