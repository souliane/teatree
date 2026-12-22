"""At the merge, the e2e gate judges the merge request's own repository and needs its changed files read."""

import os
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.dod_gate import record_override
from teatree.core.management.commands._clear_preflight import clear_e2e_refusal
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.e2e_blocked_outside import record_block
from teatree.core.models.e2e_bypass import E2EBypassApproval
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.deployment_mode import MODE_SETTING, SWITCHES
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry

CLIENT = "example-group/example-client"
TRACKER = "example-group/tracker"
BACKEND = "example-group/example-product"
PR_ID = 7
HEAD = "a" * 40
SCREEN = ["libs/feature/a.component.html"]
POSTED = f"https://gitlab.com/{CLIENT}/-/merge_requests/{PR_ID}#note_1"


def _unreadable() -> list[str]:
    msg = "the diff endpoint answered 502"
    raise RuntimeError(msg)


class _MergeGates(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        for name in SWITCHES:
            os.environ.pop(name, None)
        self.enterContext(
            declaring(
                [entry("client", CLIENT, mandatory_e2e=True), entry("product", BACKEND), entry("tracker", TRACKER)]
            )
        )
        self.enterContext(patch("teatree.core.gates.anti_vacuity_gate.check_anti_vacuity_attestation"))
        self.enterContext(patch("teatree.core.gates.rubric_gate.check_rubric_satisfied"))

    @staticmethod
    def owned_by(issue_url: str, slug: str = CLIENT) -> Ticket:
        ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url=issue_url)
        PullRequest.objects.create(
            ticket=ticket, url=f"https://gitlab.com/{slug}/-/merge_requests/{PR_ID}", repo=slug, iid=str(PR_ID)
        )
        return ticket

    @staticmethod
    def merge(read_diff: object, slug: str = CLIENT) -> None:
        assert_ticket_scoped_gates(PrRef(slug, PR_ID), head_sha=HEAD, read_diff=read_diff)  # type: ignore[arg-type]


class TestTheRepositoryJudgedIsTheMergeRequests(_MergeGates):
    def test_a_tracker_ticket_with_no_checkout_does_not_carry_a_screen_change_past_the_gate(self) -> None:
        self.owned_by(f"https://gitlab.com/{TRACKER}/-/issues/5")

        with pytest.raises(MergePreconditionError, match="customer-display-impacting"):
            self.merge(lambda: SCREEN)

    def test_a_request_in_a_repository_the_gate_does_not_cover_merges_whatever_its_ticket_names(self) -> None:
        self.owned_by(f"https://gitlab.com/{CLIENT}/-/issues/5", slug=BACKEND)

        self.merge(lambda: SCREEN, slug=BACKEND)


class TestTheChangedFilesMustBeRead(_MergeGates):
    def test_a_green_posted_run_does_not_stand_for_a_diff_nobody_read(self) -> None:
        ticket = self.owned_by(f"https://gitlab.com/{CLIENT}/-/issues/5")
        E2eMandatoryRun.objects.create(
            ticket=ticket, head_sha=HEAD, spec="e2e/a.spec.ts", result="green", posted_url=POSTED
        )

        with pytest.raises(MergePreconditionError, match="could not be read"):
            self.merge(_unreadable)

    def test_the_same_run_passes_once_the_diff_reads_and_names_no_spec(self) -> None:
        ticket = self.owned_by(f"https://gitlab.com/{CLIENT}/-/issues/5")
        E2eMandatoryRun.objects.create(
            ticket=ticket, head_sha=HEAD, spec="e2e/a.spec.ts", result="green", posted_url=POSTED
        )

        self.merge(lambda: ["api/serializers.py"])


class TestAnE2eBlockedOutsideTheFactoryLiftsNoMerge(_MergeGates):
    def test_a_change_with_no_runtime_frontend_code_and_no_spec_still_needs_its_run(self) -> None:
        for changed in (["api/serializers.py"], ["locales/de.json"], ["docs/locales/en.json"]):
            with self.subTest(changed=changed):
                ticket = self.owned_by(f"https://gitlab.com/{CLIENT}/-/issues/{len(changed[0])}")
                record_block(
                    ticket,
                    HEAD,
                    {"cause": "environment", "spec": "", "detail": "x", "noted": "2026-12-08"},
                    request_id=ticket.pull_requests.get().pk,
                )

                with pytest.raises(MergePreconditionError, match="customer-display-impacting"):
                    self.merge(lambda changed=changed: changed)
                PullRequest.objects.all().delete()


class TestTheClearAsksTheMergesOwnJudgement(_MergeGates):
    """An own-merge pass never holds a CLEAR the merge then refuses, and the merge never refuses what it cleared."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            patch("teatree.core.management.commands._clear_preflight.resolve_clear_changed_files", return_value=SCREEN)
        )
        self.enterContext(
            patch("teatree.core.management.commands._clear_preflight.resolve_clear_deleted_files", return_value=[])
        )
        self.ticket = self.owned_by(f"https://gitlab.com/{CLIENT}/-/issues/5")

    def clear(self) -> str | None:
        return clear_e2e_refusal(HEAD, None, slug=CLIENT, pr_id=PR_ID)

    def test_a_head_the_merge_refuses_is_not_cleared(self) -> None:
        record_block(
            self.ticket,
            HEAD,
            {"cause": "environment", "spec": "", "detail": "x", "noted": "2026-12-08"},
            request_id=self.ticket.pull_requests.get().pk,
        )

        assert self.clear()
        with pytest.raises(MergePreconditionError, match="customer-display-impacting"):
            self.merge(lambda: SCREEN)

    def test_the_owners_waiver_the_clear_spends_still_lets_the_merge_through(self) -> None:
        record_override(self.ticket, "the owner waived it", "U0OWNER")
        E2EBypassApproval.record(ticket=self.ticket, head_sha=HEAD, approver_id="U0OWNER")

        assert self.clear() is None
        assert not E2EBypassApproval.objects.filter(ticket=self.ticket, consumed_at__isnull=True).exists()
        self.merge(lambda: SCREEN)
