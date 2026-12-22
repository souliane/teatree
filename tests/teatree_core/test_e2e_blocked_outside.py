"""An e2e blocked from outside the factory does not hold shipping and leaves one note; one that ran must pass."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import E2EMandatoryGateError, GateInputs, check_e2e_mandatory
from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.e2e_blocked_outside import BLOCKED_KEY
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun, E2eRunEvidence
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._published_e2e_requests import serving_e2e_requests

_COMMAND = "teatree.core.evidence.e2e_block_statement"
_HEAD, _RAN_RED, _OTHER = "a" * 40, "b" * 40, "c" * 40
_SPEC = "e2e/playwright/shop/cart.spec.ts"
_DETAIL = "the tenant DEV relay is unreachable from the slot (no route to the egress host)"


class TestAnE2eBlockedOutsideTheFactory(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(
            issue_url="https://example.com/i/71", overlay="t3-teatree", role=Ticket.Role.AUTHOR
        )
        self.forge = self.enterContext(serving_e2e_requests())
        self.request = PullRequest.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            url="https://gitlab.com/acme/web/-/merge_requests/9",
            repo="acme/web",
            iid="9",
        )

    def _gate(self, head: str, *, legs: tuple[SpecLeg, ...] = (), repo: str = "", request_id: int = 0) -> None:
        check_e2e_mandatory(
            GateInputs(
                ticket=Ticket.objects.get(pk=self.ticket.pk),
                changed_files=["src/cart.component.ts"],
                head_sha=head,
                display_impacting=True,
                bypass_allowed=False,
                required_legs=legs,
                repo_slug=repo,
                request_id=request_id,
            )
        )

    def _blocked(
        self, head: str, *, cause: str = "egress", request_id: int | None = None, stderr: StringIO | None = None
    ) -> None:
        call_command(
            "ticket",
            "e2e-blocked",
            str(self.ticket.pk),
            "--head-sha",
            head if request_id is None else f"{request_id}:{head}",
            "--cause",
            cause,
            "--spec",
            _SPEC,
            "--detail",
            _DETAIL,
            stderr=stderr,
        )

    def test_an_unreadable_request_cannot_receive_a_block_note(self) -> None:
        stderr = StringIO()
        with (
            patch(f"{_COMMAND}.publish_text") as publish,
            patch(f"{_COMMAND}.build_publish_host"),
            pytest.raises(SystemExit) as exc,
        ):
            self._blocked(_HEAD, stderr=stderr)

        assert exc.value.code == 1
        assert "no verified open merge request at this head" in stderr.getvalue()
        publish.assert_not_called()
        self.ticket.refresh_from_db()
        assert BLOCKED_KEY not in self.ticket.extra

    def test_requests_at_the_same_head_each_receive_one_block_note(self) -> None:
        other = PullRequest.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            url="https://gitlab.com/acme/api/-/merge_requests/9",
            repo="acme/api",
            iid="9",
        )
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))

        with patch(f"{_COMMAND}.publish_text") as publish, patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD, request_id=self.request.pk)
            self._gate(_HEAD, repo=self.request.repo)
            with pytest.raises(E2EMandatoryGateError):
                self._gate(_HEAD, repo=other.repo)

            self.forge.publish(FakeMergeRequest(other.url, head=_HEAD, source_branch="feature"))
            self._blocked(_HEAD, request_id=other.pk)
            self._blocked(_HEAD, request_id=self.request.pk)
            self._blocked(_HEAD, request_id=other.pk)

        assert [call.args[0].target for call in publish.call_args_list] == [self.request.url, other.url]

    def test_a_legacy_note_cannot_release_a_request_without_a_request_binding(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        self.ticket.merge_extra(
            merge_into_dicts={BLOCKED_KEY: {_HEAD: {"cause": "egress", "detail": _DETAIL, "noted": "then"}}}
        )

        with pytest.raises(E2EMandatoryGateError):
            self._gate(_HEAD, repo=self.request.repo)

    def test_the_noted_request_is_found_among_two_requests_to_the_same_repository(self) -> None:
        other = PullRequest.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            url="https://gitlab.com/acme/web/-/merge_requests/10",
            repo=self.request.repo,
            iid="10",
        )
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        self.forge.publish(FakeMergeRequest(other.url, head=_OTHER, source_branch="other"))

        with patch(f"{_COMMAND}.publish_text"), patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD, request_id=self.request.pk)

        self._gate(_HEAD, repo=self.request.repo)
        with pytest.raises(E2EMandatoryGateError):
            self._gate(_OTHER, repo=other.repo)

    def test_a_block_at_a_shared_head_passes_only_for_its_request(self) -> None:
        other = PullRequest.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            url="https://gitlab.com/acme/web/-/merge_requests/10",
            repo=self.request.repo,
            iid="10",
        )
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        self.forge.publish(FakeMergeRequest(other.url, head=_HEAD, source_branch="other"))

        with patch(f"{_COMMAND}.publish_text") as publish, patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD, request_id=self.request.pk)

        assert publish.call_args.args[0].target == self.request.url
        self._gate(_HEAD, repo=self.request.repo, request_id=self.request.pk)
        with pytest.raises(E2EMandatoryGateError):
            self._gate(_HEAD, repo=other.repo, request_id=other.pk)

    def _record_a_run_in_another_repository(self) -> None:
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.com", repo="acme/api", head_sha=_HEAD, spec=_SPEC, lane="api", target="dev", result="red"
        )
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_HEAD,
            spec=_SPEC,
            evidence=E2eRunEvidence(result="red", lane="api", target="dev", receipt=receipt),
        )

    def test_a_run_in_another_repository_does_not_hide_the_noted_block(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        with patch(f"{_COMMAND}.publish_text"), patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD)
        self._record_a_run_in_another_repository()

        self._gate(_HEAD, repo=self.request.repo)

    def test_a_run_in_another_repository_does_not_prevent_publication(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        self._record_a_run_in_another_repository()

        with patch(f"{_COMMAND}.publish_text") as publish, patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD)

        assert publish.call_args.args[0].target == self.request.url

    def test_an_unattributed_run_does_not_prevent_publication(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        run = E2eMandatoryRun.record(ticket=self.ticket, head_sha=_HEAD, spec=_SPEC, result="red")
        assert run.repository == ""

        with patch(f"{_COMMAND}.publish_text") as publish, patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD, request_id=self.request.pk)

        assert publish.call_args.args[0].target == self.request.url

    def test_a_run_on_a_different_forge_with_the_same_slug_cannot_release_the_gate(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        note = f"https://gitlab.example.test/{self.request.repo}/-/merge_requests/9#note_1"
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.example.test",
            repo=self.request.repo,
            head_sha=_HEAD,
            spec=_SPEC,
            lane="api",
            target="dev",
            result="green",
            posted_url=note,
        )
        run = E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_HEAD,
            spec=_SPEC,
            evidence=E2eRunEvidence(result="green", lane="api", target="dev", posted_url=note, receipt=receipt),
        )
        assert E2eMandatoryRun.objects.published().filter(pk=run.pk).exists()

        with pytest.raises(E2EMandatoryGateError, match="has no green PUBLISHED E2E evidence"):
            self._gate(_HEAD, repo=self.request.repo)

    def test_a_block_outside_the_factory_never_stands_in_for_a_changed_spec(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        leg = SpecLeg(_SPEC, "tenanta", frozenset({"dev"}))
        with patch(f"{_COMMAND}.publish_text"), patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD)

            self._gate(_HEAD)
            with pytest.raises(E2EMandatoryGateError):
                self._gate(_HEAD, legs=(leg,))

    def test_a_marked_ticket_ships_with_one_note_unless_its_e2e_ran_and_failed(self) -> None:
        self.forge.publish(FakeMergeRequest(self.request.url, head=_HEAD, source_branch="feature"))
        with pytest.raises(E2EMandatoryGateError):
            self._gate(_HEAD)

        with patch(f"{_COMMAND}.publish_text") as publish, patch(f"{_COMMAND}.build_publish_host"):
            self._blocked(_HEAD)
            self._blocked(_HEAD)

            self._gate(_HEAD)
            assert publish.call_count == 1
            note = publish.call_args.args[0].text
            assert _SPEC in note
            assert "egress" in note
            assert _DETAIL in note

            E2eMandatoryRun.record(ticket=self.ticket, head_sha=_RAN_RED, spec=_SPEC, result="red")
            with pytest.raises(SystemExit):
                self._blocked(_RAN_RED)
            with pytest.raises(E2EMandatoryGateError):
                self._gate(_RAN_RED)

            with pytest.raises(SystemExit):
                self._blocked(_OTHER, cause="the spec fails on the product")
            with pytest.raises(E2EMandatoryGateError):
                self._gate(_OTHER)

            E2eMandatoryRun.record(
                ticket=self.ticket, head_sha=_HEAD, spec=_SPEC, result="red", posted_url=f"{self.request.url}#note_1"
            )
            with pytest.raises(E2EMandatoryGateError):
                self._gate(_HEAD)
            assert publish.call_count == 1
