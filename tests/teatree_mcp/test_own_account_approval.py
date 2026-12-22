# test-path: cross-cutting — an MCP tool flow that crosses the approvals, review CLI and core packages.
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractBaseUser
from django.utils import timezone

from teatree.approvals import github_operator_approval as github
from teatree.cli.review.mcp_seam import register
from teatree.core.models import (
    ConfigSetting,
    McpCallAudit,
    OnBehalfApproval,
    OnBehalfAudit,
    OperatorGrant,
    OperatorIdentity,
    ReviewVerdict,
)
from teatree.core.models.on_behalf_approval import ORDER_LIFETIME, ORDER_SOURCE
from teatree.core.models.operator_grant import OperatorGrantTokens, forget_stored_grants
from teatree.core.operator_auth import dashboard_roles, operator_oauth
from teatree.core.publishing.forge_head import ForgeHead
from teatree.secret_store.secret_manager import mounted_container, read_mounted
from teatree.utils.secrets import write_pass
from tests._merge_request_detail import open_merge_request
from tests.factories import TicketFactory
from tests.teatree_mcp.test_http_transport import _ADMIN_EMAIL, _COLLEAGUE_EMAIL, _assertion, _HttpCase, _result, _rpc

_REPO = "org/repo"
_HEAD = "a" * 40
_TARGET = f"{_REPO}!7"
_URL = f"https://gitlab.com/{_REPO}/-/merge_requests/7"


