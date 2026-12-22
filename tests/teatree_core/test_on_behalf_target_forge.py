"""A consent names the forge it was given for: one path and number on GitLab and on GitHub are two consents.

A bare ``<project>!<number>`` is a GitLab merge request's key; a GitHub pull request's carries ``github:``.
"""

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.answering.on_behalf_order import consents
from teatree.core.models import OnBehalfApproval, OperatorIdentity
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent

GITLAB_URL = "https://gitlab.com/org/repo/-/merge_requests/7"
GITHUB_URL = "https://github.com/org/repo/pull/7"
GITLAB_KEY, GITHUB_KEY = "org/repo!7", "github:org/repo!7"


@pytest.mark.parametrize(
    ("target", "forge", "key"),
    [
        (GITLAB_URL, "", GITLAB_KEY),
        (GITHUB_URL, "", GITHUB_KEY),
        (GITLAB_KEY, "", GITLAB_KEY),
        (GITLAB_KEY, "github", GITHUB_KEY),
        (f" {GITHUB_KEY} ", "", GITHUB_KEY),
        ("ticket:5", "github", "ticket:5"),
        ("https://github.com/org/repo/issues/9", "", "https://github.com/org/repo/issues/9"),
    ],
)
def test_the_one_key_names_a_github_pull_request_s_forge(target: str, forge: str, key: str) -> None:
    assert canonical_on_behalf_target(target, forge=forge) == key


class TestAConsentIsForTheForgeItWasGivenFor(TestCase):
    def test_a_consent_on_one_forge_never_answers_for_the_other(self) -> None:
        for given, asked in ((GITLAB_URL, GITHUB_URL), (GITHUB_URL, GITLAB_URL), (GITLAB_KEY, GITHUB_KEY)):
            with self.subTest(given=given, asked=asked):
                OnBehalfApproval.objects.all().delete()
                OnBehalfApproval.record(given, "approve", "gitlab:alice")

                assert (consents(given, "approve").count(), consents(asked, "approve").count()) == (1, 0)

    def test_one_path_and_number_on_both_forges_are_two_consents(self) -> None:
        on_gitlab = OnBehalfApproval.record(GITLAB_URL, "approve", "gitlab:alice")
        on_github = OnBehalfApproval.record(GITHUB_URL, "approve", "gitlab:alice")

        assert [row.pk for row in consents(GITLAB_KEY, "approve")] == [on_gitlab.pk]
        assert [row.pk for row in consents(GITHUB_KEY, "approve")] == [on_github.pk]

    def test_spending_the_consent_on_one_forge_leaves_the_other_live(self) -> None:
        alice = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=alice, platform="gitlab", handle="alice", external_id="11")
        for spent, kept in ((GITHUB_KEY, GITLAB_KEY), (GITLAB_KEY, GITHUB_KEY)):
            with self.subTest(spent=spent):
                OnBehalfApproval.objects.all().delete()
                OnBehalfApproval.record(GITLAB_KEY, "approve", "gitlab:alice")
                OnBehalfApproval.record(GITHUB_KEY, "approve", "gitlab:alice")

                order = Consent.spend("gitlab:alice", spent, "approve")

                assert order is not None
                assert order.target == spent
                assert (consents(spent, "approve").count(), consents(kept, "approve").count()) == (0, 1)
