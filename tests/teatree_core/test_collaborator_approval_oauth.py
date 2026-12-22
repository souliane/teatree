from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from teatree.core.models import ConfigSetting, OperatorGrant, OperatorIdentity
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.utils.forge_http import ForgeConnections, ForgeSession
from teatree.utils.secrets import write_pass


class TestCollaboratorApprovalOAuth(TestCase):
    def test_invited_collaborator_can_sign_in_and_authorize_their_own_grant(self) -> None:
        user = get_user_model().objects.create_user("bo")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="bo", external_id="2")
        Operator.objects.create(gitlab_handle="bo", slack_id="U0BO", role=OperatorRole.COLLABORATOR, user=user)
        ConfigSetting.objects.set_value(
            "operator_oauth_apps",
            value={
                "gitlab": {
                    "client_id": "forge-client",
                    "client_secret_pass_key": "gitlab/oauth-app",
                    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
                    "base_url": "https://gitlab.example",
                },
            },
        )

        def forge(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/user"):
                return httpx.Response(200, json={"id": 2, "username": "bo"})
            return httpx.Response(200, json={"access_token": "grant", "refresh_token": "refresh", "expires_in": 3600})

        write_pass("gitlab/oauth-app", "app-secret")
        with httpx.Client(transport=httpx.MockTransport(forge)) as transport:
            session = ForgeSession(ForgeConnections(max_connections=1), transport)
            self.enterContext(patch("teatree.core.operator_auth.operator_oauth.client_for_url", return_value=session))
            self._flow("operator-oauth-start")
            self._flow("operator-oauth-approvals")

        grant = OperatorGrant.objects.get(user=user, forge="gitlab")
        assert grant.reveal().access_token == "grant"
        user.refresh_from_db()
        assert not user.is_staff
        assert not user.is_superuser

    def _flow(self, route: str) -> None:
        start = self.client.get(reverse(route, args=["gitlab"]))
        assert start.status_code == 302, start.content
        query = parse_qs(urlsplit(start.headers["Location"]).query)
        assert "state" in query, start.headers["Location"]
        state = query["state"][0]
        finish = self.client.get(reverse("operator-oauth-callback", args=["gitlab"]), {"code": "code", "state": state})
        assert finish.status_code == 302, finish.content
        assert finish.headers["Location"] == reverse("dash:index")
