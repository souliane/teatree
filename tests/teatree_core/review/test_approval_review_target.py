from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.backends.apps import _forge_head_for_url
from teatree.backends.gitlab.approval_at_head import forget_forge_heads
from teatree.core.models import ReviewVerdict
from teatree.core.review.review_flow import ReviewState
from teatree.core.review.review_flow_state import approval_review
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from tests.factories import TicketFactory

_REPO = "example-team/mirrored"
_HEAD = "a" * 40
_MIRROR = "https://gitlab.example"
_MIRROR_API = f"{_MIRROR}/api/v4"
_URL = f"{_MIRROR}/{_REPO}/-/merge_requests/7"


class TestApprovalReviewTarget(TestCase):
    def test_explicit_gitlab_target_is_used_for_head_threads_and_checks(self) -> None:
        forget_forge_heads()
        self.addCleanup(forget_forge_heads)
        ReviewVerdict.objects.create(
            ticket=TicketFactory(issue_url=_URL, role="reviewer"),
            slug=_REPO,
            pr_id=7,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            gh_verify_result="green",
        )
        visited: list[httpx.URL] = []

        def forge(request: httpx.Request) -> httpx.Response:
            visited.append(request.url)
            endpoint = request.url.path.rsplit("/", 1)[-1]
            match endpoint:
                case "7":
                    reply = {"sha": _HEAD, "state": "opened", "author": {"username": "writer"}}
                case "approvals":
                    reply = {"approved_by": []}
                case "pipelines":
                    reply = [{"id": 100, "sha": _HEAD, "status": "success", "source": "push"}]
                case "discussions" | "notes" | "versions":
                    reply = []
                case _:
                    raise AssertionError(request.url)
            return httpx.Response(200, json=reply)

        credential = ForgeTokenResolution("gitlab_token", "", ForgeTokenState.TOKEN, "test-reader")
        with (
            patch.dict("os.environ", {"GITLAB_URL": _MIRROR_API}),
            patch.dict(
                "teatree.core.publishing.forge_head._head_readers", dict.fromkeys((False, True), _forge_head_for_url)
            ),
            patch("teatree.backends.gitlab.approval_at_head.resolve_url_token", return_value=credential),
            patch("teatree.core.merge.ci_rollup.resolve_slug_token", return_value=credential),
            httpx.Client(transport=httpx.MockTransport(forge)) as transport,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=transport),
        ):
            decision = approval_review(_URL, _HEAD, base_url=_MIRROR_API)

        assert decision.state is ReviewState.APPROVABLE
        assert {url.host for url in visited} == {"gitlab.example"}
        assert {url.path.rsplit("/", 1)[-1] for url in visited} >= {"7", "discussions", "pipelines"}