class TestOwnAccountApproval(_HttpCase):
    def setUp(self) -> None:
        super().setUp()
        register()
        self.user = get_user_model().objects.get(username="bo")
        self.admin = get_user_model().objects.get(username="amy")
        dashboard_roles.grant(self.user.pk, dashboard_roles.DashRole.COLLABORATOR)
        self.admin.is_superuser = True
        self.admin.save(update_fields=["is_superuser"])
        self.ticket = TicketFactory(issue_url=_URL, requested_by="gitlab:bo")
        self.posts: list[httpx.Request] = []
        self.gitlab_exists = True
        forge = self.enterContext(httpx.Client(transport=httpx.MockTransport(self._answer_forge)))
        self.enterContext(patch("teatree.backends.gitlab.http_client.client_for_url", return_value=forge))
        self.enterContext(
            patch.dict("os.environ", {"GITLAB_TOKEN": "instance-token", "GITLAB_URL": "https://gitlab.com/api/v4"})
        )
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                return_value=ForgeHead(_HEAD, approved_at_head=False),
            )
        )
        self.checks = self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green")
        )

    def _answer_forge(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if request.method == "POST":
            self.posts.append(request)
            return httpx.Response(200, json={})
        approver = "amy" if request.headers.get("Authorization") == "Bearer admin-token" else "bo"
        match endpoint:
            case "user":
                return httpx.Response(200, json={"username": approver})
            case "discussions":
                return httpx.Response(200, json=[{"notes": [{"author": {"username": approver}}]}])
            case "approvals":
                return httpx.Response(200, json={"approved_by": [{"user": {"username": approver}}]})
            case "draft_notes":
                return httpx.Response(200, json=[])
            case "7" if not self.gitlab_exists:
                return httpx.Response(404, json={})
            case "7":
                return httpx.Response(200, json=open_merge_request(author={"username": "writer"}, sha=_HEAD))
        raise AssertionError(request.url)

    def _grant(self, user: AbstractBaseUser, token: str, *, expires_in: int = 3600) -> OperatorGrant:
        return OperatorGrant.objects.store(
            user=user,
            forge="gitlab",
            tokens=OperatorGrantTokens(
                access_token=token,
                refresh_token="collaborator-refresh",
                expires_at=timezone.now() + timedelta(seconds=expires_in),
                scope="api",
            ),
        )

    def _clean_review(self, *, url: str = _URL) -> None:
        ReviewVerdict.objects.create(
            ticket=TicketFactory(issue_url=url, role="reviewer") if url != self.ticket.issue_url else self.ticket,
            slug=_REPO,
            pr_id=7,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            gh_verify_result="green",
        )

    def _approve(self, email: str = _COLLEAGUE_EMAIL, *, forge: str = "") -> dict[str, object]:
        call = _rpc("tools/call", {"name": "review_approve", "arguments": {"repo": _REPO, "mr": 7, "forge": forge}})
        return _result(self.post(call, _assertion(email)))["structuredContent"]

    def test_collaborator_request_records_and_spends_their_own_consent(self) -> None:
        self._grant(self.user, "collaborator-token")
        self._clean_review()

        result = self._approve()

        assert result["code"] == 0, result
        [posted] = self.posts
        assert posted.url.path.endswith("/merge_requests/7/approve")
        assert posted.headers["Authorization"] == "Bearer collaborator-token"
        consent = OnBehalfApproval.objects.get(target=_TARGET, action="approve")
        assert consent.consumed_at is not None
        assert OnBehalfAudit.objects.get(approval=consent).approver_id == "gitlab:bo"
        assert McpCallAudit.objects.get(tool="review_approve").caller_key == "gitlab:bo"

    def test_signed_in_admin_cannot_spend_another_persons_consent(self) -> None:
        self._grant(self.user, "collaborator-token")
        self._grant(self.admin, "admin-token")
        self._clean_review()
        other = OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")
        own = OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy")

        result = self._approve(_ADMIN_EMAIL)

        assert "No consent from gitlab:amy" in str(result["message"])
        for consent in (other, own):
            consent.refresh_from_db()
            assert consent.consumed_at is None
        assert not self.posts

    def test_admin_needs_a_recorded_clean_review_even_with_a_review_note(self) -> None:
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["requested_by"])
        self._grant(self.admin, "admin-token")
        consent = OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy")

        result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 1, result
        assert "clean review" in str(result["message"])
        consent.refresh_from_db()
        assert consent.consumed_at is None
        assert not self.posts

    def test_admin_needs_green_checks_for_the_reviewed_head(self) -> None:
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["requested_by"])
        self._grant(self.admin, "admin-token")
        self._clean_review()
        self.checks.return_value = "failed"
        OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy")

        result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 1, result
        assert not self.posts

    def test_the_forge_write_names_the_checked_head(self) -> None:
        self._grant(self.user, "collaborator-token")
        self._clean_review()
        OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")

        result = self._approve()

        assert result["code"] == 0, result
        [posted] = self.posts
        assert posted.content
        assert json.loads(posted.content) == {"sha": _HEAD}

    def test_the_older_expired_order_is_not_spent(self) -> None:
        self._grant(self.user, "collaborator-token")
        self._clean_review()
        expired = OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo", source=f"{ORDER_SOURCE}channel:old")
        OnBehalfApproval.objects.filter(pk=expired.pk).update(
            created_at=timezone.now() - ORDER_LIFETIME - timedelta(seconds=1)
        )
        live = OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")

        result = self._approve()

        assert result["code"] == 0, result
        expired.refresh_from_db()
        live.refresh_from_db()
        assert expired.consumed_at is None
        assert live.consumed_at is not None
        assert OnBehalfAudit.objects.get().approval_id == live.pk

    def test_consent_that_expires_after_selection_cannot_be_claimed(self) -> None:
        self._grant(self.admin, "admin-token")
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["requested_by"])
        self._clean_review()
        order = OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy", source=f"{ORDER_SOURCE}channel:now")
        now = timezone.now()
        transitions: list[str] = []

        def expire_during_forge_read(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user") and not transitions:
                assert OnBehalfApproval.objects.live().filter(pk=order.pk).exists()
                transitions.append(request.url.path)
                OnBehalfApproval.objects.filter(pk=order.pk).update(
                    created_at=now - ORDER_LIFETIME - timedelta(seconds=1)
                )
            return self._answer_forge(request)

        with (
            httpx.Client(transport=httpx.MockTransport(expire_during_forge_read)) as forge,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=forge),
        ):
            result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 1, result
        assert len(transitions) == 1
        assert not self.posts
        order.refresh_from_db()
        assert order.consumed_at is None

    def test_same_slug_on_github_does_not_choose_the_gitlab_requester(self) -> None:
        self.ticket.issue_url = f"https://github.com/{_REPO}/pull/7"
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["issue_url", "requested_by"])
        self._grant(self.user, "collaborator-token")
        self._clean_review()
        OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")
        github = OnBehalfApproval.record(f"github:{_TARGET}", "approve", "gitlab:amy")

        result = self._approve(forge="gitlab")

        assert result["code"] == 0, result
        github.refresh_from_db()
        assert github.consumed_at is None
        assert len(self.posts) == 1

    def test_consent_for_another_gitlab_host_does_not_authorize_this_merge_request(self) -> None:
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["requested_by"])
        self._grant(self.admin, "admin-token")
        self._clean_review()
        mirror = OnBehalfApproval.record(f"https://gitlab.example/{_REPO}/-/merge_requests/7", "approve", "gitlab:amy")

        result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 1, result
        assert not self.posts
        mirror.refresh_from_db()
        assert mirror.consumed_at is None

    def test_verdict_for_another_gitlab_host_does_not_authorize_this_merge_request(self) -> None:
        self.ticket.requested_by = "gitlab:amy"
        self.ticket.save(update_fields=["requested_by"])
        self._grant(self.admin, "admin-token")
        self._clean_review(url=f"https://gitlab.example/{_REPO}/-/merge_requests/7")
        consent = OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy")

        result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 1, result
        assert "clean review" in str(result["message"])
        assert not self.posts
        consent.refresh_from_db()
        assert consent.consumed_at is None

    def test_slack_requester_spends_their_existing_gitlab_consent(self) -> None:
        OperatorIdentity.objects.create(user=self.admin, platform="slack", handle="U-AMY")
        self.ticket.requested_by = "slack:U-AMY"
        self.ticket.save(update_fields=["requested_by"])
        self._grant(self.admin, "admin-token")
        self._clean_review()
        consent = OnBehalfApproval.record(_TARGET, "approve", "gitlab:amy")
        later = OnBehalfApproval.record(_TARGET, "approve", "slack:U-AMY")

        result = self._approve(_ADMIN_EMAIL)

        assert result["code"] == 0, result
        assert OnBehalfAudit.objects.get().approval_id == consent.pk
        later.refresh_from_db()
        assert later.consumed_at is None

    def test_consent_uses_the_merge_request_at_the_end_of_the_project_path(self) -> None:
        repo = "org/-/merge_requests/2/repo"
        url = f"https://gitlab.example/{repo}/-/merge_requests/7"
        consent = OnBehalfApproval.record(url, "approve", "gitlab:bo")

        assert consent.target == f"gitlab@gitlab.example:{repo}!7"
        assert OnBehalfApproval.objects.for_action(f"{url}/?tab=notes", "approve").get() == consent
        assert not OnBehalfApproval.objects.for_action(
            "https://gitlab.example/org/-/merge_requests/2", "approve"
        ).exists()

    def test_github_only_target_uses_its_own_author_and_account(self) -> None:
        self.ticket.issue_url = f"https://github.com/{_REPO}/pull/7"
        self.ticket.save(update_fields=["issue_url"])
        self.gitlab_exists = False
        OperatorIdentity.objects.create(user=self.user, platform="github", handle="bo-gh")
        OnBehalfApproval.record(self.ticket.issue_url, "approve", "gitlab:bo")
        host = SimpleNamespace(get_pr_author=lambda *, pr_url: "writer")
        with (
            patch.object(github, "code_host_for_url", return_value=host),
            patch.object(github, "read_forge_head", return_value=ForgeHead(_HEAD, approved_at_head=False)),
            patch.object(github.ForgeWriterRelay, "for_venue", return_value=object()),
            patch.object(github, "PersonAct") as writer,
        ):
            writer.return_value.perform.return_value = httpx.Response(200, json={"status": 200})

            result = self._approve(forge="github")

        assert result["code"] == 0, result
        request = writer.return_value.perform.call_args.args[0]
        assert (request.account, request.forge, request.head) == ("bo", "github", _HEAD)
        assert not self.posts

    def test_missing_grant_names_the_collaborators_setup_path(self) -> None:
        OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")

        result = self._approve()

        message = str(result["message"])
        assert "gitlab:bo" in message, result
        assert "/login/oauth/gitlab/approvals/" in message
        assert not self.posts

    def test_admin_renews_a_mounted_grant_used_by_https_approval(self) -> None:
        self._clean_review()
        OnBehalfApproval.record(_TARGET, "approve", "gitlab:bo")
        grant = self._grant(self.user, "expiring-token", expires_in=-1)
        forget_stored_grants()
        write_pass("gitlab/operator-oauth-client-secret", "app-secret")
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            {
                "gitlab": {
                    "client_id": "client",
                    "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                }
            },
        )
        self.enterContext(patch("teatree.core.models.operator_grant.secret_writable", return_value=False))
        with (
            TemporaryDirectory() as mount,
            patch.dict("os.environ", {"FACTORY_SECRET_DIR": mount, "FACTORY_ROLE": "mcp"}),
        ):
            container = mounted_container(grant.entry)
            assert container
            projection = Path(mount, container)
            projection.write_text(
                json.dumps({"access": "expiring-token", "refresh": "collaborator-refresh"}, separators=(",", ":")),
                encoding="utf-8",
            )
            assert read_mounted(grant.entry) == projection.read_text(encoding="utf-8")
            self.enterContext(patch("teatree.core.models.operator_grant.read_pass", side_effect=read_mounted))

            waiting = self._approve()

            assert waiting["code"] == 1, waiting
            assert "renewing" in str(waiting["message"])
            assert not self.posts
            with (
                patch("teatree.core.models.operator_grant.secret_writable", return_value=True),
                patch.object(operator_oauth, "client_for_url") as rotate,
                patch("teatree.core.models.operator_grant.write_pass") as store,
            ):
                rotate.return_value.request.return_value = httpx.Response(
                    200,
                    request=httpx.Request("POST", "https://gitlab.com/oauth/token"),
                    json={"access_token": "renewed-token", "refresh_token": "next-refresh", "expires_in": 3600},
                )
                operator_oauth.refresh_due_approval_grants()
                entry, value = store.call_args.args
                assert entry == grant.entry
                projection.write_text(value, encoding="utf-8")
            forget_stored_grants()

            approved = self._approve()

        assert approved["code"] == 0, approved
        [posted] = self.posts
        assert posted.headers["Authorization"] == "Bearer renewed-token"
