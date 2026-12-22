from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.cli.review.operator_target import ReviewRequester, review_requester
from teatree.core.models import OperatorIdentity, Ticket


class TestReviewRequester(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict("os.environ", {"GITLAB_URL": "https://gitlab.com/api/v4"}))

    def test_unknown_target_keeps_owner_channel(self) -> None:
        assert review_requester("org/repo!7", owner_id="U-OWNER", owner_channel="D-OWNER") == ReviewRequester(
            "", "U-OWNER", "D-OWNER"
        )

    def test_known_requester_without_slack_identity_is_never_given_the_owners_channel(self) -> None:
        user = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="alice", external_id="101")
        Ticket.objects.create(issue_url="https://gitlab.com/org/repo/-/merge_requests/7", requested_by="gitlab:alice")

        assert review_requester("org/repo!7", owner_id="U-OWNER", owner_channel="D-OWNER") == ReviewRequester(
            "gitlab:alice", "", ""
        )

    def test_bare_reference_uses_the_configured_host(self) -> None:
        for handle, host in (("alice", "gitlab.com"), ("bea", "forge.example")):
            user = get_user_model().objects.create_superuser(username=handle, email="", password=None)
            OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
            OperatorIdentity.objects.create(user=user, platform="slack", handle=f"U-{handle.upper()}")
            Ticket.objects.create(
                issue_url=f"https://{host}/org/repo/-/merge_requests/7", requested_by=f"gitlab:{handle}"
            )

        with patch.dict("os.environ", {"GITLAB_URL": "https://forge.example/api/v4"}):
            assert review_requester("org/repo!7", owner_id="U-OWNER", owner_channel="D-OWNER") == ReviewRequester(
                "gitlab:bea", "U-BEA", ""
            )

    def test_bare_reference_without_a_host_is_refused(self) -> None:
        with (
            patch.dict("os.environ", {"GITLAB_URL": "/api/v4"}),
            pytest.raises(ValueError, match="GitLab host"),
        ):
            review_requester("org/repo!7", owner_id="U-OWNER", owner_channel="D-OWNER")
