"""The published-message gate: a merge publishes only a scanned title/body (§17.4.3 step 7).

Before this gate the merge request sent no commit message, so the forge's template
copied the PR body onto the default branch unscanned, AI footer included. Every
merge route crosses ``execute_bound_merge``; these drive it through the keystone and
the no-CLEAR sweep route with only the GitLab HTTP client stubbed.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PrMessage
from teatree.core.gates.merge_message_gate import scanned_merge_message
from teatree.core.merge import MergePreconditionError, execute_bound_merge, merge_ticket_pr
from teatree.core.models import MergeClear, PullRequest, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.utils.pr_ref import PrRef
from tests._forge_stub import CLEAN_PR_BODY, CLEAN_PR_TITLE
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.teatree_core.test_merge_execution import _SHA, _clear, _merge_calls, _record_merge_safe_verdict

_FOOTER = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
_REF = PrRef(slug="souliane/teatree", pr_id=859)
_LEAKED_ADDRESS = "person" + "@" + "firm.tld"
_HOOK_ADMITTED_BODY = "Behavior preservation: the selector moved verbatim, so the merge gate's choice is unchanged."
_STRUCTURED_QUOTE = '> "Never merge on a Friday," the owner wrote.'


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The author gate is exercised by test_merge_execution_author_gate.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _message_stub(*, title: str = CLEAN_PR_TITLE, body: str = CLEAN_PR_BODY) -> GitLabApiStub:
    return GitLabApiStub(title=title, description=body)


def _keystone(stub: GitLabApiStub, clear: MergeClear | None = None, *, squash: bool = True) -> None:
    if clear is None:
        clear = _clear(Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED))
    with patch_gitlab(stub):
        merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop", squash=squash)


def _bound_merge(stub: GitLabApiStub) -> str:
    _record_merge_safe_verdict(pr_id=859, sha=_SHA)
    with patch_gitlab(stub):
        return execute_bound_merge(ref=_REF, expected_head_oid=_SHA)


class TestScannedMergeMessage(TestCase):
    def test_a_robot_footer_refuses_and_names_the_trailer(self) -> None:
        with pytest.raises(MergePreconditionError, match="AI-signature") as refused:
            scanned_merge_message(_REF, PrMessage(title="Tidy the widget", body=f"Tidies it.\n\n{_FOOTER}"))
        assert "generated-with" in str(refused.value)

    def test_a_model_co_author_trailer_refuses(self) -> None:
        body = "Tidies it.\n\nCo-Authored-By: Claude <noreply@anthropic.com>"  # privacy-scan:allow fake trailer fixture
        with pytest.raises(MergePreconditionError, match="AI-signature"):
            scanned_merge_message(_REF, PrMessage(title="Tidy the widget", body=body))

    def test_a_footer_described_in_prose_is_not_a_trailer(self) -> None:
        message = PrMessage(title="Ban the footer", body=f"Refuses a body ending in `{_FOOTER}`.")
        assert scanned_merge_message(_REF, message) == message

    def test_a_merge_message_that_reproduces_the_owners_recorded_words_refuses_on_a_private_repo(self) -> None:
        quote = "the landing branch carries every finished change and nothing that was only started or half done"
        OwnerGrant.objects.create(quote=quote, source="slack:C1:1.1", recorded_by="listener", quote_found=True)
        message = PrMessage(title="Land the round", body=f"Scope:\n\n> {quote}\n")
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
            pytest.raises(MergePreconditionError, match="owner's own words") as refused,
        ):
            scanned_merge_message(_REF, message)
        assert "half done" not in str(refused.value)


@pytest.mark.real_merge_privacy_scan
class TestPublicTargetLeakScan(TestCase):
    _BODY = f"Rolls the widget out; ask {_LEAKED_ADDRESS}."

    def test_a_private_ip_bound_for_a_public_repo_is_refused_before_the_merge_request(self) -> None:
        stub = _message_stub(body="Connect to 10.24.8.9")  # privacy-scan:allow synthetic fixture
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            pytest.raises(MergePreconditionError, match="generic:private_ip"),
        ):
            _bound_merge(stub)
        assert _merge_calls(stub) == []

    def test_the_same_body_to_a_private_repo_merges(self) -> None:
        stub = _message_stub(body=self._BODY)
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False):
            assert _bound_merge(stub)
        assert _merge_calls(stub)

    def test_a_body_the_publish_hook_admitted_merges_to_a_public_repo(self) -> None:
        stub = _message_stub(body=_HOOK_ADMITTED_BODY)
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True):
            assert _bound_merge(stub)
        assert _merge_calls(stub)

    def test_a_structured_user_quote_bound_for_a_public_repo_is_refused(self) -> None:
        stub = _message_stub(body=_STRUCTURED_QUOTE)
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            pytest.raises(MergePreconditionError, match="blockquote-attributed"),
        ):
            _bound_merge(stub)
        assert _merge_calls(stub) == []

    def test_an_overlay_block_pattern_bound_for_a_public_repo_is_refused(self) -> None:
        stub = _message_stub(body="Ships widget-codename-7 to everyone.")
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [r"widget-codename-\d+"])),
            pytest.raises(MergePreconditionError, match="block:"),
        ):
            _bound_merge(stub)
        assert _merge_calls(stub) == []

    def test_unresolvable_overlay_rules_refuse_a_public_merge(self) -> None:
        stub = _message_stub()
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=None),
            pytest.raises(MergePreconditionError, match="overlay-rules-unresolvable"),
        ):
            _bound_merge(stub)
        assert _merge_calls(stub) == []


class TestClosingKeywordAtMerge(TestCase):
    def _own_issue(self, number: int = 4242) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url=f"https://gitlab.com/souliane/teatree/-/issues/{number}",
        )
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://gitlab.com/souliane/teatree/-/merge_requests/859",
            repo="souliane/teatree",
            iid="859",
        )

    def test_a_foreign_closing_keyword_is_refused_before_the_merge_request(self) -> None:
        stub = _message_stub(body="Tidies the widget.\n\nCloses #31")
        with pytest.raises(MergePreconditionError, match="closing keyword"):
            _bound_merge(stub)
        assert _merge_calls(stub) == []

    def test_a_closing_keyword_for_another_issue_is_refused_when_the_ticket_has_its_own(self) -> None:
        self._own_issue()
        with pytest.raises(MergePreconditionError, match="closing keyword"):
            scanned_merge_message(_REF, PrMessage(title="Tidy the widget", body="Closes #31"))

    def test_the_pull_requests_own_ticket_issue_may_be_closed(self) -> None:
        self._own_issue()
        message = PrMessage(title="Tidy the widget", body="Closes #4242")
        assert scanned_merge_message(_REF, message) == message


class TestKeystonePublishesOnlyTheScannedMessage(TestCase):
    def test_a_footer_body_is_refused_before_any_merge_request(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket)
        stub = _message_stub(body=f"Tidies the widget.\n\n{_FOOTER}\n")
        with pytest.raises(MergePreconditionError, match="AI-signature"):
            _keystone(stub, clear)

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert _merge_calls(stub) == []
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None

    def test_an_unreadable_message_is_refused_before_any_merge_request(self) -> None:
        stub = _message_stub(title="")
        with pytest.raises(MergePreconditionError, match="could not be read"):
            _keystone(stub)
        assert _merge_calls(stub) == []

    def test_a_clean_merge_sends_exactly_the_scanned_title_and_body(self) -> None:
        stub = _message_stub(title="Tidy the widget", body="Tidies the widget.\n\nKeeps the gears.")
        _keystone(stub)

        (payload,) = stub.merge_payloads
        assert payload["squash_commit_message"] == "Tidy the widget"
        assert payload["merge_commit_message"] == "Tidy the widget\n\nTidies the widget.\n\nKeeps the gears."

    def test_a_no_squash_merge_also_sends_the_scanned_message(self) -> None:
        stub = _message_stub(title="Tidy the widget", body="Tidies the widget.")
        stub.project = {"merge_method": "merge"}
        _keystone(stub, squash=False)

        (payload,) = stub.merge_payloads
        assert payload["squash"] is False
        assert payload["merge_commit_message"] == "Tidy the widget\n\nTidies the widget."


class TestSweepRouteIsGated(TestCase):
    def test_the_no_clear_bound_merge_refuses_a_footer_body(self) -> None:
        _record_merge_safe_verdict(pr_id=859, sha=_SHA)
        stub = _message_stub(body=f"Tidies the widget.\n\n{_FOOTER}")
        with (
            patch_gitlab(stub),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
        ):
            result = GlabPrApiClient().merge_pr_bound(slug="souliane/teatree", pr_id=859, expected_head_oid=_SHA)

        assert result.merged is False
        assert "AI-signature" in result.refusal
        assert _merge_calls(stub) == []
