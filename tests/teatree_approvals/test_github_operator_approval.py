"""``t3 review approve`` on GitHub: the consenting person's approval, asked of the forge writer at the live head.

The writer, the forge reads and the person act are stood in for at their seams; people and repositories are invented.
"""

from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.approvals import github_operator_approval as github
from teatree.approvals.person_orders import OrderMissingError
from teatree.cli.review.operator_action import run_operator_action
from teatree.core.models import OnBehalfApproval, OperatorIdentity
from teatree.core.publishing.forge_head import ForgeHead
from teatree.forge_writer.owner_request import OwnerRequest, Verb
from teatree.forge_writer.relay import ForgeWriterRefusedError
from tests._consented_approve import no_consented_approve

HEAD = "c" * 40


@dataclass
class FakePersonAct:
    relay: object
    answer: httpx.Response | Exception = field(default_factory=lambda: httpx.Response(200, json={"status": 200}))
    asked: list[OwnerRequest] = field(default_factory=list)

    def perform(self, request: OwnerRequest, *, selected: OnBehalfApproval | None = None) -> httpx.Response:
        assert selected is not None
        self.asked.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class TestAGitHubApprovalGoesThroughTheWriter(TestCase):
    def setUp(self) -> None:
        self.enterContext(no_consented_approve())
        alice = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=alice, platform="gitlab", handle="alice", external_id="11")
        OperatorIdentity.objects.create(user=alice, platform="github", handle="alice-gh", external_id="21")
        OnBehalfApproval.record("https://github.com/org/repo/pull/7", "approve", "gitlab:alice")
        self.act = FakePersonAct(relay=None)
        self.author = "someone-else"
        host = SimpleNamespace(get_pr_author=lambda *, pr_url: self.author)
        self.enterContext(patch.object(github.ForgeWriterRelay, "for_venue", return_value=object()))
        self.enterContext(patch.object(github, "code_host_for_url", return_value=host))
        self.enterContext(patch.object(github, "read_forge_head", return_value=ForgeHead(HEAD, approved_at_head=False)))
        self.enterContext(patch.object(github, "PersonAct", side_effect=self._act))

    def _act(self, relay: object) -> FakePersonAct:
        self.act.relay = relay
        return self.act

    def test_the_person_s_approval_of_the_live_head_is_asked_of_the_writer_on_their_rung(self) -> None:
        assert run_operator_action("org/repo", 7, "approve", "github") == ("OK approved !7", 0)

        [asked] = self.act.asked
        assert (asked.verb, asked.project, asked.iid, asked.head) == (Verb.APPROVE, "org/repo", 7, HEAD)
        assert (asked.account, asked.forge) == ("alice", "github")

    def test_each_refusal_writes_nothing_and_says_why(self) -> None:
        rows = [
            ("unapprove", {}, "GitHub has no call that takes an approval back"),
            ("approve", {"author": "alice-gh"}, "alice-gh wrote org/repo#7, and GitHub never lets an author approve"),
            ("approve", {"relay": None}, "the forge writer socket is not configured"),
            ("approve", {"answer": ForgeWriterRefusedError("the head moved")}, "the head moved"),
            ("approve", {"answer": OrderMissingError("alice gave no live order")}, "alice gave no live order"),
            ("approve", {"answer": httpx.Response(409, json={})}, "the forge writer answered HTTP 409"),
            ("approve", {"answer": httpx.Response(307, json={})}, "the forge writer answered HTTP 307"),
        ]
        for action, change, said in rows:
            with self.subTest(said=said):
                self.author = change.get("author", "someone-else")
                self.act.answer = change.get("answer", httpx.Response(200, json={}))
                relay = change.get("relay", object())
                with patch.object(github.ForgeWriterRelay, "for_venue", return_value=relay):
                    message, code = run_operator_action("org/repo", 7, action, "github")

                assert (code, said in message) == (1, True), message

    def test_a_consent_given_only_for_the_gitlab_merge_request_of_that_path_and_number_is_refused(self) -> None:
        OnBehalfApproval.objects.all().delete()
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        message, code = run_operator_action("org/repo", 7, "approve", "github")

        assert (code, "was given for the GitLab merge request, not this GitHub pull request" in message) == (1, True)
        assert "record one for github:org/repo!7" in message
        assert (self.act.asked, OnBehalfApproval.objects.live().count()) == ([], 1)

    def test_a_person_with_no_github_login_is_refused_before_anything_is_read(self) -> None:
        OperatorIdentity.objects.filter(platform="github").delete()

        message, code = run_operator_action("org/repo", 7, "approve", "github")

        assert (code, "gitlab:alice needs both a GitLab and a GitHub login registered" in message) == (1, True)
        assert self.act.asked == []
